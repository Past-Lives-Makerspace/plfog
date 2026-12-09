"""Dollar credit spent where money is taken: the plan, the hold and its release (#1490 part 4).

Credit pays first and the card pays the rest. The spend is decided under the paying member's row
lock, the dollar counterpart of #787's equipment lock (``membership.equipment._locked_credit_balance``):
the balance is read inside the lock and the negative SPENT line is written before it is let go, so
two tabs spending one balance at once cannot both have it.

A class signup's SPENT lines are a hold while the row is PENDING. Releasing the hold (an abandoned
checkout, a re-mint at a new price) deletes them, as #787's unpaid hold takes its SPENT line with
it, because the spend never happened. Once the row confirms they are its payment.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import transaction

from billing.exceptions import CreditChangedError
from billing.models import Credit

if TYPE_CHECKING:
    from classes.models import Registration
    from membership.models import Member

#: Stripe refuses a USD charge under $0.50, so a card part is 0 or at least this.
STRIPE_MIN_CHARGE_CENTS = 50


@dataclass(frozen=True)
class CreditSpend:
    """How one price is paid: ``credit_cents`` from a balance of ``balance_cents``, the rest by card."""

    price_cents: int
    balance_cents: int
    credit_cents: int

    @property
    def card_cents(self) -> int:
        """What the card pays."""
        return self.price_cents - self.credit_cents

    @property
    def left_cents(self) -> int:
        """The credit still on the balance after this spend."""
        return self.balance_cents - self.credit_cents

    @property
    def covers(self) -> bool:
        """True when credit pays it all, so no card is needed."""
        return self.credit_cents > 0 and self.card_cents == 0


def plan_spend(price_cents: int, balance_cents: int) -> CreditSpend:
    """Credit first, the card the rest, and never a card part Stripe would refuse.

    A card part between 1 and 49 cents uses that much less credit so the card pays $0.50;
    a balance that covers the whole price covers it.
    """
    credit = max(0, min(balance_cents, price_cents))
    if 0 < price_cents - credit < STRIPE_MIN_CHARGE_CENTS:
        credit = max(0, price_cents - STRIPE_MIN_CHARGE_CENTS)
    return CreditSpend(price_cents=price_cents, balance_cents=max(0, balance_cents), credit_cents=credit)


def _lock_members(*member_ids: int | None) -> None:
    """Take the row locks on these members, in pk order so two spends never wait on each other crosswise."""
    from membership.models import Member

    ids = sorted({pk for pk in member_ids if pk is not None})
    list(Member.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))


def hold_for_registration(
    registration: Registration, member: Member | None, *, price_cents: int, shown_cents: int
) -> CreditSpend:
    """Hold ``member``'s credit against a PENDING class signup, replacing any hold it already has.

    The old hold goes back and the balance is read again inside the lock, so a re-mint at a new
    price or a changed choice spends exactly what this submission planned. ``member`` is None when
    the signup uses no credit. ``shown_cents`` is the credit the page showed: when the balance under
    the lock plans a different amount, nothing moves.

    Raises:
        CreditChangedError: If the credit this would spend differs from what the page showed.
    """
    if member is None and not registration.credit_cents:
        # Nothing to spend and nothing held: no lock, no write.
        spend = plan_spend(price_cents, 0)
        if spend.credit_cents != shown_cents:
            raise CreditChangedError
        return spend
    with transaction.atomic():
        held = list(Credit.objects.held_by(registration).values_list("member_id", flat=True))
        _lock_members(member.pk if member is not None else None, *held)
        Credit.objects.held_by(registration).delete()
        balance = Credit.objects.dollar_balance(member) if member is not None else 0
        spend = plan_spend(price_cents, balance)
        if spend.credit_cents != shown_cents:
            raise CreditChangedError
        if spend.credit_cents:
            Credit.objects.create(
                unit=Credit.Unit.DOLLARS,
                amount=-spend.credit_cents,
                member=member,
                kind=Credit.Kind.SPENT,
                registration=registration,
            )
        registration.credit_cents = spend.credit_cents
        registration.save(update_fields=["credit_cents"])
    return spend


def release_registration_hold(registration: Registration) -> int:
    """Give back the credit a PENDING class signup was holding; returns the cents released.

    Called inside the cancel that ends the hold, so the release and the cancel commit together.
    """
    released = registration.credit_cents
    Credit.objects.held_by(registration).delete()
    registration.credit_cents = 0
    return released


def settle_paid_hold(registration: Registration, *, planned_cents: int, member_id: int) -> int:
    """Make a paid signup's credit what its paid session was planned with; returns the cents still owed.

    The row's hold may not be that session's: a resume re-held credit for a newer session, or the
    checkout was abandoned and its hold released, before an older session was paid. A hold the
    session did not plan goes back, and credit it planned is taken again (``member_id``'s). Call
    inside the confirm's transaction.
    """
    if registration.credit_cents == planned_cents:
        return 0
    release_registration_hold(registration)
    if not planned_cents:
        return 0
    return planned_cents - retake_for_paid_registration(registration, member_id=member_id, cents=planned_cents)


def retake_for_paid_registration(registration: Registration, *, member_id: int, cents: int) -> int:
    """Take credit again for a checkout paid after its hold was released; returns the cents taken.

    The card already paid its part, so this takes what the balance still holds, up to ``cents``,
    and never refuses: whatever it cannot take stays owed on the signup. Call inside the confirm's
    transaction.
    """
    from membership.models import Member

    _lock_members(member_id)
    member = Member.objects.get(pk=member_id)
    taken = min(cents, Credit.objects.dollar_balance(member))
    if taken > 0:
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-taken, member=member, kind=Credit.Kind.SPENT, registration=registration
        )
    registration.credit_cents = max(0, taken)
    return registration.credit_cents
