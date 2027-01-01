"""The Instagram-style preview card the team's tabs draw for each submission (#1457, part 3).

The Submit page draws its preview in the browser from the member's own files. The Inbox,
Calendar, post page and Archive draw the same card on the server from what is stored: each
file through a short-lived signed link from the private bucket (:func:`social.uploads.view_urls`),
never a public URL. ``templates/social/partials/_post_card.html`` renders a :class:`PostCard`.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils.html import escape, format_html
from django.utils.safestring import SafeString, mark_safe

from social import uploads
from social.instagram_limits import TAG_PATTERN

if TYPE_CHECKING:
    from social.models import Asset, Submission


@dataclass(frozen=True)
class Slide:
    """One file of the carousel and its signed link; the link is "" while the bucket is not set."""

    asset: Asset
    url: str

    @property
    def is_video(self) -> bool:
        from social.models import Asset

        return self.asset.kind == Asset.Kind.VIDEO


@dataclass(frozen=True)
class PostCard:
    """One submission as its preview card draws it."""

    submission: Submission
    slides: tuple[Slide, ...]
    #: Every run this class post advertises is full (#1551 AC10): the auto poster won't post it for now.
    class_full: bool = False

    @property
    def not_posting(self) -> str:
        """Why the auto poster is holding this post back, for its card; ``""`` when nothing is.

        The publishing note (``Submission.publish_note``) comes first; a class post in the Inbox or on the
        calendar whose class is full says so, since it won't post while it stays full.
        """
        from social.models import Submission

        if self.submission.publish_note:
            return self.submission.publish_note
        waiting = self.submission.status in (Submission.Status.INBOX, Submission.Status.SCHEDULED)
        return "Not posting: the class is full" if self.class_full and waiting else ""

    @property
    def caption_html(self) -> SafeString:
        """The caption with its hashtags and @ tags in Instagram's link colour (:func:`linked_caption`)."""
        return linked_caption(self.submission.caption)

    @property
    def cover(self) -> Slide | None:
        """The first slide, for a thumbnail on the Content Calendar."""
        return self.slides[0] if self.slides else None


def linked_caption(text: str) -> SafeString:
    """``text`` escaped, with each hashtag and @ tag wrapped in ``<span class="pl-ig__link">``.

    Tags are found in the raw text and each piece escaped on its own, so an escaped character
    (an apostrophe becomes ``&#x27;``) can never be read as a hashtag.
    """
    pieces: list[str] = []
    end = 0
    for match in TAG_PATTERN.finditer(text):
        pieces.append(escape(text[end : match.start()]))
        pieces.append(format_html('<span class="pl-ig__link">{}</span>', match.group(0)))
        end = match.end()
    pieces.append(escape(text[end:]))
    return mark_safe("".join(pieces))  # noqa: S308 — every piece above is escaped or format_html


def cards_for(submissions: Iterable[Submission]) -> list[PostCard]:
    """A card per submission, in the order given, with every file signed in one pass.

    Reads each submission's files through ``assets.all()``, so prefetch them
    (:meth:`SubmissionQuerySet.for_cards`). While the private bucket is not set the cards still
    draw, with no pictures.
    """
    from social.class_post_rules import full_post_ids

    submissions = list(submissions)
    assets = [asset for submission in submissions for asset in submission.assets.all()]
    ready = uploads.is_configured()
    urls = uploads.view_urls(assets) if ready else {}
    full = full_post_ids(submissions)
    return [
        PostCard(
            submission=submission,
            slides=tuple(Slide(asset=asset, url=urls[asset.pk] if ready else "") for asset in submission.assets.all()),
            class_full=submission.pk in full,
        )
        for submission in submissions
    ]
