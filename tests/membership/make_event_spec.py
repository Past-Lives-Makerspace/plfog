"""BDD specs for Make It an Event in the service (#1952, part 4): an event takes a reservation's time, and the
reservation is released in the same save or not at all. The pages are ``tests/hub/make_event_spec.py``; two people at
once is ``room_race_spec.py``.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from classes.spec.room_uses import a_booking, a_class, a_room, an_event, at
from core.activity_log import OFF_LOG_KEY
from core.models import Notification, SiteActivity, SiteConfiguration
from membership import equipment as equipment_service
from membership.models import (
    AlreadyAnEventError,
    CommunityEvent,
    Equipment,
    EquipmentError,
    EquipmentReservation,
    Member,
)
from membership.services.room_clashes import RoomTakenError
from membership.space_open import SpaceUse
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

State = CommunityEvent.ModerationState
Status = EquipmentReservation.Status
Access = Equipment.ReserveAccess
APPROVAL = SiteConfiguration.MemberEventPolicy.APPROVAL


def _person(username: str) -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=username, email=f"{username}@example.com").member
    member.status, member.full_legal_name = Member.Status.ACTIVE, f"{username.title()} Sample"
    member.save()
    return member


@pytest.fixture
def owner() -> Member:
    return _person("plover")


@pytest.fixture
def room() -> Equipment:
    guild = GuildFactory(name="Visual Arts Guild")
    return a_room(LocationFactory(name="Visual Arts", guild=guild), name="Visual Arts")


@pytest.fixture
def keeper(room) -> Member:
    member = _person("keeper")
    GuildStaffMembershipFactory(guild=room.guild, member=member)
    return member


@pytest.fixture
def booking(room, owner) -> EquipmentReservation:
    return a_booking(room, at(18), at(20), member=owner, purpose="Zine Table")


def _event_from(booking: EquipmentReservation, by: Member) -> CommunityEvent:
    event = CommunityEvent(created_by=by.user, event_type=CommunityEvent.EventType.COMMUNITY)
    event.take_over(booking, by=by)
    return event


def _propose(event: CommunityEvent, by: Member) -> CommunityEvent:
    event.propose(by=by.user, guild=None, policy=APPROVAL, editing=False, event_type=CommunityEvent.EventType.COMMUNITY)
    return event


def _status(booking: EquipmentReservation) -> str:
    return EquipmentReservation.objects.get(pk=booking.pk).status


def _in_the_room(room: Equipment) -> list[str]:
    """Everything that has the room that day, by name."""
    fresh = Equipment.objects.get(pk=room.pk)
    check = fresh.check_times(at(8), at(22))
    return [clash.name for clash in (*check.taken, *check.shared)]


def describe_taking_over():
    def it_keeps_the_room_time_purpose_and_space(room, owner, booking):
        booking.space_open, booking.space_note = True, "Sit anywhere."
        event = _event_from(booking, owner)
        assert (event.area, event.title) == (room.area, "Zine Table")
        assert (event.starts_at, event.ends_at) == (at(18), at(20))
        assert (event.space_open, event.space_note) == (True, "Sit anywhere.")
        assert not CommunityEvent.objects.exists()

    def it_is_for_its_owner_and_the_rooms_managers(booking, keeper):
        _event_from(booking, keeper)
        with pytest.raises(EquipmentError, match="Only whoever reserved it"):
            _event_from(booking, _person("wren"))

    @pytest.mark.parametrize(
        "changes",
        [
            {"amount_paid_cents": 2500},
            {"credit_minutes": 60},
            {"credit_cents": 500, "amount_paid_cents": 500},
            {"is_season": True},
            {"status": Status.PENDING_APPROVAL},
            {"status": Status.PENDING_PAYMENT},
            {"status": Status.CANCELLED},
            {"starts_at": timezone.now() - timedelta(hours=1)},
            {"starts_at": timezone.now() - timedelta(hours=3), "ends_at": timezone.now() - timedelta(hours=1)},
        ],
    )
    def it_refuses_one_an_event_may_not_take(booking, owner, changes):
        for name, value in changes.items():
            setattr(booking, name, value)
        with pytest.raises(EquipmentError, match="can't be made an event"):
            _event_from(booking, owner)

    def it_refuses_a_tool_and_a_bed_which_hold_no_whole_room(room, owner):
        tool = EquipmentFactory(name="Etching Press", area=room.area)
        bed = EquipmentFactory(name="Garden Bed", kind=Equipment.Kind.SPACE, area=room.area)
        for item in (tool, bed):
            with pytest.raises(EquipmentError, match="can't be made an event"):
                _event_from(a_booking(item, at(18), at(20), member=owner), owner)


def describe_an_event_that_goes_live():
    @pytest.mark.parametrize("state", [State.PUBLISHED, State.SCHEDULED])
    def it_takes_the_time_and_releases_the_reservation(room, owner, booking, state):
        event = _event_from(booking, owner)
        assert event.save_in_room(state=state).shared == ()
        booking.refresh_from_db()
        assert (booking.status, booking.cancelled_by, booking.cancelled_reason) == (
            Status.CANCELLED,
            owner,
            "Made into an event.",
        )
        assert booking.cancelled_at is not None and booking.was_made_event
        assert not booking.cancelled_as_manager and not booking.is_cancelled_by_manager
        assert len(_in_the_room(room)) == 1

    def it_tells_nobody_the_reservation_went(
        room, owner, keeper, booking, mailoutbox, django_capture_on_commit_callbacks
    ):
        config = SiteConfiguration.load()
        config.late_cancel_fees_enabled, config.late_cancel_notice_hours = True, 24 * 365
        config.save()
        Equipment.objects.filter(pk=room.pk).update(late_cancel_fee_cents=2500)
        booking.write_message(author=owner.user, body="Setting up at 5.")
        with (
            patch("core.activity_log.post_activity") as posted,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            _event_from(booking, keeper).save_in_room(state=State.PUBLISHED)
        assert callbacks == [] and not posted.called
        assert mailoutbox == [] and not Notification.objects.exists()
        booking.refresh_from_db()
        assert not hasattr(booking, "late_fee") and not booking.late_fee_waived
        assert booking.messages.count() == 1
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.RESERVATION_CANCELLED)
        assert (row.actor, row.target, row.line.note) == (keeper.user, booking, "Made into an event.")
        assert row.payload[OFF_LOG_KEY] is True
        # Somebody else made the event, and still nobody "cancelled" it.
        assert booking.cancelled_by == keeper and not booking.is_cancelled_by_manager

    def it_takes_a_managers_hold_with_no_activity_row(room, keeper):
        hold = equipment_service.block_time(room, keeper, at(18), at(20), reason="Guild Meeting", space=SpaceUse())
        _event_from(hold, keeper).save_in_room(state=State.PUBLISHED)
        assert _status(hold) == Status.CANCELLED
        assert not SiteActivity.objects.exists()

    def it_releases_it_when_the_event_went_somewhere_else_or_moved(room, owner):
        gallery = LocationFactory(name="Gallery")
        for hour, change in enumerate(({"area": None}, {"area": gallery}, {"starts_at": at(21), "ends_at": at(22)})):
            booking = a_booking(room, at(10 + hour), at(11 + hour), member=owner)
            event = _event_from(booking, owner)
            for name, value in change.items():
                setattr(event, name, value)
            event.save_in_room(state=State.PUBLISHED)
            assert _status(booking) == Status.CANCELLED
        assert _in_the_room(room) == ["Print swap"]

    def it_ignores_that_reservation_and_nothing_else(room, owner, booking):
        a_booking(room, at(20), at(21), purpose="Life Drawing")
        event = _event_from(booking, owner)
        event.ends_at = at(21)
        assert event.check_room().refuses
        with pytest.raises(RoomTakenError, match="Life Drawing"):
            event.save_in_room(state=State.PUBLISHED)
        assert _status(booking) == Status.CONFIRMED
        assert not CommunityEvent.objects.exists()

    def it_keeps_the_reservation_when_the_save_breaks(owner, booking):
        event = _event_from(booking, owner)
        with (
            patch.object(EquipmentReservation, "release_to_event", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            event.save_in_room(state=State.PUBLISHED)
        assert _status(booking) == Status.CONFIRMED and not CommunityEvent.objects.exists()


def describe_a_reservation_that_changed_meanwhile():
    def it_saves_a_normal_event_when_it_was_cancelled(owner, booking):
        event = _event_from(booking, owner)
        EquipmentReservation.objects.filter(pk=booking.pk).update(status=Status.CANCELLED)
        event.save_in_room(state=State.PUBLISHED)
        event.refresh_from_db()
        assert event.replaces is None
        booking.refresh_from_db()
        assert not booking.was_made_event

    def it_is_held_to_the_clash_check_once_cancelled(room, owner, booking):
        event = _event_from(booking, owner)
        EquipmentReservation.objects.filter(pk=booking.pk).update(status=Status.CANCELLED)
        an_event(room.area, at(18), at(19))
        with pytest.raises(RoomTakenError):
            event.save_in_room(state=State.PUBLISHED)

    def it_saves_a_normal_event_when_it_is_gone(owner, booking):
        event = _event_from(booking, owner)
        EquipmentReservation.objects.filter(pk=booking.pk).delete()
        event.save_in_room(state=State.PUBLISHED)
        event.refresh_from_db()
        assert event.replaces is None

    def it_meets_it_like_any_other_once_money_was_taken(owner, booking):
        event = _event_from(booking, owner)
        EquipmentReservation.objects.filter(pk=booking.pk).update(amount_paid_cents=2500)
        with pytest.raises(RoomTakenError, match="Zine Table"):
            event.save_in_room(state=State.PUBLISHED)
        assert _status(booking) == Status.CONFIRMED

    def it_becomes_one_event_however_often_it_is_sent(owner, booking):
        first, second = _event_from(booking, owner), _event_from(booking, owner)
        second.space_open = True
        first.space_open = True
        first.save_in_room(state=State.PUBLISHED)
        with pytest.raises(AlreadyAnEventError):
            second.save_in_room(state=State.PUBLISHED)
        assert CommunityEvent.objects.count() == 1


def describe_an_event_that_waits_for_review():
    def it_takes_the_time_at_once_when_it_holds_the_room(room, keeper):
        Equipment.objects.filter(pk=room.pk).update(who_can_reserve=Access.OWNING_GUILD)
        booking = a_booking(room, at(18), at(20), member=keeper)
        event = _propose(_event_from(booking, keeper), keeper)
        assert _status(booking) == Status.CANCELLED
        assert Equipment.objects.get(pk=room.pk).check_times(at(18), at(20)).refuses
        event.decline(reviewer=_person("pepper").user, notes="Not this week.")
        assert _in_the_room(room) == []

    def it_keeps_the_reservation_when_the_event_is_open_to_others(room, keeper):
        # An open proposal lets somebody who closes the room in, so it could not be approved.
        Equipment.objects.filter(pk=room.pk).update(who_can_reserve=Access.OWNING_GUILD)
        booking = a_booking(room, at(18), at(20), member=keeper)
        event = _event_from(booking, keeper)
        event.space_open = True
        _propose(event, keeper)
        assert _status(booking) == Status.CONFIRMED

    def it_keeps_the_reservation_until_it_is_approved(room, owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        assert _status(booking) == Status.CONFIRMED
        assert Equipment.objects.get(pk=room.pk).check_times(at(18), at(20)).refuses
        event = CommunityEvent.objects.get(pk=event.pk)
        reviewer = _person("pepper")
        event.approve(reviewer=reviewer.user)
        booking.refresh_from_db()
        # The one who asked for the event gave the time up, not the reviewer.
        assert booking.was_made_event and booking.cancelled_by == owner
        assert _in_the_room(room) == ["Zine Table"]

    def it_is_released_by_an_approval_after_it_started(owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        EquipmentReservation.objects.filter(pk=booking.pk).update(starts_at=timezone.now() - timedelta(hours=1))
        CommunityEvent.objects.get(pk=event.pk).approve(reviewer=_person("pepper").user)
        assert _status(booking) == Status.CANCELLED

    def it_refuses_an_approval_over_somebody_else_and_keeps_the_reservation(room, owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        event = CommunityEvent.objects.get(pk=event.pk)
        event.ends_at = at(21)
        event.save()
        a_class(room.area, at(20), at(21))
        with pytest.raises(RoomTakenError, match="Figure Drawing"):
            event.approve(reviewer=_person("pepper").user)
        assert _status(booking) == Status.CONFIRMED

    def it_leaves_the_reservation_in_place_when_declined_and_lets_it_try_again(owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        event.decline(reviewer=_person("pepper").user, notes="Not this week.")
        event.refresh_from_db()
        assert event.replaces is None and _status(booking) == Status.CONFIRMED
        _event_from(booking, owner).save_in_room(state=State.PUBLISHED)
        assert _status(booking) == Status.CANCELLED

    def it_leaves_the_reservation_in_place_when_withdrawn(owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        event.withdraw(by=owner.user)
        assert _status(booking) == Status.CONFIRMED

    def it_keeps_the_reservation_through_changes_and_a_resubmit(owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        reviewer = _person("pepper").user
        event.request_changes(reviewer=reviewer, notes="Say what to bring.")
        event = CommunityEvent.objects.get(pk=event.pk)
        event.propose(by=owner.user, guild=None, policy=APPROVAL, editing=True, event_type=event.event_type)
        assert _status(booking) == Status.CONFIRMED
        event.approve(reviewer=reviewer)
        assert _status(booking) == Status.CANCELLED

    def it_is_approved_as_usual_when_the_reservation_was_cancelled_meanwhile(owner, booking):
        event = _propose(_event_from(booking, owner), owner)
        with patch("membership.equipment.notify_self_cancelled"):
            booking.cancel(owner)
        event.approve(reviewer=_person("pepper").user)
        booking.refresh_from_db()
        assert event.is_published and not booking.was_made_event


def describe_afterwards():
    def it_never_releases_twice_or_copies_the_link(owner, booking):
        event = _event_from(booking, owner)
        event.save_in_room(state=State.PUBLISHED)
        released_at = EquipmentReservation.objects.get(pk=booking.pk).cancelled_at
        event.title = "Zine Night"
        event.save_in_room()
        assert EquipmentReservation.objects.get(pk=booking.pk).cancelled_at == released_at
        copy = event.duplicate(by=owner.user)
        assert copy.replaces is None and event.replaces == booking


def describe_an_event_with_no_reservation():
    def it_takes_no_lock_when_it_has_no_location():

        event = CommunityEvent(
            title="Ink Social", event_type=CommunityEvent.EventType.COMMUNITY, starts_at=at(18), ends_at=at(20)
        )
        with patch("membership.models.lock_floor") as locked:
            event.save_in_room(state=State.PUBLISHED)
        assert not locked.called
