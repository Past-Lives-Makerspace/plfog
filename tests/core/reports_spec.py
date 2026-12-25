"""The shared report pieces (FRONTEND.md, Report Pages): the period, the one before it, the change between them and the period form."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from core.forms import ReportPeriodForm
from core.reports import (
    Delta,
    ReportPeriod,
    bar_fill,
    compared_labels,
    delta,
    next_month,
    percent,
    previous_window,
    report_months,
)

PACIFIC = ZoneInfo("America/Los_Angeles")
TODAY = date(2026, 3, 2)


def _midnight(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=PACIFIC)


def _month(year: int, month: int) -> ReportPeriod:
    first = date(year, month, 1)
    return ReportPeriod(_midnight(first), _midnight(next_month(first)))


def _range(first: date, last: date) -> ReportPeriod:
    return ReportPeriod(_midnight(first), _midnight(last + timedelta(days=1)))


def _form(today: date = TODAY, **data: Any) -> ReportPeriodForm:
    return ReportPeriodForm(data, months=report_months(None, today), today=today)


def describe_previous_window():
    def it_is_the_month_before_a_whole_month():
        assert previous_window(_month(2026, 2)) == (_midnight(date(2026, 1, 1)), _midnight(date(2026, 2, 1)))

    def it_crosses_new_year():
        assert previous_window(_month(2026, 1)) == (_midnight(date(2025, 12, 1)), _midnight(date(2026, 1, 1)))

    def it_is_the_same_number_of_days_just_before_a_range():
        week = _range(date(2026, 2, 10), date(2026, 2, 16))
        assert previous_window(week) == (_midnight(date(2026, 2, 3)), _midnight(date(2026, 2, 10)))

    def it_counts_days_not_hours_across_a_clock_change():
        # Clocks go forward on 8 March 2026: that day has 23 hours, and is still one day.
        start, end = previous_window(_range(date(2026, 3, 9), date(2026, 3, 9)))
        assert (start, end) == (_midnight(date(2026, 3, 8)), _midnight(date(2026, 3, 9)))
        assert end.timestamp() - start.timestamp() == 23 * 3600


def describe_a_period():
    @pytest.mark.parametrize(
        ("period", "label", "stamp", "spans"),
        [
            (_month(2026, 2), "February 2026", "2026-02", False),
            (_range(date(2026, 2, 1), date(2026, 2, 27)), "February 1 to February 27, 2026", None, False),
            (_range(date(2026, 11, 3), date(2026, 11, 3)), "November 3, 2026", "2026-11-03-to-2026-11-03", False),
            (_range(date(2026, 1, 31), date(2026, 2, 1)), "January 31 to February 1, 2026", None, True),
            (_range(date(2025, 2, 1), date(2026, 2, 28)), "February 1, 2025 to February 28, 2026", None, True),
        ],
    )
    def it_is_named_by_its_month_or_its_days(period: ReportPeriod, label: str, stamp: str | None, spans: bool):
        assert (period.period_label, period.spans_months) == (label, spans)
        assert period.file_stamp == (stamp or period.file_stamp)

    def it_reads_in_a_sentence():
        day = _range(date(2026, 11, 3), date(2026, 11, 3))
        days = _range(date(2026, 11, 3), date(2026, 11, 5))
        assert day.when_label == "on November 3, 2026"
        assert days.when_label == "from November 3 to November 5, 2026"
        assert _month(2026, 11).when_label == "in November 2026"

    def it_names_the_period_it_is_compared_with():
        month, days = _month(2026, 1), _range(date(2026, 2, 10), date(2026, 2, 16))
        assert compared_labels(month, ReportPeriod(*previous_window(month))) == ("December", "December 2025")
        assert compared_labels(days, ReportPeriod(*previous_window(days))) == (
            "the previous 7 days",
            "February 3 to February 9, 2026",
        )


def describe_delta():
    def it_shows_a_small_change_alone():
        assert delta(7, 5, "September") == Delta("up", "▲ 2", "September")
        assert delta(5, 6, "September").text == "▼ 1 vs September"

    def it_adds_the_percent_from_one_hundred():
        assert delta(21860, 19420, "September").change == "▲ 2,440 (+13%)"
        assert delta(151, 184, "September").change == "▼ 33 (−18%)"

    def it_writes_the_change_as_the_caller_shows_it_and_adds_the_percent_from_their_line():
        def shown(now: int, before: int) -> str:
            return delta(now, before, "May", show=lambda cents: f"${cents // 100}", percent_from=10_000).change

        assert shown(7500, 5000) == "▲ $25"
        assert shown(15000, 10000) == "▲ $50 (+50%)"

    def it_says_same_when_equal():
        assert delta(4, 4, "September").text == "Same as September"
        assert delta(4, 4, "September").direction == "same"

    def it_says_nothing_to_compare_when_the_previous_period_had_none():
        assert delta(4, 0, "September").text == "Nothing in September to compare"
        assert delta(0, 0, "September").direction == "none"


def describe_percent():
    def it_rounds_half_up_and_is_zero_of_nothing():
        assert percent(1, 8) == 13
        assert percent(5, 0) == 0


def describe_bar_fill():
    def it_is_a_percent_of_the_top_row_and_empty_when_that_is_nothing():
        assert (bar_fill(42, 100), bar_fill(1, 3), bar_fill(0, 0)) == ("42.0", "33.3", "0.0")


def describe_report_months():
    def it_offers_twelve_months_newest_first_when_nothing_is_older():
        months = report_months(None, TODAY)
        assert (months[0], months[1], months[-1], len(months)) == (
            date(2026, 3, 1),
            date(2026, 2, 1),
            date(2025, 4, 1),
            12,
        )

    def it_goes_back_to_the_oldest_in_Portland_time():
        # 1 November in UTC, still 31 October in Portland.
        months = report_months(datetime(2024, 11, 1, 3, tzinfo=ZoneInfo("UTC")), TODAY)
        assert (months[-1], len(months)) == (date(2024, 10, 1), 18)


def describe_the_period_form():
    def it_opens_on_this_month():
        form = _form()
        assert form.is_valid()
        assert form.window == (_midnight(date(2026, 3, 1)), _midnight(date(2026, 4, 1)))
        assert (form.month_value, form.step(-1), form.step(1)) == ("2026-03", "2026-02", "")

    def it_includes_the_whole_of_the_To_day():
        form = _form(start="2026-03-08", end="2026-03-08")
        assert form.is_valid()
        assert form.window == (_midnight(date(2026, 3, 8)), _midnight(date(2026, 3, 9)))

    @pytest.mark.parametrize(
        ("dates", "says"),
        [
            ({"start": "2026-02-10"}, "Pick both a From and a To date."),
            ({"start": "2026-02-10", "end": "2026-02-01"}, "From must be on or before To."),
            ({"start": "0001-01-01", "end": "2026-02-01"}, "Pick dates from 2000 to 2099."),
            ({"start": "2026-02-01", "end": "9999-12-31"}, "Pick dates from 2000 to 2099."),
        ],
    )
    def it_refuses_dates_it_cannot_report_on(dates: dict[str, str], says: str):
        assert _form(**dates).errors["__all__"] == [says]

    def it_says_a_date_it_cannot_read_is_not_one():
        form = _form(start="soon", end="2026-02-01")
        assert list(form.errors) == ["start"]
