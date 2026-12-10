"""The Content Calendar's month grid (#1457, part 3): whole weeks, Monday first, as the portal's calendar draws them.

Pure date arithmetic over the cards the view hands in, so the specs need no database.
"""

from __future__ import annotations

import calendar
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from social.cards import PostCard

#: The grid's column headings, Monday first, as ``hub.calendar_window`` has them.
WEEKDAY_HEADERS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _scheduled_for(card: PostCard) -> datetime.date | None:
    """A post card's day: the day it is scheduled for."""
    return card.submission.scheduled_for


@dataclass(frozen=True)
class CalendarDay:
    """One square of the grid and what falls on it: posts on the Content Calendar, class sessions on the Class Calendar."""

    date: datetime.date
    in_month: bool
    is_today: bool
    cards: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class Month:
    """The month on screen: its first day, the days the grid shows and its neighbours for the arrows."""

    first: datetime.date

    @classmethod
    def parse(cls, value: str | None, today: datetime.date) -> Month:
        """The month a ``?month=YYYY-MM`` names, or ``today``'s for a blank or malformed one."""
        try:
            year, month = (int(part) for part in (value or "").split("-"))
            return cls(datetime.date(year, month, 1))
        except ValueError:
            return cls(today.replace(day=1))

    @property
    def key(self) -> str:
        """``YYYY-MM``, the form ``?month=`` takes."""
        return self.first.strftime("%Y-%m")

    @property
    def previous(self) -> Month:
        return Month((self.first - datetime.timedelta(days=1)).replace(day=1))

    @property
    def next(self) -> Month:
        days = calendar.monthrange(self.first.year, self.first.month)[1]
        return Month(self.first + datetime.timedelta(days=days))

    @property
    def grid_first(self) -> datetime.date:
        """The Monday on or before the 1st, where the grid starts."""
        return self.first - datetime.timedelta(days=self.first.weekday())

    @property
    def grid_last(self) -> datetime.date:
        """The Sunday on or after the month's last day, where the grid ends."""
        last = self.next.first - datetime.timedelta(days=1)
        return last + datetime.timedelta(days=6 - last.weekday())

    def days(
        self,
        cards: list[PostCard] | list[Any],
        today: datetime.date,
        day_of: Callable[[Any], datetime.date | None] = _scheduled_for,
    ) -> list[CalendarDay]:
        """Every square of the grid, each with the cards on its day, in the order given.

        ``day_of`` names a card's day: a post's scheduled day by default; the Class Calendar
        passes a session's Portland day (``social.class_calendar``).
        """
        by_day: dict[datetime.date | None, list[Any]] = defaultdict(list)
        for card in cards:
            by_day[day_of(card)].append(card)
        squares = []
        day = self.grid_first
        while day <= self.grid_last:
            squares.append(
                CalendarDay(date=day, in_month=day.month == self.first.month, is_today=day == today, cards=by_day[day])
            )
            day += datetime.timedelta(days=1)
        return squares
