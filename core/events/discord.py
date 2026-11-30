"""Discord webhook posting + event→webhook routing (design §2.4, Decision 9).

Discord is the spine's one **per-event broadcast** channel: an event posts a
single embed to a configured webhook, not one message per recipient. This module
owns two concerns kept deliberately separate:

1. **Routing** — :func:`webhook_for_event` maps an event key to the webhook it
   should post to. For now every event routes to the **global** webhook
   (``settings.DISCORD_NOTIFY_WEBHOOK_URL``); :data:`EVENT_WEBHOOK_OVERRIDES` is the
   override structure a Phase-3 admin surface will populate (e.g.
   ``"class_review_requested" → a guild's staff channel``). Keeping it as data now
   means per-event routing is configurable later with zero adapter changes.
2. **Posting** — :func:`post_embed` builds the Discord embed payload from a rendered
   message and POSTs it to a webhook. Best-effort: it logs and returns ``False`` on
   any failure and never raises (the spine must keep fanning out).

Per the project's "disabled when blank" idiom (see ``MailchimpClient``), a blank
global webhook makes the whole channel a no-op.

On staging (``settings.IS_STAGING``) every resolver here answers blank and
:func:`post_embed` refuses even a URL it is handed, because staging carries a copy of
production's Site Settings, routes and guild webhooks: the real server's webhooks are in
its database, and the environment variable being blank is not enough to keep it quiet.

HTTP uses ``httpx`` (mocked with ``respx`` in tests) — the event spine's outbound
HTTP layer, distinct from the legacy ``requests``-based integration clients.
"""

from __future__ import annotations

import enum
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from django.conf import settings

if TYPE_CHECKING:
    from django.utils.safestring import SafeString

    from core.events.channels import Message
    from core.models import DiscordWebhookRoute

logger = logging.getLogger(__name__)

# Discord's blurple, the conventional accent for bot embeds.
_EMBED_COLOR = 0x5865F2
_DEFAULT_TIMEOUT_SECONDS = 5.0

# A CSS hex color as a guild stores it (``#E4572E``): the leading ``#`` and six hex digits.
_HEX_COLOR_RE = re.compile(r"#([0-9A-Fa-f]{6})")

# A role ping literal is ``<@&{role_id}>``; capturing the numeric id lets us build the
# ``allowed_mentions`` gate that actually authorizes the role ping (see _allowed_mentions_for).
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")

# Per-event routing overrides: event_key → webhook URL. EMPTY by default — every
# event falls back to the global webhook. A Phase-3 admin surface populates this
# (today it's a code-level structure so the routing seam exists and is tested).
# Kept as a plain dict (not a setting) so it can become DB-backed later without a
# call-site change: callers only ever ask :func:`webhook_for_event`.
EVENT_WEBHOOK_OVERRIDES: dict[str, str] = {}

# Events pinned to a Site Settings webhook FIELD instead of the global default.
# A pinned event resolves to that field's value — INCLUDING blank, which silences
# Discord for it (the owner asked for #reservations only, never the central notify
# channel). A DB route or in-code override still wins, so the admin routing
# surface keeps its authority.
SITE_CONFIG_EVENT_WEBHOOKS: dict[str, str] = {
    "equipment.reservation_made": "discord_reservations_webhook_url",
}


def global_webhook() -> str:
    """The site-wide default Discord webhook URL (blank = channel disabled; always blank on staging)."""
    if settings.IS_STAGING:
        return ""
    return (getattr(settings, "DISCORD_NOTIFY_WEBHOOK_URL", "") or "").strip()


def guild_webhook(guild: object) -> str:
    """The guild's own Discord webhook for the dual-route post (blank = disabled).

    Mirrors :func:`global_webhook`'s "blank is disabled" idiom for the per-guild
    channel: returns the guild's stripped ``discord_webhook_url`` only when the guild
    has opted in (``discord_post_enabled``) AND the URL is non-blank; otherwise ``""``
    (the broadcast fan-out treats a blank result as "no guild post").

    Defensive / duck-typed on purpose: the emit spine passes whatever object the
    event context carries under ``"guild"``. A context that carries a non-Guild object
    (or no toggle / no URL attribute) must never raise into the spine, so a missing
    attribute resolves to ``""`` rather than an exception.

    Args:
        guild: The guild-like object from the event context (``context["guild"]``).

    Returns:
        The guild's webhook URL, or ``""`` when disabled, blank, not a guild, or on staging.
    """
    if settings.IS_STAGING:
        return ""
    if not getattr(guild, "discord_post_enabled", False):
        return ""
    return (getattr(guild, "discord_webhook_url", "") or "").strip()


def webhook_for_event(event_key: str) -> str:
    """Resolve the webhook ``event_key`` should broadcast to.

    Resolution order (most specific first):

    1. **DB-backed route** (:class:`core.models.DiscordWebhookRoute`, Phase 3) — an
       *enabled* route overrides the global webhook: a non-blank URL redirects the
       post; a blank URL deliberately *disables* Discord for this event (returns
       ``""``). A disabled route is ignored.
    2. **In-code override** (:data:`EVENT_WEBHOOK_OVERRIDES`) — the Phase-2 seam, kept
       as a secondary fallback for tests / programmatic config.
    3. **Site Settings pin** (:data:`SITE_CONFIG_EVENT_WEBHOOKS`) — an event pinned to
       a :class:`core.models.SiteConfiguration` webhook field resolves to that field's
       value, INCLUDING blank (a blank pin silences Discord for the event; it never
       falls through to the global webhook).
    4. **Global webhook** (``settings.DISCORD_NOTIFY_WEBHOOK_URL``).

    A blank result means Discord is disabled for this event (the adapter treats it
    as a no-op). Staging is blank before any of the four, so a copied production route
    or Site Settings pin never wins there.

    Args:
        event_key: The :class:`core.events.registry.EventType` key being emitted.

    Returns:
        The webhook URL, or ``""`` when none is configured / disabled.
    """
    if settings.IS_STAGING:
        return ""
    route = _db_route(event_key)
    if route is not None and route.overrides_global:
        # Enabled route wins — its effective_webhook is the URL, or "" for a
        # deliberate disable (which we honor by returning "" without falling back).
        return route.effective_webhook

    override = EVENT_WEBHOOK_OVERRIDES.get(event_key, "").strip()
    if override:
        return override

    pinned_field = SITE_CONFIG_EVENT_WEBHOOKS.get(event_key)
    if pinned_field is not None:
        from core.models import SiteConfiguration

        # No getattr default (CLAUDE.md fail-loudly): a typo'd field name in a future
        # pin must raise immediately, not silence the event forever as a fake blank.
        return (getattr(SiteConfiguration.load(), pinned_field) or "").strip()
    return global_webhook()


def _db_route(event_key: str) -> DiscordWebhookRoute | None:
    """Fetch the DB routing row for ``event_key``, or ``None`` if absent / unavailable.

    Imported lazily (the model layer must not be touched at import time) and tolerant
    of the table not yet existing (pre-migration) — Discord routing is best-effort
    and must never break the spine.
    """
    try:
        from core.models import DiscordWebhookRoute

        return DiscordWebhookRoute.objects.filter(event_key=event_key).first()
    except Exception:  # pragma: no cover - defensive: DB unavailable / table missing
        return None


def _allowed_mentions_for(mention: str) -> dict[str, object]:
    """The ``allowed_mentions`` gate that authorizes ``mention`` to actually fire.

    Discord renders a ping literal in ``content`` but suppresses the notification unless
    ``allowed_mentions`` explicitly authorizes it. Two shapes:

    * a **role** ping (``"<@&123>"`` — the guild-role option on ``/create-announcement``):
      ``{"parse": [], "roles": ["123", …]}`` — only the listed role ids fire, and an empty
      ``parse`` deliberately blocks any stray ``@everyone`` / ``@here`` text from also pinging.
    * ``@here`` / ``@everyone``: ``{"parse": ["everyone"]}`` — the single flag that gates BOTH
      (byte-identical to the pre-role behavior, so every existing caller is unchanged).

    Args:
        mention: A non-blank ping literal from :attr:`Message.discord_mention`.

    Returns:
        The ``allowed_mentions`` dict for the payload.
    """
    role_ids = _ROLE_MENTION_RE.findall(mention)
    if role_ids:
        return {"parse": [], "roles": role_ids}
    return {"parse": ["everyone"]}


def embed_color_from_hex(value: str) -> int | None:
    """The Discord embed color for a CSS hex string like ``#E4572E``, or ``None`` for anything else.

    ``None`` (a blank or malformed value) keeps the default blurple, so a bad color typed into a
    guild's settings never breaks or recolors the post.

    Args:
        value: A guild's stored color, as typed.

    Returns:
        The color as the integer Discord expects, or ``None``.
    """
    match = _HEX_COLOR_RE.fullmatch(value.strip())
    if match is None:
        return None
    return int(match.group(1), 16)


def _with_icon(part: dict[str, str], icon_url: str) -> dict[str, str]:
    """An embed author or footer, with ``icon_url`` added only when there is one."""
    return {**part, "icon_url": icon_url} if icon_url else part


def build_embed_payload(message: Message) -> dict[str, object]:
    """Build the Discord webhook JSON payload from a rendered message.

    Discord's webhook API takes ``{"embeds": [<embed>]}``. The embed carries the
    event's ``title`` and ``body`` (as the embed description); ``url`` makes the
    title a clickable link when present.

    When ``message.discord_mention`` is set, the ping is added as top-level ``content``
    — embeds themselves never notify anyone, so the literal must ride in the message body
    — and ``allowed_mentions`` is set (via :func:`_allowed_mentions_for`) to the flag that
    authorizes exactly that ping: ``{"parse": ["everyone"]}`` for ``@here`` / ``@everyone``,
    or ``{"parse": [], "roles": […]}`` for a ``<@&id>`` guild-role ping. A blank mention
    leaves the payload byte-identical to before.

    ``message.discord_username`` / ``message.discord_avatar_url`` become the webhook's top-level
    ``username`` / ``avatar_url`` (an announcement posted under its sender's Discord name, #730);
    each is added only when set, so a message without them posts under the webhook's own name.

    ``message.discord_image_url`` becomes the embed's ``image`` (an announcement's picture, #1064),
    added only when set, so a message without one posts the embed it always did.

    The guild welcome's dressing (#1326) follows the same rule, each part added only when set:
    ``message.discord_color`` replaces the blurple, ``discord_thumbnail_url`` becomes the
    ``thumbnail``, ``discord_author_name`` (with ``discord_author_icon_url``) the ``author``, and
    ``discord_footer_text`` (with ``discord_footer_icon_url``) the ``footer``. An icon without its
    name or text is dropped, since Discord rejects an author or footer with no name or text.

    Args:
        message: The rendered :class:`core.events.channels.Message`.

    Returns:
        A JSON-serialisable dict ready to POST to a Discord webhook.
    """
    embed: dict[str, object] = {
        "title": message.title,
        "description": message.body,
        "color": _EMBED_COLOR if message.discord_color is None else message.discord_color,
    }
    if message.url:
        embed["url"] = message.url
    if message.discord_image_url:
        embed["image"] = {"url": message.discord_image_url}
    if message.discord_thumbnail_url:
        embed["thumbnail"] = {"url": message.discord_thumbnail_url}
    if message.discord_author_name:
        embed["author"] = _with_icon({"name": message.discord_author_name}, message.discord_author_icon_url)
    if message.discord_footer_text:
        embed["footer"] = _with_icon({"text": message.discord_footer_text}, message.discord_footer_icon_url)
    payload: dict[str, object] = {"embeds": [embed]}
    if message.discord_mention:
        payload["content"] = message.discord_mention
        payload["allowed_mentions"] = _allowed_mentions_for(message.discord_mention)
    if message.discord_username:
        payload["username"] = message.discord_username
    if message.discord_avatar_url:
        payload["avatar_url"] = message.discord_avatar_url
    return payload


def post_embed(webhook_url: str, message: Message) -> bool:
    """POST one embed to a Discord webhook. Best-effort — never raises.

    Args:
        webhook_url: The target webhook (already resolved via
            :func:`webhook_for_event`). A blank value is a no-op returning
            ``False`` (disabled).
        message: The rendered message to broadcast.

    Returns:
        ``True`` on a 2xx response, ``False`` on a blank webhook, a network error,
        any non-2xx status, or on staging (refused before any request, and logged, so a
        caller that resolved a URL on its own still never reaches Discord).
        Failures are logged (never the webhook value).
    """
    if not webhook_url:
        return False
    if settings.IS_STAGING:
        logger.warning("Discord webhook post refused: ENVIRONMENT=staging never reaches Discord (%s).", message.title)
        return False
    payload = build_embed_payload(message)
    try:
        response = httpx.post(webhook_url, json=payload, timeout=_DEFAULT_TIMEOUT_SECONDS)
    except httpx.HTTPError as exc:
        logger.warning("Discord webhook post failed (network error): %s", exc)
        return False
    if response.is_success:
        return True
    logger.warning(
        "Discord webhook post failed: %s %s",
        response.status_code,
        response.text[:300],
    )
    return False


#: Statuses that say Discord did not store the message, so sending it again cannot post it twice:
#: rate limited, and the two a proxy answers without reaching Discord.
_NOT_RECEIVED_STATUSES = frozenset({429, 502, 503})


class PostOutcome(enum.StrEnum):
    """What :func:`post_text` got from Discord, so a caller can tell a retry from a refusal."""

    SENT = "sent"
    #: Blank webhook or staging: nothing was sent, and nothing should be.
    OFF = "off"
    #: Discord certainly did not take it (no connection, a 429, a 502 or a 503): worth trying again later.
    RETRY = "retry"
    #: Discord may have stored it anyway (a read timeout, any other 5xx): a retry could post it twice.
    UNSURE = "unsure"
    #: Any other status, such as a deleted webhook's 404: trying again would get the same answer.
    REFUSED = "refused"


@dataclass(frozen=True)
class TextPost:
    """What :func:`send_text` got: the outcome, and the new message's id when Discord gave one."""

    outcome: PostOutcome
    message_id: str = ""


def post_text(webhook_url: str, content: str) -> PostOutcome:
    """POST one plain message (no embed) to a Discord webhook, pinging nobody. Best-effort: never raises.

    The activity log's line (#1330). ``allowed_mentions`` with an empty ``parse`` keeps a name
    that happens to read ``@everyone`` from pinging anyone. Refused on staging, like
    :func:`post_embed`.

    Args:
        webhook_url: The target webhook. Blank sends nothing.
        content: The message text.

    Returns:
        The :class:`PostOutcome`: :attr:`~PostOutcome.RETRY` only when Discord certainly did not
        take the message, :attr:`~PostOutcome.UNSURE` when it may have. Failures are logged at
        warning, never the webhook value.
    """
    return _send_text("POST", webhook_url, webhook_url, content).outcome


def send_text(webhook_url: str, content: str) -> TextPost:
    """:func:`post_text` with ``?wait=true``, so Discord answers with the message and its id (#1379).

    The id is what :func:`edit_text` needs to change the message later. A sent message whose
    answer carries no id is still :attr:`~PostOutcome.SENT`, with a blank id, logged at warning.
    """
    url = str(httpx.URL(webhook_url).copy_merge_params({"wait": "true"}))
    return _send_text("POST", webhook_url, url, content)


def edit_text(webhook_url: str, message_id: str, content: str) -> PostOutcome:
    """Replace the text of a message this webhook posted: ``PATCH .../messages/{id}`` (#1379).

    The same outcomes, staging refusal and mention guard as :func:`post_text`. A PATCH sets the
    whole text, so sending the same edit twice leaves one message saying it once.
    """
    parsed = httpx.URL(webhook_url)
    url = str(parsed.copy_with(path=f"{parsed.path.rstrip('/')}/messages/{message_id}"))
    return _send_text("PATCH", webhook_url, url, content).outcome


def _send_text(method: str, webhook_url: str, url: str, content: str) -> TextPost:
    """Send ``content`` to ``url`` with ``method``, and say what Discord answered. Never raises.

    Args:
        method: ``POST`` for a new message, ``PATCH`` for an edit.
        webhook_url: The configured webhook; blank sends nothing.
        url: The address to send to, built from ``webhook_url``.
        content: The message text.
    """
    if not webhook_url:
        return TextPost(PostOutcome.OFF)
    if settings.IS_STAGING:
        logger.warning("Discord webhook post refused: ENVIRONMENT=staging never reaches Discord (activity line).")
        return TextPost(PostOutcome.OFF)
    payload = {"content": content, "allowed_mentions": {"parse": []}}
    try:
        response = httpx.request(method, url, json=payload, timeout=_DEFAULT_TIMEOUT_SECONDS)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        logger.warning("Discord webhook post failed (no connection): %s", exc)
        return TextPost(PostOutcome.RETRY)
    except httpx.HTTPError as exc:
        # The request may have reached Discord: a read timeout can follow a stored message.
        logger.warning("Discord webhook post may not have landed (network error after sending): %s", exc)
        return TextPost(PostOutcome.UNSURE)
    if response.is_success:
        return TextPost(PostOutcome.SENT, _message_id(response) if response.content else "")
    logger.warning("Discord webhook post failed: %s %s", response.status_code, response.text[:300])
    if response.status_code in _NOT_RECEIVED_STATUSES:
        return TextPost(PostOutcome.RETRY)
    if response.status_code >= 500:
        return TextPost(PostOutcome.UNSURE)
    return TextPost(PostOutcome.REFUSED)


def _message_id(response: httpx.Response) -> str:
    """The message id in a ``?wait=true`` answer, or "" (logged) when the answer carries none."""
    try:
        return str(response.json()["id"])
    except (ValueError, KeyError, TypeError):
        logger.warning("Discord webhook answer carried no message id: %s", response.text[:300])
        return ""


# The characters that make Discord markdown: escaping each with a backslash shows it as typed.
_MARKDOWN_SPECIALS_RE = re.compile(r"([\\*_`~|>])")

# What the preview renders: a backslash escape, `inline code`, or **bold** (whose inner text may
# itself hold escapes). One alternation scanned left to right, so an escaped asterisk or backtick
# never opens bold or code.
_PREVIEW_TOKEN_RE = re.compile(r"\\([\\*_`~|>])|`([^`\n]+)`|\*\*((?:\\.|[^*\\\n])+?)\*\*")


def escape_discord_markdown(text: str) -> str:
    """Backslash-escape Discord's markdown characters so ``text`` shows exactly as typed.

    For text the app did not write, placed inside markup it did (a guild name inside the
    results announcement's bold): ``Wood`work **Bold**`` must not open code or bold.
    """
    return _MARKDOWN_SPECIALS_RE.sub(r"\\\1", text)


def discord_markdown_html(text: str) -> SafeString:
    """Render an embed description as HTML the way Discord would show it, for a preview card.

    Everything is HTML-escaped, so whatever a member typed shows as text. The markdown the
    app's embeds use becomes markup: inline code (the ``/voting`` style bars, kept monospace)
    and bold, and a backslash escape shows its character as typed, just as Discord does.
    Anything else Discord would format stays as written. The caller keeps the line breaks
    (``white-space: pre-line``).
    """
    from django.utils.safestring import mark_safe

    return mark_safe(_preview_html(text))


def _preview_html(text: str) -> str:
    """The escaped, marked-up HTML for :func:`discord_markdown_html` (recursing into bold)."""
    from django.utils.html import escape

    parts: list[str] = []
    position = 0
    for match in _PREVIEW_TOKEN_RE.finditer(text):
        parts.append(escape(text[position : match.start()]))
        escaped, code, bold = match.groups()
        if escaped is not None:
            parts.append(escape(escaped))
        elif code is not None:
            parts.append(f'<code class="pl-discord-preview__code">{escape(code)}</code>')
        else:
            parts.append(f"<strong>{_preview_html(bold)}</strong>")
        position = match.end()
    parts.append(escape(text[position:]))
    return "".join(parts)
