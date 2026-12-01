"""How Priority Hours (#1393) read to guides: My Hours' note, the Calendar's bands and Give Tours' point.

Felix wanted the windows shown openly, not only on the admins' Settings tab. Every word here is
built from :class:`~tours.models.TourPriorityHours` rows, so nothing names a guide in code. A
guide's windows are grouped by their times: Monday and Tuesday, both 10:00 to 16:00, read as
"Mondays and Tuesdays, 10 AM to 4 PM".
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import time
from typing import TYPE_CHECKING

from django.db.models import Q
from django.utils import timezone

from hours.edit import and_list
from tours.models import TourHours, TourPriorityHours

if TYPE_CHECKING:
    from membership.models import Member

WEEKDAY_PLURALS = ("Mondays", "Tuesdays", "Wednesdays", "Thursdays", "Fridays", "Saturdays", "Sundays")

#: A guide's pronouns (their profile's first word, "he/him" -> "he") to "<subject> is" and the object;
#: anything else, or none, is "they".
_PRONOUNS: dict[str, tuple[str, str]] = {"he": ("he's", "him"), "she": ("she's", "her")}
_THEY = ("they're", "them")


def plain_clock(moment: time) -> str:
    """``10 AM``, ``4:30 PM``: a time as a sentence says it."""
    hour = moment.hour % 12 or 12
    minutes = f":{moment.minute:02d}" if moment.minute else ""
    return f"{hour}{minutes} {'AM' if moment.hour < 12 else 'PM'}"


def when_phrase(windows: Iterable[TourPriorityHours]) -> str:
    """``Mondays and Tuesdays, 10 AM to 4 PM``: one guide's windows, days grouped by matching times.

    Groups keep week order (the first day of each), joined by a semicolon:
    ``Mondays, 10 AM to 4 PM; Fridays, 1 PM to 3 PM``.
    """
    groups: dict[tuple[time, time], list[int]] = {}
    for window in sorted(windows, key=lambda row: (row.weekday, row.start_time, row.end_time)):
        days = groups.setdefault((window.start_time, window.end_time), [])
        if window.weekday not in days:
            days.append(window.weekday)
    return "; ".join(
        f"{and_list([WEEKDAY_PLURALS[day] for day in days])}, {plain_clock(start)} to {plain_clock(end)}"
        for (start, end), days in groups.items()
    )


def pronouns(guide: Member) -> tuple[str, str]:
    first = guide.pronouns.strip().lower().split("/")[0].strip()
    return _PRONOUNS.get(first, _THEY)


def sentence(guide: Member, windows: list[TourPriorityHours], *, you: bool = False) -> str:
    """The whole note for one guide's windows.

    ``Morlock has priority Mondays and Tuesdays, 10 AM to 4 PM: when he's free, tour bookings in
    those hours go to him.`` With ``you`` (the guide reading their own My Hours), ``You have
    priority ...: when you're free, tour bookings in those hours go to you.``
    """
    when = when_phrase(windows)
    if you:
        return f"You have priority {when}: when you're free, tour bookings in those hours go to you."
    subject, obj = pronouns(guide)
    return f"{guide.display_name} has priority {when}: when {subject} free, tour bookings in those hours go to {obj}."


def _by_guide(windows: Iterable[TourPriorityHours]) -> dict[int, list[TourPriorityHours]]:
    grouped: dict[int, list[TourPriorityHours]] = {}
    for window in windows:
        grouped.setdefault(window.guide_id, []).append(window)
    return grouped


def all_windows() -> list[TourPriorityHours]:
    """Every row, each with its guide, in week order. One query."""
    return list(TourPriorityHours.objects.in_week_order().select_related("guide"))


def _touches(window: TourPriorityHours, hours: list[TourHours]) -> bool:
    """Whether one of ``hours`` overlaps ``window`` on its weekday (a start at the other's end does not)."""
    return any(
        row.weekday == window.weekday and row.start_time < window.end_time and window.start_time < row.end_time
        for row in hours
    )


@dataclass(frozen=True)
class PriorityNote:
    """One line of My Hours' Priority Hours note: whose windows, and the sentence."""

    guide_id: int
    is_own: bool
    text: str


def my_hours_notes(member: Member, *, is_self: bool) -> list[PriorityNote]:
    """The Priority Hours My Hours shows ``member`` (#1393): their own, then any other guide's they share time with.

    Another guide's windows show when one of them overlaps ``member``'s tour hours (weekly, or
    dated from today) on its weekday; then every window of that guide's is named, so the note
    reads as the whole of their Priority Hours (Felix's "Mondays and Tuesdays"). ``member``'s own windows all
    show, as "You have priority ..." on their own page and by name when an admin opens it. Two
    queries at most: the windows, then ``member``'s tour hours only when another guide has any.
    """
    windows = _by_guide(all_windows())
    notes: list[PriorityNote] = []
    own = windows.pop(member.pk, [])
    if own:
        notes.append(PriorityNote(member.pk, True, sentence(member, own, you=is_self)))
    if not windows:
        return notes
    hours = list(
        TourHours.objects.filter(guide=member).filter(Q(date__isnull=True) | Q(date__gte=timezone.localdate()))
    )
    shared = [
        PriorityNote(guide_id, False, sentence(rows[0].guide, rows))
        for guide_id, rows in windows.items()
        if any(_touches(window, hours) for window in rows)
    ]
    return notes + sorted(shared, key=lambda note: note.text.casefold())


def tutorial_point() -> str | None:
    """Give Tours' Priority Hours point (#1393), naming the windows set now; None when there are none. One query."""
    windows = _by_guide(all_windows())
    if not windows:
        return None
    named = " ".join(sentence(rows[0].guide, rows) for rows in windows.values())
    return f"Priority Hours, set by admins: {named} Outside them, a time nobody has booked goes to the guide with the fewest upcoming tours."
