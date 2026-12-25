"""What counts as a discount given (#1856, part 3): ``OrientationBookingQuerySet.discounted``, the one answer
the Discounts tab, its CSV and its print page read, over every status and money state a booking can be in."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from billing.models import PaymentRefund
from membership.models import OrientationBooking
from tests.billing.factories import PaymentRefundFactory
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

Status = OrientationBooking.Status
Refund = PaymentRefund.Status
ASKED = datetime(2026, 12, 1, 18, tzinfo=UTC)
CONFIRMED = datetime(2026, 12, 3, 18, tzinfo=UTC)
PAID = datetime(2026, 12, 9, 18, tzinfo=UTC)
KINDS: dict[str, dict[str, Any]] = {
    "sliding": {"discount_kind": "sliding"},
    "percent": {"discount_kind": "percent", "discount_percent": 50},
    "first": {"discount_kind": "first", "discount_percent": 50},
    "bill": {"discount_kind": "bill", "billed_at": ASKED, "bill_amount_cents": 2500},
}


def _booking(kind: str = "percent", **fields: Any) -> OrientationBooking:
    """A $50 orientation booked with ``kind``'s discount and $25 paid, unless ``fields`` say otherwise."""
    booking = OrientationBookingFactory(
        **{
            "status": Status.CONFIRMED,
            "confirmed_at": CONFIRMED,
            "regular_price_cents": 5000,
            "amount_paid_cents": 2500,
            "paid_at": PAID,
            **KINDS.get(kind, {}),
            **fields,
        }
    )
    OrientationBooking.objects.filter(pk=booking.pk).update(requested_at=ASKED)
    return booking


def _refund(booking: OrientationBooking, cents: int, status: str = Refund.SUCCEEDED) -> None:
    PaymentRefundFactory(registration=None, orientation_booking=booking, amount_cents=cents, status=status)


def _given() -> list[Any]:
    return list(OrientationBooking.objects.discounted())


def describe_a_paid_booking():
    @pytest.mark.parametrize("kind", list(KINDS))
    def it_counts_with_the_regular_price_less_what_was_paid_on_the_day_the_money_landed(kind: str):
        booking = _booking(kind)
        (row,) = _given()
        assert (row.pk, row.discount_cents, row.discounted_at) == (booking.pk, 2500, PAID)

    @pytest.mark.parametrize("status", [s for s in Status.values if s != Status.PENDING_PAYMENT])
    def it_counts_whatever_became_of_it_while_the_money_was_kept(status: str):
        _booking(status=status)
        assert len(_given()) == 1

    def it_is_dated_when_it_was_asked_for_when_it_charged_at_once():
        _booking(paid_at=None)
        assert _given()[0].discounted_at == ASKED

    @pytest.mark.parametrize("paid", [5000, 8000])
    def it_counts_with_no_discount_when_the_member_chose_the_regular_price_or_more(paid: int):
        _booking("sliding", amount_paid_cents=paid)
        assert [row.discount_cents for row in _given()] == [0]

    def it_never_counts_without_a_discount():
        _booking("none")
        _booking("none", regular_price_cents=None)
        assert _given() == []


def describe_a_refund():
    def it_counts_with_what_was_paid_before_a_refund_in_part():
        booking = _booking()
        _refund(booking, 1000)
        _refund(booking, 1000)
        assert [row.discount_cents for row in _given()] == [2500]

    @pytest.mark.parametrize("parts", [(2500,), (1000, 1500)])
    @pytest.mark.parametrize("kind", ["percent", "sliding"])
    def it_drops_a_booking_refunded_in_full(kind: str, parts: tuple[int, ...]):
        booking = _booking(kind)
        for cents in parts:
            _refund(booking, cents)
        assert _given() == []

    @pytest.mark.parametrize("status", [Refund.PENDING, Refund.FAILED])
    def it_ignores_a_refund_that_never_went_through(status: str):
        _refund(_booking(), 2500, status)
        assert len(_given()) == 1

    def it_reads_only_the_bookings_own_refunds():
        refunded, kept = _booking(), _booking()
        _refund(refunded, 2500)
        assert [row.pk for row in _given()] == [kept.pk]


def describe_money_not_in_hand():
    @pytest.mark.parametrize("kind", ["sliding", "percent", "first"])
    @pytest.mark.parametrize(
        "fields",
        [
            {"status": Status.PENDING_PAYMENT},
            {"status": Status.REQUESTED, "authorized_cents": 2500, "authorized_at": ASKED},
            {"status": Status.CONFIRMED, "authorized_cents": 2500, "authorized_at": ASKED},
            {"status": Status.DECLINED, "authorized_cents": 2500, "hold_released_at": ASKED},
        ],
    )
    def it_does_not_count_a_checkout_or_a_card_hold(kind: str, fields: dict[str, Any]):
        _booking(kind, amount_paid_cents=0, paid_at=None, **fields)
        assert _given() == []

    @pytest.mark.parametrize("fields", [{}, {"bill_cancelled_at": CONFIRMED}])
    def it_does_not_count_a_bill_unpaid_or_cancelled(fields: dict[str, Any]):
        _booking("bill", amount_paid_cents=0, paid_at=None, is_completed=True, **fields)
        assert _given() == []


def describe_nothing_on_a_sliding_scale():
    def _chose_nothing(status: str = Status.CONFIRMED, **fields: Any) -> OrientationBooking:
        return _booking("sliding", amount_paid_cents=0, paid_at=None, status=status, **fields)

    @pytest.mark.parametrize("completed", [True, False])
    def it_counts_the_whole_price_on_the_day_it_was_confirmed(completed: bool):
        _chose_nothing(is_completed=completed)
        (row,) = _given()
        assert (row.discount_cents, row.discounted_at) == (5000, CONFIRMED)

    def it_is_dated_when_it_was_asked_for_when_no_confirmation_was_noted():
        _chose_nothing(confirmed_at=None)
        assert _given()[0].discounted_at == ASKED

    @pytest.mark.parametrize("status", [s for s in Status.values if s != Status.CONFIRMED])
    def it_does_not_count_until_confirmed_nor_once_it_fell_through(status: str):
        _chose_nothing(status)
        assert _given() == []

    def it_does_not_count_a_seat_staff_gave_by_hand():
        slot = OrientationSlotFactory(
            orientation_type=OrientationTypeFactory(price_cents=5000), price_kind="sliding", sliding_minimum_cents=0
        )
        slot.book(OrientationBookingFactory().member, by_staff=True).confirm()
        assert _given() == []


def describe_whose_orientation_it_was():
    def it_puts_equipment_under_its_guild_and_names_equipment_with_none():
        guild = GuildFactory(name="Woodshop")
        laser = EquipmentFactory(name="Laser Cutter", guild=guild)
        lathe = EquipmentFactory(name="Old Lathe")

        def _on(**owner: Any) -> OrientationBooking:
            orientation_type = OrientationTypeFactory(**owner, name="Safety")
            return _booking(slot=OrientationSlotFactory(orientation_type=orientation_type, guild=owner["guild"]))

        ours = _on(guild=guild)
        on_laser = _on(guild=None, equipment=laser)
        on_lathe = _on(guild=None, equipment=lathe)
        rows = {row.pk: row for row in _given()}
        owners = {pk: (row.owner_guild_id, row.owner_equipment_id, row.owner_name) for pk, row in rows.items()}
        assert owners == {
            ours.pk: (guild.pk, None, "Woodshop"),
            on_laser.pk: (guild.pk, None, "Woodshop"),
            on_lathe.pk: (None, lathe.pk, "Old Lathe"),
        }
        assert [rows[b.pk].report_name for b in (ours, on_laser, on_lathe)] == [
            "Safety",
            "Safety, Laser Cutter",
            "Safety",
        ]


def describe_discount_label():
    def it_names_the_type_with_its_percent():
        labels = {kind: _booking(kind).discount_label for kind in [*KINDS, "none"]}
        assert labels == {
            "sliding": "Sliding scale time",
            "percent": "Percent off time (50%)",
            "first": "First orientation (50%)",
            "bill": "Bill below the regular price",
            "none": "",
        }
