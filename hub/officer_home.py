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
- **Officer Shortcuts**: each guild the viewer leads or staffs, the open HQ while one is open, the orientation requests
  waiting on them (``orientation_bookings.needs_reply_count``) and the Running a Guild help category.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.urls import reverse
from django.utils import timezone

from hq.access import viewer_member
from membership.models import CalendarEvent, CommunityEvent, GuildMeetingNote

if TYPE_CHECKING:
    from collections.abc import Iterator
    from datetime import date, datetime, time

    from django.http import HttpRequest

    from membership.models import Member

#: How many council notes the tab shows before "All council notes (N)".
NOTES_ON_HOME = 3

#: The Help Center category the Running a Guild shortcut opens (``membership/help_content.py``).
RUNNING_A_GUILD = "running-a-guild"

#: The word a General Calendar entry's title carries to be a Council Meeting (#1513): the synced feed has no kind.
COUNCIL = "council"

#: How far ahead a Guild Lead Meeting is read for its next date: ten years, as far as an event page link reaches
#: (``hub.forms.EventDateForm``), so a meeting put in early still shows.
_SERIES_HORIZON = timedelta(days=3660)


@dataclass(frozen=True)
class NextCouncilMeeting:
    """When the next Council Meeting is, as a moment and as words, and its Add to my calendar links."""

    start: datetime
    when: str
    google_event_url: str
    ics_url: str


@dataclass(frozen=True)
class Shortcut:
    """One Officer Shortcuts tile: what it opens, the line under it and a key for specs."""

    key: str
    label: str
    hint: str
    url: str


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


def _portal_council_meetings(now: datetime) -> Iterator[NextCouncilMeeting]:
    """Each published Guild Lead Meeting event at its next date still to come; one that has ended yields nothing."""
    from hub.calendar_entries import google_calendar_event_url

    # From yesterday, so a meeting running past midnight is still on until its end passes.
    frm = timezone.localdate(now) - timedelta(days=1)
    lead_meetings = CommunityEvent.objects.published().upcoming()
    for event in lead_meetings.filter(event_type=CommunityEvent.EventType.LEAD_MEETING):
        duration = event.ends_at - event.starts_at
        for start in event.occurrences_in(frm, frm + _SERIES_HORIZON):
            if start + duration >= now:
                yield NextCouncilMeeting(
                    start=start,
                    when=_when(start, start + duration),
                    google_event_url=google_calendar_event_url(event, start, event.public_url_on(start)),
                    ics_url=reverse("hub_event_ics", args=[event.pk]) + event.date_query(start),
                )
                break


def _synced_council_meeting() -> NextCouncilMeeting | None:
    """The soonest General Calendar entry naming the Council still to come, minus the Google echo of a portal event."""
    from hub.calendar_entries import calendar_day, google_calendar_entry_url, pushed_uids

    entry = (
        CalendarEvent.objects.upcoming()
        .filter(source=CalendarEvent.Source.GENERAL, title__icontains=COUNCIL)
        .exclude(uid__in=pushed_uids())
        .order_by("start_dt")
        .first()
    )
    if entry is None:
        return None
    when = when_label(calendar_day(entry), None, None) if entry.all_day else _when(entry.start_dt, entry.end_dt)
    return NextCouncilMeeting(
        start=entry.start_dt,
        when=when,
        google_event_url=google_calendar_entry_url(entry),
        ics_url=reverse("hub_calendar_entry_ics", args=[entry.pk]),
    )


def next_council_meeting() -> NextCouncilMeeting | None:
    """The soonest Council Meeting still to come on the calendar members see, or None (#1513).

    A guild's own meeting and a General Calendar entry that does not name the Council are never it.
    """
    candidates = list(_portal_council_meetings(timezone.now()))
    synced = _synced_council_meeting()
    if synced is not None:
        candidates.append(synced)
    return min(candidates, key=lambda meeting: meeting.start, default=None)


def officer_shortcuts(request: HttpRequest, member: Member | None) -> list[Shortcut]:
    """The viewer's guild pages, the open HQ, the orientation requests waiting and the Running a Guild guides."""
    from hq.models import EventHub
    from hub.orientation_bookings import needs_reply_count

    shortcuts = [
        Shortcut(
            key=f"guild-{guild.pk}",
            label=guild.name,
            hint="your guild page",
            url=reverse("hub_guild_detail", args=[guild.slug]),
        )
        for guild in (member.staffed_guilds.order_by("name") if member is not None else [])
    ]
    hub = EventHub.objects.open()
    if hub is not None:
        shortcuts.append(
            Shortcut(key="hq", label=hub.title, hint="the event HQ", url=reverse("hq:page", args=[hub.slug]))
        )
    waiting = needs_reply_count(request)
    shortcuts.append(
        Shortcut(
            key="orientation-requests",
            label="Orientation requests",
            hint=f"{waiting} waiting" if waiting else "none waiting",
            url=f"{reverse('hub_orientations')}?view=bookings&show=reply",
        )
    )
    shortcuts.append(
        Shortcut(
            key="running-a-guild",
            label="Running a Guild",
            hint="help guides",
            url=reverse("hub_help_category", args=[RUNNING_A_GUILD]),
        )
    )
    return shortcuts


def officer_tab_context(request: HttpRequest, greeting: str) -> dict[str, Any]:
    """What ``templates/hub/partials/_home_officers.html`` draws."""
    notes = GuildMeetingNote.objects.council()
    shown = list(notes.select_related("created_by__member").prefetch_related("attachments")[:NOTES_ON_HOME])
    total = len(shown) if len(shown) < NOTES_ON_HOME else notes.count()
    return {
        "officer_greeting": greeting,
        "next_council_meeting": next_council_meeting(),
        "council_notes": shown,
        "council_notes_total": total,
        "council_notes_more": total > len(shown),
        "officer_shortcuts": officer_shortcuts(request, viewer_member(request)),
    }
