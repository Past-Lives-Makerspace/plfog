"""BDD specs for an event's repeat stored as one RFC 5545 RRULE (#1780 part 1): the rule each
Repeats choice stores, the migration that wrote it, its expansion, its sentence, and the
surfaces that follow it (iCal, Google, Discord, reminders)."""

from __future__ import annotations

import importlib
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from dateutil.relativedelta import FR, MO, SA, SU, TH, TU, WE, relativedelta
from django.apps import apps
from django.utils import timezone

from core.integrations import discord_events as de
from core.integrations import google_calendar as gc
from membership.events import event_reminder_occurrences
from membership.models import CommunityEvent
from membership.repeats import RepeatRule, expand, next_starts, rule_for_choice, sentence_for
from tests.membership.factories import CommunityEventFactory

pytestmark = pytest.mark.django_db

Recurrence = CommunityEvent.Recurrence
MIGRATION = importlib.import_module("membership.migrations.0331_communityevent_rrule")


def _at(y: int, m: int, d: int, hour: int = 18, minute: int = 0) -> datetime:
    return timezone.make_aware(datetime(y, m, d, hour, minute))


def _series(recurrence: str, start: datetime, **fields: Any) -> CommunityEvent:
    return CommunityEventFactory(recurrence=recurrence, starts_at=start, ends_at=start + timedelta(hours=2), **fields)


def _with_rule(rule: str, start: datetime) -> CommunityEvent:
    """A saved weekly event whose stored rule is then replaced, the way part 2's picker will store one."""
    event = _series(Recurrence.WEEKLY, start)
    CommunityEvent.objects.filter(pk=event.pk).update(rrule=rule)
    event.rrule = rule
    return event


def _days(starts: list[datetime]) -> list[date]:
    return [timezone.localdate(start) for start in starts]


# --- The expansion every choice had before #1780, kept here to prove the rule matches it -------

_OLD_INTERVALS = {
    "semi_monthly": 1,
    "monthly": 1,
    "every_2_months": 2,
    "every_3_months": 3,
    "every_6_months": 6,
    "yearly": 12,
}


def _old_nth_weekday(month_anchor: date, weekday: Any, ordinal: int) -> date:
    if ordinal == 5:
        return month_anchor + relativedelta(day=31, weekday=weekday(-1))
    return month_anchor + relativedelta(day=1, weekday=weekday(ordinal))


def _old_dates(recurrence: str, local_start: datetime, frm: date, to: date) -> list[datetime]:
    """``CommunityEvent._series_starts`` as it stood on main before #1780."""
    if recurrence == "weekly":
        start_date = max(local_start.date(), frm)
        cursor = start_date + timedelta(days=(local_start.weekday() - start_date.weekday()) % 7)
        found = []
        while cursor <= to:
            found.append(local_start.replace(year=cursor.year, month=cursor.month, day=cursor.day))
            cursor += timedelta(days=7)
        return found
    wd = (MO, TU, WE, TH, FR, SA, SU)[local_start.weekday()]
    week = (local_start.day - 1) // 7 + 1
    ordinal = 5 if week == 5 else week
    anchor = local_start.date()
    interval = _OLD_INTERVALS[recurrence]
    months_to_window = (frm.year - anchor.year) * 12 + (frm.month - anchor.month)
    steps = max(0, -(-months_to_window // interval))
    cursor_month = anchor.replace(day=1) + relativedelta(months=steps * interval)
    found = []
    while cursor_month <= to:
        first = _old_nth_weekday(cursor_month, wd, ordinal)
        candidates = [first]
        second = first + relativedelta(weeks=2)
        if recurrence == "semi_monthly" and second.month == first.month:
            candidates.append(second)
        for occ in candidates:
            if occ >= anchor and frm <= occ <= to:
                found.append(local_start.replace(year=occ.year, month=occ.month, day=occ.day))
        cursor_month += relativedelta(months=interval)
    return found


#: Starts spread over every week of the month, every weekday, both sides of a clock change and
#: a month with five of a weekday, at a morning and an evening time.
_ANCHORS = [
    _at(2026, 1, 1, 9),
    _at(2026, 2, 28, 18, 30),
    _at(2026, 3, 8, 10),
    _at(2026, 3, 29, 19),
    _at(2026, 5, 13, 17),
    _at(2026, 7, 31, 12),
    _at(2026, 8, 24, 16, 30),
    _at(2026, 10, 15, 20),
    _at(2026, 11, 1, 1, 30),
    _at(2026, 12, 30, 18),
]
_REPEATING = [choice for choice in Recurrence.values if choice != Recurrence.NONE]


def describe_the_stored_rule():
    @pytest.mark.parametrize(
        ("choice", "start", "rule"),
        [
            (Recurrence.WEEKLY, _at(2026, 12, 2), "FREQ=WEEKLY;BYDAY=WE"),
            (Recurrence.MONTHLY, _at(2026, 12, 9), "FREQ=MONTHLY;BYDAY=2WE"),
            (Recurrence.MONTHLY, _at(2026, 12, 30), "FREQ=MONTHLY;BYDAY=-1WE"),
            (Recurrence.SEMI_MONTHLY, _at(2026, 12, 2), "FREQ=MONTHLY;BYDAY=1WE,3WE"),
            (Recurrence.SEMI_MONTHLY, _at(2026, 12, 23), "FREQ=MONTHLY;BYDAY=4WE"),
            (Recurrence.EVERY_2_MONTHS, _at(2026, 12, 16), "FREQ=MONTHLY;INTERVAL=2;BYDAY=3WE"),
            (Recurrence.EVERY_3_MONTHS, _at(2026, 12, 16), "FREQ=MONTHLY;INTERVAL=3;BYDAY=3WE"),
            (Recurrence.EVERY_6_MONTHS, _at(2026, 12, 16), "FREQ=MONTHLY;INTERVAL=6;BYDAY=3WE"),
            (Recurrence.YEARLY, _at(2026, 12, 30), "FREQ=YEARLY;BYMONTH=12;BYDAY=-1WE"),
        ],
    )
    def it_stores_one_rule_per_choice_never_with_an_end(choice: str, start: datetime, rule: str):
        event = _series(choice, start)
        event.refresh_from_db()
        assert event.rrule == rule
        assert "UNTIL" not in rule and "COUNT" not in rule

    def it_stores_no_rule_for_a_one_off():
        assert _series(Recurrence.NONE, _at(2026, 12, 2)).rrule == ""
        assert not _series(Recurrence.NONE, _at(2026, 12, 2)).is_recurring

    def it_rebuilds_the_rule_when_a_targeted_save_moves_the_start():
        event = _series(Recurrence.MONTHLY, _at(2026, 12, 9))
        event.starts_at, event.ends_at = _at(2026, 12, 31), _at(2026, 12, 31, 20)
        event.save(update_fields=["starts_at", "ends_at"])
        event.refresh_from_db()
        assert event.rrule == "FREQ=MONTHLY;BYDAY=-1TH"

    def it_leaves_the_rule_alone_on_a_targeted_save_of_other_fields():
        event = _series(Recurrence.WEEKLY, _at(2026, 12, 2))
        event.title = "Renamed"
        event.save(update_fields=["title"])
        event.refresh_from_db()
        assert event.rrule == "FREQ=WEEKLY;BYDAY=WE"

    def it_builds_no_rule_for_an_event_with_no_start_yet():
        event = CommunityEvent(recurrence=Recurrence.WEEKLY)
        event.sync_rule()
        assert event.rrule == ""


def describe_the_migration():
    @pytest.mark.parametrize("choice", _REPEATING)
    def it_keeps_the_next_24_months_of_every_choice(choice: str):
        for start in _ANCHORS:
            event = _series(choice, start)
            local = timezone.localtime(event.starts_at)
            frm, to = local.date(), local.date() + relativedelta(months=24)
            assert event.occurrences_in(frm, to) == _old_dates(choice, local, frm, to), (choice, local)

    @pytest.mark.parametrize("choice", _REPEATING)
    def it_keeps_a_window_that_starts_long_after_the_first_date(choice: str):
        event = _series(choice, _at(2025, 6, 27, 18))
        local = timezone.localtime(event.starts_at)
        frm, to = date(2026, 12, 19), date(2028, 12, 19)
        assert event.occurrences_in(frm, to) == _old_dates(choice, local, frm, to)

    def it_froze_the_same_mapping_the_model_uses():
        for choice in Recurrence.values:
            for start in _ANCHORS:
                local = timezone.localtime(start)
                assert MIGRATION._rule_for_choice(choice, local) == rule_for_choice(choice, local)

    def it_writes_a_rule_onto_every_repeating_row():
        monthly = _series(Recurrence.MONTHLY, _at(2026, 12, 30))
        weekly = _series(Recurrence.WEEKLY, _at(2026, 12, 2))
        one_off = _series(Recurrence.NONE, _at(2026, 12, 2))
        CommunityEvent.objects.update(rrule="")
        MIGRATION.store_rules(apps, None)
        rules = dict(CommunityEvent.objects.values_list("pk", "rrule"))
        assert rules == {monthly.pk: "FREQ=MONTHLY;BYDAY=-1WE", weekly.pk: "FREQ=WEEKLY;BYDAY=WE", one_off.pk: ""}

    def it_blanks_every_rule_when_reversed():
        _series(Recurrence.WEEKLY, _at(2026, 12, 2))
        MIGRATION.clear_rules(apps, None)
        assert set(CommunityEvent.objects.values_list("rrule", flat=True)) == {""}


def describe_expand():
    def it_repeats_every_2_weeks():
        start = timezone.localtime(_at(2026, 12, 2))
        assert _days(expand("FREQ=WEEKLY;INTERVAL=2;BYDAY=WE", start, date(2026, 12, 1), date(2026, 12, 31))) == [
            date(2026, 12, 2),
            date(2026, 12, 16),
            date(2026, 12, 30),
        ]

    def it_repeats_on_several_weekdays():
        start = timezone.localtime(_at(2026, 12, 7))  # a Monday
        found = expand("FREQ=WEEKLY;BYDAY=MO,TH", start, date(2026, 12, 7), date(2026, 12, 17))
        assert _days(found) == [date(2026, 12, 7), date(2026, 12, 10), date(2026, 12, 14), date(2026, 12, 17)]

    def it_skips_the_31st_in_a_short_month():
        start = timezone.localtime(_at(2026, 1, 31))
        found = expand("FREQ=MONTHLY;BYMONTHDAY=31", start, date(2026, 1, 1), date(2026, 5, 31))
        assert _days(found) == [date(2026, 1, 31), date(2026, 3, 31), date(2026, 5, 31)]

    def it_takes_the_nth_and_the_last_weekday():
        start = timezone.localtime(_at(2026, 12, 9))
        nth = expand("FREQ=MONTHLY;BYDAY=2WE", start, date(2026, 12, 1), date(2027, 2, 28))
        last = expand("FREQ=MONTHLY;BYDAY=-1WE", start, date(2026, 12, 1), date(2027, 2, 28))
        assert _days(nth) == [date(2026, 12, 9), date(2027, 1, 13), date(2027, 2, 10)]
        assert _days(last) == [date(2026, 12, 30), date(2027, 1, 27), date(2027, 2, 24)]

    def it_repeats_yearly():
        start = timezone.localtime(_at(2026, 12, 30))
        found = expand("FREQ=YEARLY;BYMONTH=12;BYMONTHDAY=30", start, date(2026, 1, 1), date(2028, 12, 31))
        assert _days(found) == [date(2026, 12, 30), date(2027, 12, 30), date(2028, 12, 30)]

    def it_keeps_the_wall_clock_time_across_a_clock_change():
        start = timezone.localtime(_at(2026, 10, 28, 18, 30))  # PDT
        found = expand("FREQ=WEEKLY;BYDAY=WE", start, date(2026, 10, 28), date(2026, 11, 4))
        assert [timezone.localtime(day).strftime("%H:%M %Z") for day in found] == ["18:30 PDT", "18:30 PST"]

    def it_never_starts_before_the_first_date():
        start = timezone.localtime(_at(2026, 12, 16))
        assert expand("FREQ=WEEKLY;BYDAY=WE", start, date(2026, 12, 1), date(2026, 12, 10)) == []

    def it_lists_the_next_dates_from_a_day():
        start = timezone.localtime(_at(2026, 12, 2))
        assert _days(next_starts("FREQ=WEEKLY;BYDAY=WE", start, date(2026, 12, 10), 2)) == [
            date(2026, 12, 16),
            date(2026, 12, 23),
        ]

    def it_still_drops_a_skipped_date_from_a_stored_rule():
        event = _with_rule("FREQ=WEEKLY;BYDAY=MO,TH", _at(2026, 12, 7))
        event.skips.create(date=date(2026, 12, 10))
        event._forget_skips()
        assert _days(event.occurrences_in(date(2026, 12, 7), date(2026, 12, 14))) == [
            date(2026, 12, 7),
            date(2026, 12, 14),
        ]


def describe_the_sentence():
    @pytest.mark.parametrize(
        ("rule", "sentence"),
        [
            ("FREQ=WEEKLY;BYDAY=WE", "Every week on Wednesday"),
            ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH", "Every 2 weeks on Monday and Thursday"),
            ("FREQ=WEEKLY;BYDAY=MO,WE,FR", "Every week on Monday, Wednesday and Friday"),
            ("FREQ=WEEKLY", "Every week"),
            ("FREQ=MONTHLY;BYDAY=2WE", "Every month on the 2nd Wednesday"),
            ("FREQ=MONTHLY;BYDAY=-1WE", "Every month on the last Wednesday"),
            ("FREQ=MONTHLY;BYDAY=1TH,3TH", "Every month on the 1st and 3rd Thursday"),
            ("FREQ=MONTHLY;BYDAY=1MO,3WE", "Every month on the 1st Monday and the 3rd Wednesday"),
            ("FREQ=MONTHLY;INTERVAL=3;BYDAY=4SA", "Every 3 months on the 4th Saturday"),
            ("FREQ=MONTHLY;BYDAY=WE", "Every month"),
            ("FREQ=MONTHLY;BYMONTHDAY=15", "Every month on day 15"),
            ("FREQ=MONTHLY;BYMONTHDAY=1,15", "Every month on days 1 and 15"),
            ("FREQ=YEARLY;BYMONTH=12;BYDAY=-1WE", "Every year on the last Wednesday of December"),
            ("FREQ=YEARLY;BYMONTH=12;BYMONTHDAY=30", "Every year on December 30"),
            ("FREQ=YEARLY", "Every year"),
            ("", ""),
        ],
    )
    def it_says_the_rule_in_plain_words(rule: str, sentence: str):
        assert sentence_for(rule) == sentence

    def it_labels_the_event_with_it():
        event = _series(Recurrence.MONTHLY, _at(2026, 12, 30))
        assert event.repeat_label == "Every month on the last Wednesday"
        assert event.when_display.endswith(" · Every month on the last Wednesday")
        assert _series(Recurrence.NONE, _at(2026, 12, 30)).repeat_label == ""

    @pytest.mark.parametrize(
        "rule",
        ["FREQ=WEEKLY;UNTIL=20271231T000000Z", "FREQ=WEEKLY;COUNT=3", "FREQ=DAILY", "FREQ=WEEKLY;BYDAY=XX", "FREQ"],
    )
    def it_refuses_a_rule_it_does_not_support(rule: str):
        with pytest.raises(ValueError):
            RepeatRule.parse(rule)


def describe_the_exports():
    def it_sends_google_and_the_ics_the_stored_rule_with_its_skipped_dates():
        event = _with_rule("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH", _at(2026, 12, 7))
        event.skips.create(date=date(2026, 12, 10))
        event._forget_skips()
        body = gc._build_event_body(event, actor=None)
        assert body["recurrence"][0] == "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"
        assert body["recurrence"][1].startswith("EXDATE;TZID=America/Los_Angeles:20261210T180000")
        lines = event.ics_vevent_lines(event.starts_at)
        assert "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH" in lines


def describe_discord():
    def it_maps_every_other_week_on_one_day():
        event = _with_rule("FREQ=WEEKLY;INTERVAL=2;BYDAY=WE", _at(2026, 12, 2, 12))
        assert de._recurrence_rule_for(event, event.starts_at) == {"frequency": 2, "interval": 2, "by_weekday": [2]}

    @pytest.mark.parametrize(
        "rule",
        [
            "FREQ=WEEKLY;BYDAY=MO,TH",
            "FREQ=WEEKLY;INTERVAL=3;BYDAY=WE",
            "FREQ=WEEKLY;BYDAY=1WE",
            "FREQ=MONTHLY;BYMONTHDAY=15",
            "FREQ=MONTHLY;INTERVAL=2;BYDAY=2WE",
            "FREQ=MONTHLY;BYDAY=-1WE",
            "FREQ=MONTHLY;BYDAY=1WE,3WE",
            "FREQ=YEARLY;BYMONTH=12;BYDAY=-1WE",
            "FREQ=YEARLY;BYDAY=2WE",
        ],
    )
    def it_sends_any_other_shape_as_its_next_date(rule: str):
        event = _with_rule(rule, _at(2026, 12, 2, 12))
        assert de._recurrence_rule_for(event, event.starts_at) is None
        assert not de.pushes_as_native_series(event)

    def it_maps_nothing_for_a_one_off():
        assert de._native_rule(_series(Recurrence.NONE, _at(2026, 12, 2, 12))) is None


def describe_reminders():
    def it_reminds_before_each_last_weekday():
        event = _series(Recurrence.MONTHLY, _at(2026, 12, 30), remind_1d=True)
        sends = event.reminder_sends(1, _at(2027, 1, 1, 0), _at(2027, 3, 1, 0))
        assert [timezone.localdate(day) for _send, day in sends] == [date(2027, 1, 27), date(2027, 2, 24)]

    def it_queues_the_reminder_for_a_stored_rule():
        event = _with_rule("FREQ=WEEKLY;BYDAY=MO,TH", _at(2026, 12, 7))
        CommunityEvent.objects.filter(pk=event.pk).update(remind_1d=True)
        found = list(event_reminder_occurrences(_at(2026, 12, 9, 0), _at(2026, 12, 10, 0)))
        assert [timezone.localdate(occ.anchor) for occ in found] == [date(2026, 12, 10)]
