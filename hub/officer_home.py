"""Home's Guild Officers tab (#1359): the next Council Meeting, its notes and the officer's shortcuts.

Who gets the tab is ``hq.access.runs_hq`` (an admin, or an ACTIVE member who leads or staffs a guild, ADR 0004) by the
effective role, read on every request in ``hub.views.home_tabs``. ``hub.views.home`` calls :func:`officer_tab_context`
only for a viewer on the tab, so none of these queries run for anyone else.

- **Next Council Meeting** is the soonest Council Meeting still to come on the calendar members see (#1513): a
  published Guild Lead Meeting :class:`~membership.models.CommunityEvent` at its next date, or a General Calendar
  :class:`~membership.models.CalendarEvent` whose title names the Council, minus the Google echo of a pushed portal
  event (``hub.calendar_entries.pushed_uids``). A meeting is over once its end passes. Add to my calendar links the
  event's page and ``hub_event_ics``, or the synced entry's own Google link and ``hub_calendar_entry_ics``.
- **Council Meeting Notes** are ``GuildMeetingNote.objects.council()``, newest meeting first: the first
  :data:`NOTES_ON_HOME` here, every one on ``hub_council_notes``.
- **The guild dashboard** under the council band is ``hub.officer_dashboard`` (#1514): the guild switcher, the period,
  the four tiles and the guild's Shortcuts, built here into the same context.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.urls import reverse
from django.utils import timezone

from hub.officer_dashboard import officer_dashboard_context
from membership.models import CalendarEvent, CommunityEvent, GuildMeetingNote

if TYPE_CHECKING:
    from collections.abc import Iterator

    from membership.models import CalendarEventQuerySet, CommunityEventQuerySet
    from datetime import date, datetime, time

    from django.http import HttpRequest

#: How many council notes the tab shows before "All council notes (N)".
NOTES_ON_HOME = 3

#: The word a General Calendar entry's title carries to be a Council Meeting (#1513): the synced feed has no kind.
COUNCIL = "council"

#: How far ahead a Guild Lead Meeting is read for its next date: ten years, as far as an event page link reaches
#: (``hub.forms.EventDateForm``), so a meeting put in early still shows.
_SERIES_HORIZON = timedelta(days=3660)


@dataclass(frozen=True)
class NextCouncilMeeting:
    """When the next Council Meeting is, as a moment and as words, and its Add to my calendar links.

    ``title``, ``end`` (None for an all day entry), ``location`` (blank when the calendar names none) and ``day`` (the
    local date the calendar draws it on) are what the council reminders say about it (#1737,
    ``membership.council_reminders``).
    """

    start: datetime
    when: str
    google_event_url: str
    ics_url: str
    title: str = "Council Meeting"
    end: datetime | None = None
    location: str = ""
    day: date | None = None


def _clock(moment: time, *, meridiem: bool = True) -> str:
    hour = moment.hour % 12 or 12
    text = f"{hour}:{moment.minute:02d}"
    return f"{text} {'am' if moment.hour < 12 else 'pm'}" if meridiem else text


def clock_range(start: time, end: time | None) -> str:
    """ "6:30 to 8:00 pm", "11:30 am to 1:00 pm", or "6:30 pm" with no end; never a dash."""
    if end is None:
        return _clock(start)
    same_half = (start.hour < 12) == (end.hour < 12)
    return f"{_clock(start, meridiem=not same_half)} to {_clock(end)}"


def when_label(day: date, start: time | None, end: time | None) -> str:
    """ "Thursday, December 17 · 6:30 to 8:00 pm", or the date alone for an all day entry."""
    label = f"{day:%A, %B} {day.day}"
    if start is None:
        return label
    return f"{label} · {clock_range(start, end)}"


def _when(start: datetime, end: datetime) -> str:
    """:func:`when_label` for a timed meeting, in the makerspace's local time."""
    local_start = timezone.localtime(start)
    return when_label(local_start.date(), local_start.time(), timezone.localtime(end).time())


def _portal_meeting(event: CommunityEvent, start: datetime) -> NextCouncilMeeting:
    """One Guild Lead Meeting date as a Council Meeting; ``event.area`` should be selected with it."""
    from hub.calendar_entries import google_calendar_event_url

    end = start + (event.ends_at - event.starts_at)
    return NextCouncilMeeting(
        start=start,
        when=_when(start, end),
        google_event_url=google_calendar_event_url(event, start, event.public_url_on(start)),
        ics_url=reverse("hub_event_ics", args=[event.pk]) + event.date_query(start),
        title=event.title,
        end=end,
        location=event.location or (event.area.name if event.area is not None else ""),
        day=timezone.localdate(start),
    )


def _synced_meeting(entry: CalendarEvent) -> NextCouncilMeeting:
    """One General Calendar entry as a Council Meeting, on the day the calendar draws it (``calendar_day``)."""
    from hub.calendar_entries import calendar_day, google_calendar_entry_url

    day = calendar_day(entry)
    return NextCouncilMeeting(
        start=entry.start_dt,
        when=when_label(day, None, None) if entry.all_day else _when(entry.start_dt, entry.end_dt),
        google_event_url=google_calendar_entry_url(entry),
        ics_url=reverse("hub_calendar_entry_ics", args=[entry.pk]),
        title=entry.title,
        end=None if entry.all_day else entry.end_dt,
        location=entry.location,
        day=day,
    )


def _lead_meetings() -> CommunityEventQuerySet:
    """Published Guild Lead Meeting events, each with its area."""
    return CommunityEvent.objects.published().filter(event_type=CommunityEvent.EventType.LEAD_MEETING)


def _council_entries() -> CalendarEventQuerySet:
    """General Calendar entries naming the Council, minus the Google echo of a pushed portal event."""
    from hub.calendar_entries import pushed_uids

    return CalendarEvent.objects.filter(source=CalendarEvent.Source.GENERAL, title__icontains=COUNCIL).exclude(
        uid__in=pushed_uids()
    )


def _portal_council_meetings(now: datetime) -> Iterator[NextCouncilMeeting]:
    """Each published Guild Lead Meeting event at its next date still to come; one that has ended yields nothing."""
    # From yesterday, so a meeting running past midnight is still on until its end passes.
    frm = timezone.localdate(now) - timedelta(days=1)
    for event in _lead_meetings().upcoming().with_skips().select_related("area"):
        duration = event.ends_at - event.starts_at
        for start in event.occurrences_in(frm, frm + _SERIES_HORIZON):
            if start + duration >= now:
                yield _portal_meeting(event, start)
                break


def _synced_council_meeting() -> NextCouncilMeeting | None:
    """The soonest General Calendar entry naming the Council still to come, minus the Google echo of a portal event."""
    entry = _council_entries().filter(end_dt__gte=timezone.now()).order_by("start_dt").first()
    return _synced_meeting(entry) if entry is not None else None


def council_meetings_on(frm: date, to: date) -> list[NextCouncilMeeting]:
    """Every Council Meeting on a local day in ``[frm, to]``, from both sources, ended or not, soonest first (#1737).

    The council reminders read this rather than :func:`next_council_meeting`, so a reminder due before the next
    meeting for a later one, or after a meeting has ended, still finds its meeting.
    """
    from hub.calendar_entries import calendar_day

    meetings = [
        _portal_meeting(event, start)
        for event in _lead_meetings().candidates_for_window(frm, to).with_skips().select_related("area")
        for start in event.occurrences_in(frm, to)
    ]
    # The date lookup reads local time, and an all day entry stored at UTC midnight draws on the day it names, so
    # widen by a day and keep the entries whose calendar day is in range.
    entries = _council_entries().filter(
        start_dt__date__gte=frm - timedelta(days=1), start_dt__date__lte=to + timedelta(days=1)
    )
    meetings += [_synced_meeting(entry) for entry in entries if frm <= calendar_day(entry) <= to]
    return sorted(meetings, key=lambda meeting: meeting.start)


def next_council_meeting() -> NextCouncilMeeting | None:
    """The soonest Council Meeting still to come on the calendar members see, or None (#1513).

    A guild's own meeting and a General Calendar entry that does not name the Council are never it.
    """
    candidates = list(_portal_council_meetings(timezone.now()))
    synced = _synced_council_meeting()
    if synced is not None:
        candidates.append(synced)
    return min(candidates, key=lambda meeting: meeting.start, default=None)


def officer_tab_context(request: HttpRequest, greeting: str) -> dict[str, Any]:
    """What ``templates/hub/partials/_home_officers.html`` draws: the council band, then the guild dashboard (#1514)."""
    from hub.view_as import has_council_secretary_access

    now = timezone.now()
    notes = GuildMeetingNote.objects.council()
    shown = list(notes.select_related("created_by__member").prefetch_related("attachments")[:NOTES_ON_HOME])
    total = len(shown) if len(shown) < NOTES_ON_HOME else notes.count()
    return {
        "officer_greeting": greeting,
        "next_council_meeting": next_council_meeting(),
        "council_reminders_access": has_council_secretary_access(request),
        "council_notes": shown,
        "council_notes_total": total,
        "council_notes_more": total > len(shown),
        "council_notes_newest": shown[0].meeting_date if shown else None,
        **officer_dashboard_context(request, now),
    }
