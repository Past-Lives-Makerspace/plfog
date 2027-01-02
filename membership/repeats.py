"""An event's repeat as one RFC 5545 ``RRULE`` (#1780).

A repeating :class:`~membership.models.CommunityEvent` stores its rule in ``rrule``: the
rule's body without the ``RRULE:`` prefix, such as ``FREQ=MONTHLY;BYDAY=-1WE``. The rule
is read here three ways: :func:`expand` turns it into dates for ``occurrences_in``,
:class:`RepeatRule` parses it for the Discord mapping and :meth:`RepeatRule.describe`
words it for every label. A rule never carries ``UNTIL`` or ``COUNT``: a series that stops
keeps its last date beside the rule (``series_ends_on``), and :func:`rule_from_ical` splits
a rule read from a calendar that way.

:func:`rule_for_choice` builds the rule from the composer's Repeats choice and the start,
the same dates the choice has always produced, until the picker writes the rule itself.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import cast

from dateutil.rrule import rrule, rrulestr
from django.db.models import TextChoices
from django.utils import timezone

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


def _join(words: list[str], word: str = "and") -> str:
    """'A', 'A and B', 'A, B and C' (or 'or' in place of 'and')."""
    if len(words) < 3:
        return f" {word} ".join(words)
    return f"{', '.join(words[:-1])} {word} {words[-1]}"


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
                the last date is kept apart), a frequency outside :data:`FREQUENCY_UNITS`, or a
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
        Friday', 'Every month on the 15th', 'Every year on the 2nd Wednesday of December'."""
        unit = FREQUENCY_UNITS[self.freq]
        head = f"Every {unit}" if self.interval == 1 else f"Every {self.interval} {unit}s"
        on = self._on_words()
        return f"{head} on {on}" if on else head

    def _on_words(self) -> str:
        if self.freq == "WEEKLY":
            return _join([WEEKDAY_NAMES[weekday] for _n, weekday in self.by_day])
        months = _join([calendar.month_name[month] for month in self.by_month])
        if self.by_month_day:
            if self.freq == "YEARLY" and months:
                return f"{months} {_join([str(day) for day in self.by_month_day])}"
            return f"the {_join([_ordinal(day) for day in self.by_month_day])}"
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


def rule_from_ical(ical_rule: str, local_start: datetime) -> tuple[str, date | None]:
    """A calendar's own ``RRULE`` body as the rule an event stores, and the series' last date (#1953).

    Google leaves out what the start already says (a yearly rule names no month) and adds what
    an event keeps elsewhere or not at all (``UNTIL``, ``COUNT``, ``WKST``). The parts left out
    are written in, every day becomes a weekly rule on all seven, and an end becomes the last
    local date. ``WKST`` is dropped: it moves dates only for a rule repeating every few weeks on
    several days, which the caller catches by comparing the dates (:mod:`hub.google_takeover`).

    Returns:
        ``(rule, last date)``, the date None for a series that never stops.

    Raises:
        ValueError: When an event's rule cannot say it (every 3 days, the last workday of the month).
    """
    parts = dict(piece.split("=", 1) for piece in ical_rule.upper().split(";") if "=" in piece)
    parts.pop("WKST", None)
    until, count, position = (parts.pop(key, "") for key in ("UNTIL", "COUNT", "BYSETPOS"))
    if parts.get("FREQ") == "DAILY" and parts.get("INTERVAL", "1") == "1":
        parts["FREQ"] = "WEEKLY"
        parts.setdefault("BYDAY", ",".join(WEEKDAY_CODES))
    if position:
        if parts.get("BYDAY") not in WEEKDAY_CODES:
            raise ValueError(f"Unsupported BYSETPOS rule: {ical_rule!r}")
        parts["BYDAY"] = f"{position}{parts['BYDAY']}"
    if "BYDAY" not in parts and "BYMONTHDAY" not in parts:
        if parts.get("FREQ") == "WEEKLY":
            parts["BYDAY"] = WEEKDAY_CODES[local_start.weekday()]
        else:
            parts["BYMONTHDAY"] = str(local_start.day)
    if parts.get("FREQ") == "YEARLY":
        parts.setdefault("BYMONTH", str(local_start.month))
    if parts.get("INTERVAL") == "1":
        del parts["INTERVAL"]
    order = ("FREQ", "INTERVAL", "BYMONTH", "BYMONTHDAY", "BYDAY")
    keys = [*order, *(key for key in parts if key not in order)]
    rule = ";".join(f"{key}={parts[key]}" for key in keys if key in parts).replace("+", "")
    RepeatRule.parse(rule)
    if count:
        return rule, list(_series(f"{rule};COUNT={count}", local_start))[-1].date()
    return rule, _last_date(until, local_start) if until else None


def _last_date(until: str, local_start: datetime) -> date:
    """The last local date an ``UNTIL`` leaves room for: its own, or the day before when it falls
    earlier in the day than the series starts."""
    if "T" not in until:
        return datetime.strptime(until, "%Y%m%d").date()
    moment = datetime.strptime(until.removesuffix("Z"), "%Y%m%dT%H%M%S")
    if until.endswith("Z"):
        moment = timezone.localtime(moment.replace(tzinfo=UTC)).replace(tzinfo=None)
    return moment.date() if moment.time() >= local_start.time() else moment.date() - timedelta(days=1)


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


# --- The composer's picker (#1780 part 2) ---------------------------------------------------

#: The ordinals the Custom builder offers for "On the [nth] [weekday]", with their words.
BUILDER_ORDINALS: tuple[tuple[int, str], ...] = ((1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"), (-1, "last"))


class Pick(TextChoices):
    """The values of the composer's Repeats select. Each but ``CUSTOM`` and ``CURRENT`` is a
    quick pick, a rule built from the start date; ``CURRENT`` keeps a stored rule the builder
    cannot say (an old Twice a month, say) exactly as it is. The labels are the generic ones;
    :func:`quick_picks` names the start's day."""

    NONE = "none", "Does not repeat"
    WEEKLY = "weekly", "Weekly"
    MONTHLY = "monthly", "Monthly"
    MONTHLY_LAST = "monthly_last", "Monthly on the last weekday"
    YEARLY = "yearly", "Annually"
    CURRENT = "current", "As it is"
    CUSTOM = "custom", "Custom…"


def _week_of_month(day: date) -> int:
    """1 to 5: which of the month's same weekdays ``day`` is."""
    return (day.day - 1) // 7 + 1


def _is_last_of_month(day: date) -> bool:
    """Whether ``day`` is the last of its weekday in its month."""
    return day.day + 7 > calendar.monthrange(day.year, day.month)[1]


def quick_picks(local_start: date | None) -> list[tuple[Pick, str, str]]:
    """The Repeats select's quick picks for a start, as ``(value, label, rule)``, Custom aside.

    Monthly on the nth weekday is offered for a start in week 1 to 4 and Monthly on the last
    for a start that is its month's last such weekday, so a 4th Wednesday that is also the
    last offers both and a 5th offers only the last. With no start yet the labels name no day
    and the rules are blank: the form builds them once a start is posted.
    """
    if local_start is None:
        return [
            (Pick.NONE, "Does not repeat", ""),
            (Pick.WEEKLY, "Weekly", ""),
            (Pick.MONTHLY, "Monthly", ""),
            (Pick.YEARLY, "Annually", ""),
        ]
    weekday = WEEKDAY_NAMES[local_start.weekday()]
    code = WEEKDAY_CODES[local_start.weekday()]
    week = _week_of_month(local_start)
    picks: list[tuple[Pick, str, str]] = [
        (Pick.NONE, "Does not repeat", ""),
        (Pick.WEEKLY, f"Weekly on {weekday}", f"FREQ=WEEKLY;BYDAY={code}"),
    ]
    if week <= 4:
        picks.append((Pick.MONTHLY, f"Monthly on the {_ordinal(week)} {weekday}", f"FREQ=MONTHLY;BYDAY={week}{code}"))
    if _is_last_of_month(local_start):
        picks.append((Pick.MONTHLY_LAST, f"Monthly on the last {weekday}", f"FREQ=MONTHLY;BYDAY=-1{code}"))
    picks.append(
        (
            Pick.YEARLY,
            f"Annually on {calendar.month_name[local_start.month]} {local_start.day}",
            f"FREQ=YEARLY;BYMONTH={local_start.month};BYMONTHDAY={local_start.day}",
        )
    )
    return picks


@dataclass(frozen=True)
class Builder:
    """The Custom builder's state: every N weeks, months or years, and on what.

    ``freq`` is ``WEEKLY``, ``MONTHLY`` or ``YEARLY``. Weekly repeats on ``days`` (0 for
    Monday); monthly on ``month_day`` when ``monthly`` is ``"day"``, else on the ``ordinal``
    ``weekday``; yearly on the start's own date, which is why :meth:`rule` takes the start.
    """

    freq: str = "WEEKLY"
    interval: int = 1
    days: tuple[int, ...] = ()
    monthly: str = "day"
    month_day: int = 1
    ordinal: int = 1
    weekday: int = 0

    @classmethod
    def for_start(cls, local_start: date) -> Builder:
        """What the builder opens on for a start: every week on its weekday, and the month
        choices on its day and its week (the last for a 5th)."""
        week = _week_of_month(local_start)
        return cls(
            days=(local_start.weekday(),),
            month_day=local_start.day,
            ordinal=-1 if week == 5 else week,
            weekday=local_start.weekday(),
        )

    @classmethod
    def from_rule(cls, rule: str, local_start: date) -> Builder | None:
        """The builder state that writes ``rule`` back, or None when the builder cannot say it.

        It cannot say several days of the month, several nth weekdays (an old Twice a month),
        a yearly rule on anything but the start's date, or a weekly rule with an ordinal.
        """
        parsed = RepeatRule.parse(rule)
        base = cls.for_start(local_start)
        if parsed.freq == "WEEKLY":
            if parsed.by_month or parsed.by_month_day or not parsed.by_day:
                return None
            if any(n is not None for n, _weekday in parsed.by_day):
                return None
            days = tuple(sorted(weekday for _n, weekday in parsed.by_day))
            return replace(base, freq="WEEKLY", interval=parsed.interval, days=days)
        if parsed.freq == "MONTHLY" and not parsed.by_month:
            monthly = replace(base, freq="MONTHLY", interval=parsed.interval)
            if len(parsed.by_month_day) == 1 and not parsed.by_day:
                return replace(monthly, monthly="day", month_day=parsed.by_month_day[0])
            if len(parsed.by_day) == 1 and not parsed.by_month_day and parsed.by_day[0][0] in dict(BUILDER_ORDINALS):
                ordinal, weekday = parsed.by_day[0]
                return replace(monthly, monthly="weekday", ordinal=cast(int, ordinal), weekday=weekday)
            return None
        if (
            parsed.freq == "YEARLY"
            and not parsed.by_day
            and parsed.by_month == (local_start.month,)
            and parsed.by_month_day == (local_start.day,)
        ):
            return replace(base, freq="YEARLY", interval=parsed.interval)
        return None

    def problem(self) -> str:
        """Why this state makes no rule, in the member's words, or ``""`` when it does."""
        if not 1 <= self.interval <= 99:
            return "Repeat every 1 to 99."
        if self.freq == "WEEKLY" and not self.days:
            return "Pick at least one day of the week."
        if self.freq == "MONTHLY" and self.monthly == "day" and not 1 <= self.month_day <= 31:
            return "Pick a day of the month from 1 to 31."
        return ""

    def rule(self, local_start: date) -> str:
        """The rule this state writes. Call only when :meth:`problem` is blank."""
        interval = "" if self.interval == 1 else f";INTERVAL={self.interval}"
        if self.freq == "WEEKLY":
            days = ",".join(WEEKDAY_CODES[day] for day in sorted(set(self.days)))
            return f"FREQ=WEEKLY{interval};BYDAY={days}"
        if self.freq == "MONTHLY":
            if self.monthly == "day":
                return f"FREQ=MONTHLY{interval};BYMONTHDAY={self.month_day}"
            return f"FREQ=MONTHLY{interval};BYDAY={self.ordinal}{WEEKDAY_CODES[self.weekday]}"
        return f"FREQ=YEARLY{interval};BYMONTH={local_start.month};BYMONTHDAY={local_start.day}"


def pick_for_rule(rule: str, local_start: date) -> Pick:
    """The Repeats value that shows a stored rule on reopening: its quick pick, else Custom
    when the builder can say it, else :attr:`Pick.CURRENT`."""
    if not rule:
        return Pick.NONE
    for value, _label, pick_rule in quick_picks(local_start):
        if pick_rule == rule:
            return value
    return Pick.CUSTOM if Builder.from_rule(rule, local_start) is not None else Pick.CURRENT


def rule_for_pick(pick: str, local_start: datetime, builder: Builder, current: str = "") -> tuple[str, str]:
    """The rule a posted Repeats value makes for a start, and why it makes none, as
    ``(rule, problem)``: one of the two is blank.

    A quick pick is rebuilt from the start, so it always fits it; Monthly on the nth and on the
    last stand in for each other when a moved start offers only the other. ``CURRENT`` keeps
    ``current``. Custom is the builder's rule, refused with the builder's reason, or when it
    never lands on a date at all (every 12 months on the 31st, from April).
    """
    if pick == Pick.NONE:
        return "", ""
    if pick == Pick.CURRENT:
        return current, ""
    if pick == Pick.CUSTOM:
        problem = builder.problem()
        if problem:
            return "", problem
        rule = builder.rule(local_start.date())
        if not next_starts(rule, local_start, local_start.date(), 1):
            return "", "This repeat never lands on a date. Pick another day or a shorter gap."
        return rule, ""
    offered = {value: rule for value, _label, rule in quick_picks(local_start.date())}
    if pick not in offered:
        pick = Pick.MONTHLY_LAST if pick == Pick.MONTHLY else Pick.MONTHLY
    return offered[Pick(pick)], ""


def _short(day: date) -> str:
    return f"{day:%a, %b} {day.day}"


def _misfit(rule: RepeatRule) -> str:
    """What a start the rule skips is not, for the note: 'a Monday or Thursday', 'the 15th',
    'the last Wednesday'."""
    if rule.freq == "WEEKLY":
        return f"a {_join([WEEKDAY_NAMES[weekday] for _n, weekday in rule.by_day], 'or')}"
    if rule.by_month_day and not rule.by_month:
        return f"the {_join([_ordinal(day) for day in rule.by_month_day], 'or')}"
    return rule._on_words()


@dataclass(frozen=True)
class Preview:
    """What the picker says under the Repeats select: the sentence, the next dates and, when
    the start is not one of the rule's dates, the note naming where the series begins."""

    sentence: str
    next_dates: tuple[str, ...] = ()
    note: str = ""


def preview(rule: str, local_start: datetime | None, today: date) -> Preview:
    """The picker's summary of a rule: its sentence, its next three dates from the start (or
    from today, for a start already past) and the note when the start is not one of them."""
    if not rule:
        return Preview(sentence="")
    parsed = RepeatRule.parse(rule)
    if local_start is None:
        return Preview(sentence=parsed.describe())
    upcoming = next_starts(rule, local_start, max(today, local_start.date()), 3)
    first = next_starts(rule, local_start, local_start.date(), 1)
    note = ""
    if first and first[0].date() != local_start.date():
        day = local_start.date()
        on = f"{day:%b} {day.day}" if parsed.by_month_day and not parsed.by_month else _short(day)
        note = f"{on} is not {_misfit(parsed)}, so the series starts {_short(first[0].date())}."
    return Preview(sentence=parsed.describe(), next_dates=tuple(_short(found.date()) for found in upcoming), note=note)


def first_fitting_start(rule: str, local_start: datetime) -> datetime:
    """The series' first start on or after the start's date: the start itself when it fits the
    rule, else the first date that does, at the start's wall-clock time.

    Raises:
        ValueError: When the rule has no date at all (a 31st of February, say).
    """
    found = next_starts(rule, local_start, local_start.date(), 1)
    if not found:
        raise ValueError(f"The repeat rule {rule!r} has no date.")
    return local_start if found[0].date() == local_start.date() else found[0]
