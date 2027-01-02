"""Editing an event that was made in Google Calendar, which makes it a portal event (#1953).

The calendars hold a Google-made event as read only ``CalendarEvent`` rows, one per date. Pressing
Edit on one opens the event composer over the original, read fresh (:func:`read_original`), and
nothing is written until Save. The save (:func:`take_over`) makes one
:class:`~membership.models.CommunityEvent` carrying the original's iCal UID in
``import_source_uid`` and the calendar it is on in ``import_source``, which is what keeps the
original off that calendar from then on (:func:`hub.calendar_service.our_feed_rows`) and what lets
only one of two saves through. Everything here acts on that one calendar's rows, never on a UID
alone: the permission asked for covers one calendar, and a guild chooses the UIDs on its own.

Two kinds of calendar are read differently. The makerspace's own two are ours to write, so the
original is read through the Google API and the portal event updates that same Google event,
changing only what the portal keeps: its guests, attachments and the rest stay. A
guild's own calendar is only ever read, through the iCal address the guild gave (often a private
one the API refuses), and its event goes on the member calendar as a new one.

Nobody hears about any of it: the event is already known, so it is stamped announced.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.tasks import task
from django.utils import timezone

from core.html_sanitize import is_editor_html, sanitize_rich_html
from core.integrations.google_calendar import (
    DATES_HORIZON,
    DATES_STAY,
    GUESTS_STAY,
    SAVE_FIRST,
    TIMES_STAY,
    GoogleCalendarClient,
    GoogleCalendarError,
    has_guests,
    schedule_fingerprint,
)
from core.models import SiteConfiguration
from core.tasks import enqueue_on_commit
from hub.calendar_entries import google_target_feed_keys
from hub.calendar_service import fetch_ical, retire_feed_rows
from hub.officer_home import COUNCIL
from membership.calendar_seed import guild_for_title
from membership.models import CalendarEvent, CommunityEvent, Guild
from membership.permissions import can_administer_events, can_edit_guild
from membership.repeats import expand, rule_from_ical

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.contrib.auth.models import User
    from django.http import HttpRequest

logger = logging.getLogger(__name__)

_HTML_TAG = re.compile(r"</?[a-z][^>]*>", re.IGNORECASE)

UNREACHABLE = "Google Calendar could not be reached, so nothing was saved. Try again in a few minutes."
GONE = "This event is no longer in Google Calendar. It leaves this calendar on the next daily refresh."
PRIVATE = "This event, or one of its dates, is private in Google Calendar. Edit it there."
UNSUPPORTED = "This event repeats in a way the portal cannot keep. Edit it in Google Calendar."


class OriginalUnavailable(Exception):
    """The original cannot be edited here; the message is what the composer tells the person."""


class AlreadyTakenOver(Exception):
    """Someone saved this event first; ``event`` is the portal event they made."""

    def __init__(self, event: CommunityEvent) -> None:
        super().__init__(f"Already portal event {event.pk}.")
        self.event = event


@dataclass(frozen=True)
class Happening:
    """What Google says about an event, or about one date of a series.

    ``scheduled`` is when the series put it, which differs from ``starts_at`` on a date that was
    moved; ``google_id`` is blank when it was read from an iCal address.
    """

    title: str
    description: str
    location: str
    starts_at: datetime
    ends_at: datetime
    scheduled: datetime
    google_id: str = ""
    private: bool = False
    guests: bool = False

    def differs_from(self, series: Happening) -> bool:
        """Whether this date was changed on its own: moved, made longer or shorter, or reworded."""
        return (
            self.starts_at != self.scheduled
            or self.ends_at - self.starts_at != series.ends_at - series.starts_at
            or (self.title, self.description, self.location) != (series.title, series.description, series.location)
        )


@dataclass(frozen=True)
class Original:
    """An event as it stands in Google Calendar, ready for the composer."""

    event: Happening
    calendar_id: str = ""
    rrule: str = ""
    ends_on: date | None = None
    cancelled: tuple[date, ...] = ()
    changed: tuple[Happening, ...] = ()
    private: bool = False
    guests: bool = False

    @property
    def audience_hold(self) -> str:
        """Why the composer must not change the audience, in the words it shows (see
        :func:`core.integrations.google_calendar.audience_hold`); blank for a guild's, which is made anew here."""
        if not self.calendar_id:
            return ""
        if self.changed:
            return DATES_STAY
        return GUESTS_STAY if self.guests else ""

    @property
    def schedule_hold(self) -> str:
        """Why the composer must not change the times or the repeat (:func:`core.integrations.google_calendar.schedule_hold`).

        Nor on the first save of a series with changed dates, guests or not: if Google's answer to
        new times were lost, the save would be undone with nothing here naming those dates.
        """
        if not (self.calendar_id and self.changed):
            return ""
        return TIMES_STAY if any(item.guests for item in self.changed) else SAVE_FIRST


# --- Who gets an Edit button ----------------------------------------------------------------


def editable_entry_pks(request: HttpRequest, entries: Iterable[Any], guild: Guild | None = None) -> set[int]:
    """The Google-made rows among ``entries`` this request gets an Edit button on.

    The bulk form of :func:`membership.permissions.can_edit_calendar_entry`, asked once per list
    rather than per row: ``guild`` is the guild whose calendar the list is, None for the shared
    one. A row still to end, from a calendar we can write or from the guild's own.
    """
    if not (can_administer_events(request) or (guild is not None and can_edit_guild(request, guild))):
        return set()
    now = timezone.now()
    targets = _targets_by_feed()
    return {
        entry.pk
        for entry in entries
        if isinstance(entry, CalendarEvent)
        and not entry.is_busy_only
        and entry.end_dt >= now
        and (entry.source == CalendarEvent.Source.GUILD or entry.feed_id in targets)
    }


def _targets_by_feed() -> dict[int | None, str]:
    """The feeds that mirror the makerspace's own Google calendars, each with its ``GoogleCalendarTarget``."""
    return {int(key.removeprefix("feed-")): target for target, key in google_target_feed_keys().items()}


# --- Reading the original -------------------------------------------------------------------


def read_original(entry: CalendarEvent) -> Original:
    """The event behind a calendar row, as it is in Google Calendar now.

    Raises:
        OriginalUnavailable: When it cannot be read, is gone or private, or repeats in a way an
            event here cannot.
    """
    original = _read_from_feed(entry) if entry.source == CalendarEvent.Source.GUILD else _read_from_api(entry)
    if original.private:
        raise OriginalUnavailable(PRIVATE)
    return original


def _read_from_api(entry: CalendarEvent) -> Original:
    config = SiteConfiguration.load()
    target = _targets_by_feed().get(entry.feed_id)
    client = GoogleCalendarClient.from_settings()
    if target is None or not (client.enabled and config.google_calendar_sync_enabled):
        raise OriginalUnavailable(UNREACHABLE)
    public = target == CommunityEvent.GoogleCalendarTarget.PUBLIC
    calendar_id = config.public_google_calendar_id if public else config.member_google_calendar_id
    horizon = timezone.localtime() + DATES_HORIZON
    try:
        master = client.find_master(calendar_id, entry.uid)
        if master is None:
            raise OriginalUnavailable(GONE)
        recurrence: list[str] = master.get("recurrence") or []  # Google leaves the key out of a one-off
        dates = client.list_instances(calendar_id, master["id"], until=horizon) if recurrence else []
    except GoogleCalendarError as exc:
        logger.warning("Could not read Google event %s to edit it: %s", entry.uid, exc)
        raise OriginalUnavailable(UNREACHABLE) from exc
    event = _from_api(master)
    if not recurrence:
        return Original(event=event, calendar_id=calendar_id, private=event.private, guests=event.guests)
    rules = [line.partition(":")[2] for line in recurrence if line.startswith("RRULE")]
    return replace(_series(event, rules, [_from_api(item) for item in dates], horizon), calendar_id=calendar_id)


def _from_api(item: dict[str, Any]) -> Happening:
    starts_at = _api_moment(item["start"])
    return _happening(
        title=item.get("summary", ""),
        description=item.get("description", ""),
        location=item.get("location", ""),
        starts_at=starts_at,
        ends_at=_api_moment(item["end"]),
        all_day="date" in item["start"],
        scheduled=_api_moment(item["originalStartTime"]) if "originalStartTime" in item else starts_at,
        google_id=item["id"],
        private=item.get("visibility") in ("private", "confidential"),
        guests=has_guests(item),
    )


def _api_moment(value: dict[str, str]) -> datetime:
    if "dateTime" in value:
        return _moment(datetime.fromisoformat(value["dateTime"]))
    return _moment(date.fromisoformat(value["date"]))


def _read_from_feed(entry: CalendarEvent) -> Original:
    import icalendar
    import recurring_ical_events

    assert entry.guild is not None  # only a guild's own feed is read this way
    horizon = timezone.localtime() + DATES_HORIZON
    try:
        calendar = icalendar.Calendar.from_ical(fetch_ical(entry.guild.calendar_url))
    except (OSError, ValueError) as exc:  # urllib's errors are OSError; a blank address or a bad document, ValueError
        logger.warning("Could not read the calendar of guild %s to edit an event: %s", entry.guild_id, exc)
        raise OriginalUnavailable(UNREACHABLE) from exc
    parts = [part for part in calendar.walk("VEVENT") if str(part.get("UID", "")) == entry.uid]
    master = next((part for part in parts if part.get("RECURRENCE-ID") is None), None)
    if master is None:
        raise OriginalUnavailable(GONE)
    event = _from_ical(master)
    if master.get("RRULE") is None and master.get("RDATE") is None:
        return Original(event=event, private=event.private)
    only_this = icalendar.Calendar()
    for part in [*calendar.walk("VTIMEZONE"), *parts]:
        only_this.add_component(part)
    dates = recurring_ical_events.of(only_this).between(event.starts_at, horizon)
    rule = master.get("RRULE")
    found = rule if isinstance(rule, list) else [rule] if rule is not None else []
    return _series(event, [part.to_ical().decode() for part in found], [_from_ical(part) for part in dates], horizon)


def _from_ical(part: Any) -> Happening:
    start = part["DTSTART"].dt
    scheduled = part.get("RECURRENCE-ID")
    return _happening(
        title=str(part.get("SUMMARY", "")),
        description=str(part.get("DESCRIPTION", "")),
        location=str(part.get("LOCATION", "")),
        starts_at=_moment(start),
        ends_at=_moment(part["DTEND"].dt if part.get("DTEND") is not None else start),
        all_day=not isinstance(start, datetime),
        scheduled=_moment(scheduled.dt if scheduled is not None else start),
        private=str(part.get("CLASS", "")).strip().upper() in ("PRIVATE", "CONFIDENTIAL"),
    )


def _moment(value: date) -> datetime:
    """A date or datetime in local time, an all day date being its midnight."""
    if not isinstance(value, datetime):
        value = datetime.combine(value, time())
    return timezone.localtime(value) if timezone.is_aware(value) else timezone.make_aware(value)


def _happening(*, starts_at: datetime, ends_at: datetime, all_day: bool, **fields: Any) -> Happening:
    """A :class:`Happening` with an end an event here can hold.

    An all day event ends at the midnight after its last day, so it reads to 11:59 PM of that
    day; an event of no length, which Google allows, lasts a minute.
    """
    if all_day and ends_at > starts_at:
        ends_at = timezone.make_aware(datetime.combine(ends_at.date() - timedelta(days=1), time(23, 59)))
    if ends_at <= starts_at:
        ends_at = starts_at + timedelta(minutes=1)
    return Happening(starts_at=starts_at, ends_at=ends_at, **fields)


def _series(event: Happening, rules: list[str], dates: list[Happening], horizon: datetime) -> Original:
    """The repeating ``event`` with its rule, and the dates Google cancelled or changed on their own.

    ``dates`` is every date Google shows, so a date the rule makes and Google does not show was
    cancelled, however Google recorded that. The check runs the other way too: a date Google
    shows that the rule does not make means the rule was not understood (a time zone that
    shifts it, dates added by hand), and the event is refused rather than moved.

    Raises:
        OriginalUnavailable: When the rule cannot be kept here.
    """
    if len(rules) != 1:
        raise OriginalUnavailable(UNSUPPORTED)
    try:
        rrule, ends_on = rule_from_ical(rules[0], event.starts_at)
    except ValueError as exc:
        raise OriginalUnavailable(UNSUPPORTED) from exc
    # A day short of the horizon, so a date cut off by the hour never reads as cancelled.
    last = horizon.date() - timedelta(days=1)
    made = set(expand(rrule, event.starts_at, event.starts_at.date(), min(last, ends_on or last)))
    shown = {item.scheduled for item in dates if item.scheduled.date() <= last}
    if not shown <= made:
        raise OriginalUnavailable(UNSUPPORTED)
    now = timezone.now()
    changed = [item for item in dates if item.differs_from(event)]
    # A date moved forward that has already happened leaves the day it was due empty, like a cancelled one.
    happened_early = {item.scheduled for item in changed if item.ends_at < now <= item.scheduled}
    return Original(
        event=event,
        rrule=rrule,
        ends_on=ends_on,
        cancelled=tuple(sorted(start.date() for start in (made - shown) | happened_early)),
        changed=tuple(item for item in changed if item.ends_at >= now),
        private=event.private or any(item.private for item in dates if item.ends_at >= now),
        guests=event.guests or any(item.guests for item in dates),
    )


# --- The composer's event, and its save -----------------------------------------------------


def draft_event(entry: CalendarEvent, original: Original) -> CommunityEvent:
    """The unsaved portal event the composer opens on, filled in from ``original``.

    An entry on the shared calendar goes by its title on the Council's and the guilds' Next
    Meeting cards, which read a portal event's kind and guild instead, so the title sets those:
    one naming the Council is a Council Meeting, a meeting naming one guild is that guild's.
    """
    title = original.event.title
    guild = entry.guild if entry.source == CalendarEvent.Source.GUILD else None
    meeting = "meeting" in title.lower()
    council = guild is None and COUNCIL in title.lower()
    if guild is None and meeting and not council:
        named = guild_for_title(title, Guild.objects.filter(is_active=True))
        guild = named if isinstance(named, Guild) else None
    kind = CommunityEvent.EventType.COMMUNITY
    if guild is not None and meeting:
        kind = CommunityEvent.EventType.GUILD_MEETING
    elif council:
        kind = CommunityEvent.EventType.LEAD_MEETING
    return CommunityEvent(
        title=title,
        description=_composer_description(original.event.description),
        location=original.event.location,
        starts_at=original.event.starts_at,
        ends_at=original.event.ends_at,
        rrule=original.rrule,
        recurrence=CommunityEvent.Recurrence.CUSTOM if original.rrule else CommunityEvent.Recurrence.NONE,
        series_ends_on=original.ends_on,
        event_type=kind,
        guild=guild,
        google_calendar_target=_targets_by_feed().get(entry.feed_id, CommunityEvent.GoogleCalendarTarget.MEMBER),
    )


def _composer_description(text: str) -> str:
    """Google's description as the composer stores one: its HTML cleaned, its plain text as it is.

    Google mixes inline tags into text with real line breaks, so those become ``<br>`` first.
    """
    if not _HTML_TAG.search(text):
        return text
    if not is_editor_html(text):
        text = f"<p>{text}</p>"
    return sanitize_rich_html(text.replace("\n", "<br>"))


def portal_event_for(entry: CalendarEvent) -> CommunityEvent | None:
    """The portal event someone already made of ``entry``, or None."""
    return CommunityEvent.objects.filter(import_source=entry.origin, import_source_uid=entry.uid).first()


def take_over(entry: CalendarEvent, original: Original, event: CommunityEvent, *, by: User) -> None:
    """Save ``event``, the composer's filled in :func:`draft_event`, as the portal event this entry is from now on.

    One transaction, with Google's answer inside it: the save stands only if Google took it, or
    took the first half of a change of calendar, whose rest the retry job sends. The
    rows are locked first, so of two people saving at once the second finds the first one's event.
    What is left (the dates changed on their own, the old Discord copies) follows on the queue.

    Raises:
        AlreadyTakenOver: When someone saved it first.
        OriginalUnavailable: When Google did not take the save; nothing was written.
    """
    ours = entry.source == CalendarEvent.Source.GENERAL
    with transaction.atomic():
        same_event = CalendarEvent.objects.from_origin(entry.origin, entry.uid)
        rows = list(same_event.select_for_update().order_by("start_dt"))
        taken = portal_event_for(entry)
        if taken is not None:
            raise AlreadyTakenOver(taken)
        event.import_source, event.import_source_uid = entry.origin, entry.uid
        if ours:
            _name_google_copy(event, entry, original, original.event)
            as_it_was = draft_event(entry, original)
            out = {*original.cancelled, *(item.scheduled.date() for item in original.changed)}
            event.google_schedule = schedule_fingerprint(as_it_was, out)
        event.sync_state = event.discord_sync_state = CommunityEvent.SyncState.PENDING
        _save_as_known(event, by=by)
        changed = _save_changed_dates(entry, event, original, by=by) if event.is_recurring else []
        _carry_discord_copies(rows, event, changed)
        if not event.push_to_google(actor=by):
            logger.warning("Google refused the edit of %s: %s", entry.uid, event.sync_error)
            raise OriginalUnavailable(UNREACHABLE)
        enqueue_on_commit(finish_take_over, entry.origin, entry.uid, [other.pk for other in changed])
    event.push_to_discord(actor=by)


def _name_google_copy(event: CommunityEvent, entry: CalendarEvent, original: Original, copy: Happening) -> None:
    """Point ``event`` at the Google event ``copy``, which is then updated where it is and never made again."""
    event.google_event_id, event.google_calendar_id = copy.google_id, original.calendar_id
    event.google_ical_uid = entry.uid


def _save_as_known(event: CommunityEvent, *, by: User) -> None:
    """Save a live event members already know: stamped announced, so nothing posts about it as new."""
    event.created_by = by
    event.channel_announced_at = timezone.now()
    event.save()


def _save_changed_dates(
    entry: CalendarEvent, event: CommunityEvent, original: Original, *, by: User
) -> list[CommunityEvent]:
    """Skip the dates Google cancelled, and give each date changed on its own an event of its own.

    Each of those keeps being the same date of the same series on Google, guests and all: a
    service account may not invite anyone, so an event made anew could not have them. They wait
    for :func:`finish_take_over` to push them: not marked pending, so the 15 minute retry jobs
    cannot put a second copy up beside it.
    """
    google_ids = {item.scheduled.date(): item.google_id for item in original.changed}
    event.record_skips([*original.cancelled, *google_ids], by=by, google_ids=google_ids)
    limit = CommunityEvent.TITLE_MAX_LENGTH
    changed = [
        CommunityEvent(
            title=item.title[:limit],
            description=_composer_description(item.description),
            location=item.location[:limit],
            starts_at=item.starts_at,
            ends_at=item.ends_at,
            event_type=event.event_type,
            guild=event.guild,
            google_calendar_target=event.google_calendar_target,
        )
        for item in original.changed
    ]
    for other, item in zip(changed, original.changed, strict=True):
        if item.google_id:
            _name_google_copy(other, entry, original, item)
            other.google_schedule = schedule_fingerprint(other, ())
        _save_as_known(other, by=by)
    return changed


def _carry_discord_copies(rows: list[CalendarEvent], event: CommunityEvent, changed: list[CommunityEvent]) -> None:
    """Hand the Discord events the rows hold to the portal events that replace them.

    Each row has its own; a series keeps the soonest still to come, and a changed date keeps the
    one at its time. Blanking a row's id is what stops the daily mirror deleting it.
    """
    from core.integrations.discord_events import next_occurrence, pushes_as_native_series

    now = timezone.now()
    held = {row.start_dt: row for row in rows if row.discord_event_id and row.end_dt >= now}
    for other in changed:
        _carry(held.pop(other.starts_at, None), other)
    if not event.is_recurring:
        _carry(next(iter(held.values()), None), event)
        return
    _carry(next((row for row in held.values() if row.start_dt > now), None), event)
    if event.discord_event_id and not pushes_as_native_series(event):
        # Discord holds such a series as its next date, and that is the event being handed over.
        event.discord_pushed_occurrence = next_occurrence(event)
        event.save(update_fields=["discord_pushed_occurrence"])


def _carry(row: CalendarEvent | None, event: CommunityEvent) -> None:
    if row is None:
        return
    event.discord_event_id, row.discord_event_id = row.discord_event_id, ""
    event.save(update_fields=["discord_event_id"])
    row.save(update_fields=["discord_event_id"])


@task
def finish_take_over(origin: str, uid: str, changed_pks: list[int]) -> None:
    """What follows a :func:`take_over`; safe to run twice.

    Puts the dates that are now their own events on Google and Discord, and drops that calendar's
    rows of the event with the Discord copies left.
    """
    for event in CommunityEvent.objects.published().filter(pk__in=changed_pks):
        event.push_live()
    retire_feed_rows(origin, uid)
