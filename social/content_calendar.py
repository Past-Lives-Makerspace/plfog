"""The Content Calendar's month grid (#1457, part 3): whole weeks, Monday first, as the portal's calendar draws them.

Pure date arithmetic over the cards the view hands in, so the specs need no database.
"""

from __future__ import annotations

import calendar
import datetime
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from social.cards import PostCard

#: The grid's column headings, Monday first, as ``hub.calendar_window`` has them.
WEEKDAY_HEADERS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class CalendarDay:
    """One square of the grid and the posts scheduled on it."""

    date: datetime.date
    in_month: bool
    is_today: bool
    cards: list[PostCard] = field(default_factory=list)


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

    def days(self, cards: list[PostCard], today: datetime.date) -> list[CalendarDay]:
        """Every square of the grid, each with the cards scheduled on its day, in the order given."""
        by_day: dict[datetime.date, list[PostCard]] = defaultdict(list)
        for card in cards:
            by_day[card.submission.scheduled_for].append(card)  # type: ignore[index]
        squares = []
        day = self.grid_first
        while day <= self.grid_last:
            squares.append(
                CalendarDay(date=day, in_month=day.month == self.first.month, is_today=day == today, cards=by_day[day])
            )
            day += datetime.timedelta(days=1)
        return squares
