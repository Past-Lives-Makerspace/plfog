"""Who holds Financials (#1892), and who may give it or take it away.

Financials (``AdminCapability.Capability.FINANCIALS``) opens Past Lives' money: every amount on Payments and
Reports (:class:`billing.scope.PaymentsScope`), the money changing Reconciliation actions and the monthly money
report. Being an admin is not enough, and only a holder may change who holds it, so an admin cannot let
themselves in. Any admin may give the first one, and only the first: once a grant exists, whether or not its
holder can still use it, suspending or deactivating the holders lets nobody in. ``manage.py give_financials`` gives it
from the server whoever holds it (:func:`give_from_server`), which takes access to the server, not the Admin role.

A *holder* here is someone who can use it today (:func:`holders`): an Active member with an account that can sign
in. A grant left on someone suspended, departed or never signed up shows them nothing, and does not make them someone
the last holder could leave it to.

:meth:`Member.sync_admin_capabilities` and :meth:`Member.set_admin_capability` call :func:`check_change` before
they write, so no page or crafted POST gets around the rule.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import transaction

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser, User
    from django.db.models import QuerySet

    from membership.models import Member

#: What a refused person reads, on the page and in the View As menu.
LOCKED_MESSAGE = "Only someone who holds Financials can change this."


class FinancialsGrantError(Exception):
    """Giving or taking away Financials was refused; ``str()`` is what the person reads."""


def holders() -> QuerySet[Member]:
    """The members who hold Financials and can use it: Active, with an account that can sign in."""
    from membership.models import AdminCapability, Member

    return Member.objects.filter(
        admin_capabilities__capability=AdminCapability.Capability.FINANCIALS,
        status=Member.Status.ACTIVE,
        user__is_active=True,
    )


def is_holder(user: AbstractBaseUser | AnonymousUser | None) -> bool:
    """True when ``user``'s member is one of the :func:`holders`. Never true of the admin role by itself."""
    return user is not None and user.pk is not None and holders().filter(user_id=user.pk).exists()


def may_change(user: AbstractBaseUser | AnonymousUser | None) -> bool:
    """True when ``user`` may give Financials or take it away: a holder, or any admin while no grant exists at all.

    A grant nobody can use still counts here, so an admin cannot open the first grant by suspending the holders.
    Admin is the actual role (:func:`hub.view_as.compute_actual_roles`), so a View As preview changes nothing.
    ``None`` (a change nobody is named for) may not.
    """
    from membership.models import AdminCapability

    if is_holder(user):
        return True
    return (
        _is_admin(user)
        and not AdminCapability.objects.filter(capability=AdminCapability.Capability.FINANCIALS).exists()
    )


def _is_admin(user: AbstractBaseUser | AnonymousUser | None) -> bool:
    from hub.view_as import ROLE_ADMIN, compute_actual_roles

    return ROLE_ADMIN in compute_actual_roles(user)


def lock() -> None:
    """Let one change to who holds Financials run at a time; needs an open transaction.

    The billing settings row stands for the whole group, since locking the grants themselves would let two people
    both give the "first" one, or two holders each remove the other.
    """
    from billing.models import BillingSettings

    BillingSettings.load()
    BillingSettings.objects.select_for_update().get(pk=1)


def check_change(member: Member, *, grant: bool, by: AbstractBaseUser | None) -> None:
    """Refuse giving ``member`` Financials (``grant``) or taking it away when ``by`` may not.

    Call it after :func:`lock`, in the same transaction as the write.

    Raises:
        FinancialsGrantError: ``by`` may not change it, ``member`` has no account to use it with (whoever later
            linked one would be handed Financials), or ``member`` is the last holder.
    """
    if not may_change(by):
        raise FinancialsGrantError(LOCKED_MESSAGE)
    if grant and member.user_id is None:
        raise FinancialsGrantError(f"{member.display_name} needs an account before they can have Financials.")
    if not grant and holders().filter(pk=member.pk).exists() and not holders().exclude(pk=member.pk).exists():
        raise FinancialsGrantError(
            f"{member.display_name} is the last person with Financials. Give it to someone else first."
        )


def give_from_server(member: Member, *, by: User) -> None:
    """Give ``member`` Financials whoever holds it now; the ``give_financials`` command's one step.

    For the people meant to hold it whom the first holder has not added yet, and the way back in when every holder is
    gone. Only the command calls it, so it needs access to the server, never just the Admin role. Sends the grant
    email and writes the activity row.

    Raises:
        FinancialsGrantError: ``by`` is not an admin, or ``member`` holds it already or could not use it.
    """
    from membership.models import AdminCapability, Member
    from membership.permission_grants import GRANTED, log_change, record

    capability = AdminCapability.Capability.FINANCIALS
    with transaction.atomic():
        lock()
        if not _is_admin(by):
            raise FinancialsGrantError("The person named by --by is not an admin.")
        if member.status != Member.Status.ACTIVE or member.user is None or not member.user.is_active:
            raise FinancialsGrantError("They must be an Active member with an account that can sign in.")
        if member.has_admin_capability(capability):
            raise FinancialsGrantError(f"{member.display_name} already has Financials.")
        member.admin_capabilities.create(capability=capability, granted_by=by)
        record(member, [capability], granted_by=by)
        log_change(member, capability, GRANTED, by=by)
