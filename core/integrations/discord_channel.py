"""Post (and edit) channel messages (embeds) as the FOG bot.

The thin sibling of :mod:`core.integrations.discord_events`: the same bot REST auth
(``bot_token`` / ``_auth_headers`` / ``API_BASE`` from :mod:`core.events.discord_dm`), the
same fail-loudly error wrapping, and the same bounded single retry on a 429 — always on
here, because the only callers are background jobs (the weekly calendar digest and the
15-minute new-event announcer), never an interactive request.

Callers gate themselves on ``SiteConfiguration.discord_calendar_posts_enabled`` +
``discord_calendar_channel_id`` before calling; this module just posts and raises
:class:`DiscordChannelError` on any failure so a scheduled run records FAILED loudly.

The one exception is a blank bot token (unset): every entry point here is then a logged no-op
that returns its "nothing sent" value before any request is built.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

from core.events.discord_dm import API_BASE, _auth_headers, bot_disabled, bot_token

# How long one request waits for Discord. Callers that can run inside a web request keep this
# (#845 hit gunicorn's 30 s limit); a scheduled job may pass a longer ``timeout``.
DEFAULT_TIMEOUT_SECONDS = 5.0
# The 15-minute ping intake (core.discord_pings) reads the whole server, never inside a web request. Discord
# sometimes takes longer than 5 s to list channels or roles, and each such tick failed and mailed Webmasters (2026-11-17).
SCHEDULED_READ_TIMEOUT_SECONDS = 20.0
_RATE_LIMIT_MAX_WAIT_SECONDS = 15.0
# How far back a duplicate check looks; a retry runs within the hour, long before 50 posts.
_RECENT_MESSAGES_LIMIT = 50
# Discord allows at most 10 embeds per message; callers chunk above that.
MAX_EMBEDS_PER_MESSAGE = 10
# The most messages one ``GET /channels/{id}/messages`` returns.
MESSAGES_PAGE_LIMIT = 100
# The most messages one bulk delete takes (and it takes at least 2, none older than 14 days).
BULK_DELETE_MAX = 100
# The most members one ``GET /guilds/{id}/members`` returns, and how many pages a read takes at most.
MEMBERS_PAGE_LIMIT = 1000
MEMBERS_MAX_PAGES = 10


class DiscordChannelError(Exception):
    """A Discord channel-message API call failed (transport error or non-2xx response).

    ``status_code`` is Discord's answer (403, 404, ...), or None for a transport error.
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class DiscordRateLimitedError(DiscordChannelError):
    """Discord still answered 429 after the one bounded retry: the caller stops and tries next tick."""


class DiscordTimeUpError(DiscordChannelError):
    """A paged read passed the caller's deadline (a ``time.monotonic()`` value) before its next request."""


def _before_deadline(deadline: float | None) -> None:
    """Raise :class:`DiscordTimeUpError` once ``deadline`` has passed; nothing without one."""
    if deadline is not None and time.monotonic() >= deadline:
        raise DiscordTimeUpError("Discord took too long; the read stopped at its deadline.")


def discord_message_url(server_id: str, channel_id: str, message_id: str) -> str:
    """The link that opens one message in Discord."""
    return f"https://discord.com/channels/{server_id}/{channel_id}/{message_id}"


def server_channels(server_id: str) -> list[dict[str, Any]]:
    """Every channel on the server (``GET /guilds/{id}/channels``), with its overwrites and newest message id."""
    return _request("GET", f"{API_BASE}/guilds/{server_id}/channels", timeout=SCHEDULED_READ_TIMEOUT_SECONDS).json()


def server_roles(server_id: str) -> list[dict[str, Any]]:
    """Every role on the server (``GET /guilds/{id}/roles``), so a role mention can read as its name."""
    return _request("GET", f"{API_BASE}/guilds/{server_id}/roles", timeout=SCHEDULED_READ_TIMEOUT_SECONDS).json()


def channel_messages_after(channel_id: str, after: str) -> list[dict[str, Any]]:
    """Up to :data:`MESSAGES_PAGE_LIMIT` messages newer than ``after``, oldest first."""
    messages = _request(
        "GET",
        f"{API_BASE}/channels/{channel_id}/messages",
        params={"after": after, "limit": MESSAGES_PAGE_LIMIT},
        timeout=SCHEDULED_READ_TIMEOUT_SECONDS,
    ).json()
    return sorted(messages, key=lambda message: int(message["id"]))


def channel_info(channel_id: str, *, deadline: float | None = None) -> dict[str, Any]:
    """One channel (``GET /channels/{id}``): its ``name``, ``type`` and the ``guild_id`` of its server."""
    _before_deadline(deadline)
    return _request("GET", f"{API_BASE}/channels/{channel_id}", deadline=deadline).json()


def channel_messages_newest(channel_id: str, *, limit: int, deadline: float | None = None) -> list[dict[str, Any]]:
    """The channel's newest ``limit`` messages at most, newest first, read a page of
    :data:`MESSAGES_PAGE_LIMIT` at a time going back with ``before``; a short page is the channel's start.

    With a ``deadline`` (a ``time.monotonic()`` value) no request starts after it (:class:`DiscordTimeUpError`)."""
    found: list[dict[str, Any]] = []
    params: dict[str, Any] = {"limit": MESSAGES_PAGE_LIMIT}
    while len(found) < limit:
        _before_deadline(deadline)
        page = _request("GET", f"{API_BASE}/channels/{channel_id}/messages", params=params, deadline=deadline).json()
        found.extend(page)
        if len(page) < MESSAGES_PAGE_LIMIT:
            break
        params = {"limit": MESSAGES_PAGE_LIMIT, "before": min(page, key=lambda message: int(message["id"]))["id"]}
    return found[:limit]


def server_members(server_id: str, *, deadline: float | None = None) -> list[dict[str, Any]]:
    """The server's members (``GET /guilds/{id}/members``, which needs the Server Members intent), each with its
    ``user`` and server ``nick``, :data:`MEMBERS_PAGE_LIMIT` a page up to :data:`MEMBERS_MAX_PAGES` pages; with a
    ``deadline``, as :func:`channel_messages_newest`."""
    found: list[dict[str, Any]] = []
    after = "0"
    for _page in range(MEMBERS_MAX_PAGES):
        _before_deadline(deadline)
        page = _request(
            "GET",
            f"{API_BASE}/guilds/{server_id}/members",
            params={"limit": MEMBERS_PAGE_LIMIT, "after": after},
            deadline=deadline,
        ).json()
        found.extend(page)
        if len(page) < MEMBERS_PAGE_LIMIT:
            break
        after = page[-1]["user"]["id"]
    return found


def post_channel_message(
    channel_id: str,
    embeds: list[dict[str, Any]],
    *,
    content: str = "",
    components: list[dict[str, Any]] | None = None,
    allowed_mentions: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    nonce: str = "",
) -> dict[str, Any]:
    """POST one message carrying ``embeds`` to the channel; return the created message JSON.

    Raises :class:`DiscordChannelError` on any failure — these run inside scheduled jobs,
    which must fail loudly, not silently drop a post. ``content`` / ``components`` /
    ``allowed_mentions`` are included only when provided, so existing callers (the digest
    and class announcer) send exactly the ``{"embeds": …}`` body they always did.

    The returned message JSON carries the ``id`` the RSVP announcer stores so the hub can
    later refresh the embed and a cancel can strip the buttons. A 429 is retried once after
    Discord's advertised ``Retry-After`` (bounded); a second 429, or an unusable/too-long
    ``Retry-After``, raises.

    ``timeout`` is how long one request waits for Discord. Keep the 5 second default for
    anything that can run inside a web request (#845 hit gunicorn's 30 second limit); only
    a scheduled job may pass longer.

    ``nonce`` (at most 25 characters) is sent with ``enforce_nonce``, so Discord answers a repeat of the same nonce
    within a few minutes with the message it already made instead of posting again: a caller that retries after a
    timeout whose post did land passes the same one (the council reminders, #1737).
    """
    if bot_disabled("channel post"):
        return {}
    payload = _message_payload(embeds, content=content, components=components, allowed_mentions=allowed_mentions)
    if nonce:
        payload |= {"nonce": nonce, "enforce_nonce": True}
    return _send_payload("POST", f"{API_BASE}/channels/{channel_id}/messages", payload, len(embeds), timeout=timeout)


def edit_channel_message(
    channel_id: str,
    message_id: str,
    embeds: list[dict[str, Any]],
    *,
    components: list[dict[str, Any]] | None = None,
    allowed_mentions: dict[str, Any] | None = None,
) -> None:
    """PATCH an existing bot message's embeds in place — the message id (and its pin) survive.

    Used for the FOG-managed #important-info pinned post, the RSVP announcement refresh and the
    leadership directory post. ``components`` is included only when provided: omit it to leave
    Discord's existing buttons untouched (the RSVP refresh), or pass ``[]`` to strip them (a
    cancelled event). ``allowed_mentions`` likewise only when provided. Same fail-loudly
    contract and bounded single 429 retry as :func:`post_channel_message`.
    """
    if bot_disabled("channel edit"):
        return
    payload: dict[str, Any] = {"embeds": embeds}
    if components is not None:
        payload["components"] = components
    if allowed_mentions is not None:
        payload["allowed_mentions"] = allowed_mentions
    _send_payload("PATCH", f"{API_BASE}/channels/{channel_id}/messages/{message_id}", payload, len(embeds))


def channel_message_exists(channel_id: str, message_id: str) -> bool:
    """Whether the message is still in the channel: False on a 404, True on a 2xx.

    Raises :class:`DiscordChannelError` on any other failure (after the single 429 retry),
    so a caller never reads an outage as a deleted message. False with a blank bot token.
    """
    if bot_disabled("channel read"):
        return False
    try:
        _request("GET", f"{API_BASE}/channels/{channel_id}/messages/{message_id}")
    except DiscordChannelError as exc:
        if exc.status_code == 404:
            return False
        raise
    return True


def delete_channel_message(channel_id: str, message_id: str) -> bool:
    """DELETE one message; return False when it was already gone (a 404), True when deleted.

    Same fail-loudly contract and single 429 retry as :func:`post_channel_message`; a no-op
    returning False with a blank bot token.
    """
    if bot_disabled("channel delete"):
        return False
    try:
        _request("DELETE", f"{API_BASE}/channels/{channel_id}/messages/{message_id}")
    except DiscordChannelError as exc:
        if exc.status_code == 404:
            return False
        raise
    return True


def bulk_delete_channel_messages(channel_id: str, message_ids: list[str]) -> None:
    """Delete 2 to :data:`BULK_DELETE_MAX` messages in one call (``POST .../messages/bulk-delete``).

    Discord refuses a message older than 14 days here; the caller sends those one by one with
    :func:`delete_channel_message`. Same fail-loudly contract and 429 retry; a no-op with a
    blank bot token.

    Raises:
        ValueError: Fewer than 2 or more than :data:`BULK_DELETE_MAX` ids.
    """
    if not 2 <= len(message_ids) <= BULK_DELETE_MAX:
        raise ValueError(f"Bulk delete takes 2 to {BULK_DELETE_MAX} messages, got {len(message_ids)}.")
    if bot_disabled("channel bulk delete"):
        return
    _request("POST", f"{API_BASE}/channels/{channel_id}/messages/bulk-delete", {"messages": message_ids})


def recent_bot_post_titles(channel_id: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> list[str]:
    """The lead embed title of each recent bot message in the channel, oldest first.

    A POST that times out may still have landed: Discord can keep the message and answer
    after our timeout, and the scheduler then retries a run it saw fail. A weekly digest
    reads this first, so it posts against what the channel actually holds instead of
    trusting the failed run. Raises :class:`DiscordChannelError` when the channel cannot be
    read (after the same single 429 retry as a post), because posting blind is how the
    duplicate happened. Empty with a blank bot token. ``timeout`` as :func:`post_channel_message`.
    """
    if bot_disabled("channel read"):
        return []
    response = _request(
        "GET",
        f"{API_BASE}/channels/{channel_id}/messages",
        params={"limit": _RECENT_MESSAGES_LIMIT},
        timeout=timeout,
    )
    titles = [
        (message.get("embeds") or [{}])[0].get("title", "")
        for message in response.json()
        if message.get("author", {}).get("bot")
    ]
    return titles[::-1]


def _message_payload(
    embeds: list[dict[str, Any]],
    *,
    content: str,
    components: list[dict[str, Any]] | None,
    allowed_mentions: dict[str, Any] | None,
) -> dict[str, Any]:
    """The POST body: ``embeds`` always, the rest only when non-empty / provided."""
    payload: dict[str, Any] = {"embeds": embeds}
    if content:
        payload["content"] = content
    if components is not None:
        payload["components"] = components
    if allowed_mentions is not None:
        payload["allowed_mentions"] = allowed_mentions
    return payload


def fetch_channel_name_from_webhook(webhook_url: str) -> str:
    """Best-effort ``#channel-name`` of the channel a webhook posts to (``""`` on any failure).

    Two hops: GET the webhook URL (its own token authorizes it, no bot auth needed) to learn the
    ``channel_id``, then GET that channel as the bot to read its ``name``. Unlike the posting
    helpers above this NEVER raises — it backs a *display* label (the announcement composer's
    Discord channel picker shows the real ``#channel`` instead of "Our Guild Channel"), so a
    transient Discord hiccup must degrade to a generic label, not 500 the compose page. Requires
    the bot token; returns ``""`` when it is unset.
    """
    if not webhook_url or not bot_token():
        return ""
    try:
        hook = httpx.get(webhook_url, timeout=DEFAULT_TIMEOUT_SECONDS)
        hook.raise_for_status()
        channel_id = (hook.json().get("channel_id") or "").strip()
        if not channel_id:
            return ""
        channel = httpx.get(
            f"{API_BASE}/channels/{channel_id}", headers=_auth_headers(), timeout=DEFAULT_TIMEOUT_SECONDS
        )
        channel.raise_for_status()
        name = (channel.json().get("name") or "").strip()
    except (httpx.HTTPError, ValueError, AttributeError):
        return ""
    return f"#{name}" if name else ""


def _send_payload(
    method: str, url: str, payload: dict[str, Any], embed_count: int, *, timeout: float = DEFAULT_TIMEOUT_SECONDS
) -> dict[str, Any]:
    """Deliver ``payload`` via one bot REST call (shared cap check + single 429 retry).

    Returns the parsed response JSON (an empty dict when the response has no body), so a
    POST caller can read the created message's ``id``.
    """
    if embed_count > MAX_EMBEDS_PER_MESSAGE:
        raise DiscordChannelError(f"Discord allows {MAX_EMBEDS_PER_MESSAGE} embeds per message, got {embed_count}.")
    response = _request(method, url, payload, timeout=timeout)
    return response.json() if response.content else {}


def _request(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    params: dict[str, Any] | None = None,
    deadline: float | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> httpx.Response:
    """One bot REST call with the single bounded 429 retry; raises on anything but a 2xx. With a ``deadline`` (a
    ``time.monotonic()`` value) the retry is skipped when its wait would end past it."""
    response = _send(method, url, payload, params=params, timeout=timeout)
    if response.status_code == 429:
        retry_after = _retry_after_seconds(response)
        if (
            retry_after is not None
            and retry_after <= _RATE_LIMIT_MAX_WAIT_SECONDS
            and (deadline is None or time.monotonic() + retry_after < deadline)
        ):
            time.sleep(retry_after)
            response = _send(method, url, payload, params=params, timeout=timeout)
    if response.status_code == 429:
        raise DiscordRateLimitedError(f"Discord API 429: {response.text[:300]}", status_code=429)
    if not response.is_success:
        raise DiscordChannelError(
            f"Discord API {response.status_code}: {response.text[:300]}", status_code=response.status_code
        )
    return response


def _send(
    method: str,
    url: str,
    payload: dict[str, Any] | None,
    *,
    params: dict[str, Any] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> httpx.Response:
    """One raw REST call; only transport failures raise (as :class:`DiscordChannelError`)."""
    try:
        return httpx.request(
            method,
            url,
            json=payload,
            params=params,
            headers=_auth_headers(),
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise DiscordChannelError(str(exc)) from exc


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Seconds Discord asks us to wait on a 429, or ``None`` when absent/unparseable."""
    header = response.headers.get("Retry-After")
    if not header:
        return None
    try:
        return float(header)
    except ValueError:
        return None
