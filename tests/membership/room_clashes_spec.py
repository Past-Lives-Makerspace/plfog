"""BDD specs for the one availability check (#1952, part 2): ``membership.services.room_clashes``.

Each kind of thing found, each way one is not found, shared floors, series, the words, the fixed query count,
then the two kinds of thing this app saves into a Location: an event and a room's reservation or hold.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.models import SiteConfiguration
from membership import equipment as equipment_service
from membership.models import (
    AdminCapability,
    CommunityEvent,
    Equipment,
    EquipmentError,
    EquipmentReservation,
    InvalidEventTransition,
    Member,
    OrientationBooking,
)
from membership.services import room_clashes
from membership.services.location_activity import ActivityKind, Owner, Span
from membership.services.room_clashes import (
    NAMED_AT_MOST,
    ROOM_FREE,
    ROOM_HORIZON,
    RoomTakenError,
    check_room,
    taking_room,
)
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
    UserFactory,
)
from classes.spec.room_uses import (
    a_booking,
    a_class,
    a_room,
    an_event,
    an_orientation,
    at,
    label,
    the_day,
)

pytestmark = pytest.mark.django_db

State = CommunityEvent.ModerationState
Access = Equipment.ReserveAccess
NEW = Owner(ActivityKind.EVENT, 0)


@pytest.fixture
def area():
    return LocationFactory(name="Visual Arts")


def _check(area, start=None, end=None, **kwargs):
    span = Span.of(start or at(18), end or at(21))
    return check_room(area.pk, [span], **{"owner": NEW, **kwargs})


def _everything(check):
    return check.taken + check.shared


def _names(clashes):
    return [clash.name for clash in clashes]


def _person(username: str) -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=username, email=f"{username}@example.com", password="x").member
    member.status = Member.Status.ACTIVE
    member.save()
    return member


def _admin(username: str = "juniper") -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=username, email=f"{username}@example.com", password="x").member
    member.status = Member.Status.ACTIVE
    member.fog_role = Member.FogRole.ADMIN
    member.save()
    member.sync_user_permissions()
    return member


def describe_what_closes_the_space():
    def it_finds_a_published_class(area):
        a_class(area, at(19), at(21))
        check = _check(area)
        assert _names(check.taken) == ["Figure Drawing"]
        assert check.shared == ()

    def it_finds_a_published_event(area):
        an_event(area, at(19), at(21))
        assert _names(_check(area).taken) == ["Glass Night"]

    def it_finds_a_scheduled_event_without_its_title(area):
        an_event(area, at(19), at(21), moderation_state=State.SCHEDULED)
        assert _names(_check(area).taken) == ["Event not on the Calendar yet"]

    def it_finds_a_booked_orientation(area):
        an_orientation(area, at(19), at(20))
        assert _names(_check(area).taken) == ["Lathe Basics"]

    def it_finds_an_orientation_whose_checkout_is_open(area):
        an_orientation(area, at(19), at(20), status=OrientationBooking.Status.PENDING_PAYMENT)
        assert len(_check(area).taken) == 1

    def it_finds_a_rooms_reservation_by_its_purpose(area):
        a_booking(a_room(area), at(19), at(20))
        assert _names(_check(area).taken) == ["Print swap"]

    def it_finds_a_rooms_hold(area):
        a_booking(a_room(area), at(19), at(20), kind=EquipmentReservation.Kind.BLOCK, purpose="Guild meeting")
        assert _names(_check(area).taken) == ["Guild meeting"]

    def it_says_held_for_a_reservation_that_is_not_paid_yet(area):
        a_booking(a_room(area), at(19), at(20), status=EquipmentReservation.Status.PENDING_PAYMENT)
        assert _names(_check(area).taken) == ["Held: The Studio"]

    def it_names_the_room_when_a_reservation_gave_no_purpose(area):
        a_booking(a_room(area), at(19), at(20), purpose="", status=EquipmentReservation.Status.PENDING_APPROVAL)
        assert _names(_check(area).taken) == ["Reserved: The Studio"]

    def it_counts_a_room_reserved_for_a_season(area):
        a_booking(a_room(area), at(0, plus=-5), at(0, plus=5), is_season=True)
        assert len(_check(area).taken) == 1

    def it_names_a_private_class_only_private_class(area):
        a_class(area, at(19), at(21), title="Dana's Birthday", is_private=True)
        check = _check(area)
        assert _names(check.taken) == ["Private class"]
        assert "Dana" not in check.summary


def describe_what_only_warns():
    def it_warns_of_a_class_an_event_an_orientation_and_a_reservation_open_to_others(area):
        a_class(area, at(18), at(19), space_open=True)
        an_event(area, at(18), at(19), space_open=True)
        an_orientation(area, at(18), at(19), space_open=True)
        a_booking(a_room(area), at(18), at(19), space_open=True)
        check = _check(area)
        assert check.taken == ()
        assert sorted(_names(check.shared)) == ["Figure Drawing", "Glass Night", "Lathe Basics", "Print swap"]
        assert {clash.what for clash in check.shared} == {"Open to others"}

    def it_warns_of_a_tools_reservation_even_though_it_closes_the_space(area):
        a_booking(EquipmentFactory(name="Etching Press", area=area), at(18), at(19))
        check = _check(area)
        assert check.taken == ()
        assert [(clash.name, clash.what) for clash in check.shared] == [("Reserved: Etching Press", "Tool reservation")]


def describe_what_is_not_there():
    def it_lets_one_start_exactly_when_another_ends(area):
        a_class(area, at(16), at(18))
        an_event(area, at(21), at(22))
        assert _everything(_check(area)) == ()

    def it_leaves_out_another_location(area):
        a_class(LocationFactory(), at(19), at(21))
        assert _everything(_check(area)) == ()

    def it_leaves_out_studio_hours(area):
        an_event(area, at(8), at(22), studio_hours=True)
        assert _everything(_check(area)) == ()

    @pytest.mark.parametrize("state", [State.DRAFT, State.DECLINED])
    def it_leaves_out_an_event_that_holds_nothing(area, state):
        an_event(area, at(19), at(21), moderation_state=state)
        assert _everything(_check(area)) == ()

    @pytest.mark.parametrize("status", ["draft", "pending", "cancelled", "archived"])
    def it_leaves_out_a_class_that_is_not_live(area, status):
        a_class(area, at(19), at(21), status=status)
        assert _everything(_check(area)) == ()

    def it_leaves_out_a_pick_your_date_window(area):
        a_class(area, at(8, plus=-10), at(20, plus=10))
        assert _everything(_check(area)) == ()

    def it_leaves_out_an_open_orientation_time_nobody_booked(area):
        an_orientation(area, at(19), at(20), status=OrientationBooking.Status.DECLINED)
        assert _everything(_check(area)) == ()

    def it_leaves_out_a_cancelled_reservation_and_a_beds_season(area):
        a_booking(a_room(area), at(19), at(20), status=EquipmentReservation.Status.CANCELLED)
        a_booking(EquipmentFactory(area=area), at(0, plus=-5), at(0, plus=5), is_season=True)
        assert _everything(_check(area)) == ()

    def it_leaves_out_times_already_over(area):
        now = timezone.now()
        a_class(area, now - timedelta(hours=5), now - timedelta(hours=3))
        assert _everything(_check(area, now - timedelta(hours=4), now - timedelta(hours=3))) == ()

    def it_asks_nothing_with_no_location():
        with CaptureQueriesContext(connection) as queries:
            assert check_room(None, [Span.of(at(18), at(21))], owner=NEW) is ROOM_FREE
        assert len(queries) == 0


def describe_an_undecided_proposal():
    """It refuses others only when its proposer is an active member trusted with the room it asks for."""

    UNDECIDED = [State.PENDING, State.CHANGES_REQUESTED]

    def _proposed(area, member, state=State.PENDING, **fields):
        return an_event(
            area, at(19), at(21), moderation_state=state, submitted_by=member and member.user, title="Secret", **fields
        )

    @pytest.mark.parametrize("state", UNDECIDED)
    def it_only_warns_from_someone_who_may_not_reserve_the_room(area, state):
        a_room(area, who_can_reserve=Access.APPROVED)
        _proposed(area, _person("plover"), state)
        check = _check(area)
        assert check.taken == ()
        assert [(clash.name, clash.what) for clash in check.shared] == [
            ("Event not on the Calendar yet", "Waiting for review")
        ]

    @pytest.mark.parametrize("state", UNDECIDED)
    def it_refuses_from_someone_who_may(area, state):
        a_room(area, who_can_reserve=Access.APPROVED)
        member = _person("plover")
        member.admin_capabilities.create(capability=AdminCapability.Capability.RESERVE_LOCATIONS)
        _proposed(area, member, state)
        assert _names(_check(area).taken) == ["Event not on the Calendar yet"]

    def it_only_warns_when_the_location_has_no_room_or_a_retired_one_whoever_proposed(area):
        _proposed(area, _admin())
        assert _check(area).taken == ()
        a_room(area, is_active=False)
        assert len(_check(area).shared) == 1

    def it_only_warns_on_a_room_open_to_every_member_whoever_proposed(area):
        a_room(area, who_can_reserve=Access.EVERYONE)
        _proposed(area, _person("plover"))
        _proposed(area, _admin())
        check = _check(area)
        assert (check.taken, check.shared_total) == ((), 2)

    @pytest.mark.parametrize(("status", "refuses"), [("active", True), ("former", False)])
    def it_only_warns_once_its_proposer_is_no_longer_active(area, status, refuses):
        room = a_room(area, who_can_reserve=Access.OWNING_GUILD)
        lead = _person("plover")
        lead.status = status
        lead.save()
        room.guild.guild_lead = lead
        room.guild.save()
        _proposed(area, lead)
        assert _check(area).refuses is refuses

    def it_only_warns_when_nobody_is_named_as_its_proposer(area):
        a_room(area, who_can_reserve=Access.APPROVED)
        _proposed(area, None)
        assert _check(area).taken == ()

    def it_counts_a_room_on_the_events_own_floor(area):
        gallery, dock = LocationFactory(name="Gallery"), LocationFactory(name="Dock")
        gallery.shares_space_with.add(area, dock)
        a_room(dock, who_can_reserve=Access.APPROVED)
        _proposed(gallery, _admin())
        (clash,) = _check(area).taken
        assert clash.what == "Event in Gallery"

    @pytest.mark.parametrize("own", [Access.OWNING_GUILD, Access.EVERYONE])
    def it_goes_by_the_locations_own_room_not_one_next_door(area, own):
        gallery = LocationFactory(name="Gallery")
        gallery.shares_space_with.add(area)
        a_room(area, who_can_reserve=own)
        a_room(gallery, who_can_reserve=Access.APPROVED)
        outsider = _person("plover")
        outsider.set_admin_capability(AdminCapability.Capability.RESERVE_LOCATIONS, True)
        _proposed(area, outsider)
        assert (_check(area).taken, _check(area).shared_total) == ((), 1)

    def it_says_where_a_proposal_on_the_same_floor_is(area):
        gallery = LocationFactory(name="Gallery")
        area.shares_space_with.add(gallery)
        _proposed(gallery, _person("plover"))
        (clash,) = _check(area).shared
        assert clash.what == "Waiting for review in Gallery"

    def it_is_still_open_to_others_when_it_says_so(area):
        a_room(area, who_can_reserve=Access.APPROVED)
        _proposed(area, _admin(), space_open=True)
        assert [clash.what for clash in _check(area).shared] == ["Open to others"]

    def it_is_refused_at_approval_when_the_room_was_booked_meanwhile(area):
        room = a_room(area, who_can_reserve=Access.APPROVED)
        event = _proposed(area, _person("plover"))
        assert equipment_service.reserve(room, _admin(), at(19), 60).pk
        with pytest.raises(RoomTakenError):
            event.approve(reviewer=UserFactory())
        event.refresh_from_db()
        assert event.moderation_state == State.PENDING

    def it_asks_the_same_queries_however_many_proposers(area):
        SiteConfiguration.load()
        a_room(area, who_can_reserve=Access.APPROVED)

        def _queries():
            with CaptureQueriesContext(connection) as queries:
                _check(area)
            return len(queries)

        _proposed(area, _person("plover"))
        one = _queries()
        for n in range(5):
            _proposed(area, _person(f"plover{n}"))
        # The plain check's 8 less no skipped dates to read for a one-off, the floor, the rooms and four for access.
        assert one == _queries() <= 14

    def it_reads_access_in_a_batch_as_it_reads_one_member(area):
        guild, other = GuildFactory(), GuildFactory()
        people = [_person(f"person{n}") for n in range(7)]
        lead, staff, other_staff, approved, runs_all, item_staff, _nobody = people
        guild.guild_lead = lead
        guild.save()
        GuildStaffMembershipFactory(guild=guild, member=staff)
        GuildStaffMembershipFactory(guild=other, member=other_staff)
        approved.admin_capabilities.create(capability=AdminCapability.Capability.RESERVE_LOCATIONS)
        runs_all.admin_capabilities.create(capability=AdminCapability.Capability.EQUIPMENT)
        people.append(_admin())
        rooms = [a_room(LocationFactory(), name=str(access), guild=guild, who_can_reserve=access) for access in Access]
        rooms.append(EquipmentFactory(guild=None, who_can_reserve=Access.OWNING_GUILD))
        EquipmentStaffMembershipFactory(equipment=rooms[-1], member=item_staff)
        rooms = list(Equipment.objects.filter(pk__in=[room.pk for room in rooms]).select_related("guild"))
        assert Equipment.reservable_by_each(rooms, people) == {
            person.pk: Member.objects.get(pk=person.pk).reservable_equipment_ids(rooms) for person in people
        }


def describe_how_far_it_looks():
    def _far(days):
        return timezone.now() + timedelta(days=days)

    def it_looks_at_least_as_far_as_a_repeating_event_is_checked():
        assert CommunityEvent.ROOM_CHECK_AHEAD <= ROOM_HORIZON

    def it_finds_a_clash_just_inside_the_horizon_and_none_past_it(area):
        a_class(area, _far(729), _far(729) + timedelta(hours=2))
        a_class(area, _far(740), _far(740) + timedelta(hours=2))
        assert len(_check(area, _far(729), _far(729) + timedelta(hours=1)).taken) == 1
        assert _everything(_check(area, _far(740), _far(740) + timedelta(hours=1))) == ()

    def it_expands_a_repeating_event_only_up_to_the_horizon_for_a_year_9999_end(area):
        an_event(area, at(19), at(21), recurrence="weekly")
        end = timezone.make_aware(datetime(9999, 12, 31, 23, 0))
        check = _check(area, at(18), end)
        assert 90 < check.taken_total <= 105
        assert len(check.taken) == NAMED_AT_MOST

    def it_saves_a_series_whose_end_year_was_mistyped_without_counting_forever(area):
        a_class(area, at(19), at(21), space_open=True)
        event = an_event(area, at(18), at(20), recurrence="weekly")
        event.ends_at = timezone.make_aware(datetime(9999, 6, 1, 20, 0))
        assert event.save_in_room().refuses is False

    def it_never_reads_the_months_between_two_far_apart_dates(area):
        between = a_class(area, at(18, plus=180), at(20, plus=180))
        an_event(area, at(18), at(20), recurrence="weekly")
        spans = [Span.of(at(18), at(20)), Span.of(at(18, plus=364), at(20, plus=364))]
        read, real = [], room_clashes.activities_in

        def reader(*args, **kwargs):
            read.extend(real(*args, **kwargs))
            return read

        with patch.object(room_clashes, "activities_in", reader):
            check = check_room(area.pk, spans, owner=NEW, dates=2)
        assert len(check.taken) == len(read) == 2
        assert between.pk not in {use.owner.pk for use in read if use.kind == ActivityKind.CLASS}

    def it_checks_every_date_of_a_daily_event_and_refuses_more_than_one_check_takes(area):
        a_class(area, at(19, plus=200), at(21, plus=200))
        event = an_event(area, at(18), at(20))
        event.rrule, event.recurrence = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU", CommunityEvent.Recurrence.CUSTOM
        assert len(event.check_room().taken) == 1
        minutes = [Span.of(at(8) + timedelta(minutes=n), at(8) + timedelta(minutes=n + 1)) for n in range(1001)]
        check = check_room(area.pk, minutes, owner=NEW)
        assert check.refuses is True
        assert check.refusal == "That is too many dates to check at once. Keep it to 1000 or fewer."

    def it_counts_every_date_a_daily_event_meets_but_keeps_only_the_few_it_names(area):
        an_event(area, at(19), at(21), recurrence="custom", rrule="FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU")
        spans = [Span.of(at(18, plus=days), at(20, plus=days)) for days in range(300)]
        check = check_room(area.pk, spans, owner=Owner(ActivityKind.CLASS, 0), dates=300)
        assert (check.taken_total, check.taken_dates, len(check.taken), check.unlisted) == (300, 300, 5, 295)
        assert check.title == "Visual Arts is taken on 300 of your 300 dates."

    def it_draws_every_use_of_a_rooms_day(area):
        for hour in range(9, 16):
            a_class(area, at(hour), at(hour, 30), title=f"Class at {hour}", space_open=hour % 2 == 0)
        names = _names(a_room(area).room_uses_on(the_day()))
        assert names == [f"Class at {hour}" for hour in range(9, 16)]

    def it_checks_a_festival_of_several_days_and_still_saves_it(area):
        event = an_event(area, at(9), at(17, plus=4))
        event.title = "Festival"
        assert _everything(event.save_in_room()) == ()
        a_class(area, at(18, plus=2), at(20, plus=2))
        event.ends_at = at(18, plus=4)
        with pytest.raises(RoomTakenError):
            event.save_in_room()
        assert len(_check(area, at(18), at(19)).taken) == 1

    def it_ignores_a_stretch_that_ends_before_it_starts(area):
        a_class(area, at(18), at(21))
        assert _everything(_check(area, at(21), at(18))) == ()


def describe_a_shared_floor():
    def it_finds_what_is_in_a_linked_location_and_says_where(area):
        gallery = LocationFactory(name="Gallery")
        area.shares_space_with.add(gallery)
        a_class(gallery, at(19), at(21))
        (clash,) = _check(area).taken
        assert clash.what == "Class in Gallery"
        (back,) = _everything(_check(gallery, at(19), at(20)))
        assert back.what == "Class"

    def it_does_not_reach_a_link_of_a_link(area):
        gallery, dock = LocationFactory(), LocationFactory()
        area.shares_space_with.add(gallery)
        gallery.shares_space_with.add(dock)
        a_class(dock, at(19), at(21))
        assert _everything(_check(area)) == ()


def describe_a_repeating_event_that_is_there():
    def it_is_found_on_each_of_its_dates_but_a_skipped_one(area):
        series = an_event(area, at(19), at(21), recurrence="weekly")
        assert len(_check(area, at(18, plus=14), at(20, plus=14)).taken) == 1
        assert _everything(_check(area, at(18, plus=13), at(20, plus=13))) == ()
        series.skip_dates(the_day(14), the_day(14), by=None)
        assert _everything(_check(area, at(18, plus=14), at(20, plus=14))) == ()

    def it_is_found_past_midnight(area):
        an_event(area, at(22), at(22) + timedelta(hours=4), recurrence="weekly")
        (clash,) = _check(area, at(1, plus=8), at(3, plus=8)).taken
        assert clash.when == f"{label(7)}, 10:00 PM to {label(8)}, 2:00 AM"


def describe_what_it_says():
    def it_names_one_clash_and_its_times(area):
        a_class(area, at(19), at(21))
        check = _check(area)
        assert check.title == "Visual Arts is taken from 7:00 PM to 9:00 PM."
        assert check.next_step == "Pick another time or location. Your other changes are still here."
        assert [(clash.name, clash.when, clash.what) for clash in check.listed] == [
            ("Figure Drawing", f"{label()}, 7:00 PM to 9:00 PM", "Class")
        ]
        assert check.refusal == (
            f"Visual Arts is taken from 7:00 PM to 9:00 PM: Figure Drawing, {label()}, 7:00 PM to 9:00 PM. "
            "Pick another time or location."
        )

    def it_says_at_that_time_when_several_things_are_there(area):
        a_class(area, at(18), at(19))
        an_event(area, at(20), at(21))
        assert _check(area).title == "Visual Arts is taken at that time."

    def it_counts_a_classs_dates(area):
        area.name = "Common Area"
        area.save()
        an_event(area, at(17, plus=7), at(19, plus=7), title="Small Business Coworking", space_open=True)
        spans = [Span.of(at(18, plus=days), at(21, plus=days)) for days in (0, 7, 14)]
        owner = Owner(ActivityKind.CLASS, 0)
        check = check_room(area.pk, spans, owner=owner, dates=3)
        assert check.title == "You would share the Common Area on 1 of your 3 dates."
        assert check.next_step == "That is fine if your class can share the space."
        an_event(area, at(18, plus=14), at(19, plus=14))
        taken = check_room(area.pk, spans, owner=owner, dates=3, is_draft=True)
        assert taken.title == "Common Area is taken on 1 of your 3 dates."
        assert taken.next_step == "Change that date or pick another location. You can still save a draft."
        an_event(area, at(18), at(19))
        both = check_room(area.pk, spans, owner=owner, dates=3)
        assert both.next_step == "Change those dates or pick another location. Your other changes are still here."
        assert both.refusal.endswith("Change the date or location.")

    def it_names_five_and_counts_the_rest(area):
        for hour in range(8, 15):
            a_class(area, at(hour), at(hour, 30), title=f"Class at {hour}")
        check = _check(area, at(8), at(20))
        assert (len(check.listed), check.unlisted) == (5, 2)
        assert "; and 2 more. Pick" in check.refusal

    def it_does_not_double_the_article(area):
        area.name = "The Landing"
        area.save()
        a_class(area, at(18), at(19), space_open=True)
        check = _check(area, owner=Owner(ActivityKind.RESERVATION, 0))
        assert check.title == "You would share The Landing from 6:00 PM to 7:00 PM."
        assert check.next_step == "That is fine if you can share the space."


def describe_query_count():
    def it_stays_the_same_however_many_dates_or_bookings(area):
        SiteConfiguration.load()
        gallery = LocationFactory()
        area.shares_space_with.add(gallery)

        def _queries(spans):
            with CaptureQueriesContext(connection) as queries:
                check_room(area.pk, spans, owner=NEW)
            return len(queries)

        an_event(area, at(19), at(21), recurrence="weekly")
        few = _queries([Span.of(at(18), at(21))])
        for days in range(6):
            a_class(area, at(18, plus=days), at(19, plus=days))
            a_class(gallery, at(18, plus=days), at(19, plus=days))
            an_event(area, at(18, plus=days), at(19, plus=days), recurrence="weekly")
            an_orientation(area, at(18, plus=days), at(19, plus=days))
            a_booking(EquipmentFactory(area=area), at(18, plus=days), at(19, plus=days))
        many = _queries([Span.of(at(18, plus=days), at(21, plus=days)) for days in range(30)])
        # The Location, its links, the site row, one per source and the events' skipped dates.
        assert few == many == 8


def describe_taking_room():
    def it_runs_the_save_with_no_transaction_when_nothing_is_newly_taken(area):
        span = Span.of(at(18), at(21))
        a_class(area, at(18), at(21))
        with (
            CaptureQueriesContext(connection) as queries,
            taking_room(area.pk, [span], owner=NEW, held=[span]) as check,
        ):
            pass
        assert check is ROOM_FREE
        assert len(queries) == 0

    def it_never_runs_the_save_over_something_that_closes_the_space(area):
        a_class(area, at(18), at(21))
        ran = []
        with pytest.raises(RoomTakenError) as refused, taking_room(area.pk, [Span.of(at(18), at(21))], owner=NEW):
            ran.append(True)
        assert ran == []
        assert refused.value.messages == [refused.value.check.refusal]


def describe_saving_an_event():
    def it_refuses_a_time_a_class_closes_and_changes_nothing(area):
        event = an_event(area, at(10), at(12))
        a_class(area, at(18), at(21))
        event.starts_at, event.ends_at = at(18), at(20)
        with pytest.raises(RoomTakenError):
            event.save_in_room()
        event.refresh_from_db()
        assert event.starts_at == at(10)

    def it_saves_beside_something_open_and_says_what_it_shares(area):
        a_class(area, at(18), at(21), space_open=True)
        event = an_event(area, at(10), at(12))
        event.starts_at, event.ends_at = at(18), at(20)
        assert _names(event.save_in_room().shared) == ["Figure Drawing"]
        event.refresh_from_db()
        assert event.starts_at == at(18)

    def it_saves_an_unrelated_edit_of_an_event_that_already_overlaps(area):
        event = an_event(area, at(18), at(20), recurrence="weekly")
        a_class(area, at(18), at(21))
        event.title, event.space_open = "Renamed", True
        event.save_in_room()
        event.refresh_from_db()
        assert event.title == "Renamed"

    def it_refuses_a_move_to_a_location_that_is_taken_at_the_same_time(area):
        event = an_event(LocationFactory(), at(18), at(20))
        a_class(area, at(18), at(21))
        event.area = area
        with pytest.raises(RoomTakenError):
            event.save_in_room()

    def it_checks_each_date_of_a_series(area):
        a_class(area, at(18, plus=21), at(21, plus=21))
        event = an_event(area, at(18), at(20))
        event.recurrence = "weekly"
        check = event.check_room()
        assert check.title == "Visual Arts is taken on 1 date of this event."
        a_class(area, at(18, plus=28), at(21, plus=28))
        assert event.check_room().title == "Visual Arts is taken on 2 dates of this event."
        with pytest.raises(RoomTakenError):
            event.save_in_room()

    def it_never_checks_studio_hours_or_an_event_that_holds_nothing(area):
        a_class(area, at(18), at(21))
        hours = an_event(area, at(10), at(12), studio_hours=True)
        hours.starts_at, hours.ends_at = at(18), at(20)
        assert hours.check_room() is ROOM_FREE
        hours.save_in_room()
        declined = an_event(area, at(10), at(12), declined=True)
        declined.starts_at, declined.ends_at = at(18), at(20)
        declined.save_in_room()
        declined.refresh_from_db()
        assert declined.starts_at == at(18)

    @pytest.mark.parametrize("state", [State.PENDING, State.CHANGES_REQUESTED, State.DRAFT, State.DECLINED])
    def it_takes_every_time_anew_when_it_goes_live_even_if_the_instance_says_it_is(area, state):
        event = an_event(area, at(18), at(20), moderation_state=state)
        a_class(area, at(18), at(21))
        with pytest.raises(RoomTakenError):
            event.save_in_room(state=State.PUBLISHED)
        event.moderation_state = State.PUBLISHED  # a caller that set it first changes nothing
        with pytest.raises(RoomTakenError):
            event.save_in_room()
        event.refresh_from_db()
        assert event.moderation_state == state

    def it_saves_an_unrelated_edit_of_a_proposal_that_already_overlaps(area):
        event = an_event(area, at(18), at(20), moderation_state=State.PENDING)
        a_class(area, at(18), at(21))
        event.title = "Renamed"
        event.save_in_room()
        event.refresh_from_db()
        assert event.title == "Renamed"

    def it_leaves_the_scheduled_publish_job_alone(area):
        event = an_event(area, at(18), at(20), moderation_state=State.SCHEDULED)
        a_class(area, at(18), at(21))
        with patch.object(CommunityEvent, "publish"):
            event.publish_scheduled()
        event.refresh_from_db()
        assert event.moderation_state == State.PUBLISHED


def describe_reviewing_a_proposal():
    def it_refuses_to_approve_one_sent_back_whose_time_is_gone(area):
        event = an_event(area, at(18), at(20), pending=True)
        event.request_changes(reviewer=UserFactory(), notes="A photo, please.")
        an_event(area, at(18), at(20), title="Took it")
        with pytest.raises(RoomTakenError):
            event.approve(reviewer=UserFactory())
        event.refresh_from_db()
        assert (event.moderation_state, event.reviewed_by is None) == (State.CHANGES_REQUESTED, False)

    def it_approves_one_that_held_its_time(area):
        event = an_event(area, at(18), at(20), pending=True)
        with patch.object(CommunityEvent, "publish"):
            event.approve(reviewer=UserFactory())
        event.refresh_from_db()
        assert event.moderation_state == State.PUBLISHED

    def it_refuses_to_resubmit_one_over_a_taken_time(area):
        event = an_event(area, at(18), at(20), moderation_state=State.CHANGES_REQUESTED)
        a_class(area, at(18), at(21))
        with pytest.raises(RoomTakenError):
            event.propose(by=UserFactory(), guild=event.guild, policy="approval", editing=True)
        event.refresh_from_db()
        assert event.moderation_state == State.CHANGES_REQUESTED

    def it_still_refuses_to_propose_a_published_event_again(area):
        event = an_event(area, at(18), at(20))
        with pytest.raises(InvalidEventTransition):
            event.propose(by=UserFactory(), guild=event.guild, policy="approval", editing=True)
        event.refresh_from_db()
        assert event.moderation_state == State.PUBLISHED


def describe_restoring_a_skipped_date():
    def it_is_refused_when_something_took_the_date(area):
        series = an_event(area, at(18), at(20), recurrence="weekly")
        series.skip_dates(the_day(7), the_day(7), by=None)
        a_class(area, at(18, plus=7), at(21, plus=7))
        with pytest.raises(RoomTakenError):
            series.restore_date(the_day(7), by=None)
        assert series.skips.count() == 1

    def it_is_restored_when_the_date_is_still_free(area):
        series = an_event(area, at(18), at(20), recurrence="weekly")
        series.skip_dates(the_day(7), the_day(7), by=None)
        assert series.restore_date(the_day(7), by=None) is True
        assert series.skips.count() == 0


def describe_reserving_and_holding_a_room():
    @pytest.mark.parametrize("use", [a_class, an_event, an_orientation])
    def it_is_refused_over_something_that_closes_it(area, use):
        room = a_room(area)
        use(area, at(18), at(20))
        admin = _admin()
        with pytest.raises(EquipmentError, match="Visual Arts is taken from 6:00 PM to 8:00 PM: .*Pick another time.$"):
            equipment_service.reserve(room, admin, at(19), 120)
        with pytest.raises(EquipmentError, match="Visual Arts is taken"):
            equipment_service.block_time(room, admin, at(19), at(21), reason="Set up")
        assert EquipmentReservation.objects.count() == 0

    def it_is_refused_over_a_booking_of_another_room_on_its_floor(area):
        gallery = LocationFactory(name="Gallery")
        area.shares_space_with.add(gallery)
        a_booking(a_room(gallery, name="Gallery"), at(18), at(20))
        with pytest.raises(EquipmentError, match="Visual Arts is taken"):
            equipment_service.reserve(a_room(area), _admin(), at(19), 60)

    def it_goes_ahead_beside_something_open_and_right_after_something_closed(area):
        room = a_room(area)
        a_class(area, at(18), at(20), space_open=True)
        a_class(area, at(16), at(18))
        assert equipment_service.reserve(room, _admin(), at(18), 60).pk

    def it_checks_again_before_checkout_opens(area):
        room = a_room(area, pricing="hourly", hourly_rate_cents=2000)
        a_class(area, at(18), at(20))
        with (
            patch("billing.stripe_utils.create_checkout_session") as checkout,
            pytest.raises(EquipmentError, match="Visual Arts is taken"),
        ):
            equipment_service.start_reservation_checkout(room, _admin(), at(19), 60)
        checkout.assert_not_called()

    def it_refuses_a_whole_season_something_falls_inside(area):
        room = a_room(area, season_starts_on=the_day(-3), season_ends_on=the_day(3))
        a_class(area, at(18), at(20))
        with pytest.raises(EquipmentError, match="Visual Arts is taken"):
            equipment_service.reserve(room, _admin(), room.season_span()[0], room.season_minutes)

    def it_never_checks_a_tool(area):
        tool = a_room(area)
        tool.reserves_location = False
        tool.save()
        a_class(area, at(18), at(20))
        assert tool.room_uses_on(the_day()) == ()
        assert equipment_service.reserve(tool, _admin(), at(19), 60).pk

    def it_offers_no_start_while_the_room_is_taken_and_reads_the_day_once(area):
        room = a_room(area)
        a_class(area, at(12), at(14))
        an_event(area, at(16), at(17), space_open=True)
        starts = room.free_starts_for_day(the_day())
        assert at(11) in starts and at(14) in starts and at(16) in starts
        assert not {at(12), at(13), at(13, 30)} & set(starts)
        assert max(room.durations_for(at(11))) == 60
        with CaptureQueriesContext(connection) as queries:
            room.room_uses_on(the_day())
        assert len(queries) == 0
