"""Discord Guild Scheduled Events API client + push service (FOG → Discord, one-way).

Mirrors :mod:`core.integrations.google_calendar` shape-for-shape: build via
:meth:`DiscordScheduledEventsClient.from_settings`, check ``.enabled``, and **never raise
to the caller** — a Discord outage records a ``discord_sync_error`` on the event and the
FOG save proceeds regardless.

The bot REST auth is reused verbatim from :mod:`core.events.discord_dm`
(``bot_token`` / ``_auth_headers`` / ``API_BASE``). Two gates make a client ``enabled``:
the admin runtime toggle (``SiteConfiguration.discord_events_sync_enabled``) and a linked
Discord server (``SiteConfiguration.discord_server_id``) plus a non-blank
``DISCORD_BOT_TOKEN``. Any blank → a disabled client, never a raise.

The model (:class:`membership.models.CommunityEvent`) delegates here via a lazy import
(``push_to_discord`` / ``remove_from_discord``), keeping the ``membership → core`` layering
clean — exactly as ``push_to_google`` does.

.. note::
    **Recurrence-map limits are build-time-verify (§5.3 of the spec).** The
    :func:`_recurrence_rule_for` mapping (which ``frequency`` / ``interval`` / ``by_*``
    combinations Discord accepts, whether ``by_n_weekday`` forbids ``interval > 1``,
    whether Monday is weekday ``0``, whether YEARLY supports an nth-weekday, and whether
    the ``recurrence_rule`` object needs its own ``start`` matching
    ``scheduled_start_time``) is implemented from early-2026 documentation knowledge and
    Discord iterates on this endpoint. Confirm each row against a real (or sandbox-server)
    call before go-live; a newly-supported cadence just moves a row from "fallback" to
    "mappable". EXTERNAL events also *require* ``scheduled_end_time`` +
    ``entity_metadata.location`` — omitting either is a hard 400, not a soft degrade.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

import httpx

from core.events.discord_dm import API_BASE, _auth_headers, bot_disabled, bot_token

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from membership.models import CommunityEvent
    from membership.repeats import RepeatRule

logger = logging.getLogger(__name__)

# The one-and-only default venue for an event whose ``location`` is blank — Discord's
# EXTERNAL entity requires a 1–100 char ``entity_metadata.location`` (a blank 400s).
DEFAULT_LOCATION = "Past Lives Makerspace"

_TIMEOUT_SECONDS = 5.0
_RATE_LIMIT_MAX_WAIT_SECONDS = 15.0
_RATE_LIMIT_MAX_ATTEMPTS = 3  # the initial send + up to 2 retries
_SYNC_ERROR_MAX = 500
_NAME_MAX = 100
_LOCATION_MAX = 100
_DESCRIPTION_MAX = 1000
_ENTITY_TYPE_EXTERNAL = 3
_PRIVACY_GUILD_ONLY = 2
_FREQUENCY_MONTHLY = 1
_FREQUENCY_WEEKLY = 2
# How far ahead to look for the next concrete occurrence of an unmappable-cadence event.
_FALLBACK_HORIZON_DAYS = 366
# Ceiling on the photo we will read back and send as a cover image. Uploads are already
# capped (``MAX_UPLOAD_IMAGE_BYTES``) and downscaled to the hero long edge on save, so a file
# above this is an old or odd row rather than the norm; it gets no cover instead of a slow
# push. Discord takes the cover as base64, which inflates the payload by about a third.
_COVER_IMAGE_MAX_BYTES = 6 * 1024 * 1024


class DiscordEventsError(Exception):
    """A Discord Scheduled Events API call failed (wrapped so callers record a sync error)."""


class DiscordEventsConfig:
    """Sentinel copy for the "why we're not pushing" reasons, so tests + the service share
    one source of truth."""

    SYNC_OFF = "Discord Events sync is off."
    STUDIO_HOURS = "Studio hours are not pushed to Discord."
    SERIES_ENDED = "An ended series is not kept on Discord."


class DiscordScheduledEventsClient:
    """Minimal Discord Guild Scheduled Events client. Disabled when the toggle is off, the
    bot token is blank, or no Discord server is linked."""

    def __init__(self, *, enabled: bool, server_id: str) -> None:
        self._enabled = enabled
        self._server_id = server_id

    @classmethod
    def from_settings(cls) -> DiscordScheduledEventsClient:
        """Build a client from ``settings`` + ``SiteConfiguration``.

        Returns a disabled client (``enabled is False``) when the admin toggle is off, the
        ``DISCORD_BOT_TOKEN`` is blank, or no ``discord_server_id`` is set — never raises,
        so a mis-set config degrades to "sync off", not a 500.
        """
        from core.models import SiteConfiguration

        config = SiteConfiguration.load()
        server_id = (config.discord_server_id or "").strip()
        enabled = bool(bot_token() and server_id and config.discord_events_sync_enabled)
        return cls(enabled=enabled, server_id=server_id)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def server_id(self) -> str:
        return self._server_id

    def insert_event(
        self, server_id: str, body: dict[str, Any], *, retry_on_rate_limit: bool = False
    ) -> dict[str, Any]:
        """Create a Scheduled Event; return the event resource (with ``id``)."""
        return self._execute(
            "POST", f"/guilds/{server_id}/scheduled-events", json=body, retry_on_rate_limit=retry_on_rate_limit
        )

    def update_event(
        self, server_id: str, event_id: str, body: dict[str, Any], *, retry_on_rate_limit: bool = False
    ) -> dict[str, Any]:
        """Patch an existing Scheduled Event; return the updated event resource."""
        return self._execute(
            "PATCH",
            f"/guilds/{server_id}/scheduled-events/{event_id}",
            json=body,
            retry_on_rate_limit=retry_on_rate_limit,
        )

    def list_event_ids(self, server_id: str, *, retry_on_rate_limit: bool = False) -> set[str]:
        """The ids of the server's live Scheduled Events (``GET /guilds/{id}/scheduled-events``).

        One call returns them all; a copy deleted by hand on Discord is missing from it.
        """
        # This endpoint returns a JSON array; _execute is annotated for the dict-shaped calls.
        events = cast(
            "list[dict[str, Any]]",
            self._execute("GET", f"/guilds/{server_id}/scheduled-events", retry_on_rate_limit=retry_on_rate_limit),
        )
        return {str(event["id"]) for event in events}

    def list_interested_user_ids(self, server_id: str, event_id: str) -> "list[str]":
        """Every Discord user id marked Interested on a Scheduled Event, paginated.

        Walks ``GET /guilds/{id}/scheduled-events/{id}/users`` in pages of 100 (Discord's
        cap) using the ``after`` cursor until a short page arrives. Raises
        :class:`DiscordEventsError` like every other call — the sync skips that event and
        moves on.
        """
        ids: list[str] = []
        after = ""
        while True:
            path = f"/guilds/{server_id}/scheduled-events/{event_id}/users?limit=100&with_member=false"
            if after:
                path += f"&after={after}"
            # This endpoint returns a JSON array; _execute is annotated for the dict-shaped
            # calls, so narrow the actual shape here.
            page = cast("list[dict[str, Any]]", self._execute("GET", path))
            ids.extend(row["user"]["id"] for row in page)
            if len(page) < 100:
                return ids
            after = ids[-1]

    def delete_event(self, server_id: str, event_id: str, *, retry_on_rate_limit: bool = False) -> None:
        """Delete a Scheduled Event. Wraps API errors (caller catches one type)."""
        self._execute(
            "DELETE", f"/guilds/{server_id}/scheduled-events/{event_id}", retry_on_rate_limit=retry_on_rate_limit
        )

    @staticmethod
    def _execute(
        method: str, path: str, *, json: dict[str, Any] | None = None, retry_on_rate_limit: bool = False
    ) -> dict[str, Any]:
        """Run a bot-authed REST call, translating any failure into :class:`DiscordEventsError`
        so callers catch one exception type (mirrors ``GoogleCalendarClient._execute``).

        Both a transport failure (``httpx.HTTPError``) and a non-2xx status become a
        ``DiscordEventsError``; a 2xx with an empty body (a ``DELETE`` 204) returns ``{}``.
        With ``retry_on_rate_limit`` a 429 is retried up to ``_RATE_LIMIT_MAX_ATTEMPTS - 1``
        more times, each after Discord's ``Retry-After`` — the scheduled-events bucket is
        tiny, so the daily mirror's burst of ~a-dozen calls reliably trips it mid-run, at
        times on consecutive calls; waiting the advertised second or two each time clears it.
        Only batch paths opt in: an interactive FOG save should fail fast into the retry
        cron, not hang the request sleeping. A 429 without the flag, or with no usable or
        too-long ``Retry-After`` on any attempt, raises immediately.
        """
        # A blank token (unset) never builds a request: callers
        # already check ``enabled``, and this keeps a client built any other way honest.
        if bot_disabled("scheduled events call"):
            raise DiscordEventsError("Discord bot token is blank; nothing was sent.")
        response = DiscordScheduledEventsClient._send(method, path, json=json)
        attempts = 1
        while response.status_code == 429 and retry_on_rate_limit and attempts < _RATE_LIMIT_MAX_ATTEMPTS:
            retry_after = _retry_after_seconds(response)
            if retry_after is None or retry_after > _RATE_LIMIT_MAX_WAIT_SECONDS:
                break
            time.sleep(retry_after)
            response = DiscordScheduledEventsClient._send(method, path, json=json)
            attempts += 1
        if not response.is_success:
            raise DiscordEventsError(f"Discord API {response.status_code}: {response.text[:300]}")
        return response.json() if response.content else {}

    @staticmethod
    def _send(method: str, path: str, *, json: dict[str, Any] | None = None) -> httpx.Response:
        """One raw REST call; only transport failures raise (as :class:`DiscordEventsError`)."""
        try:
            return httpx.request(
                method,
                f"{API_BASE}{path}",
                json=json,
                headers=_auth_headers(),
                timeout=_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise DiscordEventsError(str(exc)) from exc


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Seconds Discord asks us to wait on a 429, or ``None`` when absent/unparseable."""
    header = response.headers.get("Retry-After")
    if not header:
        return None
    try:
        return float(header)
    except ValueError:
        return None


def _build_description(event: CommunityEvent) -> str:
    """The Discord event description: a "Join online" line first (when set) so it's visible
    above the fold, then the event's own description (if any), a blank line, then the
    absolute public URL — so the entry is actionable, not a dead title."""
    parts: list[str] = []
    if event.video_url:
        parts.append(f"Join online: {event.video_url}")
    # Plain text, never the stored editor HTML (#831).
    details = event.description_text
    if details:
        parts.append(details)
    parts.append(event.public_url)
    return "\n\n".join(parts)


def _crosses_utc_date_line(event: CommunityEvent) -> bool:
    """Whether the event's local wall-clock start lands on the next calendar day in UTC under
    either of the zone's offsets (standard or daylight), so under any clock change.

    Checked against both offsets, not just the anchor's: a 4:30 PM Portland start is 23:30
    UTC the same day in summer and 00:30 UTC the next day in winter, and a monthly rule that
    held in July would snap to the wrong week in November.
    """
    from django.utils import timezone

    local = timezone.localtime(event.starts_at)
    naive = local.replace(tzinfo=None)
    for probe in (
        datetime(local.year, 1, 1, 12, tzinfo=local.tzinfo),
        datetime(local.year, 7, 1, 12, tzinfo=local.tzinfo),
    ):
        offset = probe.utcoffset()
        if offset is not None and (naive - offset).date() != local.date():
            return True
    return False


def _native_rule(event: CommunityEvent) -> RepeatRule | None:
    """The event's stored rule when it is a shape Discord's API is documented to accept, else None.

    Discord's recurrence rule (docs.discord.com, Guild Scheduled Event, "System limitations",
    read 2026-12-19) takes, besides daily sets FOG never makes: weekly on exactly one weekday
    with an interval of 1 or 2; monthly on one nth weekday (``by_n_weekday``, n 1 to 5) with
    an interval of 1; yearly on one month and day of month. Only the first two are mapped:
    - weekly, one plain weekday, every week or every other week;
    - monthly, one weekday in week 1 to 4, every month, when the start stays on its local
      calendar day in UTC all year (see :func:`_crosses_utc_date_line`).
    The last weekday (``-1``) has no Discord form: ``n=5`` is the 5th weekday, which a month
    with four lacks, so a last-weekday series is not mapped (before #1780 it went as ``n=5``
    while FOG and Google kept the last weekday). Everything else (several weekdays, a day of
    the month, every 2+ months, yearly) takes the single-next-occurrence fallback.
    """
    from membership.repeats import RepeatRule

    if not event.is_recurring:
        return None
    rule = RepeatRule.parse(event.rrule)
    if rule.by_month or rule.by_month_day or len(rule.by_day) != 1:
        return None
    ordinal = rule.by_day[0][0]
    if rule.freq == "WEEKLY":
        return rule if rule.interval in (1, 2) and ordinal is None else None
    if rule.freq == "MONTHLY" and rule.interval == 1 and ordinal in (1, 2, 3, 4):
        return None if _crosses_utc_date_line(event) else rule
    return None


def pushes_as_native_series(event: CommunityEvent) -> bool:
    """Whether Discord can hold this event as one recurring Scheduled Event (a rule), as
    opposed to the single-next-occurrence fallback.

    Only a shape :func:`_native_rule` maps can. The cron uses this to catch a series that was
    pushed as a rule before the map tightened.

    Nor can a series with a skipped date today or later (#1760): Discord's public API has no
    way to except one date from a rule, so the series takes the fallback, whose dates come
    from :meth:`~membership.models.CommunityEvent.occurrences_in` and so leave the skipped
    date out, until its last skipped date has passed or is restored. Nor a series with a last
    date (#1953): Discord's rule cannot stop on one.
    """
    from django.utils import timezone

    if event.series_ends_on is not None:
        return False
    today = timezone.localdate()
    if any(on >= today for on in event.skipped_dates):
        return False
    return _native_rule(event) is not None


def _recurrence_rule_for(event: CommunityEvent, start: datetime) -> dict[str, Any] | None:
    """Map a :class:`CommunityEvent` recurrence to a Discord ``recurrence_rule`` dict anchored
    at ``start``, the instant being sent as ``scheduled_start_time``.

    Returns a dict for the cadences Discord natively expresses (weekly, and monthly-by-weekday
    when the start sits on the same calendar day in UTC as in Portland all year) and ``None``
    for a one-off event and for the cadences it cannot express — a ``None`` routes the caller
    to the single-next-occurrence fallback (§5.3). Weekday encoding is ``0=Monday … 6=Sunday``
    (Python ``weekday()`` == Discord's convention). See the module docstring: these limits are
    build-time-verify.

    Both halves of the rule are computed from the **UTC** value of ``start``, never local
    time and never the series anchor: Discord expands the rule on the UTC calendar from the
    ``scheduled_start_time`` it is sent (dateutil rrule semantics, reproduced in the spec's
    ``_discord_series`` and checked against a live series 2026-10-09), and a Portland evening
    event from 5 PM PDT (4 PM PST) onward crosses the UTC date line, so its UTC weekday is one
    day later than its local weekday. Sending the local weekday made Discord snap the whole
    series a day early (a Thursday 5–8 PM meeting displayed as Wednesday 5–8 PM, 2026-07-28).
    The rule follows the pushed start rather than the anchor because the clock change moves
    the UTC weekday of a 4–5 PM series: 4:30 PM Thursday is Thursday 23:30 UTC in summer and
    Friday 00:30 UTC in winter, and the series is re-anchored at each change (see
    :func:`series_needs_reanchor`).

    The **monthly** rule is the one exception to "from the pushed start": its week and weekday
    come from the stored rule (#1780), which under the gate below is its UTC position in every
    month, rather than whichever week the pushed occurrence happens to land in.

    A monthly series that crosses the date line has no rule at all. Discord counts the nth
    weekday on the UTC calendar, and "the nth Saturday in UTC" is not "the nth Friday in
    Portland": the first Friday of August 2026 was the 7th, so its UTC instant was the *second*
    Saturday, and the rule ``{"n": 2, "day": 5}`` put the First Friday Art Walk on the second
    Friday of every later month (the live bug, 2026-10-09). Keeping the local ordinal with the
    UTC weekday fails the other way, in every month that starts on a Saturday (July 31 for
    August 2026, April 30 for May 2027). So such a series is unmappable and takes the fallback,
    whose dates come from FOG's own local-calendar
    :meth:`~membership.models.CommunityEvent.occurrences_in`.
    """
    from datetime import UTC

    if not pushes_as_native_series(event):
        return None
    rule = cast("RepeatRule", _native_rule(event))
    if rule.freq == "WEEKLY":
        return {
            "frequency": _FREQUENCY_WEEKLY,
            "interval": rule.interval,
            "by_weekday": [start.astimezone(UTC).weekday()],
        }
    ordinal, weekday = rule.by_day[0]
    return {"frequency": _FREQUENCY_MONTHLY, "interval": 1, "by_n_weekday": [{"n": ordinal, "day": weekday}]}


def next_occurrence(event: CommunityEvent) -> datetime | None:
    """The next concrete start datetime (>= now) of a recurring event, within the fallback
    horizon, or ``None`` when the series has no occurrence in that window yet."""
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    today = timezone.localdate(now)
    horizon = today + timedelta(days=_FALLBACK_HORIZON_DAYS)
    for occ in event.occurrences_in(today, horizon):
        if occ >= now:
            return occ
    return None


def _series_start(event: CommunityEvent) -> datetime:
    """The instant a native series is pushed at: its next occurrence (>= now) in local
    wall-clock time, or the anchor itself while that is still ahead or beyond the horizon.

    Never the anchor once it has passed: Discord rejects a ``scheduled_start_time`` in the
    past (``GUILD_SCHEDULED_EVENT_SCHEDULE_PAST``), which is why every edit of a weekly
    meeting after its first date failed to reach Discord until 2026-10-10. And the next
    occurrence carries the UTC offset in force on its own date, which is what keeps the
    series at its local time across a clock change.
    """
    if not event.is_recurring:
        return event.starts_at
    return next_occurrence(event) or event.starts_at


def _occurrence_in_progress(event: CommunityEvent) -> bool:
    """Whether one of the event's occurrences is running right now."""
    from datetime import timedelta

    from django.utils import timezone

    now = timezone.now()
    duration = event.ends_at - event.starts_at
    today = timezone.localdate(now)
    for occ in event.occurrences_in(today - timedelta(days=duration.days + 1), today):
        if occ <= now < occ + duration:
            return True
    return False


def series_needs_reanchor(event: CommunityEvent) -> bool:
    """Whether the series Discord holds for a synced native event drifted from its local time.

    Discord keeps a rule at the fixed UTC instant it was last given, with no time zone, so a
    5 PM Portland series pushed in summer (00:00 UTC) shows 4 PM all winter. The cron asks
    this each tick: when the next occurrence's UTC time of day differs from the one last
    pushed (``discord_pushed_start``), a re-push PATCHes the same Discord event with the next
    occurrence as its start, and the series reads at its local time again until the next
    change. A row pushed before ``discord_pushed_start`` existed is re-anchored once.

    Never while an occurrence is running: :func:`_series_start` would skip the running one,
    and a PATCH that moves an ACTIVE Discord event's start a week out either fails until it
    ends or moves it out from under the people at it. The last occurrence before a clock
    change is exactly when the drift first shows, so the first tick after it ends re-anchors,
    still days before the change.
    """
    from datetime import UTC

    if _occurrence_in_progress(event):
        return False
    if event.discord_pushed_start is None:
        return True
    pushed = event.discord_pushed_start.astimezone(UTC)
    return _series_start(event).astimezone(UTC).timetz() != pushed.timetz()


def _cover_image_data_uri(event: CommunityEvent) -> str:
    """The event's photo as a ``data:`` URI for the Scheduled Event cover, or ``""``.

    Discord takes a cover image as base64 bytes in the body, not as a URL, so unlike the
    #calendar card (which hands Discord a link and lets it fetch) this has to read the object
    back out of storage while the push is in flight. That makes it the one part of a push
    that depends on the bucket answering, so **every** failure returns ``""`` and is logged:
    a missing object, an unreadable one, a bucket that is slow or down, or a file above
    :data:`_COVER_IMAGE_MAX_BYTES`. A picture must never be the reason a calendar sync fails.
    """
    import base64
    import mimetypes

    if not event.photo:
        return ""
    try:
        size = event.photo.size
        if size > _COVER_IMAGE_MAX_BYTES:
            logger.info("Discord cover skipped for event %s: %d bytes is over the cap", event.pk, size)
            return ""
        with event.photo.open("rb") as handle:
            raw = handle.read()
    except Exception:  # storage is a network call: any failure degrades to no cover
        logger.warning("Discord cover skipped for event %s: the photo could not be read", event.pk, exc_info=True)
        return ""
    mime = mimetypes.guess_type(event.photo.name or "")[0] or "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _build_scheduled_event_body(event: CommunityEvent, *, occurrence: datetime | None = None) -> dict[str, Any]:
    """Build the Discord Scheduled Event payload for a :class:`CommunityEvent`.

    All FOG events are off-Discord (physical), so they are ``entity_type = 3`` (EXTERNAL),
    which *requires* ``scheduled_end_time`` + ``entity_metadata.location`` (a blank location
    falls back to the video link when set, then :data:`DEFAULT_LOCATION`) — a purely-online
    event should not read as happening at the makerspace, while a physical location always
    wins (the join link still shows in the description). When ``occurrence`` is given (the
    unmappable fallback, §5.3) the event is pushed as a single instance at that start with no
    ``recurrence_rule``; otherwise a mappable cadence carries its ``recurrence_rule``.

    An event with a photo also carries it as the cover ``image``, which is what Discord shows
    as the banner in its Events tab. That read can fail where nothing else here can (it goes
    to object storage), so :func:`_cover_image_data_uri` swallows its own failures and the
    key is simply absent — the event still syncs, without a banner.

    A series starts at :func:`_series_start`, its next occurrence, never a passed anchor.
    """
    start = occurrence if occurrence is not None else _series_start(event)
    end = start + (event.ends_at - event.starts_at)
    location = event.location or event.video_url or DEFAULT_LOCATION
    body: dict[str, Any] = {
        "name": event.title[:_NAME_MAX],
        "privacy_level": _PRIVACY_GUILD_ONLY,
        "entity_type": _ENTITY_TYPE_EXTERNAL,
        "scheduled_start_time": start.isoformat(),
        "scheduled_end_time": end.isoformat(),
        "entity_metadata": {"location": location[:_LOCATION_MAX]},
        "description": _build_description(event)[:_DESCRIPTION_MAX],
    }
    cover = _cover_image_data_uri(event)
    if cover:
        body["image"] = cover
    if occurrence is None:
        rule = _recurrence_rule_for(event, start)
        if rule is not None:
            # Discord requires the rule to carry its own start matching scheduled_start_time
            # (omitting it is a hard 400: recurrence_rule.start BASE_TYPE_REQUIRED —
            # confirmed against the live API 2026-07-21).
            rule["start"] = start.isoformat()
            body["recurrence_rule"] = rule
    return body


def _mark(event: CommunityEvent, state: str, error: str) -> None:
    """Set the in-memory Discord sync bookkeeping fields; the caller (the model method) saves."""
    from django.utils import timezone

    from membership.models import CommunityEvent as CE

    event.discord_sync_state = state
    event.discord_sync_error = error
    if state == CE.SyncState.SYNCED:
        event.discord_synced_at = timezone.now()


def _retire_native_series(client: DiscordScheduledEventsClient, event: CommunityEvent) -> bool:
    """Delete the Discord series an event holds under a native rule, ahead of its re-push as a
    single occurrence. True once the series is gone (deleted, or already a 404).

    On any other failure the row is marked FAILED with the series id **kept**, so the retry
    cron runs the whole push again next tick, rather than a wrong series orphaned on Discord
    with no trace of which one it was; returns False so the caller stops.
    """
    from membership.models import CommunityEvent as CE

    try:
        client.delete_event(client.server_id, event.discord_event_id)
    except DiscordEventsError as exc:
        if "404" not in str(exc):
            logger.warning("Discord series %s delete failed for event %s: %s", event.discord_event_id, event.pk, exc)
            _mark(event, CE.SyncState.FAILED, f"Old series {event.discord_event_id}: {exc}"[:_SYNC_ERROR_MAX])
            return False
    event.discord_event_id = ""
    return True


def _retire_single_occurrence(client: DiscordScheduledEventsClient, event: CommunityEvent) -> bool:
    """Clear the single date a series holds on Discord as its fallback, ahead of its push as a
    native rule again (its skipped dates passed or were restored, #1760). True once it is out
    of the way.

    A date still to come is deleted, or Discord would show it twice: once on its own and once
    as the new series' first date. One that has begun has completed, or will, on Discord and
    cannot be PATCHed into a series, so only its id is dropped. A failed delete marks the row
    FAILED with the id kept, as :func:`_retire_native_series` does, so the retry cron runs the
    whole push again.
    """
    from django.utils import timezone

    from membership.models import CommunityEvent as CE

    pushed = event.discord_pushed_occurrence
    if pushed is not None and pushed > timezone.now():
        try:
            client.delete_event(client.server_id, event.discord_event_id)
        except DiscordEventsError as exc:
            if "404" not in str(exc):
                logger.warning("Discord event %s delete failed for event %s: %s", event.discord_event_id, event.pk, exc)
                _mark(event, CE.SyncState.FAILED, f"Old single date {event.discord_event_id}: {exc}"[:_SYNC_ERROR_MAX])
                return False
    event.discord_event_id = ""
    return True


def push_community_event(event: CommunityEvent, *, actor: User | None = None) -> None:
    """Create or update the event as a Discord Guild Scheduled Event; set the sync fields.

    NEVER raises — records ``IDLE`` (studio hours), ``PENDING`` (sync off), or ``FAILED``
    (API error) instead, so the FOG save is never rolled back. Does not itself save; the
    model's ``push_to_discord`` persists the mutated fields.

    Studio hours are ambient standing hours and are never pushed (the first of the three
    guard sites — the ``needs_discord_push`` queryset and the ``push_to_discord`` delegator
    are the other two). An unmappable-cadence event is pushed as its single next occurrence
    and rolled forward nightly (§5.3); when it has already rolled past its stored occurrence
    the old Discord event has auto-completed and cannot be PATCHed, so a fresh one is created.
    """
    from membership.models import CommunityEvent as CE

    if event.event_type == CE.EventType.STUDIO_HOURS:
        _mark(event, CE.SyncState.IDLE, DiscordEventsConfig.STUDIO_HOURS)
        return

    # from_settings() already folds discord_events_sync_enabled into client.enabled, so this
    # guard needs no second SiteConfiguration.load() — one config query per event, not two.
    client = DiscordScheduledEventsClient.from_settings()
    if not client.enabled:
        _mark(event, CE.SyncState.PENDING, DiscordEventsConfig.SYNC_OFF)
        return

    if event.is_recurring and event.series_ends_on is not None and next_occurrence(event) is None:
        _remove_ended_series(client, event)
        return
    if event.is_recurring and not pushes_as_native_series(event):
        _push_single_occurrence(client, event)
        return
    if event.discord_event_id and event.discord_pushed_occurrence is not None:
        # A series held as its single next date can be a rule again (its skipped dates passed
        # or were restored, #1760). PATCHing a rule onto that single event would turn a
        # completed one into the series, so it goes and a fresh series is created.
        if not _retire_single_occurrence(client, event):
            return
    _push_body(client, event, occurrence=None)


def _remove_ended_series(client: DiscordScheduledEventsClient, event: CommunityEvent) -> None:
    """Take a series with no date left off Discord (#1781): its past dates are over there. A
    series held as its single last date leaves that one to finish by itself; a failed delete
    keeps the id and marks the row FAILED, so the retry cron tries again."""
    from membership.models import CommunityEvent as CE

    retire = _retire_native_series if event.discord_pushed_occurrence is None else _retire_single_occurrence
    if event.discord_event_id and not retire(client, event):
        return
    event.discord_pushed_occurrence = None
    event.discord_pushed_start = None
    _mark(event, CE.SyncState.IDLE, DiscordEventsConfig.SERIES_ENDED)


def _push_single_occurrence(client: DiscordScheduledEventsClient, event: CommunityEvent) -> None:
    """Push a series Discord cannot hold as a rule as its single next date (the fallback, §5.3)."""
    from membership.models import CommunityEvent as CE

    if event.discord_event_id and event.discord_pushed_occurrence is None:
        # A native series became unmappable (an edit moved a monthly event past 5 PM, the map
        # tightened, or a date was skipped). Left alone, the old series keeps showing its wrong
        # dates beside the new single instance, so it goes first.
        if not _retire_native_series(client, event):
            return
    occurrence = next_occurrence(event)
    if occurrence is None:
        # Nothing in the horizon yet — record SYNCED with no remote event; the nightly
        # roll-forward pushes one when an occurrence enters the window.
        event.discord_pushed_occurrence = None
        _mark(event, CE.SyncState.SYNCED, "")
        return
    if event.discord_event_id and occurrence != event.discord_pushed_occurrence:
        # The previously-pushed single occurrence has rolled forward: the old Discord
        # event auto-completed and cannot be PATCHed into the future — create a fresh one.
        event.discord_event_id = ""
    _push_body(client, event, occurrence=occurrence)


def _push_body(client: DiscordScheduledEventsClient, event: CommunityEvent, *, occurrence: datetime | None) -> None:
    """Send the event's body (a single date at ``occurrence``, else the event or its series) and record the result."""
    from membership.models import CommunityEvent as CE

    body = _build_scheduled_event_body(event, occurrence=occurrence)
    try:
        result = _send(client, event, body)
        event.discord_event_id = str(result["id"])
        event.discord_pushed_occurrence = occurrence
        event.discord_pushed_start = datetime.fromisoformat(body["scheduled_start_time"])
        _mark(event, CE.SyncState.SYNCED, "")
    except DiscordEventsError as exc:
        _mark(event, CE.SyncState.FAILED, str(exc)[:_SYNC_ERROR_MAX])


def _send(client: DiscordScheduledEventsClient, event: CommunityEvent, body: dict[str, Any]) -> dict[str, Any]:
    """PATCH the event's Discord Scheduled Event, or POST a new one when it has none.

    A 404 on the PATCH means the remote event is gone (cancelled by hand on Discord, or a
    series Discord retired), so the id is dropped and a fresh one is created rather than the
    row failing every tick against an event that no longer exists.
    """
    if event.discord_event_id:
        try:
            return client.update_event(client.server_id, event.discord_event_id, body)
        except DiscordEventsError as exc:
            if "404" not in str(exc):
                raise
            logger.info("Discord event %s for event %s is gone; creating a fresh one", event.discord_event_id, event.pk)
            event.discord_event_id = ""
    return client.insert_event(client.server_id, body)


def remove_community_event(event: CommunityEvent) -> None:
    """Delete the event from Discord (best-effort) BEFORE the FOG row is deleted.

    Needs the stored ``discord_event_id``; a stale remote event on a delete failure is a
    minor, loggable residue — the FOG delete still proceeds.
    """
    client = DiscordScheduledEventsClient.from_settings()
    if client.enabled and event.discord_event_id:
        try:
            client.delete_event(client.server_id, event.discord_event_id)
        except DiscordEventsError:
            logger.warning(
                "Discord Scheduled Event delete failed for event %s; leaving a stale remote event.", event.pk
            )
