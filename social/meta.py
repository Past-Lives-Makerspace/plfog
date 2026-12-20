"""A thin client for Instagram's content publishing through Meta's Graph API (#1545).

Every call ``social.autopost`` makes to Meta goes through here, so the specs fake this module and no
spec touches the network. The flow, per Meta's publishing docs (Graph API v23.0):

1. a container per file of a carousel (``is_carousel_item``), then a ``CAROUSEL`` container with
   the children and the caption; or one container for a single photo (``image_url``) or video
   (``REELS``);
2. the container's ``status_code`` until ``FINISHED``;
3. ``/{ig-user-id}/media_publish`` with the container, which puts the post on Instagram;
4. the new media's ``permalink``.

The system user token is a secret. It travels only in the ``Authorization`` header, never in a
URL, and the parameters go in the POST body, so no logged request line or exception text holds
the token or a signed file link. A refusal keeps Meta's own words for the reason, nothing else.
"""

from __future__ import annotations

from typing import Any

import httpx
from django.conf import settings

GRAPH_URL = "https://graph.facebook.com/v23.0"

#: How long one call to Meta may take before it counts as Meta being briefly unavailable.
TIMEOUT_SECONDS = 30.0

#: Meta's error codes for "slow down" or "try again", which a later run retries rather than failing the post:
#: 1 and 2 (temporary), 4, 17, 32 and 613 (rate limits), 9007 (the media is not ready yet).
TRANSIENT_CODES = frozenset({1, 2, 4, 17, 32, 613, 9007})


class MetaNotConfigured(RuntimeError):
    """``META_SYSTEM_USER_TOKEN`` or ``META_IG_USER_ID`` is blank, so auto posting is off."""


class MetaError(Exception):
    """Meta refused or could not be reached.

    Attributes:
        reason: Meta's own explanation (or what went wrong reaching it), safe to show on the calendar.
        transient: True when trying again later may work; False when Meta refused the post itself.
    """

    def __init__(self, reason: str, *, transient: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


def is_configured() -> bool:
    """True when the token and the Instagram account id are both set, so scheduled posts publish."""
    return bool(settings.META_SYSTEM_USER_TOKEN and settings.META_IG_USER_ID)


def _ig_user_id() -> str:
    """The @pastlivesmakerspace account's Instagram user id.

    Raises:
        MetaNotConfigured: The token or the id is blank.
    """
    if not is_configured():
        raise MetaNotConfigured("Set META_SYSTEM_USER_TOKEN and META_IG_USER_ID to publish to Instagram.")
    return str(settings.META_IG_USER_ID)


def _call(
    method: str, path: str, *, data: dict[str, str] | None = None, params: dict[str, str] | None = None
) -> dict[str, Any]:
    """One Graph API call, its JSON answer back.

    Raises:
        MetaNotConfigured: The token or the account id is blank.
        MetaError: Meta answered with an error, or could not be reached.
    """
    _ig_user_id()
    headers = {"Authorization": f"Bearer {settings.META_SYSTEM_USER_TOKEN}"}
    try:
        response = httpx.request(
            method,
            f"{GRAPH_URL}/{path}",
            headers=headers,
            data=data,
            params=params,
            timeout=TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as error:
        # The exception's own text can carry the request; name only what kind of failure it was.
        raise MetaError(f"Couldn't reach Instagram ({type(error).__name__}).", transient=True) from None
    try:
        body: dict[str, Any] = response.json()
    except ValueError:
        body = {}
    if response.is_success and "error" not in body:
        return body
    # Meta's error object is external and its fields optional, so absent ones are read as absent.
    problem: dict[str, Any] = body["error"] if isinstance(body.get("error"), dict) else {}
    reason = str(
        problem.get("error_user_msg") or problem.get("message") or f"Instagram answered {response.status_code}."
    )
    transient = (
        response.status_code >= 500 or bool(problem.get("is_transient")) or problem.get("code") in TRANSIENT_CODES
    )
    raise MetaError(reason, transient=transient)


def _media_fields(url: str, *, video: bool) -> dict[str, str]:
    """The fields that hand Meta one file: an image link, or a video link with its type."""
    return {"media_type": "VIDEO", "video_url": url} if video else {"image_url": url}


def create_child(url: str, *, video: bool) -> str:
    """A container for one file of a carousel; returns its id."""
    fields = {**_media_fields(url, video=video), "is_carousel_item": "true"}
    return str(_call("POST", f"{_ig_user_id()}/media", data=fields)["id"])


def create_carousel(children: list[str], caption: str) -> str:
    """The carousel's own container, its files in order and its caption; returns its id."""
    fields = {"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption}
    return str(_call("POST", f"{_ig_user_id()}/media", data=fields)["id"])


def create_single(url: str, *, video: bool, caption: str) -> str:
    """A container for a post of one file, with its caption; a video posts as a Reel. Returns its id."""
    fields = {"media_type": "REELS", "video_url": url} if video else {"image_url": url}
    return str(_call("POST", f"{_ig_user_id()}/media", data={**fields, "caption": caption})["id"])


def status(container_id: str) -> tuple[str, str]:
    """A container's ``status_code`` (``IN_PROGRESS``, ``FINISHED``, ``PUBLISHED``, ``ERROR``, ``EXPIRED``)
    and Meta's description of it."""
    body = _call("GET", container_id, params={"fields": "status_code,status"})
    return str(body["status_code"]), str(body.get("status", ""))


def publish(container_id: str) -> str:
    """Put a finished container on Instagram; returns the live post's media id."""
    return str(_call("POST", f"{_ig_user_id()}/media_publish", data={"creation_id": container_id})["id"])


def permalink(media_id: str) -> str:
    """The live post's link on instagram.com."""
    return str(_call("GET", media_id, params={"fields": "permalink"})["permalink"])


def recent_media(limit: int = 10) -> list[dict[str, Any]]:
    """The account's newest posts (id, caption, permalink), newest first, to find one a run published
    but died before recording."""
    body = _call("GET", f"{_ig_user_id()}/media", params={"fields": "id,caption,permalink", "limit": str(limit)})
    return list(body["data"])


#: What the Content Calendar copies of a post made outside the portal (#1605): its own fields, and each
#: carousel piece's type and file.
POSTED_FIELDS = (
    "id,caption,permalink,timestamp,media_type,media_url,thumbnail_url,children{media_type,media_url,thumbnail_url}"
)


def posted_media(limit: int = 25) -> list[dict[str, Any]]:
    """The account's newest posts with what it takes to copy each onto the Content Calendar, newest first.

    Each has ``id``, ``caption`` (absent when blank), ``permalink``, ``timestamp`` (ISO 8601, UTC),
    ``media_type`` (``IMAGE``, ``VIDEO``, ``CAROUSEL_ALBUM``), ``media_url``, a video's ``thumbnail_url`` and, for
    a carousel, ``children.data``: each piece's ``media_type``, ``media_url`` and ``thumbnail_url``. Instagram
    leaves ``media_url`` off a video with licensed music, so its cover (``thumbnail_url``) may be all there is.
    """
    body = _call("GET", f"{_ig_user_id()}/media", params={"fields": POSTED_FIELDS, "limit": str(limit)})
    return list(body["data"])


def download(url: str) -> bytes:
    """One of a post's files from Instagram's file servers. The link is Instagram's own signed one, so
    no token travels with it.

    Raises:
        MetaError: The file could not be fetched; transient, since a later run gets a fresh link.
    """
    try:
        response = httpx.get(url, timeout=TIMEOUT_SECONDS, follow_redirects=True)
    except httpx.HTTPError as error:
        raise MetaError(f"Instagram's file couldn't be fetched ({type(error).__name__}).", transient=True) from error
    if response.status_code != 200:
        raise MetaError(f"Instagram's file answered {response.status_code}.", transient=True)
    return response.content
