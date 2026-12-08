"""Scheduled posts publish themselves to Instagram at their day and time (#1545).

``publish_scheduled_posts`` runs this every 15 minutes from ``run_scheduled_tasks``. Scheduling a post
is the approval; taking it off the calendar stops it. For each scheduled post whose time has come:

- **Missed.** Its time passed more than :data:`LATE_LIMIT` before a run first saw it: it is never
  published, and the calendar says to post it by hand (the rows posted by hand before this shipped).
- **Claimed first.** A run takes the post with a conditional update before anything goes to Meta
  (:meth:`Submission.claim_for_publishing`), so two runs that overlap cannot both publish it.
- **Resumable.** Each Instagram id is saved as it is made, so a run that died is resumed by the
  next from where it stopped, never started again. Before the one public step, ``media_publish``,
  the container's status is read: one already ``PUBLISHED`` is recorded, never published twice.
- **Failed.** Meta refusing the post marks it failed with Meta's reason, shown on the calendar, and
  it is not tried again until someone moves it. Meta briefly unavailable is retried by the next run,
  for up to :data:`GIVE_UP_AFTER` after the post's time.

A video's container can take minutes to process. A run waits up to :data:`WAIT_BUDGET_SECONDS` in all,
then leaves the rest to the next run, so a video can go up a run or two late.
"""

from __future__ import annotations

import datetime
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from django.utils import timezone

from social import meta, uploads
from social.models import Asset, LostPublishClaim, Submission

if TYPE_CHECKING:
    from collections.abc import Sequence

#: A post whose time passed longer ago than this when a run first sees it is missed, never published.
LATE_LIMIT = datetime.timedelta(hours=2)

#: How long after a post's time a run keeps retrying while Meta is unavailable, before failing it.
GIVE_UP_AFTER = datetime.timedelta(hours=24)

#: The most one run spends waiting for Instagram to process containers, across every post.
WAIT_BUDGET_SECONDS = 240.0

#: The pause between two reads of a container's status.
POLL_SECONDS = 5.0

OFF = "Auto posting is off: META_SYSTEM_USER_TOKEN or META_IG_USER_ID is blank."


class _Clock:
    """The run's waiting budget, with the sleep and the stopwatch the specs replace."""

    def __init__(self, sleep: Callable[[float], None], monotonic: Callable[[], float]) -> None:
        self.sleep = sleep
        self.monotonic = monotonic
        self.deadline = monotonic() + WAIT_BUDGET_SECONDS

    def wait(self, container_id: str) -> tuple[str, str]:
        """Read a container's status until it is no longer processing or the budget is spent."""
        while True:
            code, detail = meta.status(container_id)
            if code != "IN_PROGRESS" or self.monotonic() >= self.deadline:
                return code, detail
            self.sleep(POLL_SECONDS)


def run(*, sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic) -> list[str]:
    """Publish every scheduled post whose time has come; one line per post it looked at.

    Nothing happens while the Meta settings are blank (auto posting off).
    """
    if not meta.is_configured():
        return [OFF]
    clock = _Clock(sleep, monotonic)
    now = timezone.now()
    return [
        f"post {submission.pk}: {_attend(submission, now, clock)}"
        for submission in Submission.objects.awaiting_publish(timezone.localdate())
    ]


def _attend(submission: Submission, now: datetime.datetime, clock: _Clock) -> str:
    """Do what one post needs this run, and say what that was."""
    due = submission.due_at
    if due > now:
        return "not due yet"
    if submission.publish_status == Submission.PublishStatus.NONE and now - due > LATE_LIMIT:
        return "missed, post by hand" if submission.mark_missed() else "moved since"
    if not submission.claim_for_publishing(now):
        return "another run has it"
    try:
        return _publish(submission, clock)
    except LostPublishClaim:
        return "another run took it over"
    except uploads.PhotoUnreadable as error:
        return _fail(submission, str(error))
    except meta.MetaError as error:
        if error.transient and timezone.now() - due < GIVE_UP_AFTER:
            submission.release_publishing()
            return f"will retry: {error.reason}"
        return _fail(submission, error.reason)
    except Exception:
        # Not Meta's answer (the bucket, a bug): let the next run resume it, and fail the job loudly.
        submission.release_publishing()
        raise


def _fail(submission: Submission, reason: str) -> str:
    """Mark the post failed with ``reason``, unless another run holds it now."""
    try:
        submission.mark_publish_failed(reason)
    except LostPublishClaim:
        return "another run took it over"
    return f"failed: {reason}"


def _publish(submission: Submission, clock: _Clock) -> str:
    """Take a claimed post as far as it will go this run, from the last id saved.

    Raises:
        meta.MetaError: Meta refused or could not be reached.
        LostPublishClaim: Another run took the post over.
        uploads.PhotoUnreadable: A photo can't be opened.
    """
    if submission.ig_media_id:
        return _finish(submission, submission.ig_media_id)
    if not submission.ig_container_id:
        container = _make_container(submission, list(submission.assets.all()), clock)
        if not container:
            submission.release_publishing()
            return "files still processing on Instagram"
        submission.hold_publishing(timezone.now(), ig_container_id=container)
    code, detail = clock.wait(submission.ig_container_id)
    if code == "PUBLISHED":
        return _recover(submission)
    if code == "IN_PROGRESS":
        submission.release_publishing()
        return "still processing on Instagram"
    if code != "FINISHED":
        raise meta.MetaError(detail or f"Instagram couldn't use the files ({code}).", transient=False)
    submission.hold_publishing(timezone.now())  # still this run's, right before the one public step
    media_id = meta.publish(submission.ig_container_id)
    # Live on Instagram now: record it whatever else has happened, so no run publishes it again.
    Submission.objects.filter(pk=submission.pk).update(ig_media_id=media_id)
    submission.ig_media_id = media_id
    return _finish(submission, media_id)


def _make_container(submission: Submission, assets: Sequence[Asset], clock: _Clock) -> str:
    """The post's container: one for a single file, else a child per file then the carousel.
    ``""`` while a video child is still processing, for the next run to carry on.

    Raises:
        meta.MetaError: Meta refused a file, or could not be reached.
        LostPublishClaim: Another run took the post over.
    """
    caption = submission.caption_to_copy
    if len(assets) == 1:
        [asset] = assets
        video = asset.kind == Asset.Kind.VIDEO
        return meta.create_single(uploads.publish_url(asset), video=video, caption=caption)
    children = list(submission.ig_child_ids)
    for asset in assets[len(children) :]:
        children.append(meta.create_child(uploads.publish_url(asset), video=asset.kind == Asset.Kind.VIDEO))
        submission.hold_publishing(timezone.now(), ig_child_ids=children)
    for child, asset in zip(children, assets, strict=True):
        if asset.kind != Asset.Kind.VIDEO:
            continue
        code, detail = clock.wait(child)
        if code == "IN_PROGRESS":
            return ""
        if code != "FINISHED":
            raise meta.MetaError(detail or f"Instagram couldn't use a video ({code}).", transient=False)
    return meta.create_carousel(children, caption)


def _recover(submission: Submission) -> str:
    """A run published the container and died before recording it: find the live post by its caption
    and record it, or record it posted with no link. Never publish it again."""
    caption = submission.caption_to_copy.strip()
    # Meta leaves out the caption of a post that has none, so a missing one reads as blank.
    match = next((item for item in meta.recent_media() if str(item.get("caption", "")).strip() == caption), None)
    if match is None:
        submission.mark_published_by_portal("", "")
        return "published by an earlier run; its link wasn't found"
    submission.mark_published_by_portal(str(match["permalink"]), str(match["id"]))
    return f"published by an earlier run: {match['permalink']}"


def _finish(submission: Submission, media_id: str) -> str:
    """Record the live post with its link. It is up already, so a link Meta won't give is left blank."""
    try:
        link = meta.permalink(media_id)
    except meta.MetaError:
        link = ""
    submission.mark_published_by_portal(link, media_id)
    return f"published: {link or media_id}"
