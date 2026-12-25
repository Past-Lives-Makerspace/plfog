"""Specs for a member's first orientation discount (#1856, part 2): who is new, what they pay and where,
what the booking records, and what a later change, cancel or move does to it."""

from __future__ import annotations

from datetime import timedelta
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
    Equipment,
    Guild,
    Member,
    OrientationBooking,
    OrientationError,
    OrientationSlot,
    OrientationType,
)
from membership.orientation_pricing import PRICE_CHANGED_MESSAGE, PriceTerms
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationAvailabilityBlockFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

_SESSION = {"id": "cs_first_1", "url": "https://checkout.stripe.example/cs_first_1"}
CHECKOUT = "billing.stripe_utils.create_checkout_session"
REGULAR = PriceTerms()
FIFTH = PriceTerms(price_kind="percent", percent_off=20)
SLIDING = PriceTerms(price_kind="sliding", sliding_suggested_cents=2500)
Status = OrientationBooking.Status


def _guild(name: str = "Tech Guild") -> Guild:
    guild = GuildFactory(name=name)
    GuildOrientationSettingsFactory(guild=guild, allow_custom_requests=True)
    return guild


def _type(owner: Guild | Equipment | None = None, name: str = "Lathe", **fields: Any) -> OrientationType:
    owner = owner or _guild()
    fields = {"price_cents": 5000, "first_discount_percent": 50, **fields}
    if isinstance(owner, Equipment):
        return OrientationTypeFactory(guild=None, equipment=owner, name=name, **fields)
    return OrientationTypeFactory(guild=owner, name=name, **fields)


def _slot(orientation_type: OrientationType, terms: PriceTerms = REGULAR, *, days: float = 5) -> OrientationSlot:
    start = (timezone.now() + timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
    return OrientationSlotFactory(
        guild=orientation_type.guild,
        orientation_type=orientation_type,
        starts_at=start,
        ends_at=start + timedelta(hours=1),
        **terms.fields(),
    )


def _member(username: str = "newcomer") -> Member:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, email=f"{username}@example.com").member


def _recorded(booking: OrientationBooking) -> tuple[int | None, str, int | None]:
    booking.refresh_from_db()
    return booking.regular_price_cents, booking.discount_kind, booking.discount_percent


def _pays(orientation_type: OrientationType, member: Member) -> int | None:
    return orientation_type.price_at(None, member).cents


def describe_who_is_new():
    @pytest.mark.parametrize("scope", ["guild", "past_lives"])
    def it_counts_a_member_with_nothing_behind_or_ahead(scope: str):
        assert _pays(_type(first_discount_scope=scope), MemberFactory()) == 2500

    @pytest.mark.parametrize("scope", ["guild", "past_lives"])
    @pytest.mark.parametrize(
        ("booking", "expected"),
        [
            ({"status": Status.REQUESTED}, 5000),
            ({"status": Status.CONFIRMED}, 5000),
            ({"status": Status.PENDING_PAYMENT}, 5000),
            ({"status": Status.CONFIRMED, "is_completed": True}, 5000),
            ({"status": Status.CANCELLED}, 2500),
            ({"status": Status.DECLINED}, 2500),
            ({"status": Status.NO_SHOW}, 2500),
        ],
    )
    def it_goes_by_what_became_of_another_booking_with_the_guild(scope: str, booking: dict[str, Any], expected: int):
        orientation_type = _type(first_discount_scope=scope)
        member = MemberFactory()
        other = _type(orientation_type.guild, "CNC", first_discount_percent=None)
        OrientationBookingFactory(slot=_slot(other), member=member, **booking)
        assert _pays(orientation_type, member) == expected

    @pytest.mark.parametrize("scope", ["guild", "past_lives"])
    def it_counts_an_orientation_recorded_by_hand(scope: str):
        orientation_type = _type(first_discount_scope=scope)
        member = MemberFactory()
        OrientationRecordFactory(member=member, orientation_type=_type(orientation_type.guild, "CNC"))
        assert _pays(orientation_type, member) == 5000

    @pytest.mark.parametrize("scope", ["guild", "past_lives"])
    def it_counts_a_billed_orientation(scope: str):
        orientation_type = _type(first_discount_scope=scope)
        member = _member()
        orientation_bills.send_bill(
            member,
            _type(orientation_type.guild, "CNC"),
            completed_on=timezone.localdate() - timedelta(days=1),
            oriented_by=None,
            amount_cents=5000,
            sent_by=User.objects.create_user(username="biller"),
        )
        assert _recorded(member.orientation_bookings.get()) == (5000, "", None)
        assert _pays(orientation_type, member) == 5000

    def it_looks_past_another_guild_only_for_new_to_this_guild():
        member = MemberFactory()
        OrientationRecordFactory(member=member, orientation_type=_type(_guild("Wood Guild")))
        guild = _guild()
        assert _pays(_type(guild), member) == 2500
        assert _pays(_type(guild, "CNC", first_discount_scope="past_lives"), member) == 5000

    def it_takes_a_guild_and_its_equipment_as_one():
        guild = _guild()
        tool, other_tool = EquipmentFactory(name="CNC", guild=guild), EquipmentFactory(name="Laser", guild=guild)
        types = [_type(guild), _type(tool, "Router"), _type(other_tool, "Cutter")]
        for done in types:
            member = MemberFactory()
            OrientationRecordFactory(member=member, orientation_type=done)
            assert member.first_discount_type_ids(types) == set()

    def it_counts_only_its_own_orientations_for_equipment_with_no_guild():
        tool, other_tool = EquipmentFactory(name="Kiln"), EquipmentFactory(name="Press")
        first, second, elsewhere = _type(tool, "One"), _type(tool, "Two"), _type(other_tool, "Three")
        guild_type = _type()
        member = MemberFactory()
        OrientationBookingFactory(slot=_slot(first), member=member)
        assert member.first_discount_type_ids([second, elsewhere, guild_type]) == {elsewhere.pk, guild_type.pk}

    def it_ignores_what_other_members_did():
        orientation_type = _type()
        OrientationRecordFactory(orientation_type=orientation_type)
        assert _pays(orientation_type, MemberFactory()) == 2500

    def it_answers_for_any_number_of_orientations_in_one_query(django_assert_num_queries: Any):
        guild, wood = _guild(), _guild("Wood Guild")
        types = [_type(guild if index % 2 else wood, f"Type {index}") for index in range(8)]
        member = MemberFactory()
        for orientation_type in types[:6:2]:
            OrientationBookingFactory(slot=_slot(orientation_type), member=member)
        with django_assert_num_queries(1):
            assert member.first_discount_type_ids(types) == {t.pk for t in types if t.guild_id == guild.pk}

    def it_asks_nothing_when_no_orientation_has_a_discount_to_give(django_assert_num_queries: Any):
        guild = _guild()
        types = [
            _type(guild, "None", first_discount_percent=None),
            _type(guild, "Free", price_cents=0),
            _type(guild, "Sliding", is_donation=True),
        ]
        member = MemberFactory()
        with django_assert_num_queries(0):
            assert member.first_discount_type_ids(types) == set()
            assert [t.price_at(None, member).discount_kind for t in types] == ["", "", ""]


def describe_the_price():
    def it_takes_the_percent_off_at_a_regular_time_and_at_a_custom_time():
        orientation_type, member = _type(), MemberFactory()
        for price in (_slot(orientation_type).price_for(member), orientation_type.price_at(None, member)):
            assert (price.cents, price.discount_kind, price.discount_percent) == (2500, "first", 50)
            assert price.label == "First orientation 50% off, $25"
            assert price.is_first_discount and not price.is_time_discount
            assert price.explainer == (
                "The regular price is $50. Your first Tech Guild orientation is 50% off, so you pay $25."
            )

    def it_names_whose_first_orientation_it_is():
        guild = _guild()
        owners = [
            (_type(guild, "A", first_discount_scope="past_lives"), "Past Lives"),
            (_type(EquipmentFactory(name="CNC", guild=guild), "B"), "Tech Guild"),
            (_type(EquipmentFactory(name="Kiln"), "C"), "Kiln"),
        ]
        for orientation_type, name in owners:
            assert f"Your first {name} orientation" in orientation_type.price_at(None, is_new=True).explainer

    @pytest.mark.parametrize(("terms", "cents"), [(FIFTH, 4000), (SLIDING, None)])
    def it_never_adds_to_a_discounted_time_nor_beats_it(terms: PriceTerms, cents: int | None):
        price = _slot(_type(first_discount_percent=90), terms).price_for(MemberFactory())
        assert (price.cents, price.discount_kind) == (cents, terms.price_kind)
        assert price.is_time_discount and not price.is_first_discount

    def it_is_the_regular_price_with_no_member_in_hand():
        slot = _slot(_type())
        assert (slot.price.cents, slot.price.discount_kind) == (5000, "")
        assert slot.discount_label == ""

    @pytest.mark.parametrize(("regular", "percent", "expected"), [(1999, 50, 1000), (5000, 99, 100), (150, 50, 100)])
    def it_rounds_to_a_cent_and_never_goes_under_one_dollar(regular: int, percent: int, expected: int):
        orientation_type = _type(price_cents=regular, first_discount_percent=percent)
        assert _pays(orientation_type, MemberFactory()) == expected

    def it_is_no_discount_when_the_floor_leaves_nothing_to_take_off():
        price = _type(price_cents=100).price_at(None, MemberFactory())
        assert (price.cents, price.discount_kind) == (100, "")

    @pytest.mark.parametrize("fields", [{"price_cents": 0}, {"is_donation": True}])
    def it_waits_unused_while_there_is_no_fixed_price(fields: dict[str, Any]):
        assert _type(**fields).price_at(None, is_new=True).discount_kind == ""

    def it_still_matches_the_price_shown_when_only_the_guilds_name_changed():
        orientation_type = _type()
        shown = orientation_type.price_at(None, is_new=True)
        Guild.objects.update(name="Technology Guild")
        now = OrientationType.objects.get().price_at(None, is_new=True)
        assert "Technology Guild" in now.explainer
        now.ensure_quoted(shown.quote)


def describe_what_the_database_refuses():
    @pytest.mark.parametrize("percent", [0, 100])
    def it_refuses_a_percent_outside_one_to_ninety_nine(percent: int):
        with pytest.raises(IntegrityError), transaction.atomic():
            _type(first_discount_percent=percent)

    @pytest.mark.parametrize(
        "bad",
        [
            {"discount_percent": None, "regular_price_cents": 5000},
            {"discount_percent": 50, "regular_price_cents": None},
            {"discount_percent": 50, "regular_price_cents": 0},
        ],
    )
    def it_refuses_a_first_discount_without_its_numbers(bad: dict[str, Any]):
        with pytest.raises(IntegrityError), transaction.atomic():
            OrientationBookingFactory(discount_kind="first", **bad)


def describe_booking():
    @patch(CHECKOUT, return_value=_SESSION)
    def it_charges_and_records_it_on_all_three_roads(mock_create: Any):
        orientation_type = _type()
        window = OrientationAvailabilityBlockFactory(guild=orientation_type.guild)
        quote = orientation_type.price_at(None, is_new=True).quote
        guild = orientation_type.guild
        roads = [
            lambda m: orientations.start_orientation_checkout(_slot(orientation_type), m, quote=quote),
            lambda m: orientations.start_custom_orientation_checkout(
                guild, m, timezone.now() + timedelta(days=4), orientation_type=orientation_type, quote=quote
            ),
            lambda m: orientations.start_block_orientation_checkout(
                window, m, window.starts_at, orientation_type=orientation_type, quote=quote
            ),
        ]
        for road in roads:
            member = MemberFactory()
            road(member)
            assert mock_create.call_args.kwargs["amount_cents"] == 2500
            assert _recorded(member.orientation_bookings.get()) == (5000, "first", 50)

    @patch(CHECKOUT, return_value=_SESSION)
    def it_gives_only_the_first_of_two_orientations_the_discount(mock_create: Any):
        guild, member = _guild(), MemberFactory()
        first, second = _type(guild), _type(guild, "CNC")
        shown = second.price_at(None, member).quote
        orientations.start_orientation_checkout(_slot(first), member)
        slot = _slot(second)
        with pytest.raises(OrientationError) as refused:
            orientations.start_orientation_checkout(slot, member, quote=shown)
        assert str(refused.value) == PRICE_CHANGED_MESSAGE
        assert mock_create.call_count == 1
        orientations.start_orientation_checkout(slot, member, quote=second.price_at(slot, member).quote)
        assert [call.kwargs["amount_cents"] for call in mock_create.call_args_list] == [2500, 5000]

    @patch(CHECKOUT, return_value=_SESSION)
    def it_refuses_a_custom_request_whose_price_changed_and_leaves_no_time_behind(mock_create: Any):
        orientation_type, member = _type(), MemberFactory()
        shown = orientation_type.price_at(None, member).quote
        OrientationRecordFactory(member=member, orientation_type=_type(orientation_type.guild, "CNC"))
        starts = timezone.now() + timedelta(days=4)
        for road in (orientations.start_custom_orientation_checkout, orientations.request_custom_orientation):
            with pytest.raises(OrientationError, match="just changed"):
                road(orientation_type.guild, member, starts, orientation_type=orientation_type, quote=shown)
        assert not OrientationSlot.objects.exists()
        mock_create.assert_not_called()

    @patch(CHECKOUT, return_value=_SESSION)
    def it_refuses_the_regular_price_too_once_the_member_is_new_again(mock_create: Any):
        orientation_type, member = _type(), MemberFactory()
        other = OrientationBookingFactory(slot=_slot(_type(orientation_type.guild, "CNC")), member=member)
        slot = _slot(orientation_type)
        shown = slot.price_for(member).quote
        other.cancel()
        with pytest.raises(OrientationError, match="just changed"):
            orientations.start_orientation_checkout(slot, member, quote=shown)
        orientations.start_orientation_checkout(slot, member, quote=slot.price_for(member).quote)
        assert mock_create.call_args.kwargs["amount_cents"] == 2500

    @patch(CHECKOUT, return_value=_SESSION)
    def it_says_they_are_already_checking_out_before_it_talks_of_price(_create: Any):
        orientation_type, member = _type(), MemberFactory()
        slot = _slot(orientation_type)
        shown = slot.price_for(member).quote
        orientations.start_orientation_checkout(slot, member, quote=shown)
        with pytest.raises(OrientationError, match="checkout in progress"):
            orientations.start_orientation_checkout(_slot(orientation_type, days=6), member, quote=shown)

    @patch("billing.stripe_utils.expire_checkout_session")
    @patch(CHECKOUT, return_value=_SESSION)
    def it_gives_the_discount_back_when_an_unpaid_checkout_goes_away(_create: Any, _expire: Any):
        guild, member = _guild(), MemberFactory()
        orientations.start_orientation_checkout(_slot(_type(guild)), member)
        other = _type(guild, "CNC")
        assert _pays(other, member) == 5000
        orientations._delete_hold(member.orientation_bookings.get())
        assert _pays(other, member) == 2500

    @patch(CHECKOUT, side_effect=RuntimeError("stripe is down"))
    def it_gives_the_discount_back_when_stripe_never_opened(_create: Any):
        orientation_type, member = _type(), MemberFactory()
        with pytest.raises(RuntimeError):
            orientations.start_orientation_checkout(_slot(orientation_type), member)
        assert _pays(orientation_type, member) == 2500

    @patch(CHECKOUT, return_value=_SESSION)
    def it_keeps_what_was_recorded_when_the_orientation_changes_later(_create: Any):
        orientation_type, member = _type(), MemberFactory()
        orientations.start_orientation_checkout(_slot(orientation_type), member)
        booking = member.orientation_bookings.get()
        orientation_type.first_discount_percent, orientation_type.first_discount_scope = 10, "past_lives"
        orientation_type.price_cents = 9000
        orientation_type.save()
        landed = orientations.LandedPayment(payment_intent="pi_first", amount_cents=2500, held=True)
        orientations.finalize_landed(booking, landed)
        assert _recorded(booking) == (5000, "first", 50)
        assert (booking.status, booking.authorized_cents) == (Status.REQUESTED, 2500)

    def it_never_uses_or_records_it_when_staff_add_a_member():
        booking = orientations.request_orientation(_slot(_type()), _member(), by_staff=True)
        assert _recorded(booking) == (5000, "", None)

    def it_records_no_discount_on_a_free_orientation():
        booking = orientations.request_orientation(_slot(_type(price_cents=0)), _member())
        assert _recorded(booking) == (0, "", None)

    def it_records_a_bill_as_a_bill():
        orientation_type = _type()
        booking = orientation_bills.send_bill(
            _member(),
            orientation_type,
            completed_on=timezone.localdate() - timedelta(days=1),
            oriented_by=None,
            amount_cents=2500,
            sent_by=User.objects.create_user(username="biller"),
        )
        assert _recorded(booking) == (5000, "bill", None)


def describe_a_member_moving_their_own_booking():
    def _held(orientation_type: OrientationType, kind: str = "first") -> OrientationBooking:
        return OrientationBookingFactory(
            slot=_slot(orientation_type),
            member=_member(),
            status=Status.REQUESTED,
            amount_paid_cents=2500 if kind else 5000,
            regular_price_cents=5000,
            discount_kind=kind,
            discount_percent=50 if kind else None,
        )

    def it_offers_regular_times_and_keeps_the_amount_and_the_discount():
        orientation_type = _type()
        booking = _held(orientation_type)
        regular, _fifth = _slot(orientation_type, days=6), _slot(orientation_type, FIFTH, days=7)
        options, others = orientations.open_change_times(booking)
        assert [option.target.slot for option in options] == [regular] and others
        orientations.change_orientation_time(booking, options[0].target)
        assert _recorded(booking) == (5000, "first", 50)
        assert (booking.slot, booking.amount_paid_cents) == (regular, 2500)

    def it_refuses_a_discounted_time():
        orientation_type = _type()
        booking, fifth = _held(orientation_type), _slot(orientation_type, FIFTH, days=7)
        with pytest.raises(OrientationError, match="different price"):
            orientations.change_orientation_time(booking, ChangeTarget(starts_at=fifth.starts_at, slot=fifth))

    def it_still_moves_after_the_orientations_discount_changed_or_went():
        orientation_type = _type()
        booking = _held(orientation_type)
        OrientationType.objects.update(first_discount_percent=None)
        regular = _slot(orientation_type, days=6)
        booking = OrientationBooking.objects.get()
        orientations.change_orientation_time(booking, ChangeTarget(starts_at=regular.starts_at, slot=regular))
        assert _recorded(booking) == (5000, "first", 50)

    def it_never_gives_the_discount_to_a_booking_at_the_regular_price():
        orientation_type = _type()
        booking = _held(orientation_type, kind="")
        regular = _slot(orientation_type, days=6)
        orientations.change_orientation_time(booking, ChangeTarget(starts_at=regular.starts_at, slot=regular))
        assert _recorded(booking) == (5000, "", None)
        assert booking.amount_paid_cents == 5000

    def it_keeps_the_discount_when_staff_move_it():
        booking = _held(_type())
        booking.status = Status.CONFIRMED
        booking.save()
        orientations.move_orientation(booking, timezone.now() + timedelta(days=8), actor=None)
        assert _recorded(booking) == (5000, "first", 50)
        assert booking.amount_paid_cents == 2500


def it_costs_no_eligibility_query_at_a_discounted_time():
    slot, member = _slot(_type(), FIFTH), MemberFactory()
    slot = OrientationSlot.objects.select_related("orientation_type").get(pk=slot.pk)
    with CaptureQueriesContext(connection) as captured:
        slot.price_for(member)
    assert len(captured) == 0
