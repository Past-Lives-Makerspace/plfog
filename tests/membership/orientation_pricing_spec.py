"""Specs for discounted orientation times (#1856, part 1): the one pricing rule, how a time's terms
travel, what a booking records, and the moves a member may not make between prices."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing import orientation_bills
from membership import orientations
from membership.models import (
    ChangeTarget,
    Member,
    OrientationAvailability,
    OrientationAvailabilityBlock,
    OrientationBooking,
    OrientationError,
    OrientationSlot,
    OrientationType,
)
from membership.orientation_pricing import PRICE_CHANGED_MESSAGE, PriceTerms, percent_off_cents
from tests.membership.factories import (
    GuildOrientationSettingsFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationAvailabilityBlockFactory,
    OrientationAvailabilityFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

_SESSION = {"id": "cs_discount_1", "url": "https://checkout.stripe.example/cs_discount_1"}
REGULAR = PriceTerms()
HALF = PriceTerms(price_kind="percent", percent_off=50)
FIFTH = PriceTerms(price_kind="percent", percent_off=20)
SLIDING = PriceTerms(price_kind="sliding", sliding_minimum_cents=500, sliding_suggested_cents=2500)
SLIDING_FREE = PriceTerms(price_kind="sliding")


def _type(**fields: Any) -> OrientationType:
    settings_obj = GuildOrientationSettingsFactory(allow_custom_requests=True)
    fields.setdefault("price_cents", 5000)
    fields.setdefault("name", "Lathe")
    return OrientationTypeFactory(guild=settings_obj.guild, **fields)


def _slot(orientation_type: OrientationType, terms: PriceTerms = REGULAR, *, days: float = 5) -> OrientationSlot:
    start = (timezone.now() + timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
    return OrientationSlotFactory(
        guild=orientation_type.guild,
        orientation_type=orientation_type,
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        **terms.fields(),
    )


def _window(orientation_type: OrientationType, terms: PriceTerms = REGULAR, *, days: int = 9) -> Any:
    start = (timezone.now() + timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
    return OrientationAvailabilityBlockFactory(
        guild=orientation_type.guild,
        orientation_type=orientation_type,
        starts_at=start,
        **terms.fields(),
    )


def _member(username: str) -> Member:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, email=f"{username}@example.com").member


def _recorded(booking: OrientationBooking) -> tuple[int | None, str, int | None]:
    booking.refresh_from_db()
    return booking.regular_price_cents, booking.discount_kind, booking.discount_percent


def describe_the_pricing_rule():
    def it_charges_the_regular_price_at_a_regular_time_and_at_a_custom_time():
        orientation_type = _type()
        for time in (None, _slot(orientation_type)):
            price = orientation_type.price_at(time)
            assert (price.cents, price.discount_kind, price.label, price.explainer) == (5000, "", "$50", "")

    def it_takes_the_percent_off_at_a_percent_off_time():
        price = _slot(_type(), HALF).price
        assert price.charge_cents(None) == 2500
        assert price.charge_cents(1) == 2500
        assert price.label == "50% off, $25"
        assert price.pays == "$25"
        assert price.explainer == "The regular price is $50. This time is 50% off, so you pay $25."

    def it_lets_the_member_choose_at_a_sliding_scale_time():
        price = _slot(_type(), SLIDING).price
        assert price.member_chooses
        assert price.charge_cents(1234) == 1234
        assert (price.label, price.suggested_dollars, price.pays) == ("Sliding scale, $25 suggested", "25", "")
        assert price.explainer == "The regular price is $50. This time is on a sliding scale."
        with pytest.raises(OrientationError, match=r"minimum for this orientation is \$5"):
            price.charge_cents(499)
        with pytest.raises(OrientationError, match=r"up to \$500"):
            price.charge_cents(50001)

    def it_takes_zero_at_a_sliding_scale_time_with_no_minimum():
        price = _slot(_type(), SLIDING_FREE).price
        assert price.charge_cents(0) == 0
        assert price.label == "Pay what you can"
        with pytest.raises(OrientationError, match=r"at least \$1"):
            price.charge_cents(50)

    @pytest.mark.parametrize(
        ("regular", "percent", "expected"),
        [
            (1999, 50, 1000),  # $9.995 rounds up to the cent
            (333, 33, 223),  # $2.2311
            (5000, 1, 4950),
            (5000, 99, 100),  # 50 cents would be under the $1 floor
            (150, 50, 100),
            (100, 50, 100),
            (50, 50, 50),  # a price already under $1 never goes up
        ],
    )
    def it_rounds_to_a_cent_and_stays_between_one_dollar_and_the_regular_price(
        regular: int, percent: int, expected: int
    ):
        assert percent_off_cents(regular, percent) == expected

    def it_caps_a_stored_minimum_at_a_regular_price_that_came_down():
        slot = _slot(_type(), SLIDING)
        shown = slot.price.quote
        slot.orientation_type.price_cents = 400
        assert slot.price.minimum_cents == 400
        assert slot.price.amount_hint == "At least $4, paid by card when you book."
        assert slot.price.charge_cents(400) == 400
        assert slot.price.quote != shown

    @pytest.mark.parametrize("cents", [100, 50])
    def it_calls_a_percent_the_floor_cancels_out_the_regular_price(cents: int):
        slot = _slot(_type(price_cents=cents), HALF)
        assert slot.price == slot.orientation_type.price_at(None)
        assert slot.discount_label == ""
        assert _recorded(orientations.request_orientation(slot, MemberFactory())) == (cents, "", None)

    @pytest.mark.parametrize("terms", [HALF, SLIDING])
    def it_ignores_a_times_terms_once_the_type_is_free_or_sliding_scale(terms: PriceTerms):
        slot = _slot(_type(), terms)
        orientation_type = slot.orientation_type
        orientation_type.price_cents = 0
        assert (slot.price.cents, slot.price.discount_kind, slot.discount_label) == (0, "", "")
        assert slot.price.label == "Free"
        orientation_type.price_cents = 5000
        orientation_type.is_donation = True
        orientation_type.donation_suggested_cents = 1500
        assert slot.price == orientation_type.price_at(None)
        assert (slot.price.label, slot.price.regular_cents) == ("Sliding scale, $15 suggested", 0)
        orientation_type.is_donation = False
        assert slot.discount_label

    def it_names_the_discount_for_a_schedule_line():
        orientation_type = _type()
        labels = [_slot(orientation_type, terms).discount_label for terms in (REGULAR, HALF, SLIDING)]
        assert labels == ["", "50% off", "Sliding scale"]
        assert OrientationAvailabilityBlockFactory().discount_label == ""

    def it_refuses_a_price_other_than_the_one_shown():
        orientation_type = _type()
        shown = orientation_type.price_at(_slot(orientation_type, HALF))
        now = orientation_type.price_at(_slot(orientation_type, FIFTH))
        shown.ensure_quoted(shown.quote)
        now.ensure_quoted("")
        with pytest.raises(OrientationError, match="price for this time just changed"):
            now.ensure_quoted(shown.quote)


def describe_what_the_database_refuses():
    @pytest.mark.parametrize(
        "bad",
        [
            {"price_kind": "percent"},
            {"price_kind": "percent", "percent_off": 0},
            {"price_kind": "percent", "percent_off": 100},
            {"price_kind": "percent", "percent_off": 50, "sliding_minimum_cents": 500},
            {"price_kind": "regular", "percent_off": 50},
            {"price_kind": "regular", "sliding_suggested_cents": 500},
            {"price_kind": "sliding", "percent_off": 50},
            {"price_kind": "sliding", "sliding_minimum_cents": 50},
            {"price_kind": "sliding", "sliding_minimum_cents": 50001},
            {"price_kind": "sliding", "sliding_suggested_cents": 99},
            {"price_kind": "sliding", "sliding_suggested_cents": 50001},
            {"price_kind": "sliding", "sliding_minimum_cents": 1000, "sliding_suggested_cents": 900},
            {"price_kind": "gift"},
        ],
    )
    def it_refuses_a_kind_that_does_not_match_its_numbers(bad: dict[str, Any]):
        slot = _slot(_type())
        with pytest.raises(IntegrityError), transaction.atomic():
            OrientationSlot.objects.filter(pk=slot.pk).update(**bad)

    def it_refuses_terms_on_hours_and_windows_for_any_orientation():
        guild = _type().guild
        row = OrientationAvailabilityFactory(open_window=True, guild=guild, orientation_type=None)
        window = OrientationAvailabilityBlockFactory(guild=guild)
        for rows in (OrientationAvailability.objects.filter(pk=row.pk), _windows(window)):
            with pytest.raises(IntegrityError), transaction.atomic():
                rows.update(**HALF.fields())

    @pytest.mark.parametrize(
        "bad",
        [
            {"discount_kind": "percent", "regular_price_cents": 5000},
            {"discount_kind": "percent", "discount_percent": 50, "regular_price_cents": None},
            {"discount_kind": "sliding", "regular_price_cents": None},
            {"discount_kind": "bill", "discount_percent": 5, "regular_price_cents": 5000},
            {"discount_percent": 50},
        ],
    )
    def it_refuses_a_booking_discount_that_does_not_match_its_numbers(bad: dict[str, Any]):
        booking = OrientationBookingFactory()
        with pytest.raises(IntegrityError), transaction.atomic():
            OrientationBooking.objects.filter(pk=booking.pk).update(**bad)


def _windows(window: OrientationAvailabilityBlock) -> Any:
    return OrientationAvailabilityBlock.objects.filter(pk=window.pk)


def describe_terms_from_hours():
    def _rule(orientation_type: OrientationType, terms: PriceTerms, /, **fields: Any) -> OrientationAvailability:
        owner = {"guild": orientation_type.guild, "orientation_type": orientation_type}
        return OrientationAvailabilityFactory(**{**owner, **terms.fields(), **fields})

    def it_puts_a_monthly_rows_terms_on_its_times_and_leaves_the_other_rows_regular():
        orientation_type = _type()
        today = timezone.localdate()
        anchor = today + timedelta(days=8)
        monthly = _rule(orientation_type, HALF, weekday=anchor.weekday(), cadence="monthly", anchor_date=anchor)
        weekly = _rule(orientation_type, REGULAR, weekday=(anchor.weekday() + 1) % 7)
        orientations.generate_slots(guild=orientation_type.guild)
        assert monthly.slots.exists() and weekly.slots.count() > monthly.slots.count()
        assert {slot.terms for slot in monthly.slots.all()} == {HALF}
        assert {slot.terms for slot in weekly.slots.all()} == {REGULAR}

    def it_updates_future_times_booked_or_not_when_the_row_changes_and_leaves_bookings_alone():
        orientation_type = _type()
        rule = _rule(orientation_type, HALF)
        orientations.generate_slots(guild=orientation_type.guild)
        first = rule.slots.order_by("starts_at").first()
        booking = orientations.request_orientation(first, MemberFactory())
        rule.terms = SLIDING
        rule.save()
        orientations.generate_slots(guild=orientation_type.guild)
        assert {slot.terms for slot in rule.slots.all()} == {SLIDING}
        assert booking.slot_id == first.pk
        assert _recorded(booking) == (5000, "percent", 50)

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_keeps_what_an_open_checkout_was_quoted(mock_create: Any):
        orientation_type = _type()
        rule = _rule(orientation_type, HALF)
        orientations.generate_slots(guild=orientation_type.guild)
        slot = rule.slots.order_by("starts_at").first()
        orientations.start_orientation_checkout(slot, MemberFactory())
        rule.terms = REGULAR
        rule.save()
        orientations.generate_slots(guild=orientation_type.guild)
        hold = OrientationBooking.objects.get(slot=slot)
        orientations.finalize_paid_booking(hold, payment_intent="pi_discount_1", amount_total=2500)
        assert hold.slot.__class__.objects.get(pk=slot.pk).terms == REGULAR
        assert _recorded(hold) == (5000, "percent", 50)
        assert hold.amount_paid_cents == 2500

    def it_writes_nothing_when_the_terms_already_agree(django_assert_num_queries: Any):
        orientation_type = _type()
        rule = _rule(orientation_type, HALF)
        orientations.generate_slots(guild=orientation_type.guild)
        with patch.object(type(orientations._future_generated(rule)), "update") as update:
            orientations.generate_slots(guild=orientation_type.guild)
        update.assert_not_called()

    def it_carries_terms_onto_open_windows_and_updates_them():
        orientation_type = _type()
        rule = _rule(orientation_type, HALF, open_window=True)
        rule.guild.guild_lead = rule.orienter
        rule.guild.save()
        orientations.generate_slots(guild=orientation_type.guild)
        assert {window.terms for window in rule.windows.all()} == {HALF}
        rule.terms = SLIDING
        rule.save()
        orientations.generate_slots(guild=orientation_type.guild)
        assert {window.terms for window in rule.windows.all()} == {SLIDING}

    def _turned(orientation_type: OrientationType, terms: PriceTerms, **fields: Any) -> tuple[Any, OrientationType]:
        """A row of ``orientation_type`` at ``terms`` with its times generated, and the guild's other orientation."""
        rule = _rule(orientation_type, terms, **fields)
        orientations.generate_slots(guild=orientation_type.guild)
        return rule, OrientationTypeFactory(guild=orientation_type.guild, name="Mill", price_cents=2000)

    def _turn(rule: OrientationAvailability, to: OrientationType | None, terms: PriceTerms = REGULAR) -> None:
        rule.orientation_type = to
        rule.terms = terms
        rule.save()
        orientations.generate_slots(guild=rule.guild)

    def it_replaces_the_open_times_when_the_row_turns_to_another_orientation():
        rule, mill = _turned(_type(), HALF)
        starts = set(rule.slots.values_list("starts_at", flat=True))
        _turn(rule, mill)
        assert starts and {slot.starts_at for slot in rule.slots.all()} == starts
        assert {(slot.orientation_type, slot.terms) for slot in OrientationSlot.objects.all()} == {(mill, REGULAR)}

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_keeps_a_booked_time_and_an_open_checkout_capped_and_detached(mock_create: Any):
        orientation_type = _type()
        rule, mill = _turned(orientation_type, HALF)
        booked, paying = list(rule.slots.order_by("starts_at")[:2])
        booking = orientations.request_orientation(booked, MemberFactory())
        orientations.start_orientation_checkout(paying, MemberFactory())
        _turn(rule, mill)
        for slot in (booked, paying):
            slot.refresh_from_db()
            assert (slot.orientation_type, slot.terms, slot.seats) == (orientation_type, HALF, 1)
            assert (slot.availability, slot.is_cancelled) == (None, False)
            assert rule.slots.get(starts_at=slot.starts_at).orientation_type == mill
        assert set(OrientationSlot.objects.filter(orientation_type=orientation_type)) == {booked, paying}
        assert _recorded(booking) == (5000, "percent", 50)
        # Its seat freed, the old time closes rather than going back on sale at the old price.
        orientations.cancel_orientation(booking, actor_label="the member")
        booked.refresh_from_db()
        assert booked.is_cancelled

    def _booked_then_turned(**fields: Any) -> tuple[OrientationAvailability, OrientationSlot, OrientationBooking]:
        """A 4 seat row at 50% off with one booking on its first time, turned to another orientation."""
        rule, mill = _turned(_type(), HALF, **fields)
        slot = rule.slots.order_by("starts_at").first()
        booking = orientations.request_orientation(slot, MemberFactory())
        _turn(rule, mill)
        slot.refresh_from_db()
        assert (slot.availability, slot.seats) == (None, 1)
        return rule, slot, booking

    def it_leaves_closed_a_time_whose_last_seat_freed_while_generation_ran():
        rule, slot, booking = _booked_then_turned()
        read = orientations._detached_times

        def read_then_cancelled(**scope: Any) -> list[OrientationSlot]:
            found = read(**scope)
            orientations.cancel_orientation(booking, actor_label="the member")
            return found

        with patch("membership.orientations._detached_times", side_effect=read_then_cancelled):
            _turn(rule, slot.orientation_type)
        slot.refresh_from_db()
        assert (slot.is_cancelled, slot.availability_id) == (True, None)
        fresh = rule.slots.get(starts_at=slot.starts_at)
        assert (fresh.is_cancelled, fresh.seats_remaining) == (False, 4)

    def it_takes_its_booked_time_back_when_the_row_turns_back():
        rule, slot, booking = _booked_then_turned()
        _turn(rule, slot.orientation_type, SLIDING)
        slot.refresh_from_db()
        assert (slot.availability, slot.seats, slot.seats_remaining, slot.terms) == (rule, 4, 3, SLIDING)
        assert OrientationSlot.objects.get(starts_at=slot.starts_at) == slot
        booking.refresh_from_db()
        assert booking.slot == slot
        assert _recorded(booking) == (5000, "percent", 50)
        before = list(OrientationSlot.objects.order_by("pk").values())
        assert orientations.generate_slots(guild=rule.guild) == 0
        assert list(OrientationSlot.objects.order_by("pk").values()) == before

    def it_takes_back_a_personal_rows_time_so_its_other_seats_can_be_booked():
        lead = MemberFactory()
        orientation_type = _type()
        orientation_type.guild.guild_lead = lead
        orientation_type.guild.save()
        rule = _rule(orientation_type, REGULAR, orienter=lead)
        orientations.generate_slots(guild=rule.guild)
        slot = rule.slots.order_by("starts_at").first()
        orientations.request_orientation(slot, MemberFactory())
        _turn(rule, OrientationTypeFactory(guild=rule.guild, name="Mill"))
        _turn(rule, orientation_type)
        open_then = OrientationSlot.objects.bookable().filter(starts_at=slot.starts_at)
        assert [(time.pk, time.seats_remaining) for time in open_then] == [(slot.pk, 3)]

    @pytest.mark.parametrize("other", ["orienter", "ends_at", "source", "is_cancelled"])
    def it_leaves_a_detached_time_that_is_not_the_rows(other: str):
        rule, slot, _booking = _booked_then_turned()
        unlike = {
            "orienter": MemberFactory(),
            "ends_at": slot.ends_at + timedelta(minutes=30),
            "source": OrientationSlot.Source.MANUAL,
            "is_cancelled": True,
        }
        OrientationSlot.objects.filter(pk=slot.pk).update(**{other: unlike[other]})
        _turn(rule, slot.orientation_type)
        slot.refresh_from_db()
        assert (slot.availability, slot.seats) == (None, 1)
        assert rule.slots.get(starts_at=slot.starts_at) != slot

    def it_never_takes_one_back_where_the_row_has_a_time_or_twice_at_one_start():
        rule, slot, _booking = _booked_then_turned()
        twin = OrientationSlot.objects.create(
            **{
                field.attname: getattr(slot, field.attname)
                for field in OrientationSlot._meta.concrete_fields
                if field.name != "id"
            }
        )
        # A leader called the row's own time there off: it stays off.
        own = rule.slots.get(starts_at=slot.starts_at)
        own.mark_cancelled(reason="Away")
        _turn(rule, slot.orientation_type)
        assert set(OrientationSlot.objects.filter(availability=None)) == {slot, twin}
        own.delete()
        orientations.generate_slots(guild=rule.guild)
        assert set(OrientationSlot.objects.filter(availability=None)) == {twin}

    def it_costs_no_more_queries_to_take_three_times_back_than_one():
        def queries(bookings: int) -> int:
            rule, mill = _turned(_type(), HALF, seats=1)
            lathe = rule.orientation_type
            for slot in rule.slots.order_by("starts_at")[:bookings]:
                orientations.request_orientation(slot, MemberFactory())
            _turn(rule, mill)
            assert OrientationSlot.objects.filter(guild=rule.guild, availability=None).count() == bookings
            with CaptureQueriesContext(connection) as captured:
                _turn(rule, lathe, HALF)
            assert not OrientationSlot.objects.filter(guild=rule.guild, availability=None).exists()
            return len(captured)

        assert queries(3) <= queries(1)

    def it_cancels_an_old_time_that_only_carries_history():
        rule, mill = _turned(_type(), HALF)
        slot = rule.slots.order_by("starts_at").first()
        booking = orientations.request_orientation(slot, MemberFactory())
        orientations.decline_orientation(booking)
        _turn(rule, mill)
        slot.refresh_from_db()
        assert (slot.is_cancelled, slot.availability) == (True, None)
        assert rule.slots.get(starts_at=slot.starts_at).orientation_type == mill

    @pytest.mark.parametrize("was_any", [True, False])
    def it_replaces_windows_when_the_row_turns_to_or_from_any_orientation(was_any: bool):
        orientation_type = _type()
        before, after = (None, orientation_type) if was_any else (orientation_type, None)
        terms_before, terms_after = (REGULAR, HALF) if was_any else (HALF, REGULAR)
        rule = _rule(orientation_type, terms_before, open_window=True, orientation_type=before)
        rule.guild.guild_lead = rule.orienter
        rule.guild.save()
        orientations.generate_slots(guild=orientation_type.guild)
        booked = rule.windows.order_by("starts_at").first()
        booking = orientations.request_block_orientation(
            booked, MemberFactory(), booked.starts_at, orientation_type=orientation_type
        )
        count = rule.windows.count()
        _turn(rule, after, terms_after)
        assert {(w.orientation_type, w.terms) for w in rule.windows.all()} == {(after, terms_after)}
        assert rule.windows.count() == count
        booked.refresh_from_db()
        assert (booked.is_cancelled, booked.availability, booked.terms) == (True, None, terms_before)
        booking.slot.refresh_from_db()
        assert (booking.slot.is_cancelled, booking.slot.terms) == (False, terms_before)
        assert OrientationAvailabilityBlock.objects.count() == count + 1

    def it_regenerates_a_retired_time_at_the_rows_terms_now():
        orientation_type = _type()
        rule = _rule(orientation_type, HALF)
        orientations.generate_slots(guild=orientation_type.guild)
        slot = rule.slots.order_by("starts_at").first()
        booking = orientations.request_orientation(slot, MemberFactory())
        orientations.cancel_orientation(booking, actor_label="the member")
        orientations.retire_open_slots(rule)
        rule.terms = FIFTH
        rule.save()
        orientations.generate_slots(guild=orientation_type.guild)
        slot.refresh_from_db()
        assert (slot.is_cancelled, slot.terms) == (True, HALF)
        assert rule.slots.get(starts_at=slot.starts_at).terms == FIFTH


def describe_what_a_booking_records():
    def it_records_the_regular_price_and_no_discount_at_a_regular_time():
        booking = orientations.request_orientation(_slot(_type()), MemberFactory())
        assert _recorded(booking) == (5000, "", None)

    def it_records_zero_as_the_regular_price_of_a_type_with_no_fixed_price():
        free = orientations.request_orientation(_slot(_type(price_cents=0)), MemberFactory())
        sliding = orientations.request_orientation(_slot(_type(is_donation=True)), MemberFactory())
        assert _recorded(free) == _recorded(sliding) == (0, "", None)

    def it_leaves_a_booking_from_before_unknown():
        assert _recorded(OrientationBookingFactory()) == (None, "", None)

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_sends_stripe_the_discounted_price_and_records_it(mock_create: Any):
        slot = _slot(_type(), HALF)
        orientations.start_orientation_checkout(slot, MemberFactory(), amount_cents=1, quote=slot.price.quote)
        assert mock_create.call_args.kwargs["amount_cents"] == 2500
        hold = OrientationBooking.objects.get(slot=slot)
        slot.orientation_type.price_cents = 9000
        slot.orientation_type.save()
        assert _recorded(hold) == (5000, "percent", 50)

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_sends_stripe_the_members_amount_at_a_sliding_scale_time(mock_create: Any):
        slot = _slot(_type(), SLIDING)
        orientations.start_orientation_checkout(slot, MemberFactory(), amount_cents=1500)
        assert mock_create.call_args.kwargs["amount_cents"] == 1500
        assert _recorded(OrientationBooking.objects.get(slot=slot)) == (5000, "sliding", None)

    def it_books_zero_at_a_sliding_scale_time_as_a_free_request():
        slot = _slot(_type(), SLIDING_FREE)
        booking = orientations.request_orientation(slot, MemberFactory(), quote=slot.price.quote)
        assert booking.status == OrientationBooking.Status.REQUESTED
        assert _recorded(booking) == (5000, "sliding", None)

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_carves_a_windows_segment_at_the_windows_price(mock_create: Any):
        orientation_type = _type()
        window = _window(orientation_type, HALF)
        orientations.start_block_orientation_checkout(
            window, MemberFactory(), window.starts_at, orientation_type=orientation_type
        )
        assert mock_create.call_args.kwargs["amount_cents"] == 2500
        booking = OrientationBooking.objects.get()
        assert booking.slot.terms == HALF
        assert _recorded(booking) == (5000, "percent", 50)

    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_charges_the_regular_price_for_a_custom_time(mock_create: Any):
        orientation_type = _type()
        _slot(orientation_type, HALF)
        orientations.start_custom_orientation_checkout(
            orientation_type.guild,
            MemberFactory(),
            timezone.now() + timedelta(days=3),
            orientation_type=orientation_type,
        )
        assert mock_create.call_args.kwargs["amount_cents"] == 5000
        assert _recorded(OrientationBooking.objects.get()) == (5000, "", None)

    def it_orients_a_member_for_the_regular_orientation():
        slot = _slot(_type(), HALF)
        member = MemberFactory()
        booking = orientations.request_orientation(slot, member, by_staff=True)
        booking.confirm()
        booking.mark_completed()
        assert member.is_oriented_for_type(slot.orientation_type)


def describe_a_price_that_changed_while_the_member_decided():
    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_refuses_before_any_hold_or_charge(mock_create: Any):
        slot = _slot(_type(), HALF)
        shown = slot.price.quote
        OrientationSlot.objects.filter(pk=slot.pk).update(**FIFTH.fields())
        with pytest.raises(OrientationError) as refused:
            orientations.start_orientation_checkout(slot, MemberFactory(), quote=shown)
        assert str(refused.value) == PRICE_CHANGED_MESSAGE
        mock_create.assert_not_called()
        assert not OrientationBooking.objects.exists()

    def it_never_books_for_free_a_time_that_stopped_being_free():
        slot = _slot(_type(), SLIDING_FREE)
        shown = slot.price.quote
        OrientationSlot.objects.filter(pk=slot.pk).update(**REGULAR.fields())
        with pytest.raises(OrientationError, match="just changed"):
            orientations.request_orientation(slot, MemberFactory(), quote=shown)
        assert not OrientationBooking.objects.exists()

    def it_leaves_no_carved_segment_behind_on_either_window_road():
        orientation_type = _type()
        window = _window(orientation_type, SLIDING_FREE)
        shown = orientation_type.price_at(window).quote
        _windows(window).update(**HALF.fields())
        for book in (orientations.request_block_orientation, orientations.start_block_orientation_checkout):
            with pytest.raises(OrientationError, match="just changed"):
                book(window, MemberFactory(), window.starts_at, orientation_type=orientation_type, quote=shown)
        assert not OrientationSlot.objects.exists()


def describe_bills():
    def _bill(orientation_type: OrientationType, amount_cents: int) -> OrientationBooking:
        return orientation_bills.send_bill(
            _member(f"billed{amount_cents}{orientation_type.pk}"),
            orientation_type,
            completed_on=timezone.localdate() - timedelta(days=1),
            oriented_by=None,
            amount_cents=amount_cents,
            sent_by=User.objects.create_user(username=f"biller{amount_cents}{orientation_type.pk}"),
        )

    def it_records_a_bill_below_the_regular_price_as_a_discount():
        assert _recorded(_bill(_type(), 3000)) == (5000, "bill", None)

    @pytest.mark.parametrize("amount", [5000, 6000])
    def it_records_no_discount_at_or_above_the_regular_price(amount: int):
        assert _recorded(_bill(_type(), amount)) == (5000, "", None)

    @pytest.mark.parametrize("fields", [{"price_cents": 0}, {"is_donation": True}])
    def it_records_no_discount_for_a_type_with_no_fixed_price(fields: dict[str, Any]):
        assert _recorded(_bill(_type(**fields), 100)) == (0, "", None)


class _Held:
    """A member's booking at ``terms``, with one open time ahead at each other price and two windows."""

    def __init__(self, name: str, terms: PriceTerms, *, confirmed: bool, paid: int = 2500) -> None:
        self.type = _type()
        slot = _slot(self.type, terms)
        self.booking = OrientationBookingFactory(
            slot=slot, member=_member(name), amount_paid_cents=paid, **slot.price.booking_fields()
        )
        if confirmed:
            self.booking.status = OrientationBooking.Status.CONFIRMED
        self.booking.save()

    def slot(self, terms: PriceTerms, *, days: float) -> OrientationSlot:
        return _slot(self.type, terms, days=days)

    def offered(self) -> set[int]:
        booking = OrientationBooking.objects.get(pk=self.booking.pk)
        options = orientations.change_options(booking)
        return {(option.target.slot or option.target.block).pk for option in options}  # type: ignore[union-attr]

    def ask(self, time: OrientationSlot | OrientationAvailabilityBlock) -> OrientationBooking:
        target = (
            ChangeTarget(starts_at=time.starts_at, slot=time)
            if isinstance(time, OrientationSlot)
            else ChangeTarget(starts_at=time.starts_at, block=time)
        )
        return orientations.change_orientation_time(self.booking, target)


def describe_a_member_changing_between_prices():
    @pytest.mark.parametrize("confirmed", [False, True])
    @pytest.mark.parametrize(
        ("held", "other"),
        [(HALF, REGULAR), (REGULAR, HALF), (HALF, FIFTH), (SLIDING, REGULAR), (SLIDING, SLIDING_FREE)],
    )
    def it_refuses_a_time_or_window_at_another_price(confirmed: bool, held: PriceTerms, other: PriceTerms):
        setup = _Held("chg", held, confirmed=confirmed)
        slot, window = setup.slot(other, days=6), _window(setup.type, other)
        assert setup.offered() == set()
        for time in (slot, window):
            with pytest.raises(OrientationError, match="different price"):
                setup.ask(time)
        booking = OrientationBooking.objects.get(pk=setup.booking.pk)
        assert (booking.slot_id, booking.change_requested_at) == (setup.booking.slot_id, None)
        assert not OrientationSlot.objects.filter(block=window).exists()

    @pytest.mark.parametrize("terms", [REGULAR, HALF, SLIDING])
    def it_offers_and_takes_a_time_at_the_same_price(terms: PriceTerms):
        setup = _Held("same", terms, confirmed=False)
        slot, window = setup.slot(terms, days=6), _window(setup.type, terms)
        assert setup.offered() == {slot.pk, window.pk}
        assert setup.ask(slot).slot_id == slot.pk
        assert _recorded(setup.booking)[0] == 5000

    def it_says_when_price_is_what_left_the_picker_empty():
        setup = _Held("why", HALF, confirmed=False)
        assert orientations.open_change_times(setup.booking) == ([], False)
        slot = setup.slot(REGULAR, days=6)
        assert orientations.open_change_times(setup.booking) == ([], True)
        slot.delete()
        _window(setup.type, REGULAR)
        assert orientations.open_change_times(setup.booking) == ([], True)

    def it_goes_by_what_the_booking_recorded_when_the_row_changed_after():
        setup = _Held("edited", HALF, confirmed=False)
        regular, half = setup.slot(REGULAR, days=6), setup.slot(HALF, days=7)
        OrientationSlot.objects.filter(pk=setup.booking.slot_id).update(**REGULAR.fields())
        assert setup.offered() == {half.pk}
        with pytest.raises(OrientationError, match="different price"):
            setup.ask(regular)

    def it_refuses_a_sliding_scale_time_whose_minimum_is_over_what_they_paid():
        setup = _Held("floor", SLIDING_FREE, confirmed=False, paid=0)
        dearer = setup.slot(SLIDING, days=6)
        OrientationSlot.objects.filter(pk=setup.booking.slot_id).update(**SLIDING.fields())
        assert setup.offered() == set()
        with pytest.raises(OrientationError, match="different price"):
            setup.ask(dearer)

    def it_counts_a_held_card_as_what_they_chose():
        setup = _Held("heldcard", SLIDING, confirmed=False, paid=0)
        OrientationBooking.objects.filter(pk=setup.booking.pk).update(authorized_cents=700)
        same = setup.slot(SLIDING, days=6)
        assert setup.offered() == {same.pk}

    def it_treats_a_booking_from_before_as_regular():
        setup = _Held("before", REGULAR, confirmed=False)
        OrientationBooking.objects.filter(pk=setup.booking.pk).update(regular_price_cents=None)
        regular = setup.slot(REGULAR, days=6)
        setup.slot(HALF, days=7)
        assert setup.offered() == {regular.pk}

    def it_checks_the_price_again_when_an_orientor_confirms():
        setup = _Held("confirm", HALF, confirmed=True)
        asked = setup.slot(HALF, days=6)
        booking = setup.ask(asked)
        OrientationSlot.objects.filter(pk=asked.pk).update(**REGULAR.fields())
        assert orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "unavailable"
        booking.refresh_from_db()
        assert (booking.slot_id, booking.change_requested_at) == (setup.booking.slot_id, None)

    def it_moves_a_confirmed_booking_at_the_same_price_on_confirm():
        setup = _Held("confirmsame", HALF, confirmed=True)
        asked = setup.slot(HALF, days=6)
        booking = setup.ask(asked)
        assert orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "change_confirmed"
        booking.refresh_from_db()
        assert (booking.slot_id, booking.amount_paid_cents) == (asked.pk, 2500)
        assert _recorded(booking) == (5000, "percent", 50)


def describe_staff_moving_a_discounted_booking():
    def it_keeps_the_amount_and_the_recorded_discount_and_the_price_of_the_time_held():
        setup = _Held("moved", HALF, confirmed=True)
        moved_to: datetime = timezone.now() + timedelta(days=12)
        orientations.move_orientation(setup.booking, moved_to, actor=None)
        booking = OrientationBooking.objects.get(pk=setup.booking.pk)
        assert booking.slot.starts_at == moved_to
        assert (booking.amount_paid_cents, booking.slot.terms) == (2500, HALF)
        assert _recorded(booking) == (5000, "percent", 50)
        half = setup.slot(HALF, days=6)
        setup.slot(REGULAR, days=7)
        assert setup.offered() >= {half.pk}
        assert all(
            (option.target.slot or option.target.block).terms == HALF  # type: ignore[union-attr]
            for option in orientations.change_options(booking)
        )


def describe_equipment_orientations():
    def it_unlocks_the_equipment_from_a_discounted_time():
        orientation_type = OrientationTypeFactory(equipment_owned=True, price_cents=5000)
        equipment = orientation_type.equipment
        assert equipment is not None
        slot = OrientationSlotFactory(guild=None, orientation_type=orientation_type, **HALF.fields())
        member = MemberFactory()
        booking = orientations.request_orientation(slot, member, by_staff=True)
        booking.confirm()
        booking.mark_completed()
        assert orientation_type.pk in member.completed_orientation_type_ids()
        # Staff seated them, so nobody was given a discount.
        assert _recorded(booking) == (5000, "", None)


def describe_a_seat_staff_give_by_hand():
    @pytest.mark.parametrize("terms", [REGULAR, HALF, SLIDING, SLIDING_FREE])
    def it_records_the_regular_price_and_no_discount(terms: PriceTerms):
        booking = orientations.request_orientation(_slot(_type(), terms), _member("seated"), by_staff=True)
        assert _recorded(booking) == (5000, "", None)
        assert booking.is_staff_seat

    @pytest.mark.parametrize("terms", [REGULAR, HALF, SLIDING, SLIDING_FREE])
    @pytest.mark.parametrize("confirmed", [True, False])
    def it_still_moves_among_times_like_the_one_it_holds(terms: PriceTerms, confirmed: bool):
        orientation_type = _type()
        booking = orientations.request_orientation(_slot(orientation_type, terms), _member("seated"), by_staff=True)
        if confirmed:
            booking.confirm()
        times = {
            _slot(orientation_type, other, days=6 + index).pk: other
            for index, other in enumerate((REGULAR, HALF, FIFTH, SLIDING, replace(SLIDING, sliding_minimum_cents=1000)))
        }
        times[_slot(orientation_type, SLIDING_FREE, days=11).pk] = SLIDING_FREE
        booking = OrientationBooking.objects.get(pk=booking.pk)
        offered = {option.target.slot.pk for option in orientations.change_options(booking)}  # type: ignore[union-attr]
        assert offered == {pk for pk, other in times.items() if other == terms}
        moved = OrientationSlot.objects.get(pk=offered.pop())
        changed = orientations.change_orientation_time(booking, ChangeTarget(starts_at=moved.starts_at, slot=moved))
        assert (changed.change_slot if confirmed else changed.slot) == moved
        assert _recorded(OrientationBooking.objects.get(pk=booking.pk)) == (5000, "", None)

    def it_is_refused_a_time_that_costs_differently():
        orientation_type = _type()
        booking = orientations.request_orientation(_slot(orientation_type, HALF), _member("seated"), by_staff=True)
        regular = _slot(orientation_type, REGULAR, days=6)
        with pytest.raises(OrientationError, match="different price"):
            orientations.change_orientation_time(booking, ChangeTarget(starts_at=regular.starts_at, slot=regular))

    @pytest.mark.parametrize(
        "fields",
        [
            {"amount_paid_cents": 5000},
            {"authorized_cents": 5000},
            {"billed_at": timezone.now()},
            {"discount_kind": "sliding"},
            {"regular_price_cents": 0},
            {"regular_price_cents": None},
        ],
    )
    def it_is_none_of_the_bookings_a_member_made_or_was_billed_for(fields: dict[str, Any]):
        booking = OrientationBookingFactory.build(slot=None, member=None, **{"regular_price_cents": 5000, **fields})
        assert not booking.is_staff_seat


def describe_a_dated_row():
    def it_generates_its_one_day_at_its_terms():
        orientation_type = _type()
        day: date = timezone.localdate() + timedelta(days=4)
        rule = OrientationAvailabilityFactory(
            guild=orientation_type.guild,
            orientation_type=orientation_type,
            date=day,
            weekday=day.weekday(),
            **SLIDING.fields(),
        )
        orientations.generate_slots(guild=orientation_type.guild)
        assert [slot.terms for slot in rule.slots.all()] == [SLIDING]
