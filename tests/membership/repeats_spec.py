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
from membership.repeats import (
    Builder,
    Pick,
    Preview,
    RepeatRule,
    expand,
    first_fitting_start,
    next_starts,
    pick_for_rule,
    preview,
    quick_picks,
    rule_for_choice,
    rule_for_pick,
    rule_from_ical,
    sentence_for,
)
from tests.membership.factories import CommunityEventFactory

pytestmark = pytest.mark.django_db

Recurrence = CommunityEvent.Recurrence
MIGRATION = importlib.import_module("membership.migrations.0332_communityevent_rrule")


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


def describe_rule_from_ical():
    """A rule read from Google Calendar, as an event stores it (#1953). The start is Thursday, January 7, 6 PM."""

    @pytest.mark.parametrize(
        ("ical", "rule"),
        [
            ("FREQ=WEEKLY;WKST=SU;INTERVAL=2;BYDAY=TH", "FREQ=WEEKLY;INTERVAL=2;BYDAY=TH"),
            ("FREQ=WEEKLY;INTERVAL=1", "FREQ=WEEKLY;BYDAY=TH"),
            ("FREQ=DAILY", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU"),
            ("FREQ=DAILY;BYDAY=MO,TH", "FREQ=WEEKLY;BYDAY=MO,TH"),
            ("FREQ=MONTHLY;BYDAY=+1TH", "FREQ=MONTHLY;BYDAY=1TH"),
            ("FREQ=MONTHLY;BYDAY=TH;BYSETPOS=-1", "FREQ=MONTHLY;BYDAY=-1TH"),
            ("FREQ=MONTHLY", "FREQ=MONTHLY;BYMONTHDAY=7"),
            ("FREQ=YEARLY", "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=7"),
        ],
    )
    def it_writes_in_what_google_leaves_to_the_start(ical, rule):
        assert rule_from_ical(ical, _at(2027, 1, 7)) == (rule, None)

    @pytest.mark.parametrize(
        ("end", "last"),
        [
            ("COUNT=3", date(2027, 1, 21)),
            ("UNTIL=20270121", date(2027, 1, 21)),
            ("UNTIL=20270122T075959Z", date(2027, 1, 21)),  # 11:59 PM on the 21st in Portland
            ("UNTIL=20270121T235959", date(2027, 1, 21)),
            ("UNTIL=20270121T200000Z", date(2027, 1, 20)),  # noon, before that day's 6 PM start
        ],
    )
    def it_keeps_an_end_as_the_last_local_date(end, last):
        assert rule_from_ical(f"FREQ=WEEKLY;BYDAY=TH;{end}", _at(2027, 1, 7)) == ("FREQ=WEEKLY;BYDAY=TH", last)

    @pytest.mark.parametrize(
        "ical", ["FREQ=DAILY;INTERVAL=3", "FREQ=MONTHLY;BYDAY=MO,TU;BYSETPOS=-1", "FREQ=WEEKLY;BYDAY=TH;BYHOUR=18"]
    )
    def it_refuses_what_an_event_cannot_say(ical):
        with pytest.raises(ValueError, match="Unsupported"):
            rule_from_ical(ical, _at(2027, 1, 7))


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
_REPEATING = [choice for choice in Recurrence.values if choice not in (Recurrence.NONE, Recurrence.CUSTOM)]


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
        for choice in [Recurrence.NONE, *_REPEATING]:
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
            ("FREQ=MONTHLY;BYMONTHDAY=15", "Every month on the 15th"),
            ("FREQ=MONTHLY;BYMONTHDAY=1,15", "Every month on the 1st and 15th"),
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


# --- The composer's picker (#1780 part 2) ------------------------------------------------------

# Wednesday, December 30 2037: the 5th, and so the last, Wednesday of its month.
_LAST_WED = _at(2037, 12, 30)


def describe_a_rule_the_picker_wrote():
    def it_is_kept_by_a_save_that_changes_the_start():
        event = _series(Recurrence.CUSTOM, _LAST_WED, rrule="FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH")
        event.starts_at, event.ends_at = _at(2037, 12, 31), _at(2037, 12, 31, 20)
        event.save(update_fields=["starts_at", "ends_at"])
        event.refresh_from_db()
        assert event.rrule == "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"


def describe_quick_picks():
    def it_names_the_starts_day_and_offers_only_the_last_for_a_fifth_week():
        assert quick_picks(_LAST_WED.date()) == [
            (Pick.NONE, "Does not repeat", ""),
            (Pick.WEEKLY, "Weekly on Wednesday", "FREQ=WEEKLY;BYDAY=WE"),
            (Pick.MONTHLY_LAST, "Monthly on the last Wednesday", "FREQ=MONTHLY;BYDAY=-1WE"),
            (Pick.YEARLY, "Annually on December 30", "FREQ=YEARLY;BYMONTH=12;BYMONTHDAY=30"),
        ]

    def it_offers_the_nth_and_the_last_for_a_fourth_week_that_is_the_last():
        values = [value for value, _label, _rule in quick_picks(date(2037, 2, 25))]
        assert values == [Pick.NONE, Pick.WEEKLY, Pick.MONTHLY, Pick.MONTHLY_LAST, Pick.YEARLY]

    def it_offers_only_the_nth_mid_month():
        picks = quick_picks(date(2037, 12, 9))
        assert (Pick.MONTHLY, "Monthly on the 2nd Wednesday", "FREQ=MONTHLY;BYDAY=2WE") in picks
        assert Pick.MONTHLY_LAST not in [value for value, _label, _rule in picks]

    def it_names_no_day_before_there_is_a_start():
        assert [label for _value, label, _rule in quick_picks(None)] == [
            "Does not repeat",
            "Weekly",
            "Monthly",
            "Annually",
        ]


def describe_the_builder():
    @pytest.mark.parametrize(
        ("builder", "rule"),
        [
            (Builder(freq="WEEKLY", interval=2, days=(3, 0)), "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"),
            (Builder(freq="MONTHLY", monthly="day", month_day=15), "FREQ=MONTHLY;BYMONTHDAY=15"),
            (Builder(freq="MONTHLY", monthly="weekday", ordinal=-1, weekday=2), "FREQ=MONTHLY;BYDAY=-1WE"),
            (
                Builder(freq="MONTHLY", interval=3, monthly="weekday", ordinal=2, weekday=1),
                "FREQ=MONTHLY;INTERVAL=3;BYDAY=2TU",
            ),
            (Builder(freq="YEARLY", interval=2), "FREQ=YEARLY;INTERVAL=2;BYMONTH=12;BYMONTHDAY=30"),
        ],
    )
    def it_writes_a_rule_and_reads_it_back(builder: Builder, rule: str):
        assert builder.rule(_LAST_WED.date()) == rule
        restored = Builder.from_rule(rule, _LAST_WED.date())
        assert restored is not None
        assert restored.rule(_LAST_WED.date()) == rule

    def it_opens_on_the_starts_weekday_day_and_week():
        assert Builder.for_start(_LAST_WED.date()) == Builder(days=(2,), month_day=30, ordinal=-1, weekday=2)
        assert Builder.for_start(date(2037, 12, 9)).ordinal == 2

    @pytest.mark.parametrize(
        "rule",
        [
            "FREQ=MONTHLY;BYDAY=1WE,3WE",
            "FREQ=MONTHLY;BYMONTHDAY=1,15",
            "FREQ=YEARLY;BYMONTH=12;BYDAY=-1WE",
            "FREQ=YEARLY;BYMONTH=6;BYMONTHDAY=30",
            "FREQ=WEEKLY;BYDAY=1WE",
            "FREQ=WEEKLY;BYMONTH=6;BYDAY=WE",
            "FREQ=MONTHLY;BYMONTH=6;BYDAY=2WE",
            "FREQ=MONTHLY;BYDAY=5WE",
        ],
    )
    def it_cannot_say_some_rules(rule: str):
        assert Builder.from_rule(rule, _LAST_WED.date()) is None

    @pytest.mark.parametrize(
        ("builder", "problem"),
        [
            (Builder(freq="WEEKLY", days=()), "Pick at least one day of the week."),
            (Builder(freq="MONTHLY", monthly="day", month_day=32), "Pick a day of the month from 1 to 31."),
            (Builder(freq="MONTHLY", monthly="day", month_day=0), "Pick a day of the month from 1 to 31."),
            (Builder(freq="WEEKLY", interval=0, days=(1,)), "Repeat every 1 to 99."),
            (Builder(freq="YEARLY", interval=100), "Repeat every 1 to 99."),
            (Builder(freq="MONTHLY", monthly="weekday"), ""),
        ],
    )
    def it_names_what_makes_no_rule(builder: Builder, problem: str):
        assert builder.problem() == problem


def describe_pick_for_rule():
    @pytest.mark.parametrize(
        ("rule", "pick"),
        [
            ("", Pick.NONE),
            ("FREQ=WEEKLY;BYDAY=WE", Pick.WEEKLY),
            ("FREQ=MONTHLY;BYDAY=-1WE", Pick.MONTHLY_LAST),
            ("FREQ=YEARLY;BYMONTH=12;BYMONTHDAY=30", Pick.YEARLY),
            ("FREQ=MONTHLY;BYMONTHDAY=15", Pick.CUSTOM),
            ("FREQ=MONTHLY;BYDAY=1WE,3WE", Pick.CURRENT),
        ],
    )
    def it_reopens_a_stored_rule_on_its_pick(rule: str, pick: str):
        assert pick_for_rule(rule, _LAST_WED.date()) == pick


def describe_rule_for_pick():
    def it_rebuilds_a_quick_pick_from_the_start():
        assert rule_for_pick(Pick.WEEKLY, _LAST_WED, Builder()) == ("FREQ=WEEKLY;BYDAY=WE", "")

    def it_swaps_the_nth_and_the_last_when_a_moved_start_offers_only_the_other():
        assert rule_for_pick(Pick.MONTHLY, _LAST_WED, Builder()) == ("FREQ=MONTHLY;BYDAY=-1WE", "")
        assert rule_for_pick(Pick.MONTHLY_LAST, _at(2037, 12, 9), Builder()) == ("FREQ=MONTHLY;BYDAY=2WE", "")

    def it_keeps_the_current_rule_and_makes_none_for_does_not_repeat():
        assert rule_for_pick(Pick.CURRENT, _LAST_WED, Builder(), current="FREQ=MONTHLY;BYDAY=1WE,3WE") == (
            "FREQ=MONTHLY;BYDAY=1WE,3WE",
            "",
        )
        assert rule_for_pick(Pick.NONE, _LAST_WED, Builder()) == ("", "")

    def it_refuses_a_custom_rule_the_builder_cannot_make():
        assert rule_for_pick(Pick.CUSTOM, _LAST_WED, Builder(days=())) == ("", "Pick at least one day of the week.")

    def it_refuses_a_custom_rule_that_never_lands():
        never = Builder(freq="MONTHLY", interval=12, monthly="day", month_day=31)
        rule, problem = rule_for_pick(Pick.CUSTOM, _at(2037, 4, 1), never)
        assert rule == ""
        assert problem.startswith("This repeat never lands on a date.")


def describe_preview():
    def it_says_the_rule_the_next_three_dates_and_where_a_misfit_start_begins():
        found = preview("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH", timezone.localtime(_LAST_WED), date(2037, 12, 1))
        assert found == Preview(
            sentence="Every 2 weeks on Monday and Thursday",
            next_dates=("Thu, Dec 31", "Mon, Jan 11", "Thu, Jan 14"),
            note="Wed, Dec 30 is not a Monday or Thursday, so the series starts Thu, Dec 31.",
        )

    def it_names_the_day_of_the_month_a_start_misses():
        found = preview("FREQ=MONTHLY;BYMONTHDAY=15", timezone.localtime(_LAST_WED), date(2037, 12, 1))
        assert found.sentence == "Every month on the 15th"
        assert found.note == "Dec 30 is not the 15th, so the series starts Fri, Jan 15."

    def it_names_the_weekday_of_the_month_a_start_misses():
        found = preview("FREQ=MONTHLY;BYDAY=2WE", timezone.localtime(_LAST_WED), date(2037, 12, 1))
        assert found.note == "Wed, Dec 30 is not the 2nd Wednesday, so the series starts Wed, Jan 13."

    def it_adds_no_note_when_the_start_fits():
        found = preview("FREQ=MONTHLY;BYDAY=-1WE", timezone.localtime(_LAST_WED), date(2037, 12, 1))
        assert found == Preview("Every month on the last Wednesday", ("Wed, Dec 30", "Wed, Jan 27", "Wed, Feb 24"))

    def it_lists_the_next_dates_from_today_for_a_start_long_past():
        found = preview("FREQ=WEEKLY;BYDAY=WE", timezone.localtime(_at(2030, 1, 2)), date(2037, 12, 28))
        assert found.next_dates[0] == "Wed, Dec 30"

    def it_says_only_the_sentence_without_a_start_and_nothing_without_a_rule():
        assert preview("FREQ=WEEKLY;BYDAY=WE", None, date(2037, 12, 1)) == Preview("Every week on Wednesday")
        assert preview("", None, date(2037, 12, 1)) == Preview("")


def describe_first_fitting_start():
    def it_keeps_a_start_that_fits_and_moves_one_that_does_not():
        local = timezone.localtime(_LAST_WED)
        assert first_fitting_start("FREQ=WEEKLY;BYDAY=WE", local) == local
        moved = first_fitting_start("FREQ=WEEKLY;BYDAY=TH", local)
        assert (moved.date(), moved.hour) == (date(2037, 12, 31), 18)

    def it_refuses_a_rule_with_no_date():
        with pytest.raises(ValueError, match="has no date"):
            first_fitting_start("FREQ=MONTHLY;INTERVAL=12;BYMONTHDAY=31", timezone.localtime(_at(2037, 4, 1)))
