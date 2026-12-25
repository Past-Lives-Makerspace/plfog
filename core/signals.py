"""Auth → SiteActivity instrumentation, and the replaced file cleanup every model save shares."""

from __future__ import annotations

from typing import Any

from allauth.account.signals import user_logged_in, user_logged_out, user_signed_up
from django.contrib.auth.signals import user_logged_in as django_user_logged_in
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver

from core.files import delete_replaced_after_save
from core.login_sessions import renew
from core.models import SiteActivity, StaffRequestMixin


@receiver(user_logged_in)
def _on_login(sender: Any, request: Any, user: Any, **kwargs: Any) -> None:
    SiteActivity.log(SiteActivity.Kind.LOGIN, actor=user)


@receiver(django_user_logged_in)
def _start_login_session(sender: Any, request: Any, user: Any, **kwargs: Any) -> None:
    """Django's signal, not allauth's: biometric unlock and the host relay call ``login()`` directly."""
    renew(request.session)


@receiver(user_logged_out)
def _on_logout(sender: Any, request: Any, user: Any, **kwargs: Any) -> None:
    SiteActivity.log(SiteActivity.Kind.LOGOUT, actor=user)


@receiver(user_signed_up)
def _on_signup(sender: Any, request: Any, user: Any, **kwargs: Any) -> None:
    from membership.models import MemberEmail

    # migrate_to_user was intentionally skipped in post_save during allauth signup
    # (to avoid setup_user_email's assertion). Run it now that allauth has finished
    # its own email setup.
    MemberEmail.objects.migrate_to_user(user)

    from membership.models import Member

    # A guest account (a class site signup with no roster record or invite) is not a new
    # member, so the admins are not told one joined.
    member = getattr(user, "member", None)
    if member is not None and member.status == Member.Status.GUEST:
        return

    from core.events.emit import emit

    # emit logs the MEMBER_SIGNUP SiteActivity (registry activity_kind="member_signup")
    # with actor=user, and resolves the admin audience via FOG_ADMINS — the global
    # admin resolver that replaces the prior is_staff=True scan.
    emit(
        "new_member_joined",
        actor=user,
        context={},
        title="New member joined",
        body=f"{user.get_username()} just signed up.",
        url="/members/",
        # Scope the idempotency bucket to THIS signup. With the default one-shot
        # period ("") the delivery ledger would record new_member_joined once and
        # silently drop the admin alert for every later signup.
        period=f"signup:{user.pk}",
    )


def clear_request_bells_on_delete(sender: type[Any], instance: StaffRequestMixin, **kwargs: Any) -> None:
    """``pre_delete`` receiver: a request deleted unanswered stops asking in the bell (#894 part 3).

    Connected per request model in its app's signals module. ``pre_delete`` fires for a
    single delete, a queryset delete and a cascade alike.
    """
    instance.clear_request_bells()


@receiver(post_save, dispatch_uid="core.delete_replaced_files")
def _delete_replaced_files(
    sender: type[models.Model],
    instance: models.Model,
    update_fields: frozenset[str] | None = None,
    using: str = "default",
    **kwargs: Any,
) -> None:
    """Every model: a file a save replaced leaves storage once the row is written (#1821).

    ``Model.save()`` notes the old key through :func:`core.files.delete_orphan_on_replace`; a
    save that raises never sends ``post_save``, so its file stays.
    """
    delete_replaced_after_save(instance, update_fields, using)
