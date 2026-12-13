"""BDD specs for Orientations at once (#1681): how many members one orientor runs at the same time.

The limit counts bookings holding a seat on the orientor's slots of every kind at one moment. With
no row it is 1, the one booking rule of ``hours.busy``. Above 1, overlapping fixed slots and open
windows stay bookable until that many are held; tours, classes, Google and days off still close the
time. My Hours' Orientations at Once card sets it.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from hours.busy import Load, busy_q, busy_spans, crowded, is_busy, orientation_loads
from hours.models import OrientationsAtOnce
from membership import orientations
from membership.models import BUSY_MESSAGE, Member, OrientationBooking, OrientationError, OrientationSlot
from tests.membership.factories import (
    GuildFactory,
    MemberFactory,
    OrientationAvailabilityBlockFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)
from tests.tours.conftest import signed_in
from tests.tours.factories import TourBookingFactory

pytestmark = pytest.mark.django_db

CONFIRMED = OrientationBooking.Status.CONFIRMED
PAGE = reverse("hours:my_hours")
SAVE = reverse("hours:at_once_save")


def _day(offset: int = 5) -> date:
    return timezone.localdate() + timedelta(days=offset)


def _at(hour: int, minute: int = 0) -> datetime:
    return timezone.make_aware(datetime.combine(_day(), time(hour, minute)))


def _at_once(person: Member, limit: int) -> None:
    OrientationsAtOnce.objects.create(member=person, limit=limit)


def _slot(orientor: Member, hour: int, *, minute: int = 0, seats: int = 4, booked: int = 0) -> OrientationSlot:
    """A slot of ``orientor``'s at ``hour`` in a guild of its own (Ceramics, Printmaking, ...), ``booked`` seats taken."""
    starts_at = _at(hour, minute)
    slot = OrientationSlotFactory(
        orienter=orientor,
        guild=GuildFactory(guild_lead=orientor),
        seats=seats,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(hours=1),
    )
    for _ in range(booked):
        OrientationBookingFactory(slot=slot, status=CONFIRMED)
    return slot


def _bookable(slot: OrientationSlot) -> bool:
    return OrientationSlot.objects.bookable().filter(pk=slot.pk).exists()


def _book(slot: OrientationSlot) -> OrientationBooking:
    return orientations.request_orientation(OrientationSlot.objects.get(pk=slot.pk), MemberFactory())


def describe_crowded():
    def it_finds_where_seats_held_at_one_moment_reach_the_limit():
        loads = [Load(1, _at(10), _at(12), 2), Load(2, _at(11), _at(13), 1)]
        assert crowded(loads, 3) == [(_at(11), _at(12))]
        assert crowded(loads, 1) == [(_at(10), _at(13))]
        assert crowded(loads, 4) == []

    def it_never_adds_up_slots_that_only_touch():
        loads = [Load(1, _at(10), _at(11), 1), Load(2, _at(11), _at(12), 1)]
        assert crowded(loads, 2) == []
        assert crowded(loads, 1) == [(_at(10), _at(12))]

    def it_reads_seats_held_per_slot_across_guilds():
        orientor = MemberFactory()
        ceramics = _slot(orientor, 10, booked=3)
        printmaking = _slot(orientor, 10, minute=30, booked=1)
        _slot(orientor, 14)
        found = orientation_loads([orientor.pk], _at(0), _at(23), except_slot=printmaking.pk)[orientor.pk]
        assert found == [Load(ceramics.pk, _at(10), _at(11), 3)]


def describe_the_limit():
    def it_is_one_for_anyone_who_never_set_it():
        orientor, other = MemberFactory(), MemberFactory()
        _at_once(other, 4)
        assert OrientationsAtOnce.limits([orientor.pk, other.pk]) == {orientor.pk: 1, other.pk: 4}
        assert str(OrientationsAtOnce.objects.get(member=other)).endswith(": 4 at once")


def describe_fixed_slots():
    def it_keeps_one_booking_closing_every_other_kind_by_default():
        orientor = MemberFactory()
        _slot(orientor, 10, booked=1)
        printmaking = _slot(orientor, 10)
        assert _bookable(printmaking) is False
        with pytest.raises(OrientationError, match=BUSY_MESSAGE):
            _book(printmaking)

    def it_books_across_two_guilds_until_the_limit_is_reached():
        orientor = MemberFactory()
        _at_once(orientor, 4)
        ceramics = _slot(orientor, 10, booked=3)
        printmaking = _slot(orientor, 10, minute=30)
        assert _bookable(printmaking) is True
        assert _bookable(ceramics) is True
        _book(printmaking)
        assert _bookable(printmaking) is False
        assert _bookable(ceramics) is False
        with pytest.raises(OrientationError, match=BUSY_MESSAGE):
            _book(printmaking)
        with pytest.raises(OrientationError, match=BUSY_MESSAGE):
            _book(ceramics)

    def it_lets_a_slot_alone_sell_all_its_own_seats():
        orientor = MemberFactory()
        _at_once(orientor, 2)
        slot = _slot(orientor, 10, seats=4, booked=3)
        assert _bookable(slot) is True
        _book(slot)
        assert OrientationSlot.objects.get(pk=slot.pk).seats_taken == 4

    def it_hides_a_staggered_time_in_the_list_that_the_booking_check_would_take():
        """The list sums every overlapping booking; the booking check takes the peak at one moment."""
        orientor = MemberFactory()
        _at_once(orientor, 2)
        _slot(orientor, 10, booked=1)
        _slot(orientor, 11, booked=1)
        middle = _slot(orientor, 10, minute=30)
        assert _bookable(middle) is False
        assert is_busy(orientor.pk, middle.starts_at, middle.ends_at, except_slot=middle.pk) is False

    def it_counts_the_row_itself_when_no_slot_is_left_out():
        orientor = MemberFactory()
        slot = _slot(orientor, 10, booked=1)
        rows = OrientationSlot.objects.filter(pk=slot.pk)
        assert rows.filter(busy_q("orienter_id", "starts_at", "ends_at")).exists() is True
        assert rows.filter(busy_q("orienter_id", "starts_at", "ends_at", except_slot="pk")).exists() is False

    def it_still_closes_the_time_for_a_tour_or_a_class_whatever_the_limit():
        orientor = MemberFactory()
        _at_once(orientor, 4)
        toured = _slot(orientor, 10)
        TourBookingFactory(guide=orientor, starts_at=_at(10), ends_at=_at(11))
        taught = _slot(orientor, 14)
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, instructors=[orientor])
        ClassSessionFactory(class_offering=offering, starts_at=_at(14), ends_at=_at(15))
        assert _bookable(toured) is False
        assert _bookable(taught) is False
        assert is_busy(orientor.pk, _at(10), _at(11)) is True

    def it_still_closes_their_tour_time_for_any_booked_orientation():
        orientor = MemberFactory()
        _at_once(orientor, 4)
        _slot(orientor, 10, booked=1)
        assert busy_spans([orientor.pk], _at(0), _at(23))[orientor.pk] == [(_at(10), _at(11))]


def describe_moving_a_booking():
    def it_moves_onto_a_time_with_room_under_the_limit():
        orientor = MemberFactory()
        _slot(orientor, 10, booked=1)
        leaving = _slot(orientor, 14, booked=1)
        assert is_busy(orientor.pk, _at(10), _at(11), except_slot=leaving.pk) is True
        _at_once(orientor, 2)
        booking = OrientationBooking.objects.get(slot=leaving)
        moved = orientations.move_orientation(booking, _at(10), actor=None)
        assert moved.slot.starts_at == _at(10)


def describe_open_windows():
    def _window(orientor: Member) -> Any:
        window = OrientationAvailabilityBlockFactory(orienter=orientor, starts_at=_at(9), ends_at=_at(12))
        return window, OrientationTypeFactory(guild=window.guild, duration_minutes=60)

    def it_keeps_one_member_at_a_time_by_default():
        orientor = MemberFactory()
        window, orientation_type = _window(orientor)
        orientations.request_block_orientation(window, MemberFactory(), _at(10), orientation_type=orientation_type)
        assert window.free_intervals() == [(_at(9), _at(10)), (_at(11), _at(12))]

    def it_offers_a_start_until_the_limit_overlaps_it():
        orientor = MemberFactory()
        _at_once(orientor, 4)
        window, orientation_type = _window(orientor)
        _slot(orientor, 10, booked=3)
        assert type(window).free_intervals_by_block([window]) == {window.pk: [(_at(9), _at(12))]}
        orientations.request_block_orientation(window, MemberFactory(), _at(10), orientation_type=orientation_type)
        assert window.free_intervals() == [(_at(9), _at(10)), (_at(11), _at(12))]
        with pytest.raises(OrientationError):
            orientations.request_block_orientation(
                window, MemberFactory(), _at(10, 30), orientation_type=orientation_type
            )

    def it_lets_its_own_bookings_share_a_time_up_to_the_limit():
        orientor = MemberFactory()
        _at_once(orientor, 2)
        window, orientation_type = _window(orientor)
        for _ in range(2):
            orientations.request_block_orientation(window, MemberFactory(), _at(10), orientation_type=orientation_type)
        with pytest.raises(OrientationError):
            orientations.request_block_orientation(window, MemberFactory(), _at(10), orientation_type=orientation_type)


def describe_the_card():
    def _orientor() -> Member:
        person = MemberFactory(full_legal_name="Olive Orientor")
        OrientationTypeFactory(guild=GuildFactory(guild_lead=person))
        return person

    def it_shows_an_orientor_the_card_set_to_one():
        page = signed_in(_orientor()).get(PAGE).content.decode()
        assert "data-hours-at-once-card" in page
        assert '<option value="1" selected>1, one at a time</option>' in page
        assert "orientations can share it" not in page

    def it_shows_the_limit_in_the_week_rule_once_raised():
        person = _orientor()
        _at_once(person, 4)
        page = signed_in(person).get(PAGE).content.decode()
        assert '<option value="4" selected>4</option>' in page
        assert "up to 4 orientations can share it" in page

    def it_hides_the_card_from_someone_who_gives_no_orientations(guide: Member):
        assert "data-hours-at-once-card" not in signed_in(guide).get(PAGE).content.decode()

    def it_saves_on_change_and_saves_again():
        person = _orientor()
        response = signed_in(person).post(SAVE, {"limit": "4"}, HTTP_X_AUTOSAVE="1")
        assert response.status_code == 200
        assert OrientationsAtOnce.limits([person.pk]) == {person.pk: 4}
        signed_in(person).post(SAVE, {"limit": "2"}, HTTP_X_AUTOSAVE="1")
        assert OrientationsAtOnce.objects.get(member=person).limit == 2

    def it_saves_without_the_script_with_a_flash():
        person = _orientor()
        response = signed_in(person).post(SAVE, {"limit": "3"}, follow=True)
        assert "Orientations at once saved." in response.content.decode()
        assert OrientationsAtOnce.objects.get(member=person).limit == 3

    def it_refuses_a_number_off_the_list():
        person = _orientor()
        response = signed_in(person).post(SAVE, {"limit": "11"}, HTTP_X_AUTOSAVE="1")
        assert response.status_code == 422
        response = signed_in(person).post(SAVE, {"limit": "0"}, follow=True)
        assert "Select a valid choice" in response.content.decode()
        assert not OrientationsAtOnce.objects.filter(member=person).exists()

    def it_lets_an_admin_set_it_for_the_person_picked(admin: Member):
        person = _orientor()
        response = signed_in(admin).post(SAVE, {"limit": "4", "member": str(person.pk)})
        assert response.status_code == 302
        assert response.url == f"{PAGE}?member={person.pk}"
        assert OrientationsAtOnce.objects.get(member=person).limit == 4

    def it_refuses_anyone_else_changing_another_persons():
        person, other = _orientor(), _orientor()
        response = signed_in(other).post(SAVE, {"limit": "4", "member": str(person.pk)})
        assert response.status_code == 403
        assert not OrientationsAtOnce.objects.exists()

    def it_refuses_someone_who_gives_no_orientations(admin: Member, guide: Member):
        assert signed_in(admin).post(SAVE, {"limit": "4", "member": str(guide.pk)}).status_code == 403
        assert not OrientationsAtOnce.objects.exists()
