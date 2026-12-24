"""BDD specs for #1857: an Orientor who leaves and comes back keeps their repeating orientation hours.

Leaving (a staff or tool removal, the daily job, a member leaving Active) takes their open times
and keeps the hours rows, which offer nothing until the person is back.
"""

from __future__ import annotations

from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from hours.edit import remove_hours
from hours.models import Hours
from membership import orientations
from membership.models import (
    Equipment,
    EquipmentStaffMembership,
    Guild,
    GuildStaffMembership,
    Member,
    OrientationAvailability,
    OrientationAvailabilityBlock,
    OrientationBooking,
    OrientationError,
    OrientationSlot,
)
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    OrientationAvailabilityFactory,
    OrientationBookingFactory,
    OrientationTypeFactory,
    UserFactory,
    acting_admin,
)

pytestmark = pytest.mark.django_db

ORIENTER = GuildStaffMembership.Role.ORIENTER


def _guild() -> Guild:
    guild = GuildFactory()
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
    return guild


def _join(guild: Guild, member: Member) -> None:
    guild.add_staff(member, role=ORIENTER)


def _leave(guild: Guild, member: Member) -> None:
    guild.remove_staff(guild.staff_memberships.get(member=member), changed_by=acting_admin())


def _hours(guild: Guild, orienter: Member, **kwargs: Any) -> OrientationAvailability:
    """A personal weekly row in ``guild`` with its generated times."""
    rule = OrientationAvailabilityFactory(guild=guild, orienter=orienter, **kwargs)
    orientations.generate_slots(guild=guild)
    return rule


def _tool_hours(equipment: Equipment, orienter: Member) -> OrientationAvailability:
    rule = OrientationAvailabilityFactory(
        equipment_owned=True,
        orientation_type=OrientationTypeFactory(equipment_owned=True, equipment=equipment, guild=None),
        orienter=orienter,
    )
    orientations.generate_slots(equipment=equipment)
    return rule


def _row(rule: OrientationAvailability) -> dict[str, Any]:
    """The stored row, every column: what must be the same after the person is back."""
    return OrientationAvailability.objects.filter(pk=rule.pk).values().get()


def _offered(rule: OrientationAvailability) -> list[tuple[Any, Any, int, int]]:
    """The row's bookable times: start, end, seats and orientation."""
    slots = OrientationSlot.objects.bookable().filter(availability=rule).order_by("starts_at")
    return list(slots.values_list("starts_at", "ends_at", "seats", "orientation_type_id"))


@pytest.fixture
def guild() -> Guild:
    return _guild()


@pytest.fixture
def orientor(guild: Guild) -> Member:
    member = MemberFactory()
    _join(guild, member)
    return member


def describe_a_guild_staffer_removed_and_added_back():
    def it_removes_the_open_times_at_once_and_keeps_the_row(guild, orientor):
        rule = _hours(guild, orientor)
        before = _row(rule)
        assert _offered(rule)

        _leave(guild, orientor)

        assert _row(rule) == before
        assert not OrientationSlot.objects.filter(orienter=orientor).exists()

    def it_offers_the_same_times_again_right_away(guild, orientor):
        rule = _hours(guild, orientor, seats=3)
        before, offered = _row(rule), _offered(rule)

        _leave(guild, orientor)
        _join(guild, orientor)

        assert _row(rule) == before
        assert _offered(rule) == offered
        slot = OrientationSlot.objects.bookable().filter(availability=rule).first()
        assert orientations.request_orientation(slot, MemberFactory()).slot == slot

    def it_offers_an_open_window_again(guild, orientor):
        rule = _hours(guild, orientor, booking_style=OrientationAvailability.BookingStyle.OPEN)
        offered = OrientationAvailabilityBlock.objects.offered().filter(availability=rule)
        starts = set(offered.values_list("starts_at", flat=True))
        assert starts

        _leave(guild, orientor)
        assert not OrientationAvailabilityBlock.objects.filter(availability=rule).exists()
        _join(guild, orientor)

        assert set(offered.all().values_list("starts_at", flat=True)) == starts

    def it_brings_paused_hours_back_paused(guild, orientor):
        rule = _hours(guild, orientor, is_active=False)
        _leave(guild, orientor)
        _join(guild, orientor)
        orientations.generate_slots()
        rule.refresh_from_db()
        assert rule.is_active is False
        assert not rule.slots.exists()

    def it_offers_their_hours_on_the_guilds_tools_again(guild, orientor):
        rule = _tool_hours(EquipmentFactory(guild=guild), orientor)
        offered = _offered(rule)
        assert offered
        _leave(guild, orientor)
        orientations.retire_stale_orientor_hours()
        assert not rule.slots.exists()
        _join(guild, orientor)
        assert _offered(rule) == offered

    def it_does_not_offer_hours_in_a_guild_they_are_still_off(guild, orientor):
        other = _guild()
        _join(other, orientor)
        elsewhere = _hours(other, orientor)
        _leave(other, orientor)
        _leave(guild, orientor)
        _join(guild, orientor)
        assert not elsewhere.slots.exists()


def describe_a_tool_manager_removed_and_added_back():
    @pytest.fixture
    def admin_client(client: Client) -> Client:
        user = UserFactory()
        Member.objects.filter(user=user).update(fog_role=Member.FogRole.ADMIN)
        client.force_login(user)
        return client

    def it_keeps_the_row_and_offers_the_same_times_again(admin_client):
        equipment, manager = EquipmentFactory(), MemberFactory()
        staff = EquipmentStaffMembershipFactory(equipment=equipment, member=manager)
        rule = _tool_hours(equipment, manager)
        before, offered = _row(rule), _offered(rule)
        assert offered

        admin_client.post(reverse("hub_equipment_staff_remove", args=[equipment.slug, staff.pk]))
        assert _row(rule) == before
        assert not rule.slots.exists()

        admin_client.post(reverse("hub_equipment_staff_add", args=[equipment.slug]), {"member": manager.pk})
        assert EquipmentStaffMembership.objects.filter(equipment=equipment, member=manager).exists()
        assert _row(rule) == before
        assert _offered(rule) == offered


def describe_while_they_are_away():
    def it_generates_nothing_and_takes_no_booking(guild, orientor):
        rule = _hours(guild, orientor)
        booked = rule.slots.order_by("starts_at").first()
        OrientationBookingFactory(slot=booked)
        _leave(guild, orientor)

        assert orientations.generate_slots() == 0
        assert list(rule.slots.all()) == [booked]
        with pytest.raises(OrientationError):
            orientations.request_orientation(booked, MemberFactory())
        with pytest.raises(OrientationError):
            orientations.request_orientation(booked, MemberFactory(), by_staff=True)

    def it_reports_an_emptied_row_once(guild, orientor):
        _hours(guild, orientor)
        GuildStaffMembership.objects.filter(guild=guild, member=orientor).delete()
        first, second = StringIO(), StringIO()
        call_command("retire_stale_orientor_hours", stdout=first)
        call_command("retire_stale_orientor_hours", stdout=second)
        assert "emptying 1 hours row(s)" in first.getvalue()
        assert "Removed 0 open time(s) from Orientors who no longer run them, emptying 0 hours row(s)" in (
            second.getvalue()
        )

    def it_keeps_a_seat_freed_on_a_booked_time_closed(guild, orientor):
        rule = _hours(guild, orientor, seats=4)
        slot = rule.slots.order_by("starts_at").first()
        first, second = OrientationBookingFactory(slot=slot), OrientationBookingFactory(slot=slot)
        _leave(guild, orientor)

        orientations.cancel_orientation(first, actor_label="the member")
        slot.refresh_from_db()
        assert (slot.seats, slot.is_cancelled) == (1, False)

        orientations.cancel_orientation(second, actor_label="the member")
        slot.refresh_from_db()
        assert slot.is_cancelled is True
        # Let go of the row, so the time itself comes back with the person.
        _join(guild, orientor)
        assert rule.slots.filter(starts_at=slot.starts_at, is_cancelled=False, seats=4).exists()


def describe_a_booked_time():
    def it_stays_booked_through_the_removal_the_job_and_the_return(guild, orientor):
        rule = _hours(guild, orientor, seats=4)
        offered = _offered(rule)
        slot = rule.slots.order_by("starts_at").first()
        booking = OrientationBookingFactory(slot=slot)

        _leave(guild, orientor)
        orientations.retire_stale_orientor_hours()
        slot.refresh_from_db()
        assert (slot.is_cancelled, slot.seats) == (False, 1)

        _join(guild, orientor)
        slot.refresh_from_db()
        assert (slot.is_cancelled, slot.seats) == (False, 4)
        assert OrientationBooking.objects.get(pk=booking.pk).slot_id == slot.pk
        assert OrientationBooking.objects.get(pk=booking.pk).status == booking.status
        assert _offered(rule) == offered


def describe_coming_back_later():
    def it_keeps_the_row_through_the_daily_job(guild, orientor):
        rule = _hours(guild, orientor)
        before, offered = _row(rule), _offered(rule)
        _leave(guild, orientor)
        call_command("retire_stale_orientor_hours", stdout=StringIO())
        call_command("generate_orientation_slots", stdout=StringIO())
        assert _row(rule) == before
        assert not rule.slots.exists()

        _join(guild, orientor)
        assert _offered(rule) == offered

    def it_restores_a_member_active_again_by_the_next_daily_run(guild, orientor, django_capture_on_commit_callbacks):
        rule = _hours(guild, orientor)
        before, offered = _row(rule), _offered(rule)
        with django_capture_on_commit_callbacks(execute=True):
            orientor.status = Member.Status.SUSPENDED
            orientor.save()
        assert _row(rule) == before
        assert not rule.slots.exists()

        orientor.status = Member.Status.ACTIVE
        orientor.save()
        call_command("retire_stale_orientor_hours", stdout=StringIO())
        call_command("generate_orientation_slots", stdout=StringIO())
        assert _offered(rule) == offered


def describe_an_explicit_delete():
    @pytest.mark.parametrize("away", [False, True])
    def it_deletes_the_hours_for_good(guild, orientor, away):
        rule = _hours(guild, orientor)
        if away:
            _leave(guild, orientor)

        remove_hours(Hours.objects.get(member=orientor))

        assert not OrientationAvailability.objects.filter(pk=rule.pk).exists()
        if away:
            _join(guild, orientor)
        orientations.generate_slots()
        assert not OrientationSlot.objects.filter(orienter=orientor).exists()


def describe_with_current_orientor():
    def it_agrees_with_orientor_ids_for_every_row():
        lead, staffer, manager, gone = (MemberFactory() for _ in range(4))
        lapsed = MemberFactory(status=Member.Status.SUSPENDED)
        guild = GuildFactory(guild_lead=lead)
        _join(guild, staffer)
        _join(guild, lapsed)
        tool = EquipmentFactory(guild=guild)
        EquipmentStaffMembershipFactory(equipment=tool, member=manager)
        tool_type = OrientationTypeFactory(equipment_owned=True, equipment=tool, guild=None)
        people = [lead, staffer, manager, gone, lapsed]
        for person in people:
            OrientationAvailabilityFactory(guild=guild, orienter=person)
            OrientationAvailabilityFactory(equipment_owned=True, orientation_type=tool_type, orienter=person)
        shared = OrientationAvailabilityFactory(guild=guild)

        current = OrientationAvailability.objects.with_current_orientor()

        assert shared in current
        assert set(current.filter(guild=guild).exclude(orienter=None).values_list("orienter_id", flat=True)) == (
            guild.orientor_ids()
        )
        assert set(current.for_equipment(tool).values_list("orienter_id", flat=True)) == tool.orientor_ids()
