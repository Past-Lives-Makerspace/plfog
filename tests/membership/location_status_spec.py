"""Specs for the guild page's location lights (#616, #512 part 4): ``membership.services.location_status``.

Green while nothing is on now, yellow while everything on now leaves the space open, red while
one thing on now closes it. Classes and events leave it open by default; orientations, reservations
and holds close it.

Every case pins ``now`` to Tuesday 6 October 2026, 2:00 PM in Portland, and builds what uses the
area relative to it, so the clock never matters.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.models import SiteConfiguration
from membership.models import CommunityEvent, EquipmentReservation, OrientationBooking
from membership.services.location_status import Light, guild_location_statuses
from tests.membership.factories import (
    CommunityEventFactory,
    EquipmentFactory,
    EquipmentReservationFactory,
    GuildFactory,
    LocationFactory,
    MemberFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

NOW = timezone.make_aware(datetime(2026, 10, 6, 14, 0))


def _class_session(area, *, start, minutes=120, status=ClassOffering.Status.PUBLISHED, **offering):
    offering_row = ClassOfferingFactory(area=area, status=status, **offering)
    return ClassSessionFactory(class_offering=offering_row, starts_at=start, ends_at=start + timedelta(minutes=minutes))


def _booked_slot(area, *, start, minutes=60, booking_status=OrientationBooking.Status.CONFIRMED, **slot):
    orientation_type = OrientationTypeFactory(name="Lathe Basics", area=area)
    slot_row = OrientationSlotFactory(
        guild=orientation_type.guild,
        orientation_type=orientation_type,
        starts_at=start,
        ends_at=start + timedelta(minutes=minutes),
        **slot,
    )
    OrientationBookingFactory(slot=slot_row, status=booking_status)
    return slot_row


def _event(area, *, start, minutes=120, **fields):
    return CommunityEventFactory(
        area=area, title="Glass Night", starts_at=start, ends_at=start + timedelta(minutes=minutes), **fields
    )


def _reservation(area, *, start, minutes=60, **fields):
    equipment = EquipmentFactory(name="Kiln", area=area)
    return EquipmentReservationFactory(
        equipment=equipment, starts_at=start, ends_at=start + timedelta(minutes=minutes), **fields
    )


def _only(guild):
    statuses = guild_location_statuses(guild, now=NOW)
    assert len(statuses) == 1
    return statuses[0]


def describe_season_reservations():
    def it_leaves_a_season_out_so_a_shorter_reservation_shows():
        location = LocationFactory(name="Ploughfield Plot")
        bed = EquipmentFactory(name="Furrowline Bed", area=location)
        EquipmentReservationFactory(
            equipment=bed, is_season=True, starts_at=NOW - timedelta(days=60), ends_at=NOW + timedelta(days=90)
        )
        assert _only(location.guild).light == Light.FREE
        _reservation(location, start=NOW - timedelta(minutes=30), minutes=90)
        status = _only(location.guild)
        assert status.light == Light.CLOSED
        assert status.activity.ends_at == NOW + timedelta(minutes=60)


def describe_guild_location_statuses():
    def it_is_empty_without_a_location():
        assert guild_location_statuses(GuildFactory(), now=NOW) == []

    def it_leaves_out_inactive_locations_and_other_guilds():
        guild = GuildFactory()
        LocationFactory(guild=guild, is_active=False)
        LocationFactory(guild=GuildFactory())
        assert guild_location_statuses(guild, now=NOW) == []

    def it_lists_active_locations_in_name_order():
        guild = GuildFactory()
        LocationFactory(guild=guild, name="Woodshop Sanding Area")
        LocationFactory(guild=guild, name="Woodshop")
        names = [status.location.name for status in guild_location_statuses(guild, now=NOW)]
        assert names == ["Woodshop", "Woodshop Sanding Area"]

    def it_is_green_with_nothing_on():
        location = LocationFactory(guild=GuildFactory())
        status = _only(location.guild)
        assert status.light == Light.FREE
        assert status.activity is None
        assert status.message == ""
        assert status.note == ""

    def it_judges_against_the_current_time_when_none_is_given():
        location = LocationFactory(guild=GuildFactory())
        _class_session(location, start=timezone.now() - timedelta(minutes=10))
        [status] = guild_location_statuses(location.guild)
        assert status.light == Light.OPEN

    def describe_classes():
        def it_is_yellow_during_a_session_that_leaves_the_space_open():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=30), minutes=120, title="Intro to Lampwork")
            status = _only(location.guild)
            assert status.light == Light.OPEN
            assert status.message == "On now: Intro to Lampwork until 3:30 PM. The space is still open to others."

        def it_shows_the_note_under_a_yellow_light():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=30), space_note="Both presses are free.")
            assert _only(location.guild).note == "Both presses are free."

        def it_is_red_during_a_session_marked_closed_and_hides_its_note():
            location = LocationFactory(guild=GuildFactory())
            _class_session(
                location, start=NOW - timedelta(minutes=30), title="Kiln Firing", space_open=False, space_note="Hot."
            )
            status = _only(location.guild)
            assert status.light == Light.CLOSED
            assert status.message == "On now: Kiln Firing until 3:30 PM. The space is closed to others."
            assert status.note == ""

        def it_lights_from_the_minute_a_session_starts():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW)
            assert _only(location.guild).light == Light.OPEN

        def it_ignores_a_month_long_pick_your_date_window():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(days=3), minutes=60 * 24 * 30, title="Forge a Leaf Dish")
            assert _only(location.guild).light == Light.FREE

        def it_still_counts_a_twelve_hour_session():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(hours=1), minutes=12 * 60)
            assert _only(location.guild).light == Light.OPEN

        def it_is_green_before_a_session_starts():
            # Starting soon went with #512: the light says only what is on now.
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW + timedelta(minutes=5), title="Stained Glass")
            assert _only(location.guild).light == Light.FREE

        def it_is_green_once_the_session_has_ended():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=120), minutes=120)
            assert _only(location.guild).light == Light.FREE

        @pytest.mark.parametrize(
            "status",
            [ClassOffering.Status.CANCELLED, ClassOffering.Status.DRAFT, ClassOffering.Status.PENDING],
        )
        def it_ignores_a_class_that_is_not_published(status):
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=10), status=status)
            assert _only(location.guild).light == Light.FREE

        def it_counts_a_private_class_but_names_it_only_a_private_class():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=30), title="Members Only Qv", is_private=True)
            status = _only(location.guild)
            assert status.light == Light.OPEN
            assert status.message == "On now: Private class until 3:30 PM. The space is still open to others."

        def it_hides_a_demo_class_while_demo_classes_are_off():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=10), title="Demo Glass", slug="demo-glass")
            assert _only(location.guild).light == Light.FREE

        def it_shows_a_demo_class_while_demo_classes_are_on():
            site = SiteConfiguration.load()
            site.display_demo_classes = True
            site.save()
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=10), title="Demo Glass", slug="demo-glass")
            assert _only(location.guild).light == Light.OPEN

        def it_ignores_a_class_in_another_location():
            location = LocationFactory(guild=GuildFactory())
            _class_session(LocationFactory(), start=NOW - timedelta(minutes=10))
            _class_session(None, start=NOW - timedelta(minutes=10))
            assert _only(location.guild).light == Light.FREE

    def describe_orientations():
        def it_is_red_during_a_booked_slot_named_by_its_type():
            location = LocationFactory(guild=GuildFactory())
            _booked_slot(location, start=NOW - timedelta(minutes=15))
            status = _only(location.guild)
            assert status.light == Light.CLOSED
            assert status.message == "On now: Lathe Basics until 2:45 PM. The space is closed to others."

        def it_is_yellow_during_a_slot_marked_open():
            location = LocationFactory(guild=GuildFactory())
            _booked_slot(
                location, start=NOW - timedelta(minutes=15), space_open=True, space_note="Lathes 2 and 3 free."
            )
            status = _only(location.guild)
            assert status.light == Light.OPEN
            assert status.note == "Lathes 2 and 3 free."

        def it_is_green_before_a_booked_slot():
            location = LocationFactory(guild=GuildFactory())
            _booked_slot(
                location, start=NOW + timedelta(minutes=30), booking_status=OrientationBooking.Status.REQUESTED
            )
            assert _only(location.guild).light == Light.FREE

        @pytest.mark.parametrize(
            "booking_status",
            [
                OrientationBooking.Status.CANCELLED,
                OrientationBooking.Status.DECLINED,
                OrientationBooking.Status.PENDING_PAYMENT,
            ],
        )
        def it_ignores_a_slot_without_an_active_booking(booking_status):
            location = LocationFactory(guild=GuildFactory())
            _booked_slot(location, start=NOW - timedelta(minutes=15), booking_status=booking_status)
            assert _only(location.guild).light == Light.FREE

        def it_ignores_an_unbooked_slot():
            location = LocationFactory(guild=GuildFactory())
            orientation_type = OrientationTypeFactory(area=location)
            OrientationSlotFactory(
                guild=orientation_type.guild,
                orientation_type=orientation_type,
                starts_at=NOW - timedelta(minutes=15),
                ends_at=NOW + timedelta(minutes=45),
            )
            assert _only(location.guild).light == Light.FREE

        def it_ignores_a_cancelled_slot():
            location = LocationFactory(guild=GuildFactory())
            _booked_slot(location, start=NOW - timedelta(minutes=15), is_cancelled=True)
            assert _only(location.guild).light == Light.FREE

    def describe_events():
        def it_is_yellow_during_a_published_event():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(hours=1))
            status = _only(location.guild)
            assert status.light == Light.OPEN
            assert status.message == "On now: Glass Night until 3:00 PM. The space is still open to others."

        def it_is_red_during_an_event_marked_closed():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(hours=1), space_open=False)
            assert _only(location.guild).light == Light.CLOSED

        def it_is_green_before_a_published_event():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW + timedelta(minutes=20))
            assert _only(location.guild).light == Light.FREE

        @pytest.mark.parametrize(
            "state",
            [
                CommunityEvent.ModerationState.PENDING,
                CommunityEvent.ModerationState.SCHEDULED,
                CommunityEvent.ModerationState.DECLINED,
                CommunityEvent.ModerationState.CHANGES_REQUESTED,
            ],
        )
        def it_ignores_an_event_that_is_not_published(state):
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(hours=1), moderation_state=state)
            assert _only(location.guild).light == Light.FREE

        def it_ignores_studio_hours():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(hours=1), studio_hours=True, guild=location.guild)
            assert _only(location.guild).light == Light.FREE

        def it_lights_a_weekly_event_on_todays_date():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(days=14, minutes=30), recurrence=CommunityEvent.Recurrence.WEEKLY)
            status = _only(location.guild)
            assert status.light == Light.OPEN
            assert status.activity is not None
            assert status.activity.starts_at == NOW - timedelta(minutes=30)

        def it_is_green_before_todays_date_of_a_weekly_event():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(days=7) + timedelta(minutes=40), recurrence="weekly")
            assert _only(location.guild).light == Light.FREE

        def it_lights_a_repeating_date_that_began_last_night():
            location = LocationFactory(guild=GuildFactory())
            late = timezone.make_aware(datetime(2026, 9, 28, 23, 0))  # a Monday, a week before the night in question
            _event(location, start=late, minutes=180, recurrence=CommunityEvent.Recurrence.WEEKLY)
            after_midnight = timezone.make_aware(datetime(2026, 10, 6, 1, 0))
            [status] = guild_location_statuses(location.guild, now=after_midnight)
            assert status.light == Light.OPEN
            assert status.message == "On now: Glass Night until 2:00 AM. The space is still open to others."

        def it_stays_green_when_a_repeating_date_ends_right_now():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(days=7, hours=2), minutes=120, recurrence="weekly")
            assert _only(location.guild).light == Light.FREE

        def it_stays_green_once_todays_date_of_a_repeating_event_is_over():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(days=7, hours=4), recurrence=CommunityEvent.Recurrence.WEEKLY)
            assert _only(location.guild).light == Light.FREE

        def describe_across_a_daylight_saving_change():
            # Clocks fall back on Sunday 1 November 2026. A weekly 6 PM event anchored the
            # Tuesday before stays at 6 PM on the wall clock, an hour later in UTC.
            def _weekly_six_pm(location):
                anchor = timezone.make_aware(datetime(2026, 10, 27, 18, 0))
                return _event(location, start=anchor, minutes=120, recurrence=CommunityEvent.Recurrence.WEEKLY)

            def it_is_red_at_six_thirty_by_the_clock_after_the_change():
                location = LocationFactory(guild=GuildFactory())
                _weekly_six_pm(location)
                [status] = guild_location_statuses(
                    location.guild, now=timezone.make_aware(datetime(2026, 11, 3, 18, 30))
                )
                assert status.light == Light.OPEN
                assert status.message == "On now: Glass Night until 8:00 PM. The space is still open to others."

            def it_is_green_at_five_thirty_by_the_clock_after_the_change():
                # 5:30 PM PST is 6:30 PM PDT: a date that drifted with UTC would read on now here.
                location = LocationFactory(guild=GuildFactory())
                _weekly_six_pm(location)
                [status] = guild_location_statuses(
                    location.guild, now=timezone.make_aware(datetime(2026, 11, 3, 17, 30))
                )
                assert status.light == Light.FREE

        def it_stays_green_on_a_day_a_repeating_event_does_not_meet():
            location = LocationFactory(guild=GuildFactory())
            _event(location, start=NOW - timedelta(days=3), recurrence=CommunityEvent.Recurrence.WEEKLY)
            assert _only(location.guild).light == Light.FREE

    def describe_reservations():
        def it_is_red_during_a_confirmed_reservation_without_naming_the_member():
            location = LocationFactory(guild=GuildFactory())
            member = MemberFactory(full_legal_name="Quentin Zebulon", preferred_name="Quentin")
            _reservation(location, start=NOW - timedelta(minutes=5), minutes=90, member=member)
            status = _only(location.guild)
            assert status.light == Light.CLOSED
            assert status.message == "On now: Reserved: Kiln until 3:25 PM. The space is closed to others."
            assert "Quentin" not in status.message

        def it_is_yellow_during_a_reservation_marked_open():
            location = LocationFactory(guild=GuildFactory())
            _reservation(location, start=NOW - timedelta(minutes=5), space_open=True)
            assert _only(location.guild).light == Light.OPEN

        def it_names_a_managers_block_as_held_not_reserved():
            location = LocationFactory(guild=GuildFactory())
            _reservation(location, start=NOW - timedelta(minutes=5), kind=EquipmentReservation.Kind.BLOCK)
            status = _only(location.guild)
            assert status.light == Light.CLOSED
            assert status.activity is not None
            assert status.activity.title == "Held: Kiln"

        def it_is_green_before_a_confirmed_reservation():
            location = LocationFactory(guild=GuildFactory())
            _reservation(location, start=NOW + timedelta(minutes=10))
            assert _only(location.guild).message == ""

        def it_ignores_a_request_awaiting_approval():
            # The light reads confirmed rows only: an undecided request is not the member at the machine (#748).
            location = LocationFactory(guild=GuildFactory())
            _reservation(
                location, start=NOW - timedelta(minutes=5), status=EquipmentReservation.Status.PENDING_APPROVAL
            )
            assert _only(location.guild).light == Light.FREE

        def it_ignores_a_cancelled_reservation():
            location = LocationFactory(guild=GuildFactory())
            _reservation(location, start=NOW - timedelta(minutes=5), status=EquipmentReservation.Status.CANCELLED)
            assert _only(location.guild).light == Light.FREE

    def describe_shared_space():
        def it_counts_activity_in_a_linked_location():
            front_studio = LocationFactory(guild=GuildFactory(), name="Front Studio")
            events_stage = LocationFactory(guild=GuildFactory(), name="Events Stage")
            front_studio.shares_space_with.add(events_stage)
            _event(events_stage, start=NOW - timedelta(minutes=10))
            assert _only(front_studio.guild).light == Light.OPEN

        def it_counts_the_link_from_either_side():
            front_studio = LocationFactory(guild=GuildFactory(), name="Front Studio")
            events_stage = LocationFactory(guild=GuildFactory(), name="Events Stage")
            front_studio.shares_space_with.add(events_stage)
            _class_session(front_studio, start=NOW - timedelta(minutes=30))
            assert _only(events_stage.guild).light == Light.OPEN

        def it_counts_a_linked_location_that_has_been_deactivated():
            front_studio = LocationFactory(guild=GuildFactory())
            retired = LocationFactory(is_active=False)
            front_studio.shares_space_with.add(retired)
            _reservation(retired, start=NOW - timedelta(minutes=5))
            assert _only(front_studio.guild).light == Light.CLOSED

        def it_does_not_count_an_unlinked_neighbour():
            guild = GuildFactory()
            LocationFactory(guild=guild, name="Woodshop")
            sanding = LocationFactory(guild=guild, name="Woodshop Sanding Area")
            _event(sanding, start=NOW - timedelta(minutes=10))
            lights = {status.location.name: status.light for status in guild_location_statuses(guild, now=NOW)}
            assert lights == {"Woodshop": Light.FREE, "Woodshop Sanding Area": Light.OPEN}

    def describe_picking_what_to_name():
        def it_is_red_when_one_of_two_overlapping_bookings_closes_the_space():
            # The open class ends later, but the closed reservation decides the light and is named.
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=30), minutes=180, title="Open Class")
            _reservation(location, start=NOW - timedelta(minutes=5))
            status = _only(location.guild)
            assert status.light == Light.CLOSED
            assert status.activity is not None
            assert status.activity.title == "Reserved: Kiln"

        def it_is_yellow_when_every_overlapping_booking_leaves_it_open():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=30), title="Open Class")
            _reservation(location, start=NOW - timedelta(minutes=5), space_open=True)
            assert _only(location.guild).light == Light.OPEN

        def it_names_the_in_use_activity_that_ends_last():
            location = LocationFactory(guild=GuildFactory())
            _class_session(location, start=NOW - timedelta(minutes=30), minutes=60, title="Short Class")
            _class_session(location, start=NOW - timedelta(minutes=10), minutes=180, title="Long Class")
            assert _only(location.guild).activity.title == "Long Class"

        def it_adds_the_date_when_the_time_is_not_today():
            location = LocationFactory(guild=GuildFactory())
            _reservation(location, start=NOW - timedelta(minutes=5), minutes=60 * 20)
            assert _only(location.guild).message == (
                "On now: Reserved: Kiln until Oct 7, 9:55 AM. The space is closed to others."
            )

    def describe_query_count():
        def _queries_for(guild):
            with CaptureQueriesContext(connection) as ctx:
                guild_location_statuses(guild, now=NOW)
            return len(ctx.captured_queries)

        def it_runs_one_query_when_the_guild_has_no_location():
            SiteConfiguration.load()
            assert _queries_for(GuildFactory()) == 1

        def it_does_not_grow_with_locations_or_activity():
            SiteConfiguration.load()
            small = GuildFactory()
            _event(LocationFactory(guild=small), start=NOW - timedelta(days=7, minutes=10), recurrence="weekly")
            big = GuildFactory()
            locations = [LocationFactory(guild=big) for _ in range(3)]
            locations[0].shares_space_with.add(locations[1], LocationFactory())
            for location in locations:
                _class_session(location, start=NOW - timedelta(minutes=10))
                _booked_slot(location, start=NOW + timedelta(minutes=10))
                _event(location, start=NOW - timedelta(minutes=10))
                _event(location, start=NOW - timedelta(days=7, minutes=10), recurrence="weekly")
                _reservation(location, start=NOW + timedelta(minutes=10))
            # Locations, their links, the site row, then one query per source, and the events' skipped dates.
            assert _queries_for(small) == 8
            assert _queries_for(big) == 8
