"""BDD specs for "Every month on the last weekday" (#1780): the series lands on the last of its
start's weekday in every month, through ``occurrences_in``, so the Calendar, the event page,
reminders and the happening-now ping follow; the RRULE says ``BYDAY=-1``; the label names the
weekday; and the composer holds the first date to the last such weekday of its month."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from django.utils import timezone

from core.events.scheduling import daily_batch
from hub.calendar_entries import community_event_entries
from hub.forms import CommunityEventForm
from membership.events import event_happening_now_occurrences, event_reminder_occurrences
from membership.models import CommunityEvent, CommunityEventSkip
from tests.membership.factories import CommunityEventFactory

pytestmark = pytest.mark.django_db

LAST = CommunityEvent.Recurrence.MONTHLY_LAST
MONTHLY = CommunityEvent.Recurrence.MONTHLY


def _at(y: int, m: int, d: int, hour: int = 18) -> datetime:
    return timezone.make_aware(datetime(y, m, d, hour, 0))


def _series(start: datetime, recurrence: str = LAST, **fields: object) -> CommunityEvent:
    return CommunityEventFactory(recurrence=recurrence, starts_at=start, ends_at=start + timedelta(hours=2), **fields)


def _dates(event: CommunityEvent, frm: date, to: date) -> list[date]:
    return [timezone.localdate(start) for start in event.occurrences_in(frm, to)]


def describe_occurrences_in():
    def it_lands_on_the_last_wednesday_of_every_month_from_dec_30():
        event = _series(_at(2026, 12, 30))
        assert _dates(event, date(2027, 1, 1), date(2027, 4, 30)) == [
            date(2027, 1, 27),
            date(2027, 2, 24),
            date(2027, 3, 31),  # a five-Wednesday month
            date(2027, 4, 28),
        ]

    def it_lands_on_the_last_one_in_four_and_five_week_months_from_a_4th_week_start():
        # Nov 25, 2026 is the 4th Wednesday and the last; plain "Every month" would stay on
        # the 4th and miss Dec 30, the 5th.
        event = _series(_at(2026, 11, 25))
        assert _dates(event, date(2026, 11, 1), date(2027, 1, 31)) == [
            date(2026, 11, 25),
            date(2026, 12, 30),
            date(2027, 1, 27),
        ]

    def it_keeps_the_wall_clock_time_across_the_clock_change():
        event = _series(_at(2026, 10, 28))  # PDT; Nov 25 is PST
        starts = event.occurrences_in(date(2026, 10, 1), date(2026, 11, 30))
        assert [(timezone.localtime(s).date(), timezone.localtime(s).hour) for s in starts] == [
            (date(2026, 10, 28), 18),
            (date(2026, 11, 25), 18),
        ]

    def it_leaves_a_skipped_date_out():
        event = _series(_at(2026, 12, 30))
        CommunityEventSkip.objects.create(event=event, date=date(2027, 2, 24))
        fresh = CommunityEvent.objects.get(pk=event.pk)
        assert _dates(fresh, date(2027, 1, 1), date(2027, 3, 31)) == [date(2027, 1, 27), date(2027, 3, 31)]

    def it_leaves_a_plain_monthly_series_on_its_own_week():
        event = _series(_at(2026, 11, 25), recurrence=MONTHLY)
        assert _dates(event, date(2026, 12, 1), date(2026, 12, 31)) == [date(2026, 12, 23)]


def describe_last_weekday_of_month():
    @pytest.mark.parametrize(
        ("on", "expected"),
        [
            (date(2026, 12, 23), date(2026, 12, 30)),
            (date(2026, 12, 2), date(2026, 12, 30)),
            (date(2026, 12, 30), date(2026, 12, 30)),
            (date(2027, 2, 3), date(2027, 2, 24)),
            (date(2027, 2, 28), date(2027, 2, 28)),
        ],
    )
    def it_finds_the_last_date_on_the_same_weekday(on: date, expected: date):
        assert CommunityEvent.last_weekday_of_month(on) == expected


def describe_the_rrule():
    def it_says_the_last_weekday_for_google_and_the_ics():
        assert _series(_at(2026, 11, 25)).ical_rrule() == "FREQ=MONTHLY;BYDAY=-1WE"

    def it_keeps_skipped_dates_as_exdate_after_the_rrule():
        event = _series(_at(2026, 12, 30))
        CommunityEventSkip.objects.create(event=event, date=date(2027, 1, 27))
        lines = CommunityEvent.objects.get(pk=event.pk).ics_vevent_lines(event.starts_at)
        assert "RRULE:FREQ=MONTHLY;BYDAY=-1WE" in lines
        assert "EXDATE;TZID=America/Los_Angeles:20270127T180000" in lines

    def it_leaves_a_plain_4th_week_monthly_on_the_4th():
        assert _series(_at(2026, 11, 25), recurrence=MONTHLY).ical_rrule() == "FREQ=MONTHLY;BYDAY=4WE"


def describe_recurrence_label():
    def it_names_the_starts_weekday():
        assert _series(_at(2026, 12, 30)).recurrence_label == "Last Wednesday of every month"

    def it_is_the_choice_label_for_every_other_cadence():
        assert _series(_at(2026, 12, 30), recurrence=MONTHLY).recurrence_label == "Every month"

    def it_shows_in_the_when_line():
        assert _series(_at(2026, 12, 30)).when_display.endswith(" · Last Wednesday of every month")


def describe_the_calendar():
    def it_lists_the_last_wednesdays():
        event = _series(_at(2026, 12, 30), community=True)
        entries = community_event_entries(date(2027, 1, 1), date(2027, 4, 30))
        days = [timezone.localdate(entry.start_dt) for entry in entries if entry.title == event.title]
        assert days == [date(2027, 1, 27), date(2027, 2, 24), date(2027, 3, 31), date(2027, 4, 28)]


def describe_reminders():
    def it_reminds_before_the_last_wednesday_and_never_before_the_4th():
        _series(_at(2026, 11, 25), remind_1d=True)
        before_4th = timezone.make_aware(datetime(2026, 12, 22, 9))
        before_last = timezone.make_aware(datetime(2026, 12, 29, 9))
        assert list(event_reminder_occurrences(*daily_batch(before_4th))) == []
        assert [o.anchor.date() for o in event_reminder_occurrences(*daily_batch(before_last))] == [date(2026, 12, 30)]

    def it_pings_happening_now_on_the_last_wednesday_only():
        _series(_at(2026, 11, 25), notify_happening_now=True)
        assert list(event_happening_now_occurrences(_at(2026, 12, 23) - timedelta(minutes=5))) == []
        assert len(list(event_happening_now_occurrences(_at(2026, 12, 30) - timedelta(minutes=5)))) == 1


def _payload(starts_at: str, recurrence: str = LAST) -> dict[str, str]:
    return {
        "title": "Council",
        "starts_at": starts_at,
        "ends_at": starts_at.replace("T18", "T20"),
        "location": "Main Studio",
        "description": "Monthly.",
        "recurrence": recurrence,
    }


def describe_the_composer():
    def it_offers_the_choice():
        choices = dict(CommunityEventForm(can_choose_audience=False).fields["recurrence"].choices)
        assert choices[LAST] == "Every month on the last weekday"

    def it_refuses_a_first_date_that_is_not_the_last_weekday_and_names_the_right_one():
        form = CommunityEventForm(data=_payload("2026-12-23T18:00"), can_choose_audience=False)
        assert not form.is_valid()
        assert form.errors["starts_at"] == ["Dec 23 is not the last Wednesday of December. Start on Dec 30."]
        assert not CommunityEvent.objects.exists()

    def it_accepts_the_last_weekday():
        form = CommunityEventForm(data=_payload("2026-12-30T18:00"), can_choose_audience=False)
        assert "starts_at" not in form.errors

    def it_leaves_plain_monthly_free_to_start_any_week():
        form = CommunityEventForm(data=_payload("2026-12-23T18:00", MONTHLY), can_choose_audience=False)
        assert "starts_at" not in form.errors
