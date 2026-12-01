"""Priority Hours shown to guides (#1393, Felix 2026-11-30): on My Hours, the Calendar's hour grid and Give Tours.

Felix: "I like the idea of transparently showcasing those hours of Morlock and it saying 'Morlock
priority hours; he gets prio on tour bookings on these hours if he's available.'" Every word is
read from the Priority Hours rows, so nothing names a guide in code.
"""

from __future__ import annotations

from datetime import date, time, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourHoursFactory
from tours import coverage
from tours.models import TourPriorityHours
from tours.priority import my_hours_notes, plain_clock, pronouns, sentence, tutorial_point, when_phrase
from tours.views import GIVE_TOURS_TUTORIAL, give_tours_tutorial

pytestmark = pytest.mark.django_db

MY_HOURS = reverse("hours:my_hours")
CALENDAR = reverse("tours:calendar")
GIVE = reverse("tours:give")
MONDAY, TUESDAY, FRIDAY = 0, 1, 4


@pytest.fixture
def morlock() -> Member:
    return make_guide(full_legal_name="Morgan Lockwood", preferred_name="Morlock", pronouns="he/him")


@pytest.fixture
def amber() -> Member:
    """Gives tours Monday 1:00 to 5:00 PM, inside Morlock's afternoon."""
    member = make_guide(full_legal_name="Amber Capwell", pronouns="she/her")
    TourHoursFactory(guide=member, weekday=MONDAY, start_time=time(13), end_time=time(17))
    return member


def _window(guide: Member, weekday: int, start: int = 10, end: int = 16) -> TourPriorityHours:
    return TourPriorityHours.objects.create(guide=guide, weekday=weekday, start_time=time(start), end_time=time(end))


def _morlocks_week(morlock: Member) -> None:
    """Monday and Tuesday 10 AM to 4 PM, the rows Felix sets after the deploy."""
    _window(morlock, MONDAY)
    _window(morlock, TUESDAY)


def describe_the_words():
    def it_says_a_time_as_a_sentence_does():
        assert [plain_clock(time(10)), plain_clock(time(16, 30)), plain_clock(time(0)), plain_clock(time(12))] == [
            "10 AM",
            "4:30 PM",
            "12 AM",
            "12 PM",
        ]

    def it_groups_days_with_matching_times(morlock: Member):
        _morlocks_week(morlock)
        _window(morlock, FRIDAY, 13, 15)
        assert when_phrase(TourPriorityHours.objects.all()) == (
            "Mondays and Tuesdays, 10 AM to 4 PM; Fridays, 1 PM to 3 PM"
        )

    def it_names_one_day_once(morlock: Member):
        _window(morlock, MONDAY, 10, 12)
        _window(morlock, MONDAY, 10, 12)
        assert when_phrase(TourPriorityHours.objects.all()) == "Mondays, 10 AM to 12 PM"

    def it_reads_the_guides_pronouns(morlock: Member):
        assert pronouns(morlock) == ("he's", "him")
        morlock.pronouns = "She/They"
        assert pronouns(morlock) == ("she's", "her")
        for other in ("they/them", "", "xe/xem"):
            morlock.pronouns = other
            assert pronouns(morlock) == ("they're", "them")

    def it_says_who_has_priority(morlock: Member):
        _morlocks_week(morlock)
        rows = list(TourPriorityHours.objects.all())
        assert sentence(morlock, rows) == (
            "Morlock has priority Mondays and Tuesdays, 10 AM to 4 PM: "
            "when he's free, tour bookings in those hours go to him."
        )
        assert sentence(morlock, rows, you=True) == (
            "You have priority Mondays and Tuesdays, 10 AM to 4 PM: "
            "when you're free, tour bookings in those hours go to you."
        )


def describe_my_hours_note():
    def it_names_another_guides_window_over_your_hours(morlock: Member, amber: Member, django_assert_num_queries):
        _morlocks_week(morlock)
        with django_assert_num_queries(2):
            notes = my_hours_notes(amber, is_self=True)
        # Only Monday touches Amber's hours; the note still names all of Morlock's Priority Hours.
        assert [(note.guide_id, note.is_own, note.text) for note in notes] == [
            (
                morlock.pk,
                False,
                "Morlock has priority Mondays and Tuesdays, 10 AM to 4 PM: when he's free, tour bookings in those hours go to him.",
            )
        ]

    def it_says_you_on_the_priority_guides_own_page(morlock: Member, django_assert_num_queries):
        _morlocks_week(morlock)
        with django_assert_num_queries(1):
            notes = my_hours_notes(morlock, is_self=True)
        assert [note.text for note in notes] == [
            "You have priority Mondays and Tuesdays, 10 AM to 4 PM: when you're free, tour bookings in those hours go to you."
        ]
        assert notes[0].is_own

    def it_names_the_priority_guide_to_an_admin_on_their_page(morlock: Member):
        _morlocks_week(morlock)
        assert my_hours_notes(morlock, is_self=False)[0].text.startswith("Morlock has priority Mondays and Tuesdays")

    def it_leaves_out_a_window_your_hours_never_touch(morlock: Member, amber: Member):
        _window(morlock, MONDAY, 9, 13)  # ends as Amber's 1:00 PM starts
        _window(morlock, FRIDAY)
        assert my_hours_notes(amber, is_self=True) == []

    def it_counts_upcoming_dated_hours_and_skips_past_ones(morlock: Member):
        guide = make_guide(full_legal_name="Dee Dated")
        today = timezone.localdate()
        past, ahead = today - timedelta(days=7), today + timedelta(days=7)
        TourHoursFactory(guide=guide, weekday=past.weekday(), date=past, start_time=time(10), end_time=time(12))
        _window(morlock, past.weekday())
        assert my_hours_notes(guide, is_self=True) == []
        TourHoursFactory(guide=guide, weekday=ahead.weekday(), date=ahead, start_time=time(10), end_time=time(12))
        assert len(my_hours_notes(guide, is_self=True)) == 1

    def it_reads_one_query_when_nobody_has_priority(amber: Member, django_assert_num_queries):
        with django_assert_num_queries(1):
            assert my_hours_notes(amber, is_self=True) == []

    def it_lists_your_own_first_then_others_by_name(morlock: Member, amber: Member):
        _window(amber, MONDAY, 13, 15)
        _window(morlock, MONDAY)
        zed = make_guide(full_legal_name="Zed Zimmer")
        _window(zed, MONDAY, 14, 16)
        notes = my_hours_notes(amber, is_self=True)
        assert [note.guide_id for note in notes] == [amber.pk, morlock.pk, zed.pk]
        assert notes[2].text.startswith("Zed Zimmer has priority Mondays, 2 PM to 4 PM: when they're free")

    def it_shows_on_my_hours(morlock: Member, amber: Member):
        _morlocks_week(morlock)
        body = signed_in(amber).get(MY_HOURS).content.decode()
        assert "data-hours-priority" in body
        assert f'data-hours-priority-line="{morlock.pk}"' in body
        assert "when he&#x27;s free, tour bookings in those hours go to him." in body

    def it_shows_nothing_without_priority_hours(amber: Member):
        assert "data-hours-priority" not in signed_in(amber).get(MY_HOURS).content.decode()

    def it_names_the_priority_guide_when_an_admin_opens_their_page(morlock: Member):
        _morlocks_week(morlock)
        lead = MemberFactory(full_legal_name="Lena Lead", fog_role=Member.FogRole.ADMIN)
        response = signed_in(lead).get(f"{MY_HOURS}?member={morlock.pk}")
        assert "You have priority" not in response.content.decode()
        assert "Morlock has priority Mondays and Tuesdays" in response.content.decode()


def _next_monday() -> date:
    today = timezone.localdate()
    return today - timedelta(days=today.weekday()) + timedelta(days=7)


def describe_calendar_bands():
    def it_shades_each_window_on_its_day(morlock: Member, amber: Member):
        _morlocks_week(morlock)
        grid = coverage.hour_grid(_next_monday(), {str(morlock.pk): "#e05d5d", str(amber.pk): "#3aa883"})
        monday, tuesday, wednesday = grid.days[0], grid.days[1], grid.days[2]
        band = monday.bands[0]
        assert (band.start, band.length, band.lane, band.lanes) == (60, 360, 0, 1)
        assert (band.tone, band.key, band.label) == ("#e05d5d", str(morlock.pk), "Morlock priority")
        assert band.title == ("Morlock priority, 10 AM to 4 PM: when he's free, tour bookings in those hours go to him")
        assert len(tuesday.bands) == 1 and wednesday.bands == []
        assert grid.has_bands

    def it_gives_a_guide_without_a_chip_the_house_blue(morlock: Member):
        _window(morlock, MONDAY)
        assert coverage.hour_grid(_next_monday(), {}).days[0].bands[0].tone == coverage.PRIORITY_COLOR

    def it_sets_two_windows_side_by_side(morlock: Member, amber: Member):
        _window(morlock, MONDAY)
        _window(amber, MONDAY, 13, 17)
        bands = coverage.hour_grid(_next_monday(), {str(amber.pk): "#3aa883"}).days[0].bands
        assert [(band.lane, band.lanes) for band in bands] == [(0, 2), (1, 2)]

    def it_stretches_the_grid_to_an_early_window(morlock: Member):
        _window(morlock, MONDAY, 7, 9)
        assert coverage.hour_grid(_next_monday(), {}).first_hour == 7

    def it_has_no_bands_without_priority_hours(amber: Member):
        assert not coverage.hour_grid(_next_monday(), {str(amber.pk): "#3aa883"}).has_bands

    def it_draws_the_band_and_its_key_on_the_calendar_tab(morlock: Member, amber: Member):
        _morlocks_week(morlock)
        body = signed_in(amber).get(CALENDAR).content.decode()
        assert f'data-hourgrid-priority="{morlock.pk}"' in body
        assert "Morlock priority" in body
        assert "data-hourgrid-priority-key" in body

    def it_leaves_the_key_out_without_priority_hours(amber: Member):
        assert "data-hourgrid-priority-key" not in signed_in(amber).get(CALENDAR).content.decode()


def describe_give_tours_point():
    def it_is_absent_while_nobody_has_priority():
        assert tutorial_point() is None
        assert give_tours_tutorial() is GIVE_TOURS_TUTORIAL

    def it_names_the_windows_set_now(morlock: Member, amber: Member):
        _morlocks_week(morlock)
        _window(amber, FRIDAY, 13, 15)
        point = tutorial_point()
        assert point == (
            "Priority Hours, set by admins: "
            "Morlock has priority Mondays and Tuesdays, 10 AM to 4 PM: when he's free, tour bookings in those hours go to him. "
            "Amber Capwell has priority Fridays, 1 PM to 3 PM: when she's free, tour bookings in those hours go to her. "
            "Outside them, a time nobody has booked goes to the guide with the fewest upcoming tours."
        )

    def it_is_when_someone_books_second_point(morlock: Member):
        _morlocks_week(morlock)
        steps = give_tours_tutorial()
        booking, original = steps[1], GIVE_TOURS_TUTORIAL[1]
        assert booking.title == "When Someone Books"
        assert booking.points == (original.points[0], tutorial_point(), *original.points[1:])
        assert steps[0] == GIVE_TOURS_TUTORIAL[0] and steps[2:] == GIVE_TOURS_TUTORIAL[2:]

    def it_shows_on_give_tours(morlock: Member):
        _morlocks_week(morlock)
        visitor = MemberFactory(full_legal_name="Mel Member")
        body = signed_in(visitor).get(GIVE).content.decode()
        assert "Priority Hours, set by admins: Morlock has priority Mondays and Tuesdays" in body
