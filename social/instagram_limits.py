"""What Instagram accepts, as the one place the Social Media tab reads it from (#1457).

Every number here is Instagram's own, from Meta's publishing docs (checked 2026-12-04):
https://developers.facebook.com/docs/instagram-platform/content-publishing/ and the IG user
media reference. A post is shared by a person by hand for now, but holding submissions to the
API's limits means nothing in the library is unpostable, by hand or by a later publisher. When
Instagram changes a limit, this module is the one edit.

Pure functions over plain values: no models, so the specs need no database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: A carousel holds at most 20 images, videos or a mix; a post needs at least one.
MAX_FILES_PER_POST = 20

#: Caption limits: characters, hashtags and @ tags, all counted over the whole caption.
MAX_CAPTION_CHARACTERS = 2200
MAX_HASHTAGS = 30
MAX_MENTIONS = 20

#: Reels: 3 seconds to 15 minutes, 300 MB, MOV or MP4.
MIN_VIDEO_SECONDS = 3
MAX_VIDEO_SECONDS = 15 * 60
MAX_VIDEO_BYTES = 300 * 1000 * 1000

#: Instagram takes an 8 MB JPEG. Phones hand over HEIC and PNG, often larger, which the
#: portal converts to an Instagram-ready JPEG (part 2), so the raw photo cap is the size a
#: phone photo can reach, not Instagram's.
MAX_RAW_PHOTO_BYTES = 50 * 1000 * 1000

PHOTO_CONTENT_TYPES = frozenset({"image/jpeg", "image/png", "image/heic", "image/heif", "image/webp"})
VIDEO_CONTENT_TYPES = frozenset({"video/mp4", "video/quicktime"})

#: An Instagram username: letters, digits, periods and underscores, at most 30.
_HANDLE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
_HASHTAG = re.compile(r"(?<![\w#])#\w+")
_MENTION = re.compile(r"(?<![\w@])@[A-Za-z0-9._]+")
#: A hashtag or an @ tag, counted as above: where Instagram shows a caption's words in its link colour.
TAG_PATTERN = re.compile(f"{_HASHTAG.pattern}|{_MENTION.pattern}")


class InstagramLimitError(ValueError):
    """A submission Instagram would refuse; the message says what to change, for the member."""


@dataclass(frozen=True)
class CaptionCounts:
    """What the caption spends of each limit, for the live counter as a member types."""

    characters: int
    hashtags: int
    mentions: int


def count_caption(caption: str, handles: list[str]) -> CaptionCounts:
    """Count a caption against Instagram's limits; each tagged handle is an @ tag too.

    Args:
        caption: The post copy as the member wrote it.
        handles: Instagram handles to tag, without the ``@``.

    Returns:
        The characters, hashtags and @ tags the post would carry.
    """
    return CaptionCounts(
        characters=len(caption),
        hashtags=len(_HASHTAG.findall(caption)),
        mentions=len(_MENTION.findall(caption)) + len(handles),
    )


def mentions_in(caption: str) -> list[str]:
    """The accounts a caption @ tags, without the @, in the order written."""
    return [mention[1:] for mention in _MENTION.findall(caption)]


def check_caption(caption: str, handles: list[str]) -> None:
    """Refuse a caption Instagram would refuse.

    Raises:
        InstagramLimitError: Too long, too many hashtags or @ tags, or a handle that cannot exist.
    """
    for handle in handles:
        if not _HANDLE.match(handle):
            raise InstagramLimitError(
                f"'{handle}' isn't an Instagram handle. Use letters, numbers, periods and underscores, without the @."
            )
    counts = count_caption(caption, handles)
    if counts.characters > MAX_CAPTION_CHARACTERS:
        raise InstagramLimitError(
            f"The caption is {counts.characters} characters. Instagram allows {MAX_CAPTION_CHARACTERS}."
        )
    if counts.hashtags > MAX_HASHTAGS:
        raise InstagramLimitError(f"The caption has {counts.hashtags} hashtags. Instagram allows {MAX_HASHTAGS}.")
    if counts.mentions > MAX_MENTIONS:
        raise InstagramLimitError(
            f"The post tags {counts.mentions} accounts. Instagram allows {MAX_MENTIONS}, counting the handles "
            "to tag and every @ in the caption."
        )


def check_file_count(count: int) -> None:
    """Refuse a post with no files or more than a carousel holds.

    Raises:
        InstagramLimitError: Zero files, or more than :data:`MAX_FILES_PER_POST`.
    """
    if count < 1:
        raise InstagramLimitError("Add at least one photo or video. Instagram doesn't take text-only posts.")
    if count > MAX_FILES_PER_POST:
        raise InstagramLimitError(f"That's {count} files. An Instagram post holds at most {MAX_FILES_PER_POST}.")


def check_photo(content_type: str, size_bytes: int) -> None:
    """Refuse a photo the portal cannot turn into an Instagram JPEG.

    Raises:
        InstagramLimitError: Not a photo type the portal converts, or larger than a phone photo gets.
    """
    if content_type not in PHOTO_CONTENT_TYPES:
        raise InstagramLimitError("Photos can be JPEG, HEIC, PNG or WebP.")
    if size_bytes > MAX_RAW_PHOTO_BYTES:
        raise InstagramLimitError(
            f"That photo is {_megabytes(size_bytes)}. The limit is {_megabytes(MAX_RAW_PHOTO_BYTES)}."
        )


def check_video(content_type: str, size_bytes: int, duration_seconds: float) -> None:
    """Refuse a video Instagram would refuse as a Reel.

    Raises:
        InstagramLimitError: Not MP4 or MOV, over 300 MB, or outside 3 seconds to 15 minutes.
    """
    if content_type not in VIDEO_CONTENT_TYPES:
        raise InstagramLimitError("Videos must be MP4 or MOV.")
    if size_bytes > MAX_VIDEO_BYTES:
        raise InstagramLimitError(
            f"That video is {_megabytes(size_bytes)}. Instagram allows {_megabytes(MAX_VIDEO_BYTES)}. "
            "On an iPhone, share it again at 1080p to make it smaller."
        )
    if duration_seconds < MIN_VIDEO_SECONDS:
        raise InstagramLimitError(f"Videos must be at least {MIN_VIDEO_SECONDS} seconds long.")
    if duration_seconds > MAX_VIDEO_SECONDS:
        raise InstagramLimitError("Videos can be at most 15 minutes long.")


def _megabytes(size_bytes: int) -> str:
    return f"{size_bytes / 1_000_000:.0f} MB"
