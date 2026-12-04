"""When a class post goes up, and how its boost runs (#1457; Morlock, 2026-12-04).

The rules the Social Media team schedules by, in one place, so the import, the calendar's
suggestions and a manager's judgement all start from the same numbers. Every number is a constant
here; change one and every new plan follows. A manager can still move any single post or change
its boost on its post page.

- A single-class post goes up ``SINGLE_CLASS_LEAD_DAYS`` before the class starts and is boosted at
  ``SINGLE_CLASS_BOOST_CENTS_PER_DAY`` from that day until the day before the class. A class sold in
  more than one run (Jan 9–10 or Jan 23–24) is counted from its first run's start, and boosted
  until the day before its last run starts, so both runs are promoted.
- The monthly catalog goes up ``CATALOG_LEAD_DAYS`` before the 1st and is boosted at
  ``CATALOG_BOOST_CENTS_PER_DAY`` through the month's last day.

Pure date arithmetic: no models, so the specs need no database.
"""

from __future__ import annotations

import calendar
import datetime
from dataclasses import dataclass

SINGLE_CLASS_LEAD_DAYS = 10
SINGLE_CLASS_BOOST_CENTS_PER_DAY = 150

CATALOG_LEAD_DAYS = 7
#: The catalog advertises every class for the month, so it gets a little more per day than one class
#: (Morlock left this open; $2.00 a day, about $76 for a 31-day month with its week of lead).
CATALOG_BOOST_CENTS_PER_DAY = 200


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


def single_class_plan(first_starts_on: datetime.date, last_starts_on: datetime.date | None = None) -> PostPlan:
    """A single-class post: up ``SINGLE_CLASS_LEAD_DAYS`` before the first run, boosted to the eve of the last.

    Args:
        first_starts_on: The day the class's first run begins.
        last_starts_on: The day its last run begins, for a class sold in several runs; ``None`` for one run.

    Raises:
        ValueError: The last run starts before the first.
    """
    last = last_starts_on or first_starts_on
    if last < first_starts_on:
        raise ValueError("A class's last run can't start before its first.")
    post_on = first_starts_on - datetime.timedelta(days=SINGLE_CLASS_LEAD_DAYS)
    return _plan(post_on, last - datetime.timedelta(days=1), SINGLE_CLASS_BOOST_CENTS_PER_DAY)


def catalog_plan(year: int, month: int) -> PostPlan:
    """The monthly catalog for ``year``/``month``: up ``CATALOG_LEAD_DAYS`` before the 1st, boosted through the month."""
    first = datetime.date(year, month, 1)
    last = datetime.date(year, month, calendar.monthrange(year, month)[1])
    return _plan(first - datetime.timedelta(days=CATALOG_LEAD_DAYS), last, CATALOG_BOOST_CENTS_PER_DAY)


def replan(post_on: datetime.date, ideal: PostPlan) -> PostPlan:
    """The same boost budget as ``ideal``, run from ``post_on`` to the ideal's last day (Morlock, 2026-12-04).

    A post moved later than its rule's day gets the same money over fewer days, so more per day; one
    moved earlier spreads it thinner. The boost never ends before the day the post goes up.
    """
    ends = max(ideal.boost_ends_on, post_on)
    return PostPlan(
        post_on=post_on, boost_starts_on=post_on, boost_ends_on=ends, boost_budget_cents=ideal.boost_budget_cents
    )


#: The hour to post on each weekday (Monday is 0), Pacific time, from two large studies of Instagram
#: engagement, both in the account's local time (checked 2026-12-04): Buffer, 9.6M posts, 2024-2025
#: (buffer.com/resources/when-is-the-best-time-to-post-on-instagram), and Sprout Social, ~2B
#: engagements, Nov 2025-Feb 2026 (sproutsocial.com/insights/best-times-to-post-on-instagram).
#: Where they agree, their shared slot; where they differ, Buffer's larger sample. Wednesday and
#: Thursday are the strongest days, Friday and Saturday the weakest. Replace these with Past Lives'
#: own Instagram Insights once a few months of posts show when its followers are on.
BEST_POST_TIMES: dict[int, datetime.time] = {
    0: datetime.time(19, 0),  # Monday: Buffer's top Monday slot
    1: datetime.time(17, 0),  # Tuesday: inside both studies' windows (Buffer 3-7 PM, Sprout 1-7 PM)
    2: datetime.time(12, 0),  # Wednesday: both agree, noon
    3: datetime.time(9, 0),  # Thursday: Buffer's best slot of the week
    4: datetime.time(21, 0),  # Friday: weak day; evening is least bad
    5: datetime.time(21, 0),  # Saturday: weak day; late evening
    6: datetime.time(21, 0),  # Sunday: Buffer's Sunday peak
}


def best_post_time(day: datetime.date) -> datetime.time:
    """When to post on ``day``, Pacific time, by :data:`BEST_POST_TIMES`."""
    return BEST_POST_TIMES[day.weekday()]
