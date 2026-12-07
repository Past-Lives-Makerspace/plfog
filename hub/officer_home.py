"""Home's Guild Officers tab (#1359): the next Council Meeting, its notes and the officer's shortcuts.

Who gets the tab is ``hq.access.runs_hq`` (an admin, or an ACTIVE member who leads or staffs a guild, ADR 0004) by the
effective role, read on every request in ``hub.views.home_tabs``. ``hub.views.home`` calls :func:`officer_tab_context`
only for a viewer on the tab, so none of these queries run for anyone else.

- **Next Council Meeting** is the soonest upcoming :class:`~membership.models.Meeting` with no guild (a timed one from
  earlier today is over and skipped), with Add to my calendar from its event while that event is live on the calendar.
- **Council Meeting Notes** are ``GuildMeetingNote.objects.council()``, newest meeting first: the first
  :data:`NOTES_ON_HOME` here, every one on ``hub_council_notes``.
- **The guild dashboard** under the council band is ``hub.officer_dashboard`` (#1514): the guild switcher, the period,
  the four tiles and the guild's Shortcuts, built here into the same context.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.urls import reverse
from django.utils import timezone

from hub.officer_dashboard import officer_dashboard_context
from membership.models import CommunityEvent, GuildMeetingNote, Meeting

if TYPE_CHECKING:
    from datetime import datetime, time

    from django.http import HttpRequest

#: How many council notes the tab shows before "All council notes (N)".
NOTES_ON_HOME = 3


@dataclass(frozen=True)
class NextCouncilMeeting:
    """The meeting, the words for when it is, and the Add to my calendar links (blank while it has no live event)."""

    meeting: Meeting
    when: str
    google_event_url: str
    ics_url: str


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


def when_label(meeting: Meeting) -> str:
    """ "Thursday, December 17 · 6:30 to 8:00 pm", or the date alone while the time is not set."""
    day = meeting.scheduled_date
    if day is None:
        raise ValueError("An undated meeting is never the next one.")
    label = f"{day:%A, %B} {day.day}"
    if meeting.scheduled_time is None:
        return label
    return f"{label} · {clock_range(meeting.scheduled_time, meeting.scheduled_end_time)}"


def next_council_meeting(now: datetime) -> NextCouncilMeeting | None:
    """The soonest Council Meeting still to come, or None. A guild's own meeting is never it."""
    from hub.calendar_entries import google_calendar_event_url

    for meeting in Meeting.objects.for_scope(None).upcoming().select_related("event"):
        # Over once its end time passes; one with no end time stays up for the rest of its day.
        if meeting.scheduled_time is not None and meeting.ends_at is not None and meeting.ends_at < now:
            continue
        event = meeting.event
        if event is None or event.moderation_state != CommunityEvent.ModerationState.PUBLISHED:
            return NextCouncilMeeting(meeting=meeting, when=when_label(meeting), google_event_url="", ics_url="")
        start = event.occurrence_start(meeting.event_occurrence)
        return NextCouncilMeeting(
            meeting=meeting,
            when=when_label(meeting),
            google_event_url=google_calendar_event_url(event, start, event.public_url_on(start)),
            ics_url=reverse("hub_event_ics", args=[event.pk]) + event.date_query(start),
        )
    return None


def officer_tab_context(request: HttpRequest, greeting: str) -> dict[str, Any]:
    """What ``templates/hub/partials/_home_officers.html`` draws: the council band, then the guild dashboard (#1514)."""
    now = timezone.now()
    notes = GuildMeetingNote.objects.council()
    shown = list(notes.select_related("created_by__member").prefetch_related("attachments")[:NOTES_ON_HOME])
    total = len(shown) if len(shown) < NOTES_ON_HOME else notes.count()
    return {
        "officer_greeting": greeting,
        "next_council_meeting": next_council_meeting(timezone.now()),
        "council_notes": shown,
        "council_notes_total": total,
        "council_notes_more": total > len(shown),
        "council_notes_newest": shown[0].meeting_date if shown else None,
        **officer_dashboard_context(request, now),
    }
