"""When a class post goes up, and how its boost runs (#1457; Morlock, 2026-12-04).

The rules the Social Media team schedules by, in one place, so the import, the calendar's
suggestions and a manager's judgement all start from the same numbers. Every number is a constant
here; change one and every new plan follows. A manager can still move any single post or change
its boost on its post page.

- A single-class post goes up ``SINGLE_CLASS_LEAD_DAYS`` before the class starts and is boosted at
  ``SINGLE_CLASS_BOOST_CENTS_PER_DAY`` from that day until registration closes. A class sold in
  more than one run (Jan 9–10 or Jan 23–24) is counted from its first run's start, and boosted
  until its last run's registration closes, so both runs are promoted.
- A boost stops when nobody can sign up any more (Morlock, 2026-12-04): its last day is the last day
  registration is open past noon (``last_boost_day``). Each class sets its own cutoff (48, 36 or 24
  hours, or none), so the post carries the real closing time; a class with no cutoff takes
  sign-ups to the start and is boosted to the day before it.
- Every class with a seat left is boosted, down to the last one: one or two sign-ups can be what
  makes a class run (Morlock, 2026-12-05). Only a full class is posted unboosted (``worth_boosting``).
- A class run on single days again and again gets a post every ``REPEAT_EVERY_DAYS`` while a date is
  still ahead (#1551), each boosted only until the next goes up (``repeat_plan``).
- The monthly catalog goes up ``CATALOG_LEAD_DAYS`` before the 1st and is boosted at
  ``CATALOG_BOOST_CENTS_PER_DAY`` until the month's last class worth boosting closes registration,
  and never past the day before the next month's catalog goes up, so two catalogs never compete.

Pure date arithmetic: no models, so the specs need no database.
"""

from __future__ import annotations

import calendar
import datetime
from collections.abc import Iterable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

#: The calendar the rules count days in. A closing time stored in UTC is converted here first: a
#: class closing at 10 PM Pacific closes on the next day in UTC.
PACIFIC = ZoneInfo("America/Los_Angeles")

SINGLE_CLASS_LEAD_DAYS = 10
#: A class run on single days, again and again, gets a post this often while a date is still ahead (#1551).
REPEAT_EVERY_DAYS = 14
SINGLE_CLASS_BOOST_CENTS_PER_DAY = 150

CATALOG_LEAD_DAYS = 7
#: (month, day) the catalog never goes up on, besides weekends: Christmas Eve and Day, New Year's Eve and Day.
CATALOG_SKIP_DAYS = frozenset({(12, 24), (12, 25), (12, 31), (1, 1)})
#: The catalog advertises every class for the month, so it gets a little more per day than one class
#: (Morlock left this open; $2.00 a day, about $76 for a 31-day month with its week of lead).
CATALOG_BOOST_CENTS_PER_DAY = 200

#: The most posts one day holds; the Content Calendar draws this many slots a day (Morlock, 2026-12-05).
MAX_POSTS_PER_DAY = 2

#: How many days later a planned post may go to get a day to itself, before it shares its own day.
#: Short, because a later post has fewer days to sell the class.
SHARE_LOOK_AHEAD_DAYS = 2

#: Registration closing before noon leaves too little of that day to be worth paying for.
BOOST_LAST_DAY_CUTOFF = datetime.time(12, 0)

#: Fewer seats than this left: post it, don't boost it. Was 2 (2026-12-04: Sushi with one seat left);
#: Morlock reversed it 2026-12-05, since the last seats can make a class, so only a full class goes unboosted.
MIN_OPEN_SEATS_TO_BOOST = 1


@dataclass(frozen=True)
class PostPlan:
    """The day a post goes up, and its boost: first and last day (inclusive) and total budget."""

    post_on: datetime.date
    boost_starts_on: datetime.date
    boost_ends_on: datetime.date
    boost_budget_cents: int

    @property
    def boost_days(self) -> int:
        return (self.boost_ends_on - self.boost_starts_on).days + 1

    @property
    def cents_per_day(self) -> int:
        """The daily spend, rounded to the cent."""
        return round(self.boost_budget_cents / self.boost_days)


def _plan(post_on: datetime.date, boost_ends_on: datetime.date, cents_per_day: int) -> PostPlan:
    ends = max(boost_ends_on, post_on)
    days = (ends - post_on).days + 1
    return PostPlan(
        post_on=post_on, boost_starts_on=post_on, boost_ends_on=ends, boost_budget_cents=days * cents_per_day
    )


def last_boost_day(registration_closes_at: datetime.datetime) -> datetime.date:
    """The last day worth boosting for: the day registration closes if it closes at noon or later, else the day before.

    A naive time is taken as Pacific; an aware one (the database's UTC) is converted to Pacific first.
    """
    closes = registration_closes_at
    if closes.tzinfo is not None:
        closes = closes.astimezone(PACIFIC)
    day = closes.date()
    return day if closes.time() >= BOOST_LAST_DAY_CUTOFF else day - datetime.timedelta(days=1)


def worth_boosting(open_seats: int | None) -> bool:
    """Whether a class with ``open_seats`` left should be boosted; ``None`` (not known) is boosted."""
    return open_seats is None or open_seats >= MIN_OPEN_SEATS_TO_BOOST


def single_class_plan(
    first_starts_on: datetime.date,
    last_starts_on: datetime.date | None = None,
    registration_closes_at: datetime.datetime | None = None,
) -> PostPlan:
    """A single-class post: up ``SINGLE_CLASS_LEAD_DAYS`` before the first run, boosted until registration closes.

    Args:
        first_starts_on: The day the class's first run begins.
        last_starts_on: The day its last run begins, for a class sold in several runs; ``None`` for one run.
        registration_closes_at: When registration for the last run closes; ``None`` for a class that
            takes sign-ups to the start, which is boosted to the day before it.

    Raises:
        ValueError: The last run starts before the first.
    """
    last = last_starts_on or first_starts_on
    if last < first_starts_on:
        raise ValueError("A class's last run can't start before its first.")
    post_on = first_starts_on - datetime.timedelta(days=SINGLE_CLASS_LEAD_DAYS)
    ends = last - datetime.timedelta(days=1)
    if registration_closes_at is not None:
        ends = min(ends, last_boost_day(registration_closes_at))
    return _plan(post_on, ends, SINGLE_CLASS_BOOST_CENTS_PER_DAY)


def repeat_post_days(anchor: datetime.date, last_date: datetime.date) -> list[datetime.date]:
    """The post days of a class run on single days (#1551): ``SINGLE_CLASS_LEAD_DAYS`` before its first date
    ``anchor``, then every ``REPEAT_EVERY_DAYS``, while a date up to ``last_date`` is still ahead of the day.

    Counted from the class's first date ever, so the days stay put as its dates pass.
    """
    days = []
    day = anchor - datetime.timedelta(days=SINGLE_CLASS_LEAD_DAYS)
    while day < last_date:
        days.append(day)
        day += datetime.timedelta(days=REPEAT_EVERY_DAYS)
    return days


def repeat_plan(
    post_on: datetime.date, last_starts_on: datetime.date, registration_closes_at: datetime.datetime | None = None
) -> PostPlan:
    """One post of a class run on single days: up on ``post_on``, boosted until the next one goes up (its
    ``REPEAT_EVERY_DAYS`` window), the day before its last date, or the day registration closes, whichever
    comes first, so two posts for one class never boost at once.
    """
    ends = min(post_on + datetime.timedelta(days=REPEAT_EVERY_DAYS - 1), last_starts_on - datetime.timedelta(days=1))
    if registration_closes_at is not None:
        ends = min(ends, last_boost_day(registration_closes_at))
    return _plan(post_on, ends, SINGLE_CLASS_BOOST_CENTS_PER_DAY)


def catalog_post_day(year: int, month: int) -> datetime.date:
    """The day the catalog for ``year``/``month`` goes up, the same day as the catalog email (MARKETING, 2026-12-13).

    ``CATALOG_LEAD_DAYS`` before the 1st, stepped back a day at a time past weekends and
    :data:`CATALOG_SKIP_DAYS`: January's lands on Wed Dec 23, not on Christmas.
    """
    day = datetime.date(year, month, 1) - datetime.timedelta(days=CATALOG_LEAD_DAYS)
    while day.weekday() >= 5 or (day.month, day.day) in CATALOG_SKIP_DAYS:
        day -= datetime.timedelta(days=1)
    return day


def catalog_plan(year: int, month: int, last_class_closes_at: datetime.datetime | None = None) -> PostPlan:
    """The monthly catalog for ``year``/``month``: up about a week before the 1st (:func:`catalog_post_day`), boosted until its classes close.

    Args:
        year: The catalog's year.
        month: The catalog's month.
        last_class_closes_at: When registration closes for the month's last class worth boosting;
            ``None`` when not known, which boosts to the month's end.

    The boost never runs past the day before the next month's catalog goes up.
    """
    month_end = datetime.date(year, month, calendar.monthrange(year, month)[1])
    nxt = month_end + datetime.timedelta(days=1)
    ends = min(month_end, catalog_post_day(nxt.year, nxt.month) - datetime.timedelta(days=1))
    if last_class_closes_at is not None:
        ends = min(ends, last_boost_day(last_class_closes_at))
    return _plan(catalog_post_day(year, month), ends, CATALOG_BOOST_CENTS_PER_DAY)


def replan(post_on: datetime.date, ideal: PostPlan) -> PostPlan:
    """The same boost budget as ``ideal``, run from ``post_on`` to the ideal's last day (Morlock, 2026-12-04).

    A post moved later than its rule's day gets the same money over fewer days, so more per day; one
    moved earlier spreads it thinner. The boost never ends before the day the post goes up.
    """
    ends = max(ideal.boost_ends_on, post_on)
    return PostPlan(
        post_on=post_on, boost_starts_on=post_on, boost_ends_on=ends, boost_budget_cents=ideal.boost_budget_cents
    )


#: The hour to post on each weekday (Monday is 0), Pacific time: noon every day, from @pastlivesmakerspace's
#: own Instagram Insights (Morlock, 2026-12-05). Followers online, last 30 days (Nov 5 – Dec 4, 2026,
#: 14,252 followers), peak in the 12 PM block on six days and tie it on Saturday (9 AM 4,755, 12 PM 4,751);
#: 9 AM – 9 PM is a plateau and the 9 PM block drops ~25%. Days differ by only ~3% (Monday highest,
#: Saturday lowest), so the hour matters and the weekday barely does. The full table, read from the
#: Professional dashboard's Most active times, is plm's org/marketing/instagram-active-times-2026-12-05.md.
#: Replaced the general studies (Buffer 2024-2025, Sprout Social 2025-2026), whose evening picks sat on
#: our drop-off. Re-read it every few months; it is presence, not results.
BEST_POST_TIMES: dict[int, datetime.time] = {day: datetime.time(12, 0) for day in range(7)}


def best_post_time(day: datetime.date) -> datetime.time:
    """When to post on ``day``, Pacific time, by :data:`BEST_POST_TIMES`."""
    return BEST_POST_TIMES[day.weekday()]


#: Every kind of boost shares one monthly budget (Morlock, 2026-12-04): classes, catalogs, rescue
#: posts, memberships, tours and events. The number itself is the team's to change, on the Settings
#: tab (``social.models.SocialSettings``); this is only the starting value.
DEFAULT_MONTHLY_BOOST_BUDGET_CENTS = 40000


def boost_spend_in_month(boosts: Iterable[tuple[int, datetime.date, datetime.date]], year: int, month: int) -> int:
    """The cents ``boosts`` spend in ``year``/``month``, each boost's budget spread evenly over its days.

    A boost from Dec 25 to Jan 24 spends 7 of its 31 days' share in December and 24 in January,
    which is what the ad account bills each month.

    Args:
        boosts: ``(budget_cents, first_day, last_day)`` for each boost, both days inclusive.
        year: The month's year.
        month: The month.
    """
    first = datetime.date(year, month, 1)
    last = datetime.date(year, month, calendar.monthrange(year, month)[1])
    total = 0.0
    for cents, starts, ends in boosts:
        overlap = (min(ends, last) - max(starts, first)).days + 1
        if overlap > 0:
            total += cents * overlap / ((ends - starts).days + 1)
    return round(total)


@dataclass(frozen=True)
class Rule:
    """One rule as the Settings tab shows it: a name and a plain-English sentence."""

    name: str
    text: str


def _dollars(cents: int) -> str:
    return f"${cents / 100:.2f}"


def rules() -> list[Rule]:
    """The rules above in plain English, built from the same numbers the calendar uses, so the page can't drift."""
    return [
        Rule(
            "When a class post goes up",
            f"{SINGLE_CLASS_LEAD_DAYS} days before the class's first date. A post whose day has passed goes up today.",
        ),
        Rule(
            "How a class is boosted",
            f"{_dollars(SINGLE_CLASS_BOOST_CENTS_PER_DAY)} a day from the day it goes up. A post that goes up late "
            "keeps the same total budget, spent over the days left.",
        ),
        Rule(
            "When a boost stops",
            "On the last day registration is open past noon. Each class sets its own cutoff (48, 36 or 24 hours "
            "before, or none); a class with no cutoff is boosted until the day before it starts.",
        ),
        Rule(
            "Full classes",
            "A class is boosted while it has a seat left, down to the last seats: one or two sign-ups can be "
            "what makes a class run. A full class is still posted, to show it filled, but not boosted.",
        ),
        Rule(
            "The monthly catalog",
            f"Goes up {CATALOG_LEAD_DAYS} days before the 1st, boosted at {_dollars(CATALOG_BOOST_CENTS_PER_DAY)} "
            "a day until the month's last class worth boosting closes registration, and never past the day before "
            "next month's catalog goes up.",
        ),
        Rule(
            "One post a day, two at most",
            "One post a day is the aim. A day may hold a second when it has to, and the calendar refuses a third. "
            "Two posts on one day compete for the same followers' feeds, and two boosts aimed at the same "
            "audience bid against each other, so a shared day should pair posts that won't compete: not two "
            "boosted classes for the same crowd.",
        ),
        Rule(
            "The monthly budget",
            "Every kind of boost counts against it: classes, catalogs, rescue posts, memberships, tours and events. "
            "A boost that crosses into the next month counts each day in the month it is spent.",
        ),
    ]


WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def post_times() -> list[tuple[str, datetime.time]]:
    """Each weekday's researched best posting time, Monday first, for the Settings tab."""
    return [(WEEKDAY_NAMES[day], BEST_POST_TIMES[day]) for day in range(7)]
