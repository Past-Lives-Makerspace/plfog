"""Open facility tour times, computed live from the guides' hours (#947)."""

from __future__ import annotations

from datetime import date, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from membership.models import AdminCapability, Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, make_limited_guide
from tests.tours.factories import TourBookingFactory, TourDayOffFactory, TourHoursFactory, local
from tours.availability import BookingWindow, OpenTour, open_tour_at, open_tours
from tours.models import FacilityTourSettings, TourBooking, TourHours

pytestmark = pytest.mark.django_db

# 2030-01-07 is a Monday; the next Tuesday is the 8th.
MONDAY = date(2030, 1, 7)
TUESDAY = date(2030, 1, 8)
NOW = local(MONDAY, 9)


def _settings(**values: int) -> FacilityTourSettings:
    tour_settings = FacilityTourSettings.load()
    for name, value in values.items():
        setattr(tour_settings, name, value)
    tour_settings.save()
    return tour_settings


def _starts(tours: list[OpenTour]) -> list[tuple[str, str]]:
    return [(tour.guide.full_legal_name, f"{timezone.localtime(tour.starts_at):%Y-%m-%d %H:%M}") for tour in tours]


def describe_open_tours():
    def it_carves_the_hours_into_tours_with_their_seats(guide: Member):
        TourHoursFactory(guide=guide)
        tours = open_tours(MONDAY, TUESDAY, now=NOW)
        assert [(tour.starts_at, tour.ends_at, tour.seats_left) for tour in tours] == [
            (local(TUESDAY, 16), local(TUESDAY, 17), 4),
            (local(TUESDAY, 17), local(TUESDAY, 18), 4),
        ]

    def it_leaves_no_partial_tour_at_the_end_of_the_window(guide: Member):
        TourHoursFactory(guide=guide, end_time=time(18, 30), tour_minutes=90)
        assert [tour.starts_at for tour in open_tours(TUESDAY, TUESDAY, now=NOW)] == [local(TUESDAY, 16)]

    def it_shows_visitors_one_tour_per_time_and_staff_every_guides(guide: Member):
        other = make_guide(full_legal_name="Ana Other")
        TourHoursFactory(guide=guide)
        TourHoursFactory(guide=other)
        assert len(open_tours(TUESDAY, TUESDAY, now=NOW)) == 2
        assert _starts(open_tours(TUESDAY, TUESDAY, now=NOW, staff=True)) == [
            ("Ana Other", "2030-01-08 16:00"),
            ("Gina Guide", "2030-01-08 16:00"),
            ("Ana Other", "2030-01-08 17:00"),
            ("Gina Guide", "2030-01-08 17:00"),
        ]

    def it_lists_one_guide_alone_when_asked(guide: Member):
        TourHoursFactory(guide=guide)
        TourHoursFactory(guide=make_guide())
        assert {tour.guide for tour in open_tours(TUESDAY, TUESDAY, guide=guide, now=NOW)} == {guide}

    def it_drops_a_tour_inside_the_minimum_notice(guide: Member):
        TourHoursFactory(guide=guide)
        # Monday 5 PM: Tuesday 4 PM is 23 hours away, Tuesday 5 PM exactly 24.
        assert [tour.starts_at for tour in open_tours(MONDAY, TUESDAY, now=local(MONDAY, 17))] == [local(TUESDAY, 17)]
        _settings(min_notice_hours=0)
        assert len(open_tours(MONDAY, TUESDAY, now=local(MONDAY, 17))) == 2

    def it_drops_every_tour_past_the_horizon(guide: Member):
        TourHoursFactory(guide=guide)
        far = MONDAY + timedelta(days=90)
        tuesdays = sorted({timezone.localdate(tour.starts_at) for tour in open_tours(MONDAY, far, now=NOW)})
        # 30 days from Monday the 7th is Wednesday Feb 6, so the last Tuesday is Feb 5.
        assert tuesdays[0] == TUESDAY
        assert tuesdays[-1] == date(2030, 2, 5)

    def it_follows_a_horizon_change_at_once(guide: Member):
        TourHoursFactory(guide=guide)
        far = MONDAY + timedelta(days=60)
        assert len(open_tours(MONDAY, far, now=NOW)) == 10
        _settings(booking_horizon_days=7)
        assert {timezone.localdate(tour.starts_at) for tour in open_tours(MONDAY, far, now=NOW)} == {TUESDAY}

    def it_skips_the_days_a_guide_is_off(guide: Member):
        TourHoursFactory(guide=guide)
        other = make_guide(full_legal_name="Ana Other")
        TourHoursFactory(guide=other)
        TourDayOffFactory(guide=guide, starts_on=TUESDAY, ends_on=TUESDAY + timedelta(days=7))
        tours = open_tours(TUESDAY, TUESDAY + timedelta(days=14), now=NOW)
        # Each time is one guide's (#1309): the guide posted first, and Ana gives the tours only while they are off.
        assert {(tour.guide.pk, timezone.localdate(tour.starts_at)) for tour in tours} == {
            (other.pk, TUESDAY),
            (other.pk, TUESDAY + timedelta(days=7)),
            (guide.pk, TUESDAY + timedelta(days=14)),
        }

    def it_counts_the_seats_booked_and_attended_parties_hold(guide: Member):
        TourHoursFactory(guide=guide)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 16), party_size=2)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 17), party_size=1, status=TourBooking.Status.ATTENDED)
        for status in (TourBooking.Status.CANCELLED, TourBooking.Status.NO_SHOW):
            TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 17), party_size=3, status=status)
        assert [tour.seats_left for tour in open_tours(TUESDAY, TUESDAY, now=NOW)] == [2, 3]

    def it_keeps_another_guides_booking_off_this_guides_tour(guide: Member):
        other = make_guide(full_legal_name="Ana Other")
        TourHoursFactory(guide=guide)
        TourHoursFactory(guide=other)
        # Both booked at 4:00 before #1312: each tour keeps its own visitors and seats.
        TourBookingFactory(guide=other, starts_at=local(TUESDAY, 16), party_size=3)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 16), party_size=1)
        four = [
            tour for tour in open_tours(TUESDAY, TUESDAY, now=NOW, staff=True) if tour.starts_at == local(TUESDAY, 16)
        ]
        assert [(tour.guide, tour.seats_left) for tour in four] == [(other, 1), (guide, 3)]

    def it_drops_a_full_tour_unless_asked_for_it(guide: Member):
        TourHoursFactory(guide=guide)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 16), party_size=4)
        assert [tour.starts_at for tour in open_tours(TUESDAY, TUESDAY, now=NOW)] == [local(TUESDAY, 17)]
        full = open_tours(TUESDAY, TUESDAY, include_full=True, now=NOW)[0]
        assert (full.seats_left, full.is_full) == (0, True)

    def it_never_counts_below_zero_seats_left(guide: Member):
        TourHoursFactory(guide=guide, seats=2)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 16), party_size=3)
        assert open_tours(TUESDAY, TUESDAY, include_full=True, now=NOW)[0].seats_left == 0

    def it_offers_only_full_tour_guides_hours(guide: Member):
        # #1451: admins, superusers and Limited Tour Guides keep their rows and are not offered.
        admin = MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
        superuser = User.objects.create_superuser("root", "root@example.com", "pass")
        limited = make_limited_guide(full_legal_name="Lim Ited")
        TourHoursFactory(guide=guide)
        TourHoursFactory(guide=admin)
        TourHoursFactory(guide=superuser.member, weekday=TourHours.Weekday.WEDNESDAY)
        TourHoursFactory(guide=limited, weekday=TourHours.Weekday.WEDNESDAY)
        TourHoursFactory(guide=MemberFactory(full_legal_name="No Permission"))
        TourHoursFactory(guide=make_guide(status=Member.Status.FORMER))
        assert {tour.guide for tour in open_tours(MONDAY, MONDAY + timedelta(days=2), now=NOW)} == {guide}
        assert TourHours.objects.filter(guide=limited).count() == 1

    def it_offers_an_admin_once_they_are_granted_full():
        admin = MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
        TourHoursFactory(guide=admin)
        assert open_tours(MONDAY, MONDAY + timedelta(days=2), now=NOW) == []
        admin.set_admin_capability(AdminCapability.Capability.FULL_TOUR_GUIDE, True)
        assert {tour.guide for tour in open_tours(MONDAY, MONDAY + timedelta(days=2), now=NOW)} == {admin}

    def it_stops_offering_a_guide_whose_permission_is_revoked(guide: Member):
        TourHoursFactory(guide=guide)
        guide.admin_capabilities.all().delete()
        assert open_tours(TUESDAY, TUESDAY, now=NOW) == []

    def it_offers_a_tour_once_when_two_of_a_guides_rows_yield_it(guide: Member):
        TourHoursFactory(guide=guide)
        TourHoursFactory(guide=guide, start_time=time(16, 0), end_time=time(17, 0))
        assert len(open_tours(TUESDAY, TUESDAY, now=NOW)) == 2

    def it_skips_days_before_today_and_an_empty_range(guide: Member):
        TourHoursFactory(guide=guide)
        assert open_tours(TUESDAY - timedelta(days=14), TUESDAY - timedelta(days=7), now=NOW) == []
        assert open_tours(TUESDAY, MONDAY, now=NOW) == []

    def it_keeps_the_wall_clock_grid_across_a_daylight_saving_change(guide: Member):
        # 2030-03-10 is the Sunday clocks go forward in Portland.
        TourHoursFactory(guide=guide, weekday=TourHours.Weekday.SUNDAY, start_time=time(9, 0), end_time=time(12, 0))
        sunday = date(2030, 3, 10)
        tours = open_tours(sunday, sunday, now=local(date(2030, 3, 1), 9))
        assert [f"{tour.starts_at.astimezone(local(sunday, 9).tzinfo):%H:%M}" for tour in tours] == [
            "09:00",
            "10:00",
            "11:00",
        ]

    def it_costs_seven_queries_however_long_the_range(guide: Member, django_assert_num_queries):
        TourHoursFactory(guide=guide)
        TourDayOffFactory(guide=guide, starts_on=TUESDAY)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY + timedelta(days=7), 16))
        FacilityTourSettings.load()
        # Settings, hours, seats, busy time (orientations, classes, days off) and the guides' own notice.
        with django_assert_num_queries(7):
            open_tours(MONDAY, MONDAY + timedelta(days=30), now=NOW)

    def it_asks_nothing_more_once_no_guide_has_hours(django_assert_num_queries):
        FacilityTourSettings.load()
        with django_assert_num_queries(2):
            assert open_tours(MONDAY, TUESDAY, now=NOW) == []


def describe_open_tour_at():
    def it_finds_one_tour_with_its_seats_taken(guide: Member):
        hours = TourHoursFactory(guide=guide)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 17), party_size=3)
        tour = open_tour_at(guide, local(TUESDAY, 17), now=NOW)
        assert tour == OpenTour(
            guide=guide,
            hours_id=hours.pk,
            starts_at=local(TUESDAY, 17),
            ends_at=local(TUESDAY, 18),
            seats=4,
            seats_taken=3,
            has_confirmed_party=True,
        )
        assert tour is not None and tour.seats_left == 1

    def it_returns_a_full_tour_so_a_booking_page_can_say_it_filled(guide: Member):
        TourHoursFactory(guide=guide)
        TourBookingFactory(guide=guide, starts_at=local(TUESDAY, 16), party_size=4)
        tour = open_tour_at(guide, local(TUESDAY, 16), now=NOW)
        assert tour is not None and tour.is_full

    def it_returns_none_for_a_start_the_hours_never_yield(guide: Member):
        TourHoursFactory(guide=guide)
        assert open_tour_at(guide, local(TUESDAY, 16, 30), now=NOW) is None
        assert open_tour_at(guide, local(TUESDAY + timedelta(days=1), 16), now=NOW) is None

    def it_returns_none_on_a_day_off(guide: Member):
        TourHoursFactory(guide=guide)
        TourDayOffFactory(guide=guide, starts_on=TUESDAY - timedelta(days=1), ends_on=TUESDAY)
        assert open_tour_at(guide, local(TUESDAY, 16), now=NOW) is None

    def it_returns_none_inside_the_notice_or_past_the_horizon(guide: Member):
        TourHoursFactory(guide=guide)
        assert open_tour_at(guide, local(TUESDAY, 16), now=local(MONDAY, 17)) is None
        assert open_tour_at(guide, local(TUESDAY + timedelta(days=35), 16), now=NOW) is None

    def it_returns_none_for_someone_who_gives_no_tours():
        member = MemberFactory()
        TourHoursFactory(guide=member)
        assert open_tour_at(member, local(TUESDAY, 16), now=NOW) is None

    def it_locks_inside_a_transaction(guide: Member):
        TourHoursFactory(guide=guide)
        with transaction.atomic():
            tour = open_tour_at(guide, local(TUESDAY, 16), lock=True, now=NOW)
        assert tour is not None and tour.seats_left == 4

    @pytest.mark.django_db(transaction=True)
    def it_refuses_to_lock_outside_a_transaction():
        guide = make_guide()
        with pytest.raises(RuntimeError, match="transaction.atomic"):
            open_tour_at(guide, local(TUESDAY, 16), lock=True, now=NOW)

    @pytest.mark.postgres_only
    def it_takes_the_one_lock_every_booking_takes_on_the_tour_settings_row(guide: Member):
        TourHoursFactory(guide=guide)
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            open_tour_at(guide, local(TUESDAY, 16), lock=True, now=NOW)
        locked = [query["sql"] for query in queries.captured_queries if "FOR UPDATE" in query["sql"]]
        assert len(locked) == 1
        assert '"tours_facilitytoursettings"' in locked[0]


def describe_booking_window():
    def it_runs_from_today_to_the_horizon_and_starts_now():
        """Notice is each guide's own since #1312 (``open_tours``), never the window's."""
        window = BookingWindow.at(NOW, FacilityTourSettings.load())
        assert (window.first_day, window.last_day, window.earliest_start) == (
            MONDAY,
            MONDAY + timedelta(days=30),
            NOW,
        )
        assert window.admits(local(MONDAY + timedelta(days=30), 21))
        assert not window.admits(local(MONDAY + timedelta(days=31), 9))


def describe_the_fall_back_night():
    """2026-11-01: 1:00 to 1:59 AM happens twice. A tour carved in the first 1:00 (PDT, fold 0) and a
    booking read back from the database in UTC are the same instant and must meet (#948)."""

    SUNDAY = date(2026, 11, 1)
    BEFORE = local(date(2026, 10, 29), 9)

    def _one_am_utc() -> Any:
        from datetime import UTC, datetime

        return datetime(2026, 11, 1, 8, 0, tzinfo=UTC)  # 1:00 AM PDT, the first one

    def it_counts_a_booking_in_the_repeated_hour(guide: Member):
        TourHoursFactory(guide=guide, weekday=TourHours.Weekday.SUNDAY, start_time=time(0, 0), end_time=time(3, 0))
        TourBookingFactory(guide=guide, starts_at=_one_am_utc(), party_size=3)
        tours = open_tours(SUNDAY, SUNDAY, now=BEFORE, include_full=True)
        assert [(f"{timezone.localtime(tour.starts_at):%H:%M %Z}", tour.seats_taken) for tour in tours] == [
            ("00:00 PDT", 0),
            ("01:00 PDT", 3),
            ("02:00 PST", 0),
        ]

    def it_finds_the_tour_by_its_utc_start(guide: Member):
        TourHoursFactory(guide=guide, weekday=TourHours.Weekday.SUNDAY, start_time=time(0, 0), end_time=time(3, 0))
        TourBookingFactory(guide=guide, starts_at=_one_am_utc(), party_size=3)
        offered = [tour.starts_at for tour in open_tours(SUNDAY, SUNDAY, now=BEFORE)]
        assert _one_am_utc() in offered
        tour = open_tour_at(guide, _one_am_utc(), now=BEFORE)
        assert tour is not None
        assert (tour.starts_at, tour.seats_taken, tour.seats_left) == (_one_am_utc(), 3, 1)
        local_start = timezone.localtime(_one_am_utc())
        same = open_tour_at(guide, local_start, now=BEFORE)
        assert same is not None and same.starts_at == _one_am_utc()


def describe_parse_tour_key():
    def it_reads_back_an_open_tours_key(guide: Member):
        from datetime import UTC, datetime

        from tours.availability import parse_tour_key

        assert parse_tour_key(f"{guide.pk}-20300109T0000Z") == (guide.pk, datetime(2030, 1, 9, tzinfo=UTC))

    def it_refuses_anything_else():
        from tours.availability import parse_tour_key

        assert parse_tour_key("x-20300109T0000Z") is None
        assert parse_tour_key("12-tomorrow") is None
        assert parse_tour_key("") is None
