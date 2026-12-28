"""Who holds Financials (#1892), and who may give it or take it away.

Financials (``AdminCapability.Capability.FINANCIALS``) opens Past Lives' money: every amount on Payments and
Reports (:class:`billing.scope.PaymentsScope`), the money changing Reconciliation actions and the monthly money
report. Being an admin is not enough, and only a holder may change who holds it, so an admin cannot let
themselves in. While nobody holds it any admin may give the first one.

A *holder* here is someone who can use it today (:func:`holders`): an Active member with an account that can sign
in. A grant left on someone suspended, departed or never signed up counts for nothing, or the last such person
would lock everybody out.

:meth:`Member.sync_admin_capabilities` and :meth:`Member.set_admin_capability` call :func:`check_change` before
they write, so no page, crafted POST or command gets around the rule.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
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
    """True when ``user`` may give Financials or take it away: a holder, or any admin while nobody holds it.

    Admin is the actual role (:func:`hub.view_as.compute_actual_roles`), so a View As preview changes nothing.
    ``None`` (a change nobody is named for) may not.
    """
    from hub.view_as import ROLE_ADMIN, compute_actual_roles

    if is_holder(user):
        return True
    return ROLE_ADMIN in compute_actual_roles(user) and not holders().exists()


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
        FinancialsGrantError: ``by`` may not change it, or ``member`` is the last holder.
    """
    if not may_change(by):
        raise FinancialsGrantError(LOCKED_MESSAGE)
    if not grant and holders().filter(pk=member.pk).exists() and not holders().exclude(pk=member.pk).exists():
        raise FinancialsGrantError(
            f"{member.display_name} is the last person with Financials. Give it to someone else first."
        )
