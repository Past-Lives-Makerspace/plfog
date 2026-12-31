"""What every report page is built from (FRONTEND.md, Report Pages): the period, the change against
the period before it, tiles, the split bar, ranked lists and step lists.

A report sums its own figures and hands them to these; the partials under
``templates/components/report/`` draw them. Kiln Reports (#1234) was the first, the orientation
discounts report (#1856) the second. The period's form is :class:`core.forms.ReportPeriodForm`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import pairwise
from typing import Literal

from django.utils import timezone

Direction = Literal["up", "down", "same", "none"]

# A count under this shows the change alone; at or past it the percent is added (the standard's rule).
PERCENT_FROM = 100


def local_midnight(day: date) -> datetime:
    """The start of ``day`` in Portland time."""
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def next_month(day: date) -> date:
    """The first of the month after ``day``'s."""
    return date(day.year + day.month // 12, day.month % 12 + 1, 1)


def previous_month(day: date) -> date:
    """The first of the month before ``day``'s."""
    return date(day.year - (day.month == 1), (day.month - 2) % 12 + 1, 1)


def whole(value: Decimal | int) -> int:
    """A count or a volume as a whole number, rounded half up."""
    return int(Decimal(value).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def money(cents: int) -> str:
    """A report's dollars, with thousands separators: "$1,240" or "$12.50"."""
    dollars, remainder = divmod(cents, 100)
    return f"${dollars:,}.{remainder:02d}" if remainder else f"${dollars:,}"


def percent(part: Decimal | int, of: Decimal | int) -> int:
    """``part`` as a whole percent of ``of``; 0 when ``of`` is 0."""
    if not of:
        return 0
    return whole(Decimal(part) * 100 / Decimal(of))


@dataclass(frozen=True)
class ReportPeriod:
    """The days a report covers: ``[month_start, month_end)`` in Portland time, a whole month or any range."""

    month_start: datetime
    month_end: datetime

    @property
    def month_label(self) -> str:
        """ "October 2026"."""
        return f"{timezone.localdate(self.month_start):%B %Y}"

    @property
    def dates_label(self) -> str:
        """The days it covers in Portland time: "October 1 to October 31, 2026", with the
        first year too when the days span two ("December 15, 2025 to January 10, 2026"), and a
        single day on its own ("November 3, 2026")."""
        first = timezone.localdate(self.month_start)
        last = self.last_day
        if first == last:
            return f"{last:%B} {last.day}, {last.year}"
        first_year = f", {first.year}" if first.year != last.year else ""
        return f"{first:%B} {first.day}{first_year} to {last:%B} {last.day}, {last.year}"

    @property
    def last_day(self) -> date:
        """The last day it covers in Portland time (``month_end`` is exclusive)."""
        return timezone.localdate(self.month_end) - timedelta(days=1)

    @property
    def is_whole_month(self) -> bool:
        """Whether it covers exactly one calendar month."""
        first = timezone.localdate(self.month_start)
        return first.day == 1 and timezone.localdate(self.month_end) == next_month(first)

    @property
    def spans_months(self) -> bool:
        """Whether its days fall in more than one calendar month."""
        first, last = timezone.localdate(self.month_start), self.last_day
        return (first.year, first.month) != (last.year, last.month)

    @property
    def period_label(self) -> str:
        """The report's heading: "October 2026" for a whole month, else :attr:`dates_label`."""
        return self.month_label if self.is_whole_month else self.dates_label

    @property
    def when_label(self) -> str:
        """The period in a sentence: "in October 2026", "on November 3, 2026" for a single day, or
        "from November 3 to November 5, 2026"."""
        if self.is_whole_month:
            return f"in {self.period_label}"
        is_one_day = timezone.localdate(self.month_start) == self.last_day
        return f"{'on' if is_one_day else 'from'} {self.period_label}"

    @property
    def file_stamp(self) -> str:
        """The period in a filename: "2026-10", or "2026-09-01-to-2026-11-15" for any other range."""
        first = timezone.localdate(self.month_start)
        if self.is_whole_month:
            return f"{first:%Y-%m}"
        return f"{first.isoformat()}-to-{self.last_day.isoformat()}"


def previous_window(period: ReportPeriod) -> tuple[datetime, datetime]:
    """The period a report is compared with: the month before a whole month, else the same
    number of days ending the day before its first day, in Portland time."""
    first = timezone.localdate(period.month_start)
    if period.is_whole_month:
        return local_midnight(previous_month(first)), local_midnight(first)
    days = (period.last_day - first).days + 1
    return local_midnight(first - timedelta(days=days)), local_midnight(first)


def compared_labels(period: ReportPeriod, previous: ReportPeriod) -> tuple[str, str]:
    """How a tile names the earlier period ("September") and how the heading does ("September 2026")."""
    if period.is_whole_month:
        return f"{timezone.localdate(previous.month_start):%B}", previous.month_label
    days = (period.last_day - timezone.localdate(period.month_start)).days + 1
    return f"the previous {days} day{'s' if days != 1 else ''}", previous.dates_label


def report_months(oldest: datetime | None, today: date | None = None, *, at_least: int = 12) -> list[date]:
    """The months a report's picker offers, newest first: this month back to ``oldest``'s, and
    never fewer than ``at_least``. Each is the first of its month in Portland time."""
    months = [(today if today is not None else timezone.localdate()).replace(day=1)]
    first = timezone.localdate(oldest).replace(day=1) if oldest is not None else months[0]
    while len(months) < at_least or months[-1] > first:
        months.append(previous_month(months[-1]))
    return months


@dataclass(frozen=True)
class Delta:
    """One tile's change against the previous period: "▲ 2 vs September"."""

    direction: Direction
    change: str  # "▲ 2", "▼ 1", "▲ 2,440 (+13%)"; "" when same or none
    versus: str  # "September", "the previous 15 days"

    @property
    def text(self) -> str:
        """The whole line as words, for a spec or a screen reader."""
        if self.direction == "none":
            return f"Nothing in {self.versus} to compare"
        if self.direction == "same":
            return f"Same as {self.versus}"
        return f"{self.change} vs {self.versus}"


def _count(value: int) -> str:
    return f"{value:,}"


def delta(
    now: int, before: int, versus: str, *, show: Callable[[int], str] = _count, percent_from: int = PERCENT_FROM
) -> Delta:
    """Compare two whole numbers. Nothing before is "none", whatever ``now`` is.

    ``show`` writes the difference (dollars, for cents) and ``percent_from`` is the earlier value
    the percent is added from, in the same unit as the numbers.
    """
    if not before:
        return Delta("none", "", versus)
    if now == before:
        return Delta("same", "", versus)
    up = now > before
    diff = abs(now - before)
    change = f"{'▲' if up else '▼'} {show(diff)}"
    if before >= percent_from:
        change += f" ({'+' if up else '−'}{percent(diff, before)}%)"
    return Delta("up" if up else "down", change, versus)


@dataclass(frozen=True)
class Tile:
    """A hero tile: a slot colour ("1" to "6" or "accent"), an icon symbol, the figure and its change."""

    key: str
    slot: str
    icon: str
    label: str
    value_label: str
    delta: Delta
    unit: str = ""
    note: str = ""


@dataclass(frozen=True)
class SplitPart:
    """One part of a split bar: ``value`` sizes its segment, ``value_label`` says it."""

    name: str
    slot: str
    value: int
    value_label: str
    share: int
    tip_more: str


@dataclass(frozen=True)
class RankRow:
    """A ranked list row: its bar is ``fill`` percent of the top row's."""

    rank: int
    name: str
    value_label: str
    fill: str
    tip_value: str
    tip_more: str
    meta: str = ""
    share: int | None = None


@dataclass(frozen=True)
class RankList:
    """A ranked list card: title, one line under it, the column heads, its rows and what an empty one says.

    ``foot`` is the total row, as its label and value, on a list whose rows add up to it.
    """

    key: str
    slot: str  # "1" to "6" or "accent"
    title: str
    sub: str
    head: str
    value_head: str
    rows: tuple[RankRow, ...]
    shows_share: bool
    empty: str = ""
    foot: tuple[str, str] | None = None


def bar_fill(value: Decimal | int, top: Decimal | int) -> str:
    """A ranked bar's width as a percent of the top row's, one decimal: "42.0"."""
    if not top:
        return "0.0"
    return f"{(Decimal(value) * 100 / Decimal(top)).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}"


@dataclass(frozen=True)
class Step:
    """One step of a step list: how many reached it, how many went no further, and its bar.

    The bar is measured against everyone who took the first step: ``kept_fill`` percent went on from
    here and ``left_fill`` percent stopped.
    """

    rank: int
    name: str
    reached: int
    left: int
    kept_fill: str
    left_fill: str
    is_worst: bool
    tip_more: str

    @property
    def reached_label(self) -> str:
        """How many reached it, as the row shows it."""
        return _count(self.reached)

    @property
    def left_label(self) -> str:
        """How many left here, as the row shows it."""
        return _count(self.left)


@dataclass(frozen=True)
class StepList:
    """A step list card: the steps people go through in order, and ``foot``, the finish line and who crossed it."""

    key: str
    slot: str  # "1" to "6" or "accent"
    title: str
    sub: str
    head: str
    steps: tuple[Step, ...]
    foot: tuple[str, str]


def steps(counts: Sequence[tuple[str, int]]) -> tuple[Step, ...]:
    """The steps of a :class:`StepList` from ``(name, how many reached it)`` in order, the finish line last.

    Whoever reached a step and not the next one left there. The step most people left is the worst one;
    every step that shares the most is, and none is when nobody left.
    """
    left = [max(now - after, 0) for (_, now), (_, after) in pairwise(counts)]
    most = max(left)
    first = counts[0][1]
    return tuple(
        Step(
            rank=rank,
            name=name,
            reached=reached,
            left=gone,
            kept_fill=bar_fill(reached - gone, first),
            left_fill=bar_fill(gone, first),
            is_worst=bool(gone) and gone == most,
            tip_more=f"{gone:,} left here · {percent(gone, reached)}% of them",
        )
        for rank, ((name, reached), gone) in enumerate(zip(counts, left, strict=False), start=1)
    )
