"""Specs for a member changing their own orientation to another open time (#1738).

The model and service layer: when Change Time is open, the picker's times, a request moving at
once, a confirmed booking's change waiting on an Orientor, Confirm and Decline (by button or
emailed link), Keep My Current Time, a change whose time passes, the race for a last seat, and
the money and late fee a member's move never touches.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.utils import timezone

from billing import late_fees
from billing.models import LateCancellationFee, PaymentRefund
from core.models import Notification, SiteConfiguration
from membership import orientations
from membership.models import (
    ChangeTarget,
    GuildStaffMembership,
    Member,
    OrientationBooking,
    OrientationError,
    OrientationSlot,
)
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    GuildStaffMembershipFactory,
    MembershipPlanFactory,
    OrientationAvailabilityBlockFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _member(username: str) -> Member:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, email=f"{username}@example.com").member


def _at(days: float, hour: int = 14) -> datetime:
    """A future local time on the hour, ``days`` ahead."""
    local = timezone.localtime(timezone.now() + timedelta(days=days))
    return local.replace(hour=hour, minute=0, second=0, microsecond=0)


class _Setup:
    """A guild with a lead, two Orientors, one 60 minute type and the member's booking on Orientor A's time."""

    def __init__(self, prefix: str, *, status: str = OrientationBooking.Status.REQUESTED, days: float = 5) -> None:
        self.lead = _member(f"{prefix}_lead")
        self.guild = GuildFactory(name=f"Zzchg {prefix}", guild_lead=self.lead)
        GuildOrientationSettingsFactory(guild=self.guild, is_enabled=True)
        self.orientor_a = _member(f"{prefix}_oa")
        self.orientor_b = _member(f"{prefix}_ob")
        for person in (self.orientor_a, self.orientor_b):
            GuildStaffMembershipFactory(guild=self.guild, member=person, role=GuildStaffMembership.Role.ORIENTER)
        self.type = OrientationTypeFactory(guild=self.guild, name="Wheel", duration_minutes=60)
        self.old_slot = self.slot(days, orienter=self.orientor_a)
        self.member = _member(f"{prefix}_member")
        self.booking = OrientationBookingFactory(slot=self.old_slot, member=self.member, status=status)
        if status == OrientationBooking.Status.CONFIRMED:
            self.booking.confirmed_at = timezone.now()
            self.booking.oriented_by = self.orientor_a
            self.booking.save(update_fields=["confirmed_at", "oriented_by"])

    def slot(self, days: float, *, orienter: Member | None = None, seats: int = 4, hour: int = 14) -> OrientationSlot:
        start = _at(days, hour)
        return OrientationSlotFactory(
            guild=self.guild,
            orientation_type=self.type,
            orienter=orienter,
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            seats=seats,
        )

    def target(self, slot: OrientationSlot) -> ChangeTarget:
        return ChangeTarget(starts_at=slot.starts_at, slot=slot)

    def fresh(self) -> OrientationBooking:
        return OrientationBooking.objects.get(pk=self.booking.pk)


def _to(person: Member) -> list[Any]:
    return [m for m in mail.outbox if m.to == [person.primary_email]]


def _money(booking: OrientationBooking) -> tuple[int, int, str, str, int]:
    booking.refresh_from_db()
    return (
        booking.amount_paid_cents,
        booking.authorized_cents,
        booking.stripe_session_id,
        booking.stripe_payment_id,
        PaymentRefund.objects.filter(orientation_booking=booking).count(),
    )


def _held(booking: OrientationBooking) -> None:
    booking.authorized_cents = 4000
    booking.authorized_at = timezone.now()
    booking.stripe_session_id = "cs_chg_1"
    booking.stripe_payment_id = "pi_chg_1"
    booking.save(update_fields=["authorized_cents", "authorized_at", "stripe_session_id", "stripe_payment_id"])


def _paid(booking: OrientationBooking) -> None:
    booking.amount_paid_cents = 4000
    booking.stripe_session_id = "cs_chg_2"
    booking.stripe_payment_id = "pi_chg_2"
    booking.save(update_fields=["amount_paid_cents", "stripe_session_id", "stripe_payment_id"])


def _asked(setup: _Setup, slot: OrientationSlot) -> OrientationBooking:
    """A confirmed booking whose member asked to move to ``slot``."""
    orientations.change_orientation_time(setup.booking, setup.target(slot))
    return setup.fresh()


def describe_when_change_time_is_open():
    def it_is_open_for_a_request_or_a_confirmed_booking_before_it_starts():
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(starts_at=_at(3)))
        assert booking.is_member_changeable
        booking.status = OrientationBooking.Status.CONFIRMED
        assert booking.is_member_changeable

    def it_stays_open_right_up_to_the_start_with_no_late_window():
        start = timezone.now() + timedelta(hours=1)
        booking = OrientationBookingFactory(
            slot=OrientationSlotFactory(starts_at=start, ends_at=start + timedelta(hours=1)),
            status=OrientationBooking.Status.CONFIRMED,
        )
        assert booking.is_member_changeable
        booking.ensure_member_changeable()

    def it_is_closed_for_every_other_booking():
        booking = OrientationBookingFactory(slot=OrientationSlotFactory(starts_at=_at(3)))
        for status in (
            OrientationBooking.Status.CANCELLED,
            OrientationBooking.Status.DECLINED,
            OrientationBooking.Status.NO_SHOW,
        ):
            booking.status = status
            assert not booking.is_member_changeable
            with pytest.raises(OrientationError, match="can't change time"):
                booking.ensure_member_changeable()
        booking.status = OrientationBooking.Status.CONFIRMED
        booking.is_completed = True
        assert not booking.is_member_changeable
        booking.is_completed = False
        booking.billed_at = timezone.now()
        assert not booking.is_member_changeable

    def it_is_closed_once_the_orientation_started():
        start = timezone.now() - timedelta(minutes=10)
        booking = OrientationBookingFactory(
            slot=OrientationSlotFactory(starts_at=start, ends_at=start + timedelta(hours=1)),
            status=OrientationBooking.Status.CONFIRMED,
        )
        assert not booking.is_member_changeable

    def it_refuses_a_checkout_hold_with_the_hold_message():
        booking = OrientationBookingFactory(status=OrientationBooking.Status.PENDING_PAYMENT)
        assert not booking.is_member_changeable
        with pytest.raises(OrientationError, match="still finishing checkout"):
            booking.ensure_member_changeable()


def describe_the_booking_model():
    def it_has_no_change_key_until_a_change_is_asked():
        booking = OrientationBookingFactory()
        assert booking.change_key == ""
        assert not booking.has_open_change
        assert booking.change_target is None

    def it_links_the_change_time_picker_on_the_owner_page():
        booking = OrientationBookingFactory()
        assert booking.member_change_path == (
            f"/guilds/{booking.guild.slug}/?tab=orientations&type={booking.orientation_type_id}"
            f"&change={booking.pk}#guild-orientation"
        )

    def it_links_an_equipment_bookings_picker_on_the_equipment_page():
        booking = OrientationBookingFactory(equipment_owned=True)
        assert booking.member_change_path.endswith(f"&change={booking.pk}#equipment-orientation")

    def it_has_no_target_once_the_asked_for_slot_is_deleted():
        setup = _Setup("tgt", status=OrientationBooking.Status.CONFIRMED)
        new_slot = setup.slot(7)
        booking = _asked(setup, new_slot)
        assert booking.change_target == ChangeTarget(starts_at=new_slot.starts_at, slot=new_slot)

        new_slot.delete()
        booking.refresh_from_db()

        assert booking.change_starts_at is not None
        assert booking.change_target is None

    def it_moves_a_request_without_confirming_it_or_stamping_a_guild_move():
        setup = _Setup("to_req")
        new_slot = setup.slot(7, orienter=setup.orientor_b)
        setup.booking.change_to(new_slot)

        booking = setup.fresh()
        assert booking.slot == new_slot
        assert booking.status == OrientationBooking.Status.REQUESTED
        assert booking.oriented_by is None
        assert booking.moved_by_guild_at is None

    def it_credits_a_confirmed_booking_to_who_runs_the_new_time():
        setup = _Setup("to_conf", status=OrientationBooking.Status.CONFIRMED)
        setup.booking.change_to(setup.slot(7, orienter=setup.orientor_b))

        booking = setup.fresh()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert booking.oriented_by == setup.orientor_b
        assert booking.moved_by_guild_at is None

    def it_clears_an_open_change_on_decline_cancel_and_a_guild_move():
        for index, end in enumerate(("decline", "cancel", "move")):
            setup = _Setup(f"clr{index}", status=OrientationBooking.Status.CONFIRMED)
            booking = _asked(setup, setup.slot(7))
            assert booking.change_key
            if end == "decline":
                booking.decline()
            elif end == "cancel":
                booking.cancel()
            else:
                booking.move_to(setup.slot(8))
            booking.refresh_from_db()
            assert booking.change_requested_at is None
            assert booking.change_slot is None


def describe_change_options():
    def it_lists_the_types_posted_times_with_a_seat_soonest_first_without_the_current_time():
        setup = _Setup("opt", days=5)
        later = setup.slot(9)
        sooner = setup.slot(6, orienter=setup.orientor_b)
        full = setup.slot(7, seats=1)
        OrientationBookingFactory(slot=full, member=_member("opt_other"))
        other_type = OrientationTypeFactory(guild=setup.guild, name="Glaze")
        OrientationSlotFactory(guild=setup.guild, orientation_type=other_type, starts_at=_at(8), ends_at=_at(8, 15))

        options = orientations.change_options(setup.booking)

        assert [option.value for option in options] == [f"slot:{sooner.pk}", f"slot:{later.pk}"]
        assert options[0].with_label == sooner.with_label
        assert options[0].ends_at == sooner.ends_at
        assert options[0].target == ChangeTarget(starts_at=sooner.starts_at, slot=sooner)

    def it_leaves_out_a_time_inside_the_booking_notice():
        setup = _Setup("opt_notice")
        settings_row = setup.guild.orientation_settings
        settings_row.booking_notice_hours = 72
        settings_row.save(update_fields=["booking_notice_hours"])
        setup.slot(2)
        far = setup.slot(8)

        assert [option.value for option in orientations.change_options(setup.booking)] == [f"slot:{far.pk}"]

    def it_lists_every_free_start_inside_the_guilds_open_windows():
        setup = _Setup("opt_win", days=9)
        start = _at(6, 10)
        block = OrientationAvailabilityBlockFactory(
            guild=setup.guild,
            orienter=setup.orientor_b,
            starts_at=start,
            ends_at=start + timedelta(hours=1, minutes=30),
        )

        options = orientations.change_options(setup.booking)

        starts = [start + timedelta(minutes=15 * step) for step in range(3)]
        assert [option.value for option in options] == [
            f"block:{block.pk}:{s.astimezone(UTC).isoformat()}" for s in starts
        ]
        assert options[0].target == ChangeTarget(starts_at=start, block=block)
        assert options[0].with_label == f"with {setup.orientor_b.display_name}"
        assert options[0].ends_at == start + timedelta(hours=1)

    def it_skips_a_window_for_another_type_and_the_window_start_at_the_current_time():
        setup = _Setup("opt_skip", days=6)
        other_type = OrientationTypeFactory(guild=setup.guild, name="Glaze")
        OrientationAvailabilityBlockFactory(guild=setup.guild, orientation_type=other_type, starts_at=_at(7, 10))
        current = setup.booking.slot.starts_at
        own = OrientationAvailabilityBlockFactory(
            guild=setup.guild, starts_at=current, ends_at=current + timedelta(hours=1, minutes=15)
        )

        values = [option.value for option in orientations.change_options(setup.booking)]

        assert values == [f"block:{own.pk}:{(current + timedelta(minutes=15)).astimezone(UTC).isoformat()}"]

    def it_offers_an_equipment_type_only_its_posted_times():
        booking = OrientationBookingFactory(equipment_owned=True)
        orientation_type = booking.orientation_type
        other = OrientationSlotFactory(
            guild=None, orientation_type=orientation_type, starts_at=_at(6), ends_at=_at(6, 15)
        )

        assert [option.value for option in orientations.change_options(booking)] == [f"slot:{other.pk}"]


def describe_changing_a_request():
    def it_moves_it_at_once_still_requested_and_keeps_the_card_hold():
        setup = _Setup("req")
        _held(setup.booking)
        before = _money(setup.booking)
        new_slot = setup.slot(7, orienter=setup.orientor_b)

        orientations.change_orientation_time(setup.booking, setup.target(new_slot))

        booking = setup.fresh()
        assert booking.slot == new_slot
        assert booking.status == OrientationBooking.Status.REQUESTED
        assert booking.moved_by_guild_at is None
        assert booking.change_requested_at is None
        assert _money(booking) == before

    def it_sends_the_new_times_orientor_the_request_and_bells_the_old_ones():
        setup = _Setup("req_tell")
        new_slot = setup.slot(7, orienter=setup.orientor_b)

        orientations.change_orientation_time(setup.booking, setup.target(new_slot))

        new_mail = _to(setup.orientor_b)
        assert [m.subject for m in new_mail] == [f"New orientation request — {setup.guild.name}"]
        assert "Confirm: http" in new_mail[0].body
        assert _to(setup.orientor_a) == []
        moved = Notification.objects.get(user=setup.orientor_a.user, trigger="orientation_requested")
        assert moved.title == "Orientation request moved"
        assert "moved their" in moved.body

    def it_carves_a_window_start_and_leaves_the_posted_time_it_left_open():
        setup = _Setup("req_win")
        start = _at(7, 10)
        block = OrientationAvailabilityBlockFactory(guild=setup.guild, orienter=setup.orientor_b, starts_at=start)

        orientations.change_orientation_time(setup.booking, ChangeTarget(starts_at=start, block=block))

        booking = setup.fresh()
        assert booking.slot.block == block
        assert booking.slot.source == OrientationSlot.Source.FROM_BLOCK
        assert booking.slot.starts_at == start
        assert booking.slot.orienter == setup.orientor_b
        setup.old_slot.refresh_from_db()
        assert not setup.old_slot.is_cancelled

    def it_refuses_a_full_time_and_changes_nothing():
        setup = _Setup("req_full")
        full = setup.slot(7, seats=1)
        OrientationBookingFactory(slot=full, member=_member("req_full_other"))

        with pytest.raises(OrientationError, match="not available"):
            orientations.change_orientation_time(setup.booking, setup.target(full))

        assert setup.fresh().slot == setup.old_slot
        assert mail.outbox == []

    def it_refuses_a_window_start_that_was_taken_and_carves_nothing():
        setup = _Setup("req_taken")
        start = _at(7, 10)
        block = OrientationAvailabilityBlockFactory(guild=setup.guild, starts_at=start)
        orientations.request_block_orientation(block, _member("req_taken_other"), start, orientation_type=setup.type)
        carved = OrientationSlot.objects.filter(block=block).count()

        with pytest.raises(OrientationError, match="just taken"):
            orientations.change_orientation_time(setup.booking, ChangeTarget(starts_at=start, block=block))

        assert OrientationSlot.objects.filter(block=block).count() == carved
        assert setup.fresh().slot == setup.old_slot

    def it_moves_a_request_starting_within_the_hour():
        setup = _Setup("req_soon")
        start = timezone.now() + timedelta(minutes=50)
        OrientationSlot.objects.filter(pk=setup.old_slot.pk).update(starts_at=start, ends_at=start + timedelta(hours=1))
        new_slot = setup.slot(7)

        orientations.change_orientation_time(setup.fresh(), setup.target(new_slot))

        assert setup.fresh().slot == new_slot

    def it_refuses_another_types_slot_and_its_own_time():
        setup = _Setup("req_wrong")
        other_type = OrientationTypeFactory(guild=setup.guild, name="Glaze")
        foreign = OrientationSlotFactory(
            guild=setup.guild, orientation_type=other_type, starts_at=_at(8), ends_at=_at(8, 15)
        )
        same_time = setup.slot(5, orienter=setup.orientor_b)

        with pytest.raises(OrientationError, match="different orientation"):
            orientations.change_orientation_time(setup.booking, setup.target(foreign))
        with pytest.raises(OrientationError, match="already your time"):
            orientations.change_orientation_time(setup.booking, setup.target(same_time))


def _invite(message: Any) -> str:
    return message.attachments[0].get_content()


def _field(invite: str, name: str) -> str:
    return next(line.split(":", 1)[1] for line in invite.splitlines() if line.startswith(f"{name}:"))


def describe_the_members_calendar_invite():
    def it_moves_the_tentative_invite_of_a_moved_request_in_place():
        setup = _Setup("ics_req")
        orientations._fan_out_request(setup.booking)
        first = _invite(_to(setup.member)[0])
        new_slot = setup.slot(7)
        mail.outbox.clear()

        orientations.change_orientation_time(setup.booking, setup.target(new_slot))

        sent = _to(setup.member)
        assert [m.subject for m in sent] == [f"Orientation request received — {setup.guild.name}"]
        moved = _invite(sent[0])
        assert "METHOD:REQUEST" in moved
        assert "STATUS:TENTATIVE" in moved
        assert _field(moved, "UID") == _field(first, "UID") == f"orientation-{setup.booking.pk}@pastlives"
        assert "SEQUENCE" not in first
        booking = setup.fresh()
        assert int(_field(moved, "SEQUENCE")) == orientations.ics_sequence(booking.moved_by_member_at)
        assert booking.moved_by_guild_at is None

    def it_keeps_the_later_sequence_on_the_confirmation_that_follows():
        setup = _Setup("ics_conf")
        orientations.change_orientation_time(setup.booking, setup.target(setup.slot(7)))
        mail.outbox.clear()

        orientations.confirm_orientation(setup.fresh(), oriented_by=setup.orientor_a)

        booking = setup.fresh()
        confirmed = _invite(_to(setup.member)[0])
        assert int(_field(confirmed, "SEQUENCE")) == orientations.ics_sequence(booking.moved_by_member_at)

    def it_supersedes_the_invite_when_a_confirmed_change_is_confirmed():
        setup = _Setup("ics_chg", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        mail.outbox.clear()

        orientations.answer_member_change(booking, confirm=True, key=booking.change_key)

        booking.refresh_from_db()
        moved = _invite(_to(setup.member)[0])
        assert "STATUS:CONFIRMED" in moved
        assert int(_field(moved, "SEQUENCE")) == orientations.ics_sequence(booking.moved_by_member_at)

    def it_reads_the_latest_of_a_guild_move_and_a_member_move():
        booking = OrientationBookingFactory()
        assert booking.last_moved_at is None
        earlier = timezone.now() - timedelta(days=1)
        booking.moved_by_guild_at = earlier
        assert booking.last_moved_at == earlier
        booking.moved_by_member_at = timezone.now()
        assert booking.last_moved_at == booking.moved_by_member_at


def describe_changing_a_confirmed_booking():
    def it_keeps_its_time_and_asks_the_new_times_orientor():
        setup = _Setup("conf", status=OrientationBooking.Status.CONFIRMED)
        new_slot = setup.slot(7, orienter=setup.orientor_b)

        booking = _asked(setup, new_slot)

        assert booking.slot == setup.old_slot
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert booking.change_slot == new_slot
        assert booking.change_starts_at == new_slot.starts_at
        assert booking.has_open_change
        sent = _to(setup.orientor_b)
        assert [m.subject for m in sent] == [f"Orientation time change request — {setup.guild.name}"]
        assert "wants to move their confirmed orientation" in sent[0].body
        assert _to(setup.orientor_a) == []
        assert _to(setup.member) == []
        bell = Notification.objects.get(user=setup.orientor_b.user, trigger="orientation_requested")
        assert bell.title == "Orientation time change request"

    def it_holds_no_seat_on_the_asked_for_time():
        setup = _Setup("conf_seat", status=OrientationBooking.Status.CONFIRMED)
        new_slot = setup.slot(7, seats=1)

        _asked(setup, new_slot)

        assert OrientationSlot.objects.get(pk=new_slot.pk).seats_taken == 0

    def it_asks_a_windows_orientor_and_carves_nothing():
        setup = _Setup("conf_win", status=OrientationBooking.Status.CONFIRMED)
        start = _at(7, 10)
        block = OrientationAvailabilityBlockFactory(guild=setup.guild, orienter=setup.orientor_b, starts_at=start)

        orientations.change_orientation_time(setup.booking, ChangeTarget(starts_at=start, block=block))

        booking = setup.fresh()
        assert booking.change_block == block
        assert not OrientationSlot.objects.filter(block=block).exists()
        assert len(_to(setup.orientor_b)) == 1

    def it_refuses_a_time_that_is_already_full():
        setup = _Setup("conf_full", status=OrientationBooking.Status.CONFIRMED)
        full = setup.slot(7, seats=1)
        OrientationBookingFactory(slot=full, member=_member("conf_full_other"))

        with pytest.raises(OrientationError, match="not available"):
            orientations.change_orientation_time(setup.booking, setup.target(full))
        assert setup.fresh().change_requested_at is None

    def it_replaces_a_first_change_with_a_second_whose_links_alone_work():
        setup = _Setup("conf_two", status=OrientationBooking.Status.CONFIRMED)
        first = _asked(setup, setup.slot(7))
        first_key = first.change_key
        second_slot = setup.slot(8)

        second = _asked(setup, second_slot)

        assert second.change_slot == second_slot
        assert second.change_key != first_key
        assert orientations.answer_member_change(second, confirm=True, key=first_key) == "stale"
        assert orientations.answer_member_change(second, confirm=True, key=second.change_key) == "change_confirmed"

    def it_withdraws_with_keep_my_current_time():
        setup = _Setup("conf_keep", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        key = booking.change_key

        assert orientations.withdraw_member_change(booking) is True
        assert orientations.withdraw_member_change(booking) is False

        booking.refresh_from_db()
        assert booking.change_requested_at is None
        assert booking.slot == setup.old_slot
        assert orientations.answer_member_change(booking, confirm=True, key=key) == "stale"


def describe_answering_a_change():
    def it_confirms_by_moving_it_still_confirmed_with_the_moved_email_and_invite():
        setup = _Setup("ans", status=OrientationBooking.Status.CONFIRMED)
        _paid(setup.booking)
        before = _money(setup.booking)
        new_slot = setup.slot(7, orienter=setup.orientor_b)
        booking = _asked(setup, new_slot)
        mail.outbox.clear()

        result = orientations.answer_member_change(
            booking, confirm=True, key=booking.change_key, actor=setup.orientor_b
        )

        assert result == "change_confirmed"
        booking.refresh_from_db()
        assert booking.slot == new_slot
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert booking.oriented_by == setup.orientor_b
        assert booking.moved_by_guild_at is None
        assert booking.change_requested_at is None
        assert _money(booking) == before
        sent = _to(setup.member)
        assert [m.subject for m in sent] == [f"Your {setup.guild.name} orientation has a new time"]
        assert b"STATUS:CONFIRMED" in sent[0].attachments[0].get_content().encode()

    def it_confirms_a_window_start_by_carving_it():
        setup = _Setup("ans_win", status=OrientationBooking.Status.CONFIRMED)
        start = _at(7, 10)
        block = OrientationAvailabilityBlockFactory(guild=setup.guild, orienter=setup.orientor_b, starts_at=start)
        orientations.change_orientation_time(setup.booking, ChangeTarget(starts_at=start, block=block))
        booking = setup.fresh()

        assert orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "change_confirmed"

        booking.refresh_from_db()
        assert booking.slot.block == block
        assert booking.slot.starts_at == start

    def it_declines_by_keeping_the_old_time_and_telling_the_member():
        setup = _Setup("ans_no", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        mail.outbox.clear()

        assert orientations.answer_member_change(booking, confirm=False, key=booking.change_key) == "change_declined"

        booking.refresh_from_db()
        assert booking.slot == setup.old_slot
        assert booking.change_requested_at is None
        sent = _to(setup.member)
        assert [m.subject for m in sent] == [f"Your {setup.guild.name} orientation keeps its time"]
        assert "couldn't make the new time work" in sent[0].body
        assert f"&change={booking.pk}" in sent[0].body

    def it_tells_the_member_when_the_time_filled_up_before_the_confirm():
        setup = _Setup("ans_full", status=OrientationBooking.Status.CONFIRMED)
        new_slot = setup.slot(7, seats=1)
        booking = _asked(setup, new_slot)
        OrientationBookingFactory(slot=new_slot, member=_member("ans_full_other"))
        mail.outbox.clear()

        assert orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "unavailable"

        booking.refresh_from_db()
        assert booking.slot == setup.old_slot
        assert booking.change_requested_at is None
        assert "filled up" in _to(setup.member)[0].body

    def it_tells_the_member_when_the_time_was_deleted():
        setup = _Setup("ans_gone", status=OrientationBooking.Status.CONFIRMED)
        new_slot = setup.slot(7)
        booking = _asked(setup, new_slot)
        new_slot.delete()
        booking.refresh_from_db()

        assert orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "unavailable"
        booking.refresh_from_db()
        assert booking.slot == setup.old_slot

    def it_refuses_a_booking_no_longer_live_and_a_change_whose_time_passed():
        setup = _Setup("ans_late", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        key = booking.change_key
        OrientationBooking.objects.filter(pk=booking.pk).update(change_starts_at=timezone.now() - timedelta(minutes=1))
        booking.refresh_from_db()

        assert orientations.answer_member_change(booking, confirm=True, key=key) == "passed"

        booking.cancel()
        assert orientations.answer_member_change(booking, confirm=True, key=key) == "already"
        assert orientations.answer_member_change(booking, confirm=True, key="") == "already"


def describe_a_change_once_the_bookings_own_time_started():
    """A booking on Monday whose member asked for Friday: by Tuesday the change has passed."""

    def _monday_to_friday(prefix: str) -> tuple[_Setup, OrientationBooking]:
        setup = _Setup(prefix, status=OrientationBooking.Status.CONFIRMED, days=3)
        booking = _asked(setup, setup.slot(7))
        mail.outbox.clear()
        return setup, booking

    def it_confirms_nothing_and_closes_it_on_tuesday():
        setup, booking = _monday_to_friday("own_conf")
        key = booking.change_key
        tuesday = setup.old_slot.starts_at + timedelta(days=1)

        with patch("django.utils.timezone.now", return_value=tuesday):
            assert not booking.has_open_change
            assert orientations.change_verdict(booking, key) == "passed"
            assert orientations.proposal_link_verdict(booking, "confirm_change", key) == "passed"
            assert orientations.answer_member_change(booking, confirm=True, key=key) == "passed"

        booking.refresh_from_db()
        assert booking.slot == setup.old_slot
        assert booking.change_requested_at is None
        sent = _to(setup.member)
        assert [m.subject for m in sent] == [f"Your {setup.guild.name} orientation keeps its time"]
        assert "Nobody confirmed the new time in time." in sent[0].body

    def it_declines_nothing_on_tuesday_either():
        setup, booking = _monday_to_friday("own_dec")
        tuesday = setup.old_slot.starts_at + timedelta(days=1)

        with patch("django.utils.timezone.now", return_value=tuesday):
            assert orientations.answer_member_change(booking, confirm=False, key=booking.change_key) == "passed"
            assert orientations.answer_member_change(booking, confirm=False, key=booking.change_key) == "stale"

        assert len(_to(setup.member)) == 1

    def it_is_closed_by_the_task_queued_for_the_bookings_own_start():
        setup, booking = _monday_to_friday("own_task")

        with patch("django.utils.timezone.now", return_value=setup.old_slot.starts_at + timedelta(minutes=1)):
            orientations.close_passed_change.call(booking.pk, booking.change_key)

        booking.refresh_from_db()
        assert booking.change_requested_at is None
        assert len(_to(setup.member)) == 1


def describe_confirm_and_the_booking_notice():
    """The notice is checked when the member asks; an Orientor's Confirm later never re-checks it."""

    def _notice(setup: _Setup, hours: int) -> None:
        settings_row = setup.guild.orientation_settings
        settings_row.booking_notice_hours = hours
        settings_row.save(update_fields=["booking_notice_hours"])

    def it_moves_a_posted_time_asked_48_hours_out_and_confirmed_10_hours_out():
        setup = _Setup("notice_slot", status=OrientationBooking.Status.CONFIRMED)
        _notice(setup, 24)
        start = timezone.now() + timedelta(hours=48)
        asked = OrientationSlotFactory(
            guild=setup.guild, orientation_type=setup.type, starts_at=start, ends_at=start + timedelta(hours=1)
        )
        booking = _asked(setup, asked)

        with patch("django.utils.timezone.now", return_value=start - timedelta(hours=10)):
            assert (
                orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "change_confirmed"
            )

        assert setup.fresh().slot == asked

    def it_moves_a_window_start_asked_48_hours_out_and_confirmed_10_hours_out():
        setup = _Setup("notice_win", status=OrientationBooking.Status.CONFIRMED)
        _notice(setup, 24)
        start = (timezone.now() + timedelta(hours=48)).replace(second=0, microsecond=0)
        block = OrientationAvailabilityBlockFactory(guild=setup.guild, starts_at=start)
        orientations.change_orientation_time(setup.booking, ChangeTarget(starts_at=start, block=block))
        booking = setup.fresh()

        with patch("django.utils.timezone.now", return_value=start - timedelta(hours=10)):
            assert (
                orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "change_confirmed"
            )

        assert setup.fresh().slot.block == block

    def it_still_holds_the_member_to_the_notice_when_asking():
        setup = _Setup("notice_ask", status=OrientationBooking.Status.CONFIRMED)
        _notice(setup, 24)
        start = timezone.now() + timedelta(hours=10)
        soon = OrientationSlotFactory(
            guild=setup.guild, orientation_type=setup.type, starts_at=start, ends_at=start + timedelta(hours=1)
        )

        with pytest.raises(OrientationError):
            orientations.change_orientation_time(setup.booking, setup.target(soon))


def describe_the_emailed_links():
    def it_confirms_through_the_orientors_link_crediting_them():
        setup = _Setup("tok", status=OrientationBooking.Status.CONFIRMED)
        new_slot = setup.slot(7)
        booking = _asked(setup, new_slot)
        token = orientations.make_action_token(
            booking, "confirm_change", recipient=setup.orientor_b, proposal=booking.change_key, addressed=True
        )
        decoded, action, recipient = orientations.read_action_token(token)
        key = orientations.read_action_proposal(token)

        assert orientations.proposal_link_verdict(decoded, action, key) == ""
        assert orientations.apply_token_action(decoded, action, recipient=recipient, proposal=key) == "change_confirmed"

        booking.refresh_from_db()
        assert booking.slot == new_slot
        assert booking.oriented_by == setup.orientor_b
        assert orientations.proposal_link_verdict(booking, action, key) == "stale"

    def it_declines_through_the_link():
        setup = _Setup("tok_no", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        token = orientations.make_action_token(booking, "decline_change", proposal=booking.change_key)

        result = orientations.apply_token_action(
            booking, "decline_change", proposal=orientations.read_action_proposal(token)
        )

        assert result == "change_declined"

    def it_gives_no_credit_to_a_link_whose_reader_no_longer_runs_the_booking():
        setup = _Setup("tok_old", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        outsider = _member("tok_old_outsider")

        result = orientations.apply_token_action(
            booking, "confirm_change", recipient=outsider, proposal=booking.change_key
        )

        assert result == "change_confirmed"
        booking.refresh_from_db()
        assert booking.oriented_by == setup.lead

    def it_puts_the_change_time_link_in_the_request_and_confirmed_emails():
        setup = _Setup("tok_mail")
        orientations._fan_out_request(setup.booking)
        orientations.confirm_orientation(setup.booking, oriented_by=setup.orientor_a)

        member_mail = _to(setup.member)
        assert len(member_mail) == 2
        for message in member_mail:
            assert f"&change={setup.booking.pk}#guild-orientation" in message.body
            assert "data-change-time" in message.alternatives[0][0]


def describe_close_passed_change():
    def it_closes_a_change_nobody_answered_and_tells_the_member():
        setup = _Setup("pass", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        key = booking.change_key
        OrientationBooking.objects.filter(pk=booking.pk).update(change_starts_at=timezone.now() - timedelta(minutes=1))
        mail.outbox.clear()

        orientations.close_passed_change.call(booking.pk, key)
        orientations.close_passed_change.call(booking.pk, key)

        booking.refresh_from_db()
        assert booking.change_requested_at is None
        sent = _to(setup.member)
        assert len(sent) == 1
        assert "Nobody confirmed the new time" in sent[0].body

    def it_leaves_a_change_still_ahead_or_a_replaced_one_alone():
        setup = _Setup("pass_not", status=OrientationBooking.Status.CONFIRMED)
        booking = _asked(setup, setup.slot(7))
        mail.outbox.clear()

        orientations.close_passed_change.call(booking.pk, booking.change_key)
        orientations.close_passed_change.call(booking.pk, "123")
        orientations.close_passed_change.call(999999, "123")

        booking.refresh_from_db()
        assert booking.has_open_change
        assert mail.outbox == []

    def it_is_queued_for_the_bookings_own_start_when_that_comes_first():
        setup = _Setup("pass_q", status=OrientationBooking.Status.CONFIRMED)

        with patch.object(orientations, "enqueue_at_on_commit") as enqueue:
            orientations.change_orientation_time(setup.booking, setup.target(setup.slot(7)))

        booking = setup.fresh()
        enqueue.assert_called_once_with(
            orientations.close_passed_change, setup.old_slot.starts_at, booking.pk, booking.change_key
        )

    def it_is_queued_for_the_changes_own_time_when_that_comes_first():
        setup = _Setup("pass_q2", status=OrientationBooking.Status.CONFIRMED, days=9)
        sooner = setup.slot(6)

        with patch.object(orientations, "enqueue_at_on_commit") as enqueue:
            orientations.change_orientation_time(setup.booking, setup.target(sooner))

        booking = setup.fresh()
        enqueue.assert_called_once_with(
            orientations.close_passed_change, sooner.starts_at, booking.pk, booking.change_key
        )


def describe_money_and_late_fees():
    def _fee_guild(setup: _Setup) -> None:
        config = SiteConfiguration.load()
        config.late_cancel_fees_enabled = True
        config.save()
        settings_row = setup.guild.orientation_settings
        settings_row.late_cancel_fee_cents = 1500
        settings_row.save(update_fields=["late_cancel_fee_cents"])

    def it_never_refunds_or_charges_on_a_member_move():
        setup = _Setup("money", status=OrientationBooking.Status.CONFIRMED)
        _fee_guild(setup)
        _paid(setup.booking)
        booking = _asked(setup, setup.slot(7))

        with patch("billing.refunds.issue_refund") as refund, patch("stripe.PaymentIntent.capture") as capture:
            orientations.answer_member_change(booking, confirm=True, key=booking.change_key)

        refund.assert_not_called()
        capture.assert_not_called()
        assert not LateCancellationFee.objects.filter(orientation_booking=booking).exists()

    def it_charges_the_late_fee_after_a_guild_move_then_a_member_move():
        setup = _Setup("money_both", status=OrientationBooking.Status.CONFIRMED)
        _fee_guild(setup)
        orientations.move_orientation(setup.booking, _at(6), actor=setup.lead)
        assert setup.fresh().moved_by_guild_at is not None
        start = timezone.now() + timedelta(hours=30)
        soon = OrientationSlotFactory(
            guild=setup.guild, orientation_type=setup.type, starts_at=start, ends_at=start + timedelta(hours=1)
        )
        booking = _asked(setup, soon)
        orientations.answer_member_change(booking, confirm=True, key=booking.change_key)
        booking.refresh_from_db()
        assert booking.slot == soon
        assert booking.moved_by_guild_at is None

        with patch("django.utils.timezone.now", return_value=start - timedelta(hours=5)):
            fee = orientations.cancel_orientation(booking, actor_label="Member", self_cancel=True)

        assert fee is not None

    def it_still_charges_the_late_fee_on_a_later_late_cancel():
        setup = _Setup("money_late", status=OrientationBooking.Status.CONFIRMED)
        _fee_guild(setup)
        start = timezone.now() + timedelta(hours=30)
        soon = OrientationSlotFactory(
            guild=setup.guild, orientation_type=setup.type, starts_at=start, ends_at=start + timedelta(hours=1)
        )
        booking = _asked(setup, soon)
        orientations.answer_member_change(booking, confirm=True, key=booking.change_key)
        booking.refresh_from_db()
        assert booking.slot == soon

        with patch("django.utils.timezone.now", return_value=start - timedelta(hours=5)):
            assert late_fees.would_charge(booking)
            fee = orientations.cancel_orientation(booking, actor_label="Member", self_cancel=True)

        assert fee is not None


def describe_the_race_for_a_last_seat():
    """Two members who loaded the page before either wrote: the second decides on the locked rows."""

    def it_lets_only_the_first_of_two_requests_take_the_last_seat():
        first = _Setup("race_a")
        last = first.slot(7, seats=1)
        second_member = _member("race_b_member")
        second = OrientationBookingFactory(
            slot=first.slot(6), member=second_member, orientation_type=first.type, guild=first.guild
        )
        stale_target = first.target(OrientationSlot.objects.get(pk=last.pk))

        orientations.change_orientation_time(first.booking, first.target(last))
        with pytest.raises(OrientationError, match="not available"):
            orientations.change_orientation_time(second, stale_target)

        assert OrientationSlot.objects.get(pk=last.pk).seats_taken == 1
        second.refresh_from_db()
        assert second.slot.starts_at == _at(6)

    def it_lets_only_the_first_of_two_confirms_take_the_last_seat():
        setup = _Setup("race_conf", status=OrientationBooking.Status.CONFIRMED)
        last = setup.slot(7, seats=1)
        booking = _asked(setup, last)
        other = OrientationBookingFactory(
            slot=setup.slot(6), member=_member("race_conf_other"), orientation_type=setup.type, guild=setup.guild
        )
        orientations.change_orientation_time(other, setup.target(last))

        assert orientations.answer_member_change(booking, confirm=True, key=booking.change_key) == "unavailable"
        booking.refresh_from_db()
        assert booking.slot == setup.old_slot
        assert OrientationSlot.objects.get(pk=last.pk).seats_taken == 1

    def it_never_changes_a_booking_cancelled_first():
        setup = _Setup("race_cancel")
        stale = setup.fresh()
        orientations.cancel_orientation(setup.booking, actor_label="Member", self_cancel=True)

        with pytest.raises(OrientationError, match="can't change time"):
            orientations.change_orientation_time(stale, setup.target(setup.slot(7)))

        assert setup.fresh().slot == setup.old_slot

    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_seats_exactly_one_of_a_new_booking_and_a_change_racing_on_postgres():
        setup = _Setup("pgmix")
        last = setup.slot(7, seats=1)
        newcomer = _member("pgmix_new")
        start = threading.Barrier(2)
        outcomes: list[str] = []
        real_seat_open = OrientationSlot.ensure_seat_open

        def slow_seat_open(slot: OrientationSlot, *, by_staff: bool = False) -> None:
            # Inside the locks, after the seat was found free: without the slot row lock both would pass here.
            real_seat_open(slot, by_staff=by_staff)
            time.sleep(0.3)

        def change() -> None:
            try:
                start.wait()
                orientations.change_orientation_time(setup.booking, ChangeTarget(starts_at=last.starts_at, slot=last))
                outcomes.append("changed")
            except OrientationError as refusal:
                outcomes.append(str(refusal))
            finally:
                connection.close()

        def book() -> None:
            try:
                start.wait()
                orientations.request_orientation(OrientationSlot.objects.get(pk=last.pk), newcomer)
                outcomes.append("booked")
            except OrientationError as refusal:
                outcomes.append(str(refusal))
            finally:
                connection.close()

        with patch.object(OrientationSlot, "ensure_seat_open", slow_seat_open):
            threads = [threading.Thread(target=change), threading.Thread(target=book)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert len(outcomes) == 2
        assert "This orientation slot is not available to book." in outcomes
        assert {"changed", "booked"} & set(outcomes)
        assert OrientationBooking.objects.filter(slot=last).count() == 1

    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_seats_exactly_one_of_two_members_racing_on_postgres():
        setup = _Setup("pgrace")
        last = setup.slot(7, seats=1)
        other = OrientationBookingFactory(
            slot=setup.slot(6), member=_member("pgrace_other"), orientation_type=setup.type, guild=setup.guild
        )
        racers = [setup.booking, other]
        start = threading.Barrier(len(racers))
        outcomes: list[str] = []
        real_seat_open = OrientationSlot.ensure_seat_open

        def slow_seat_open(slot: OrientationSlot, *, by_staff: bool = False) -> None:
            # Inside the locks, after the seat was found free: without the slot row lock both would pass here.
            real_seat_open(slot, by_staff=by_staff)
            time.sleep(0.3)

        def racer(booking: OrientationBooking) -> None:
            try:
                start.wait()
                orientations.change_orientation_time(booking, ChangeTarget(starts_at=last.starts_at, slot=last))
                outcomes.append("moved")
            except OrientationError as refusal:
                outcomes.append(str(refusal))
            finally:
                connection.close()

        with patch.object(OrientationSlot, "ensure_seat_open", slow_seat_open):
            threads = [threading.Thread(target=racer, args=(booking,)) for booking in racers]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert sorted(outcomes) == ["This orientation slot is not available to book.", "moved"]
        assert OrientationBooking.objects.filter(slot=last).count() == 1
