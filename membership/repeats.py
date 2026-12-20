"""An event's repeat as one RFC 5545 ``RRULE`` (#1780).

A repeating :class:`~membership.models.CommunityEvent` stores its rule in ``rrule``: the
rule's body without the ``RRULE:`` prefix, such as ``FREQ=MONTHLY;BYDAY=-1WE``. The rule
is read here three ways: :func:`expand` turns it into dates for ``occurrences_in``,
:class:`RepeatRule` parses it for the Discord mapping and :meth:`RepeatRule.describe`
words it for every label. A series repeats forever, so a rule never carries ``UNTIL`` or
``COUNT``.

:func:`rule_for_choice` builds the rule from the composer's Repeats choice and the start,
the same dates the choice has always produced, until the picker writes the rule itself.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import cast

from dateutil.rrule import rrule, rrulestr

WEEKDAY_CODES: tuple[str, ...] = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
WEEKDAY_NAMES: tuple[str, ...] = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

#: The frequencies a rule may have, with the unit each repeats by.
FREQUENCY_UNITS: dict[str, str] = {"WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}

_BYDAY = re.compile(r"^([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)$")
_PARTS = frozenset({"FREQ", "INTERVAL", "BYDAY", "BYMONTHDAY", "BYMONTH"})


def _ordinal(n: int) -> str:
    """'1st', '2nd', '3rd', '4th', '5th' or 'last' (-1)."""
    if n == -1:
        return "last"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(n if n < 20 else n % 10, "th")
    return f"{n}{suffix}"


def _join(words: list[str]) -> str:
    """'A', 'A and B', 'A, B and C'."""
    if len(words) < 3:
        return " and ".join(words)
    return f"{', '.join(words[:-1])} and {words[-1]}"


@dataclass(frozen=True)
class RepeatRule:
    """A parsed rule: the parts of RFC 5545 an event's repeat may use, and nothing else.

    ``by_day`` pairs an ordinal (1 to 5, or -1 for the last; ``None`` for every such
    weekday) with a weekday, 0 for Monday as Python and Discord count.
    """

    freq: str
    interval: int = 1
    by_day: tuple[tuple[int | None, int], ...] = ()
    by_month_day: tuple[int, ...] = ()
    by_month: tuple[int, ...] = ()

    @classmethod
    def parse(cls, rule: str) -> RepeatRule:
        """Read a rule body (``FREQ=...;...``).

        Raises:
            ValueError: For a part outside :data:`_PARTS` (``UNTIL`` and ``COUNT`` among them:
                a series repeats forever), a frequency outside :data:`FREQUENCY_UNITS`, or a
                value that does not parse.
        """
        parts: dict[str, str] = {}
        for piece in rule.split(";"):
            key, _, value = piece.partition("=")
            if key not in _PARTS or not value:
                raise ValueError(f"Unsupported repeat rule part: {piece!r}")
            parts[key] = value
        freq = parts.get("FREQ", "")
        if freq not in FREQUENCY_UNITS:
            raise ValueError(f"Unsupported repeat frequency: {freq!r}")
        by_day: list[tuple[int | None, int]] = []
        for code in filter(None, parts.get("BYDAY", "").split(",")):
            match = _BYDAY.match(code)
            if match is None:
                raise ValueError(f"Unsupported BYDAY value: {code!r}")
            number, weekday = match.groups()
            by_day.append((int(number) if number else None, WEEKDAY_CODES.index(weekday)))
        return cls(
            freq=freq,
            interval=int(parts.get("INTERVAL", "1")),
            by_day=tuple(by_day),
            by_month_day=tuple(int(day) for day in filter(None, parts.get("BYMONTHDAY", "").split(","))),
            by_month=tuple(int(month) for month in filter(None, parts.get("BYMONTH", "").split(","))),
        )

    def describe(self) -> str:
        """The rule as a plain sentence: 'Every week on Wednesday', 'Every 2 months on the last
        Friday', 'Every month on day 15', 'Every year on the 2nd Wednesday of December'."""
        unit = FREQUENCY_UNITS[self.freq]
        head = f"Every {unit}" if self.interval == 1 else f"Every {self.interval} {unit}s"
        on = self._on_words()
        return f"{head} on {on}" if on else head

    def _on_words(self) -> str:
        if self.freq == "WEEKLY":
            return _join([WEEKDAY_NAMES[weekday] for _n, weekday in self.by_day])
        months = _join([calendar.month_name[month] for month in self.by_month])
        if self.by_month_day:
            days = [str(day) for day in self.by_month_day]
            if self.freq == "YEARLY" and months:
                return f"{months} {_join(days)}"
            return f"{'day' if len(days) == 1 else 'days'} {_join(days)}"
        if not self.by_day:
            return ""
        weekdays = {weekday for _n, weekday in self.by_day}
        if len(weekdays) == 1:
            ordinals = [_ordinal(n) for n, _weekday in self.by_day if n is not None]
            words = f"the {_join(ordinals)} {WEEKDAY_NAMES[weekdays.pop()]}" if ordinals else ""
        else:
            words = _join(
                [f"the {_ordinal(n)} {WEEKDAY_NAMES[weekday]}" for n, weekday in self.by_day if n is not None]
            )
        return f"{words} of {months}" if months and words else words


def sentence_for(rule: str) -> str:
    """:meth:`RepeatRule.describe` of a stored rule, or ``""`` for none."""
    return RepeatRule.parse(rule).describe() if rule else ""


def rule_for_choice(choice: str, local_start: datetime) -> str:
    """The rule for one of the composer's Repeats choices, anchored on ``local_start``.

    Every monthly choice repeats on the start's weekday of the month: its week 1 to 4, or
    the last for a start in the month's 5th week. Twice a month adds the weekday two weeks
    later when that still falls in the month. ``none`` (or blank) is ``""``. The data
    migration of #1780 froze a copy of this mapping, so the stored rules made the dates the
    choices made.
    """
    if not choice or choice == "none":
        return ""
    weekday = WEEKDAY_CODES[local_start.weekday()]
    if choice == "weekly":
        return f"FREQ=WEEKLY;BYDAY={weekday}"
    week = (local_start.day - 1) // 7 + 1
    ordinal = -1 if week == 5 else week
    if choice == "yearly":
        return f"FREQ=YEARLY;BYMONTH={local_start.month};BYDAY={ordinal}{weekday}"
    if choice == "semi_monthly":
        byday = f"{ordinal}{weekday},{ordinal + 2}{weekday}" if 1 <= ordinal <= 3 else f"{ordinal}{weekday}"
        return f"FREQ=MONTHLY;BYDAY={byday}"
    interval = {"monthly": 1, "every_2_months": 2, "every_3_months": 3, "every_6_months": 6}[choice]
    interval_part = "" if interval == 1 else f"INTERVAL={interval};"
    return f"FREQ=MONTHLY;{interval_part}BYDAY={ordinal}{weekday}"


def _series(rule: str, local_start: datetime) -> rrule:
    """The rule as a dateutil series on the start's naive wall clock."""
    return cast(rrule, rrulestr(rule, dtstart=local_start.replace(tzinfo=None)))


def _aware(found: datetime, local_start: datetime) -> datetime:
    """A naive wall-clock date of the series back in the start's zone, at the start's wall-clock time.

    dateutil drops the start's microseconds, so they are put back: every date then carries the
    start's exact time of day, as it did before the rule.
    """
    return found.replace(microsecond=local_start.microsecond, tzinfo=local_start.tzinfo, fold=local_start.fold)


def expand(rule: str, local_start: datetime, frm: date, to: date) -> list[datetime]:
    """Every start of the series whose local date is within ``[frm, to]``, soonest first.

    Expanded on the wall clock in the start's zone, so a date across a clock change keeps
    the start's local time; never before ``local_start``. A rule that does not land on
    the start's own date (none built by :func:`rule_for_choice` does that) simply starts
    at its first date after it.
    """
    found = _series(rule, local_start).between(
        datetime.combine(frm, time.min), datetime.combine(to, time.max), inc=True
    )
    return [_aware(start, local_start) for start in found]


def next_starts(rule: str, local_start: datetime, frm: date, count: int) -> list[datetime]:
    """The series' first ``count`` starts on or after the local date ``frm``."""
    found = _series(rule, local_start).xafter(datetime.combine(frm, time.min), count=count, inc=True)
    return [_aware(start, local_start) for start in found]
