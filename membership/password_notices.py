"""The email that tells someone their password was set, changed or removed (#1844).

A security notice, so it is not a notification anyone can turn off, and it goes to every verified
address on the account: whoever got into it could have changed which one is primary. Sent by
:class:`membership.models.Member`'s password methods, for the member's own change and an admin's.
A shared iPad's dummy account gets none.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from django.core.cache import cache
from django.tasks import task
from django.template.loader import render_to_string
from django.urls import reverse

from core.tasks import enqueue_on_commit
from core.urls_util import member_absolute_url

if TYPE_CHECKING:
    from membership.models import Member

#: What happened, as the subject says it: "Your Past Lives password was changed".
SET = "set"
CHANGED = "changed"
REMOVED = "removed"

#: How long a sent notice is remembered, so a second run of its task sends nothing.
_SENT_FOR = 7 * 24 * 60 * 60


def notify(member: Member, change: str, *, by_admin: bool) -> None:
    """Email ``member`` once this save commits that their password was ``change``.

    Raises:
        ValueError: ``change`` is not one of the three, or the member has no login account.
    """
    if change not in (SET, CHANGED, REMOVED):
        raise ValueError(f"Unknown password change: {change!r}")
    if member.user_id is None:
        raise ValueError(f"Member {member.pk} has no login account to tell")
    enqueue_on_commit(send_password_notice, member.user_id, change, by_admin, uuid.uuid4().hex)


def subject(change: str) -> str:
    """The email's subject line."""
    return f"Your Past Lives password was {change}"


def email_context(change: str, *, by_admin: bool) -> dict[str, Any]:
    """What ``membership/emails/password_changed.{txt,html}`` reads."""
    return {
        "headline": f"Your Password Was {change.title()}",
        "change": change,
        "by_admin": by_admin,
        "settings_url": member_absolute_url(f"{reverse('hub_user_settings')}?tab=account"),
        "login_url": member_absolute_url(reverse("account_login")),
    }


@task
def send_password_notice(user_id: int, change: str, by_admin: bool, batch: str) -> None:
    """One email per verified address. Safe to run twice: ``batch`` is this change's own token."""
    from allauth.account.models import EmailAddress

    from core.email import send

    context = email_context(change, by_admin=by_admin)
    text_body = render_to_string("membership/emails/password_changed.txt", context)
    html_body = render_to_string("membership/emails/password_changed.html", context)
    for email in EmailAddress.objects.filter(user_id=user_id, verified=True).values_list("email", flat=True):
        sent_key = f"password-notice:{batch}:{email.lower()}"
        if cache.get(sent_key):
            continue
        send(
            to=email,
            subject=subject(change),
            trigger_kind="auth.password_changed",
            text_body=text_body,
            html_body=html_body,
        )
        cache.set(sent_key, True, _SENT_FOR)
