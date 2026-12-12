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

import datetime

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


def media_since(since: datetime.datetime) -> list[dict[str, Any]]:
    """Every post on the account from ``since`` on (id, caption, permalink, timestamp), newest first.

    Pages back through Meta's list until it reaches a post older than ``since``, so a post the team put up by
    hand is found however busy the account has been since.

    Raises:
        MetaError: Meta refused or could not be reached.
    """
    found: list[dict[str, Any]] = []
    params = {"fields": "id,caption,permalink,timestamp", "limit": "25"}
    while True:
        body = _call("GET", f"{_ig_user_id()}/media", params=params)
        page = list(body.get("data") or [])
        for item in page:
            if posted_at(item) < since:
                return found
            found.append(item)
        after = ((body.get("paging") or {}).get("cursors") or {}).get("after")
        if not page or not after or not (body.get("paging") or {}).get("next"):
            return found
        params = {**params, "after": str(after)}


def posted_at(item: dict[str, Any]) -> datetime.datetime:
    """When a listed post went up, from Meta's ``timestamp`` (``2026-12-08T20:00:02+0000``)."""
    return datetime.datetime.strptime(str(item["timestamp"]), "%Y-%m-%dT%H:%M:%S%z")


def recent_media(limit: int = 10) -> list[dict[str, Any]]:
    """The account's newest posts (id, caption, permalink), newest first, to find one a run published
    but died before recording."""
    body = _call("GET", f"{_ig_user_id()}/media", params={"fields": "id,caption,permalink", "limit": str(limit)})
    return list(body["data"])
