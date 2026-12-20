"""The Content Calendar knows about every post on Instagram, however it was made (#1605).

A post made in Meta Business Suite or the Instagram app never passed through the portal, so the
calendar did not know it existed (the Dec 10 beadmaking Reel, scheduled in Business Suite while
Submit a Post could not upload). Every run of ``publish_scheduled_posts`` now also asks Instagram for
the account's newest posts and files each one the calendar is missing as Posted on its day, with its
caption, link and files (``Submission.file_from_instagram``). Its cards say "Posted outside the portal".

A post counts as already known when any submission, deleted ones included, carries its media id or
its link's shortcode, so a post the team took off the calendar is not brought back. A post the team
ticked posted without a link (the Posted box takes none) is matched by its day and the start of its
caption and given the link instead of a second copy.

Only posts from the last :data:`LOOKBACK` are filed, so the first run catches the calendar up on two
weeks and older history stays out. One post failing never stops the rest; it is tried again next run.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any
from urllib.parse import urlparse

from django.db.models import Q
from django.utils import timezone

from social import meta, uploads
from social.models import FileSpec, Submission

logger = logging.getLogger(__name__)

#: How far back a run looks for posts the calendar is missing.
LOOKBACK = datetime.timedelta(days=14)

#: How many of the newest posts a run reads: more than two weeks of PLM's posting.
RECENT_LIMIT = 25

#: How much of a caption has to match to pair a post with one the team ticked posted without a link.
CAPTION_MATCH_CHARS = 40

_EXTENSIONS = {"video/mp4": "mp4", "image/jpeg": "jpg"}


def _shortcode(permalink: str) -> str:
    """The post's code in its link: ``https://www.instagram.com/reel/Dgx9pwbBPhN/`` gives ``Dgx9pwbBPhN``."""
    return urlparse(permalink).path.rstrip("/").rsplit("/", 1)[-1]


def _caption_start(text: str) -> str:
    return " ".join(text.split())[:CAPTION_MATCH_CHARS].casefold()


def _is_known(post: dict[str, Any]) -> bool:
    shortcode = _shortcode(post["permalink"])
    return Submission.all_objects.filter(
        Q(ig_media_id=post["id"]) | Q(instagram_url__contains=f"/{shortcode}/")
    ).exists()


def _ticked_without_link(post: dict[str, Any], day: datetime.date) -> Submission | None:
    """A post the team marked posted on or around ``day`` with no link, whose caption starts the same."""
    start = _caption_start(post.get("caption", ""))
    if not start:
        return None
    candidates = Submission.objects.filter(
        status=Submission.Status.POSTED,
        instagram_url="",
        scheduled_for__range=(day - datetime.timedelta(days=1), day + datetime.timedelta(days=1)),
    )
    return next((sub for sub in candidates if _caption_start(sub.caption) == start), None)


def _piece(item: dict[str, Any]) -> tuple[str, str]:
    """One file as (content type, Instagram's link).

    Instagram leaves ``media_url`` off a video with licensed music and sends only its cover picture, so
    that video is copied as its cover: the calendar card still links to the post itself. Reading
    ``media_url`` outright failed the Dec 6 Reel on every run, each one posting "Couldn't copy" to Discord.
    """
    if item.get("media_url"):
        return ("video/mp4" if item["media_type"] == "VIDEO" else "image/jpeg", item["media_url"])
    return ("image/jpeg", item["thumbnail_url"])


def _pieces(post: dict[str, Any]) -> list[tuple[str, str]]:
    """Each file of the post as (content type, Instagram's link), in carousel order."""
    items = post["children"]["data"] if post["media_type"] == "CAROUSEL_ALBUM" else [post]
    return [_piece(item) for item in items]


def file_post(post: dict[str, Any]) -> Submission:
    """Copy one post from Instagram onto the Content Calendar as Posted, files and all."""
    posted_at = datetime.datetime.fromisoformat(post["timestamp"])
    shortcode = _shortcode(post["permalink"])
    pieces = _pieces(post)
    bodies = [meta.download(url) for _type, url in pieces]
    specs = [
        FileSpec(
            name=f"{shortcode}-{n + 1}.{_EXTENSIONS[content_type]}", content_type=content_type, size_bytes=len(body)
        )
        for n, ((content_type, _url), body) in enumerate(zip(pieces, bodies, strict=True))
    ]
    submission = Submission.file_from_instagram(
        media_id=post["id"],
        permalink=post["permalink"],
        caption=post.get("caption", ""),
        posted_at=posted_at,
        files=specs,
    )
    try:
        for asset, body in zip(submission.assets.order_by("position"), bodies, strict=True):
            uploads.store(asset, body)
    except Exception:
        # Half filed, it would count as known and never be tried again: take it back off so the next run starts over.
        Submission.all_objects.filter(pk=submission.pk).delete()
        raise
    return submission


def run(now: datetime.datetime | None = None) -> list[str]:
    """File every recent Instagram post the calendar is missing; one line per post it acted on.

    Off, with a line saying so, while the Meta keys or the private bucket are blank.
    """
    if not meta.is_configured() or not uploads.is_configured():
        return ["Instagram sync is off: the Meta keys or the social bucket are not set."]
    cutoff = (now or timezone.now()) - LOOKBACK
    lines: list[str] = []
    for post in meta.posted_media(RECENT_LIMIT):
        posted_at = datetime.datetime.fromisoformat(post["timestamp"])
        if posted_at < cutoff or _is_known(post):
            continue
        ticked = _ticked_without_link(post, timezone.localtime(posted_at).date())
        if ticked is not None:
            ticked.link_instagram_post(post["permalink"], post["id"])
            lines.append(f"Linked {post['permalink']} to post {ticked.pk}, ticked posted without a link.")
            continue
        try:
            submission = file_post(post)
        except Exception:
            # One post must never stop the rest; it is tried again next run. No token is in the message.
            logger.exception("Couldn't copy Instagram post %s onto the Content Calendar", post["id"])
            lines.append(f"Couldn't copy {post['permalink']}; trying again next run.")
            continue
        lines.append(f"Filed {post['permalink']} as post {submission.pk}, posted outside the portal.")
    return lines
