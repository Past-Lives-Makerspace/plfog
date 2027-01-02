"""The abandoned carts on the Checkout report (#1951): who reached the payment page and did not pay.

A cart is one Stripe Checkout that ended unpaid (:meth:`classes.models.RegistrationQuerySet.abandoned_carts`),
so a group order is one cart with its whole amount, under the person paying. Within a period one person and
class is one cart, the latest. Names and amounts come from the sign-ups themselves; nothing here is stored.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, cast

from django.db.models import F, Min
from django.utils import timezone

from classes.models import Registration
from core.reports import money

if TYPE_CHECKING:
    from core.reports import ReportPeriod


@dataclass(frozen=True)
class AbandonedCart:
    """One person's unpaid cart for one class: when it ended, what the card would have paid, and what came after."""

    person: str
    class_record_id: int
    class_title: str
    when: datetime
    unpaid_cents: int
    came_back: bool

    @property
    def unpaid_label(self) -> str:
        """The unpaid amount, as the page shows it."""
        return money(self.unpaid_cents)

    @property
    def since_label(self) -> str:
        """What happened since: whether they signed up for the same class after all."""
        return "Came back and paid" if self.came_back else "Not back"


def first_cart_on() -> date | None:
    """The day of the oldest abandoned cart on record, None before there is one."""
    first = Registration.objects.abandoned_carts().aggregate(first=Min("cancelled_at"))["first"]
    return None if first is None else timezone.localdate(first)


def _payer_keys(seat: Registration) -> list[tuple[str, int | str]]:
    """Who pays for ``seat``: their email, and their member record when they have one."""
    email: tuple[str, int | str] = ("email", seat.payer_email.lower())
    return [email] if seat.payer_member_id is None else [email, ("member", seat.payer_member_id)]


def _started(seat: Registration) -> datetime:
    """When this try began: the sign-up, or for a place off the waitlist, when it was offered, not when they joined."""
    return max(seat.registered_at, seat.waitlist_notified_at or seat.registered_at)


def _last_paid(class_record_ids: Iterable[int], since: datetime) -> dict[tuple[int, str, int | str], datetime]:
    """When each payer last signed up for each of these classes, on any dates, from ``since``.

    A seat still owing money is not paid, and one an instructor or admin gave was nobody's purchase.
    """
    seats = (
        Registration.objects.filter(
            class_offering__class_record__in=class_record_ids,
            confirmed_at__gte=since,
            payment_due_cents__lte=F("amount_paid_cents"),
        )
        .exclude(source=Registration.Source.GIFTED)
        .select_related("class_offering", "gift")
        .order_by("confirmed_at")
    )
    return {
        (seat.class_offering.class_record_id, *key): cast("datetime", seat.confirmed_at)
        for seat in seats
        for key in _payer_keys(seat)
    }


def carts_in(period: ReportPeriod) -> tuple[AbandonedCart, ...]:
    """The period's abandoned carts, newest first, in two queries however many there are."""
    seats = (
        Registration.objects.abandoned_carts()
        .filter(cancelled_at__gte=period.month_start, cancelled_at__lt=period.month_end)
        .select_related("class_offering__class_record", "gift")
        .order_by("-cancelled_at", "-pk")
    )
    orders: dict[str, list[Registration]] = {}
    for seat in seats:
        orders.setdefault(seat.stripe_session_id, []).append(seat)
    latest: dict[tuple[str, int], list[Registration]] = {}
    for order in orders.values():  # newest first, so the first one met is the latest
        latest.setdefault((order[0].payer_email.lower(), order[0].class_offering.class_record_id), order)
    if not latest:
        return ()
    paid = _last_paid({record_id for _, record_id in latest}, min(_started(order[0]) for order in latest.values()))
    return tuple(
        AbandonedCart(
            person=order[0].payer_name,
            class_record_id=record_id,
            class_title=order[0].class_offering.class_record.title,
            when=cast("datetime", order[0].cancelled_at),
            unpaid_cents=sum(seat.amount_paid_cents - seat.released_credit_cents for seat in order),
            came_back=any(
                (at := paid.get((record_id, *key))) is not None and at > _started(order[0])
                for key in _payer_keys(order[0])
            ),
        )
        for (_, record_id), order in latest.items()
    )
