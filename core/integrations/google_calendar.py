"""Google Calendar API client + push service (FOG → Google, one-way).

Mirrors the deferred-integration pattern of :mod:`core.integrations.mailchimp`: build via
:meth:`GoogleCalendarClient.from_settings`, check ``.enabled``, and **never raise to
the caller** — a Google outage records a ``sync_error`` on the event and the FOG save
proceeds regardless.

Credentials come from ``settings.GOOGLE_SERVICE_ACCOUNT_JSON`` (raw service-account JSON
or its base64 encoding) behind the ``settings.GOOGLE_CALENDAR_SYNC_ENABLED`` master
flag. The admin runtime toggle (``SiteConfiguration.google_calendar_sync_enabled``) is
the second gate, checked in :func:`push_community_event`. **Both** must be on, plus a
target Calendar ID, before any event is pushed.

The model (:class:`membership.models.CommunityEvent`) delegates here via a lazy import
(``push_to_google`` / ``remove_from_google``), keeping the ``membership → core`` layering
clean — exactly as ``CommunityEvent.announce`` lazily imports ``emit``.
:class:`classes.models.ClassSession` does the same for a class's dates (#1512):
:func:`push_class_session` and :func:`remove_class_session_copy`, Public calendar only.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.utils import timezone
from google.oauth2 import service_account
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.http import build_http

if TYPE_CHECKING:
    from collections.abc import Collection
    from datetime import date, datetime

    from django.contrib.auth.models import User

    from classes.models import ClassSession
    from membership.models import CommunityEvent

logger = logging.getLogger(__name__)

_SCOPES = ["https://www.googleapis.com/auth/calendar"]
_EVENT_TIMEZONE = "America/Los_Angeles"
_SYNC_ERROR_MAX = 500
#: ``sendUpdates`` on every write: the portal tells members itself, and Google tells nobody.
_NOBODY_EMAILED = "none"
#: How long one call may take. A push holds its event's row while Google answers, and a request is killed at 30
#: seconds, so not the library's 60.
_TIMEOUT_SECONDS = 8
#: How far ahead a series' dates are read, for the ones cancelled, changed or given guests on their own.
DATES_HORIZON = timedelta(days=730)

#: What a class date's Google event says for its place (#1512): classes have no location field.
CLASS_LOCATION = "Past Lives Makerspace"
#: How much of a class's description its Google event carries (#1512): the cut the calendar row already carries.
CLASS_DESCRIPTION_CUT = 500


class GoogleCalendarError(Exception):
    """A Google Calendar API call failed (wrapped so callers can record ``sync_error``)."""


class GoogleCalendarGone(GoogleCalendarError):
    """The event was deleted on Google, which still answers for it, as cancelled."""


class GoogleCalendarHalfDone(GoogleCalendarError):
    """Google took the first of an update and a move and refused the second; the next push does the rest."""


class GoogleCalendarConfig:
    """Sentinel names for the two "why we're not pushing" reasons, so tests + the sync
    badge share one source of truth for the copy."""

    SYNC_OFF = "Google Calendar sync is turned off."
    NO_CALENDAR = "No Google Calendar linked for this event yet."


class GoogleCalendarClient:
    """Minimal Google Calendar v3 client. Disabled when the flag is off or creds blank."""

    def __init__(self, service: Any | None) -> None:
        # Typed ``Any`` so the API methods (only reached when ``enabled``) don't trip
        # union-attr; ``enabled`` reflects whether it was actually built.
        self._service: Any = service

    @classmethod
    def from_settings(cls) -> GoogleCalendarClient:
        """Build a client from ``settings``.

        Returns a disabled client (``enabled is False``) when the master flag is off, the
        service-account JSON is blank/unparseable, or credential/discovery construction
        fails — never raises, so a mis-set env var degrades to "sync off", not a 500.
        """
        from django.conf import settings

        raw = (getattr(settings, "GOOGLE_SERVICE_ACCOUNT_JSON", "") or "").strip()
        if not getattr(settings, "GOOGLE_CALENDAR_SYNC_ENABLED", False) or not raw:
            return cls(service=None)
        info = _parse_service_account_info(raw)
        if info is None:
            return cls(service=None)
        try:
            credentials = service_account.Credentials.from_service_account_info(info, scopes=_SCOPES)
            http = build_http()
            http.timeout = _TIMEOUT_SECONDS
            service = build("calendar", "v3", http=AuthorizedHttp(credentials, http=http), cache_discovery=False)
        except Exception as exc:  # credential/discovery failure → stay disabled, never raise
            logger.warning("Google Calendar client init failed: %s", exc)
            return cls(service=None)
        return cls(service=service)

    @property
    def enabled(self) -> bool:
        return self._service is not None

    # Every write names ``sendUpdates``: left out, Google emails guests outside Google Calendar.

    def insert_event(self, calendar_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Create an event; return the Google event resource (with ``id`` + ``iCalUID``)."""
        return self._execute(
            self._service.events().insert(calendarId=calendar_id, body=body, sendUpdates=_NOBODY_EMAILED)
        )

    def update_event(self, calendar_id: str, event_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Change what ``body`` names on an existing event; return the whole updated resource.

        A patch, never ``events.update``, which replaces the event: guests and their replies,
        attachments, the video call, reminders, color, visibility and guest permissions are
        nothing the portal knows, and a field left out of a patch stays as it is (#1953). A
        patch clears a field only when told null, so that is what a blank becomes here, and a
        timed start takes the place of an all day date the same way.

        Raises:
            GoogleCalendarGone: When the event was deleted: changing it would not bring it back.
        """
        changes = {key: value or None for key, value in body.items()}
        for key in ("start", "end"):
            if key in changes:
                changes[key] = {"date": None, **body[key]}
        item = self._execute(
            self._service.events().patch(
                calendarId=calendar_id,
                eventId=event_id,
                body=changes,
                sendUpdates=_NOBODY_EMAILED,
                supportsAttachments=True,
            )
        )
        if item.get("status") == "cancelled":
            raise GoogleCalendarGone("This event was deleted in Google Calendar.")
        return item

    def move_event(self, calendar_id: str, event_id: str, destination: str) -> dict[str, Any]:
        """Move an event to another calendar with everything on it; return the event as it is there."""
        return self._execute(
            self._service.events().move(
                calendarId=calendar_id, eventId=event_id, destination=destination, sendUpdates=_NOBODY_EMAILED
            )
        )

    def delete_event(self, calendar_id: str, event_id: str) -> None:
        """Delete an event. No-op-safe from the caller's view (wraps API errors)."""
        self._execute(
            self._service.events().delete(calendarId=calendar_id, eventId=event_id, sendUpdates=_NOBODY_EMAILED)
        )

    def get_event(self, calendar_id: str, event_id: str) -> dict[str, Any]:
        """One event as Google has it now."""
        return self._execute(self._service.events().get(calendarId=calendar_id, eventId=event_id))

    def find_event(self, calendar_id: str, ical_uid: str) -> dict[str, Any] | None:
        """The event on ``calendar_id`` carrying ``ical_uid``, a cancelled one (deleted by hand) included, or None.

        ``showDeleted`` is on because a cancelled copy still holds its UID: an insert under that
        UID answers 409, and the copy is what has to be revived, never a second one made.
        """
        found = self._execute(
            self._service.events().list(calendarId=calendar_id, iCalUID=ical_uid, maxResults=1, showDeleted=True)
        )
        items = found.get("items") or []  # Google leaves the key out when nothing matches
        return items[0] if items else None

    def find_master(self, calendar_id: str, ical_uid: str) -> dict[str, Any] | None:
        """The live event on ``calendar_id`` carrying ``ical_uid``, or None; for a series the series itself (#1953).

        A series shares its UID with each date changed or cancelled on its own, and the list answers
        with all of them, so the one that is no date of another is picked.
        """
        found = self._execute(self._service.events().list(calendarId=calendar_id, iCalUID=ical_uid, maxResults=250))
        items = found.get("items") or []  # Google leaves the key out when nothing matches
        return next((item for item in items if "recurringEventId" not in item), None)

    def list_instances(self, calendar_id: str, event_id: str, *, until: datetime) -> list[dict[str, Any]]:
        """Every date of a series that starts before ``until``, as Google shows it (#1953): a cancelled date is
        absent, and a changed one carries its own times beside its ``originalStartTime``."""
        instances: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            page = self._execute(
                self._service.events().instances(
                    calendarId=calendar_id,
                    eventId=event_id,
                    timeMax=until.isoformat(),
                    maxResults=2500,
                    pageToken=page_token,
                )
            )
            instances.extend(page.get("items") or [])
            page_token = page.get("nextPageToken")
            if not page_token:
                return instances

    @staticmethod
    def _execute(request: Any) -> Any:
        """Run a built request, translating any failure into our own
        :class:`GoogleCalendarError` so callers catch one exception type.

        Catches broadly (like :meth:`from_settings`): the service-account token is minted
        lazily on the first ``execute()``, so a transport/auth failure surfaces here as a
        ``google.auth`` ``RefreshError``/``TransportError`` or a socket ``OSError`` — NOT a
        ``googleapiclient`` ``HttpError``. Wrapping only ``HttpError`` would let those escape
        the ``GoogleCalendarError`` guards in :func:`push_community_event` /
        :func:`remove_community_event` and 500 the event request path, breaking this module's
        "never raise to the caller" contract.
        """
        try:
            return request.execute()
        except Exception as exc:
            # Broad by design: HttpError + google.auth transport/refresh + socket errors must
            # all degrade to a recorded sync_error, never 500 the caller (see the docstring).
            raise GoogleCalendarError(str(exc)) from exc


def _parse_service_account_info(raw: str) -> dict[str, Any] | None:
    """Parse the service-account key from raw JSON or base64-of-JSON. ``None`` on failure."""
    for candidate in (raw, _maybe_b64_decode(raw)):
        if candidate is None:
            continue
        try:
            info = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(info, dict):
            return info
    logger.warning("GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON or base64-encoded JSON.")
    return None


def _maybe_b64_decode(raw: str) -> str | None:
    try:
        return base64.b64decode(raw, validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None


def _display_name(user: User | None) -> str:
    """A friendly attribution name for the public calendar: the member's public name (never a legal
    name behind a preferred one), then the account's full name, then the username, then a graceful
    generic when nothing is set."""
    if user is None:
        return "a Past Lives member"
    member = getattr(user, "member", None)
    public = (getattr(member, "public_name", "") or "").strip() if member is not None else ""
    if public:
        return public
    full = (user.get_full_name() or "").strip()
    if full:
        return full
    return user.get_username()


def _build_event_body(event: CommunityEvent, *, actor: User | None, releasing: bool = False) -> dict[str, Any]:
    """Build the Google event body from a :class:`CommunityEvent`.

    Attribution ("Added by <name> via FOG") is appended to the description. Events are
    always timed (``dateTime`` + Portland timezone) — ``CommunityEvent`` has no
    ``all_day`` field, so Google's all-day ``date`` form is reserved for a future field.
    A recurring event carries its ``ical_rrule()`` as a single ``RRULE`` line, and an
    ``EXDATE`` line for each skipped date (#1760), so Google leaves those dates out; a date
    Google itself keeps as its own changed event is not one of them (#1953), unless it is being
    released (``releasing``, :meth:`~membership.models.CommunityEvent.release_google_dates`).
    """
    who = _display_name(event.created_by or event.submitted_by or actor)
    # The plain text of the description: the composer stores editor HTML (#831).
    details = event.description_text
    description = f"{details}\n\n" if details else ""
    description += f"Added by {who} via FOG"
    if event.video_url:
        description = f"Join online: {event.video_url}\n\n{description}"
    body: dict[str, Any] = {
        "summary": event.title,
        "location": event.location,
        "description": description,
        "start": {"dateTime": event.starts_at.isoformat(), "timeZone": _EVENT_TIMEZONE},
        "end": {"dateTime": event.ends_at.isoformat(), "timeZone": _EVENT_TIMEZONE},
    }
    rrule = event.ical_rrule()
    if rrule:
        body["recurrence"] = [
            f"RRULE:{rrule}",
            *event.exdate_lines(leave_out=event.dates_kept_on_google(over=True if releasing else None)),
        ]
    return body


def _mark(event: CommunityEvent | ClassSession, state: str, error: str) -> None:
    """Set the in-memory sync bookkeeping fields; the caller (the model method) saves."""
    from membership.models import CommunityEvent as CE

    event.sync_state = state
    event.sync_error = error
    if state == CE.SyncState.SYNCED:
        event.synced_at = timezone.now()


def push_community_event(event: CommunityEvent, *, actor: User | None = None) -> bool:
    """Insert or update the event on its target Google calendar; set the sync fields.

    NEVER raises — records ``PENDING`` (sync off / no calendar) or ``FAILED`` (API error)
    instead, so the FOG save is never rolled back. Does not itself save; the model's
    ``push_to_google`` persists the mutated fields.

    Returns:
        Whether Google holds any of the change: all of it, or the first half of a change of
        calendar, which is ``FAILED`` and finished by the next push.
    """
    from core.models import SiteConfiguration
    from membership.models import CommunityEvent as CE

    client = GoogleCalendarClient.from_settings()
    config = SiteConfiguration.load()
    if event.google_calendar_target == CE.GoogleCalendarTarget.PUBLIC:
        target = config.public_google_calendar_id
    else:
        target = config.member_google_calendar_id

    if not (client.enabled and config.google_calendar_sync_enabled):
        _mark(event, CE.SyncState.PENDING, GoogleCalendarConfig.SYNC_OFF)
        return False
    if not target:
        _mark(event, CE.SyncState.PENDING, GoogleCalendarConfig.NO_CALENDAR)
        return False

    try:
        # New times would take the dates that are events of their own along, so those leave the series. Only
        # once Google has the new times: a refusal before that must cost nothing.
        releasing = bool(event.google_schedule) and times_changed(event)
        body = _build_event_body(event, actor=actor, releasing=releasing)
        g = (
            _update_copy(client, event, target, body)
            if event.google_event_id
            else _make_copy(client, event, target, body)
        )
        event.google_event_id = g["id"]
        event.google_ical_uid = g.get("iCalUID") or f"{g['id']}@google.com"
        event.google_calendar_id = target
        if releasing and not event.release_google_dates():
            raise GoogleCalendarHalfDone("Google would not let go of a date changed on its own.")
        if event.google_schedule:
            event.google_schedule = schedule_fingerprint(event, event.skipped_dates)
        _mark(event, CE.SyncState.SYNCED, "")
        return True
    except GoogleCalendarError as exc:
        _mark(event, CE.SyncState.FAILED, str(exc)[:_SYNC_ERROR_MAX])
        return isinstance(exc, GoogleCalendarHalfDone)


def _update_copy(
    client: GoogleCalendarClient, event: CommunityEvent, target: str, body: dict[str, Any]
) -> dict[str, Any]:
    """Update the event's Google copy, and move it when its target calendar changed (:func:`_update_and_move`).

    A copy that is gone from its own calendar is made again, as a class date's is, unless a move
    whose answer was lost took it to the other one; then it is wanted back here and moves.
    """
    changes = _changes(event, body)
    if event.google_calendar_id not in ("", target):
        return _update_and_move(client, event, target, body, changes)
    try:
        return client.update_event(target, event.google_event_id, changes)
    except GoogleCalendarError as exc:
        if not _is_gone(exc):
            raise
    elsewhere = _other_calendar(target)
    if not (elsewhere and _copy_on(client, elsewhere, event.google_event_id)):
        return _make_again(client, event, target, body)
    event.google_calendar_id = elsewhere
    return _update_and_move(client, event, target, body, changes)


def _update_and_move(
    client: GoogleCalendarClient, event: CommunityEvent, target: str, body: dict[str, Any], changes: dict[str, Any]
) -> dict[str, Any]:
    """Take the event's copy to ``target``, moving it first or last.

    The order keeps members-only words off the public calendar, where they would stay if the
    next call failed: an event going to the members calendar moves before it is updated, and
    one going public is updated before it moves. A move is written on ``event`` at once, so a
    push that fails after it is finished by the next one on the right calendar.

    Raises:
        GoogleCalendarHalfDone: Google took one of the two steps.
        GoogleCalendarError: Google refused the first. Either way the event is whole on the
            calendar ``event.google_calendar_id`` names, except after a move whose answer was
            lost, which :func:`_move_copy` finds on the next push.
    """
    from membership.models import CommunityEvent as CE

    updated = False
    if event.google_calendar_target == CE.GoogleCalendarTarget.PUBLIC:
        try:
            client.update_event(event.google_calendar_id, event.google_event_id, changes)
            updated = True
        except GoogleCalendarError as exc:
            if not _is_gone(exc):
                raise  # gone: perhaps moved already, which the move below finds out
    try:
        moved = _move_copy(client, event, target)
        if moved is None:
            return _make_again(client, event, target, body)
        event.google_event_id = moved["id"]
        event.google_ical_uid = moved.get("iCalUID") or event.google_ical_uid
        event.google_calendar_id = target
        return moved if updated else client.update_event(target, event.google_event_id, changes)
    except GoogleCalendarError as exc:
        if updated or event.google_calendar_id == target:
            raise GoogleCalendarHalfDone(str(exc)) from exc
        raise


def _make_again(
    client: GoogleCalendarClient, event: CommunityEvent, target: str, body: dict[str, Any]
) -> dict[str, Any]:
    """Make an event whose copy is gone once more. A series took its separately changed dates with it, so those are
    let go to be made as events by themselves, and the new series leaves every one of their days out."""
    event.release_google_dates(even_if_refused=True)
    if "recurrence" in body:
        body = {**body, "recurrence": [body["recurrence"][0], *event.exdate_lines()]}
    return _make_copy(client, event, target, body)


def _make_copy(
    client: GoogleCalendarClient, event: CommunityEvent, target: str, body: dict[str, Any]
) -> dict[str, Any]:
    """Make the event on ``target``; one made from a calendar event (#1953) is made once however often it is asked for.

    Its first save is undone when Google's answer is lost, and then no row names the copy Google
    may have made. So it carries a UID that the original decides: a second try is refused (409)
    and takes up the copy that is there, as a class date's does (:func:`_insert_session`).
    """
    if not event.import_source:
        return client.insert_event(target, body)
    original = f"{event.import_source} {event.import_source_uid}"
    uid = f"plfog-{hashlib.sha256(original.encode()).hexdigest()[:40]}@pastlives.space"
    elsewhere = _other_calendar(target)
    stray = client.find_event(elsewhere, uid) if elsewhere else None
    if stray is not None and stray.get("status") != "cancelled":
        # Made on the other calendar by a save whose answer was lost, before the audience was changed.
        event.google_event_id, event.google_calendar_id = stray["id"], elsewhere
        return _update_copy(client, event, target, body)
    try:
        return client.insert_event(target, {**body, "iCalUID": uid})
    except GoogleCalendarError as exc:
        existing = client.find_event(target, uid) if _is_conflict(exc) else None
        if existing is None:
            raise
    return client.update_event(target, existing["id"], {"recurrence": None, **body, "status": "confirmed"})


def _other_calendar(calendar_id: str) -> str:
    """Of the makerspace's Member and Public calendars, the one that is not ``calendar_id``; ``""`` for none."""
    from core.models import SiteConfiguration

    config = SiteConfiguration.load()
    calendars = (config.member_google_calendar_id, config.public_google_calendar_id)
    return next((other for other in calendars if other and other != calendar_id), "")


def delete_event_copy(client: GoogleCalendarClient, event: CommunityEvent) -> None:
    """Delete an event's Google copy from the calendar it is on; one already gone counts, any other failure raises."""
    try:
        client.delete_event(event.google_calendar_id, event.google_event_id)
    except GoogleCalendarError as exc:
        if not _is_gone(exc):
            raise
        elsewhere = _other_calendar(event.google_calendar_id)  # where a move whose answer was lost took it
        if elsewhere:
            delete_google_copy(client, elsewhere, event.google_event_id)


def _move_copy(client: GoogleCalendarClient, event: CommunityEvent, target: str) -> dict[str, Any] | None:
    """Move the event's copy to ``target`` and return it there, or None when neither calendar has one.

    A move that finds nothing (404 or 410) may have happened already, in a push whose answer was
    lost, so the destination is looked at before anything is made again; and a copy still on its
    old calendar means the move itself was refused, never that a second one is wanted.
    """
    try:
        return client.move_event(event.google_calendar_id, event.google_event_id, target)
    except GoogleCalendarError as exc:
        if not _is_gone(exc):
            raise
        already_there = _copy_on(client, target, event.google_event_id)
        if already_there is None and _copy_on(client, event.google_calendar_id, event.google_event_id) is not None:
            raise
        return already_there


def _copy_on(client: GoogleCalendarClient, calendar_id: str, event_id: str) -> dict[str, Any] | None:
    """The live event ``event_id`` on a calendar, or None when it is not there or was deleted."""
    try:
        item = client.get_event(calendar_id, event_id)
    except GoogleCalendarError as exc:
        if _is_gone(exc):
            return None
        raise
    return None if item.get("status") == "cancelled" else item


def _changes(event: CommunityEvent, body: dict[str, Any]) -> dict[str, Any]:
    """``body`` as a change to the event's Google copy, where leaving a field out leaves it alone.

    An event made in Google (#1953) whose times and dates are still the ones Google has is sent
    without them: writing a series' schedule again could cost the replies guests gave for one
    date. A single date of a Google series has no repeat of its own to clear.
    """
    if event.google_schedule and event.google_schedule == schedule_fingerprint(event, event.skipped_dates):
        return {key: value for key, value in body.items() if key not in ("start", "end", "recurrence")}
    return body if event.is_date_of_google_series else {"recurrence": None, **body}


def schedule_fingerprint(event: CommunityEvent, skipped: Collection[date]) -> str:
    """When the event happens, as two short hashes: its start, end and rule, then the dates ``skipped``."""
    when = [event.starts_at.timestamp(), event.ends_at.timestamp(), event.ical_rrule()]
    return ":".join(
        hashlib.sha256(json.dumps(part).encode()).hexdigest()[:31] for part in (when, sorted(map(str, skipped)))
    )


def times_changed(event: CommunityEvent) -> bool:
    """Whether a Google-made event's start, end or rule differ from what Google has; a skipped date does not count."""
    return event.google_schedule.partition(":")[0] != schedule_fingerprint(event, ()).partition(":")[0]


GUESTS_STAY = "People are invited to this event in Google Calendar, so its audience cannot be changed."
DATES_STAY = "Some dates of this event were changed on their own in Google Calendar, so its audience cannot be changed."
SAVE_FIRST = (
    "Some dates of this event were changed on their own in Google Calendar. "
    "Save it once with the times and repeat as they are, then change them."
)
TIMES_STAY = (
    "Some dates of this event were changed on their own in Google Calendar and have guests, "
    "so its times and repeat cannot be changed here."
)
UNREADABLE = "Google Calendar could not be reached, so this cannot be changed right now. Try again in a few minutes."


def has_guests(item: dict[str, Any]) -> bool:
    """Whether anyone is invited to a Google event: a person, not the calendar itself or a room."""
    return any(
        not (attendee.get("self") or attendee.get("organizer") or attendee.get("resource"))
        for attendee in item.get("attendees", [])
    )


def audience_hold(event: CommunityEvent) -> str:
    """Why the event's audience, which is the calendar it is on, must stay; ``""`` when it may change.

    Moving an event hands it to another organizer, and Google does not say its guests come along,
    so one with guests stays. A series some of whose dates are events of their own here would
    leave them behind.
    """
    if not (event.google_event_id and event.google_calendar_id):
        return ""
    if event.is_date_of_google_series or event.dates_kept_on_google():
        return DATES_STAY
    client = GoogleCalendarClient.from_settings()
    if not client.enabled:
        return ""
    try:
        item = client.get_event(event.google_calendar_id, event.google_event_id)
        dates = (
            client.list_instances(event.google_calendar_id, event.google_event_id, until=timezone.now() + DATES_HORIZON)
            if item.get("recurrence")
            else []
        )
    except GoogleCalendarError as exc:
        return "" if _is_gone(exc) else UNREADABLE
    return GUESTS_STAY if any(has_guests(found) for found in [item, *dates]) else ""


def schedule_hold(event: CommunityEvent) -> str:
    """Why a series' times and repeat must stay; ``""`` when they may change.

    Changing them makes the dates that are events of their own here anew on Google
    (:meth:`~membership.models.CommunityEvent.release_google_dates`), and a service account may
    not invite anyone, so a date with guests would lose them.
    """
    kept = event.events_kept_on_google()
    client = GoogleCalendarClient.from_settings() if kept else None
    if client is None or not client.enabled:
        return ""
    try:
        found = [_copy_on(client, one.google_calendar_id, one.google_event_id) for one in kept]
    except GoogleCalendarError:
        return UNREADABLE
    return TIMES_STAY if any(item is not None and has_guests(item) for item in found) else ""


def delete_google_copy(client: GoogleCalendarClient, calendar_id: str, event_id: str) -> None:
    """Delete one Google copy; a 404 or 410 (already gone) counts as deleted, anything else raises."""
    try:
        client.delete_event(calendar_id, event_id)
    except GoogleCalendarError as exc:
        if not _is_gone(exc):
            raise


def _is_gone(exc: GoogleCalendarError) -> bool:
    """True when the wrapped API error says the remote event no longer exists (404/410), or it reads as cancelled."""
    return isinstance(exc, GoogleCalendarGone) or _status_of(exc) in (404, 410)


def _is_conflict(exc: GoogleCalendarError) -> bool:
    """True when the wrapped API error says the identifier is already taken (409)."""
    return _status_of(exc) == 409


def _status_of(exc: GoogleCalendarError) -> int | None:
    """The HTTP status behind a wrapped ``HttpError``, or None for a transport or auth failure."""
    status = getattr(getattr(exc.__cause__, "resp", None), "status", None)
    return status if isinstance(status, int) else None


def remove_community_event(event: CommunityEvent) -> None:
    """Delete the event from Google (best-effort) BEFORE the FOG row is deleted.

    A stale remote event on a delete failure is a minor, loggable residue — the FOG
    delete still proceeds.
    """
    client = GoogleCalendarClient.from_settings()
    if client.enabled and event.google_event_id and event.google_calendar_id:
        try:
            delete_event_copy(client, event)
        except GoogleCalendarError:
            logger.warning("Google Calendar delete failed for event %s; leaving a stale remote event.", event.pk)


# --- Class dates (#1512) -------------------------------------------------------


def build_session_body(session: ClassSession) -> dict[str, Any]:
    """The Google event body for one class date (#1512).

    The class title with its date suffix stripped (as the calendar shows it), the description's
    plain text cut to :data:`CLASS_DESCRIPTION_CUT` followed by the class page on the public
    class site, :data:`CLASS_LOCATION`, and Portland times. Never a recurrence: every date is
    its own event.
    """
    from classes.templatetags.classes_tags import strip_date_suffix

    offering = session.class_offering
    details = offering.description_text[:CLASS_DESCRIPTION_CUT]
    description = f"{details}\n\n{offering.public_url}" if details else offering.public_url
    return {
        "summary": strip_date_suffix(offering.title),
        "location": CLASS_LOCATION,
        "description": description,
        "start": {"dateTime": session.starts_at.isoformat(), "timeZone": _EVENT_TIMEZONE},
        "end": {"dateTime": session.ends_at.isoformat(), "timeZone": _EVENT_TIMEZONE},
    }


def google_body_fingerprint(body: dict[str, Any]) -> str:
    """SHA-256 of an event body, so the daily reconcile can tell an unchanged date from a changed one without a call."""
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def push_class_session(session: ClassSession, *, client: GoogleCalendarClient | None = None) -> None:
    """Insert or update one class date on the Public Google Calendar; set its sync fields (#1512).

    The twin of :func:`push_community_event` for a :class:`classes.models.ClassSession`: the
    same two gates, the Public calendar only, and it NEVER raises: PENDING with the reason when
    sync is off or no Public calendar is linked, FAILED with the error when Google refuses. Does
    not itself save; ``ClassSession.push_to_google`` persists the fields. ``client`` lets the
    daily reconcile build one client for every date.

    A copy whose update answers 404 or 410 was deleted on Google by hand: the date is inserted
    again. A stored calendar id other than the Public one (the admin changed the setting) has
    its old copy deleted first, as an event's target change does. The body's fingerprint is
    stored with a successful push.
    """
    from classes.models import ClassSession as CS
    from core.models import SiteConfiguration

    if client is None:
        client = GoogleCalendarClient.from_settings()
    config = SiteConfiguration.load()
    if not (client.enabled and config.google_calendar_sync_enabled):
        _mark(session, CS.SyncState.PENDING, GoogleCalendarConfig.SYNC_OFF)
        return
    target = config.public_google_calendar_id
    if not target:
        _mark(session, CS.SyncState.PENDING, GoogleCalendarConfig.NO_CALENDAR)
        return

    body = build_session_body(session)
    try:
        if session.google_event_id and session.google_calendar_id != target:
            delete_google_copy(client, session.google_calendar_id, session.google_event_id)
            session.google_event_id = ""
        if session.google_event_id:
            try:
                g = client.update_event(target, session.google_event_id, body)
            except GoogleCalendarError as exc:
                if not _is_gone(exc):
                    raise
                g = _insert_session(client, target, session, body)
        else:
            g = _insert_session(client, target, session, body)
        session.google_event_id = g["id"]
        session.google_ical_uid = g.get("iCalUID") or session.google_ical_uid
        session.google_calendar_id = target
        session.google_payload_hash = google_body_fingerprint(body)
        _mark(session, CS.SyncState.SYNCED, "")
    except GoogleCalendarError as exc:
        _mark(session, CS.SyncState.FAILED, str(exc)[:_SYNC_ERROR_MAX])


def _insert_session(
    client: GoogleCalendarClient, target: str, session: ClassSession, body: dict[str, Any]
) -> dict[str, Any]:
    """Insert the date under plfog's own iCal UID, written to the row first (#1512).

    The UID is on the row before Google answers, so a crash between the call and the save
    leaves an echo the feed read still skips. The next pass then inserts again under the same
    UID, which Google refuses (409): the copy carrying it, live or cancelled (deleted by hand),
    is updated back to ``confirmed`` with the body under its own id, so the row's UID is always
    the UID of whatever copy exists. When nothing at all holds the UID the 409 propagates and the
    date reads FAILED with it: a copy is never made under a UID the row does not hold, because a
    crash before the row learned that UID would leave a copy nothing names.
    """
    uid = session.claim_google_uid()
    try:
        return client.insert_event(target, {**body, "iCalUID": uid})
    except GoogleCalendarError as exc:
        if not _is_conflict(exc):
            raise
        existing = client.find_event(target, uid)
        if existing is None:
            raise
        return client.update_event(target, existing["id"], {**body, "status": "confirmed"})


def remove_class_session_copy(session: ClassSession, *, client: GoogleCalendarClient | None = None) -> bool:
    """Delete one class date's Google copy (#1512); True when nothing of it is left on Google.

    Never pushed is True. A disabled client (sync off) is False with nothing recorded: the ids
    stay, so the reconcile removes the copy once sync is back. A refused delete records FAILED
    with the reason and is False; a copy already gone counts as removed.
    """
    from classes.models import ClassSession as CS

    if not (session.google_event_id and session.google_calendar_id):
        return True
    if client is None:
        client = GoogleCalendarClient.from_settings()
    if not client.enabled:
        return False
    try:
        delete_google_copy(client, session.google_calendar_id, session.google_event_id)
    except GoogleCalendarError as exc:
        _mark(session, CS.SyncState.FAILED, f"Could not remove it from Google Calendar: {exc}"[:_SYNC_ERROR_MAX])
        return False
    return True
