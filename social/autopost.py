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

- **One post never stops the rest.** Anything else going wrong with a post (a file missing from the
  bucket, blank R2 keys, a bug) is logged without the token and the post let go, so the next run
  tries it again and staff can move or unschedule it meanwhile. One still breaking
  :data:`BROKEN_GIVE_UP_AFTER` after its time is failed with a reason staff can read.
- **A moved post's old container is checked first.** Moving a failed post keeps its old container id;
  the next run asks Instagram about it before making a new one, and one ``PUBLISHED`` after all is
  recorded rather than posted again. One Meta won't read (expired, gone) never went up, so the post
  starts again; Meta unreachable leaves the check for the next run.

A video's container can take minutes to process. A run waits up to :data:`WAIT_BUDGET_SECONDS` in all,
then leaves the rest to the next run, so a video can go up a run or two late.
"""

from __future__ import annotations

import datetime
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.utils import timezone

from social import class_posts, instagram_sync, meta, uploads
from social.models import Asset, LostPublishClaim, SocialSettings, Submission

if TYPE_CHECKING:
    from collections.abc import Sequence

#: A post whose time passed longer ago than this when a run first sees it is missed, never published.
LATE_LIMIT = datetime.timedelta(hours=2)

#: How long after a post's time a run keeps retrying while Meta is unavailable, before failing it.
GIVE_UP_AFTER = datetime.timedelta(hours=24)

#: How long after a post's time a run keeps retrying a post that breaks for a reason other than Meta's,
#: before failing it so staff can see why and move it: about four runs.
BROKEN_GIVE_UP_AFTER = datetime.timedelta(hours=1)

logger = logging.getLogger(__name__)

#: The most one run spends waiting for Instagram to process containers, across every post.
WAIT_BUDGET_SECONDS = 240.0

#: The pause between two reads of a container's status.
POLL_SECONDS = 5.0

OFF = "Auto posting is off: META_SYSTEM_USER_TOKEN or META_IG_USER_ID is blank."

SWITCHED_OFF = "Auto posting is switched off: posts go out from Meta Business Suite (SocialSettings.auto_publish)."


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

    Nothing happens while the team has it switched off (``SocialSettings.auto_publish``, off by default since
    Morlock's 2026-12-19 call to post from Meta Business Suite) or the Meta settings are blank.
    """
    if not SocialSettings.publishing_is_on():
        return [SWITCHED_OFF]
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
    held_back = _hold_back(submission, now, due)
    if held_back:
        return held_back
    fresh = submission.publish_status == Submission.PublishStatus.NONE
    if not submission.claim_for_publishing(now):
        return "another run has it"
    try:
        return _publish(submission, clock, fresh=fresh)
    except LostPublishClaim:
        return "another run took it over"
    except uploads.PhotoUnreadable as error:
        return _fail(submission, str(error))
    except meta.MetaError as error:
        if error.transient and timezone.now() - due < GIVE_UP_AFTER:
            return _let_go(submission, f"will retry: {error.reason}")
        return _fail(submission, error.reason)
    except Exception as error:  # noqa: BLE001  # one post's trouble must never stop the posts after it
        reason = _without_token(f"{type(error).__name__}: {error}")
        logger.warning("Instagram post %s couldn't be published: %s", submission.pk, reason)
        if timezone.now() - due < BROKEN_GIVE_UP_AFTER:
            return _let_go(submission, f"will retry: {reason}")
        return _fail(submission, f"The portal couldn't get this post ready ({reason}). Move it to try again.")


def _without_token(text: str) -> str:
    """``text`` with the Meta token blanked out, should an error ever have carried it. Only called while
    auto posting is on, so the token is never blank here."""
    return text.replace(str(settings.META_SYSTEM_USER_TOKEN), "[token]")


def _hold_back(submission: Submission, now: datetime.datetime, due: datetime.datetime) -> str:
    """Why this run leaves the post unclaimed, or ``""`` to go on: not due, missed, or its class is full."""
    if due > now:
        return "not due yet"
    untried = submission.publish_status == Submission.PublishStatus.NONE
    if untried and now - due > LATE_LIMIT:
        # "Missed" tells the team to post it by hand, so first make sure nobody already has (#39).
        try:
            found = _already_on_instagram(submission)
        except meta.MetaError as error:
            return f"couldn't check Instagram, will look again: {error.reason}"
        if found is not None:
            return _record_elsewhere(submission, found) or "moved since"
        if not submission.mark_missed():
            return "moved since"
        _queue_redraw(submission)
        return "missed, post by hand"
    if untried and submission.pk in class_posts.no_public_run_ids([submission]):
        # Its class was cancelled, unpublished or made private since it was scheduled (#1570 review).
        return "class has no public dates, not posting"
    if untried and submission.pk in class_posts.full_post_ids([submission]):
        # Every run it advertises is full (#1551 AC10): not claimed, so the next run looks again and posts it if
        # a seat opens before its time; past its time it goes missed like any other.
        return "class is full, not posting"
    return ""


def _queue_redraw(submission: Submission) -> None:
    """Redraw the post once this run lets it go (#1551): a refresh that came while it was being published was
    refused, so its files may be stale, and its next attempt (a fresh one) is built from its files."""
    from core.tasks import enqueue_on_commit
    from social.tasks import redraw_post

    enqueue_on_commit(redraw_post, submission.pk)


def _let_go(submission: Submission, line: str) -> str:
    """Release the post for the next run (and for staff to move), and say ``line``."""
    try:
        submission.release_publishing()
    except LostPublishClaim:
        return "another run took it over"
    _queue_redraw(submission)
    return line


def _fail(submission: Submission, reason: str) -> str:
    """Mark the post failed with ``reason``, unless another run holds it now."""
    try:
        submission.mark_publish_failed(reason)
    except LostPublishClaim:
        return "another run took it over"
    _queue_redraw(submission)
    return f"failed: {reason}"


def _publish(submission: Submission, clock: _Clock, *, fresh: bool) -> str:
    """Take a claimed post as far as it will go this run, from the last id saved.

    A ``fresh`` claim (the post was moved since an earlier attempt) still carrying that attempt's
    container checks it on Instagram first: published after all, it is recorded; otherwise it is
    dropped and the post starts again.

    Raises:
        meta.MetaError: Meta refused or could not be reached.
        LostPublishClaim: Another run took the post over.
        uploads.PhotoUnreadable: A photo can't be opened.
    """
    up_already = _up_already(submission) if fresh else ""
    if up_already:
        return up_already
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


def _old_container_published(container_id: str) -> bool:
    """True only when Instagram confirms an earlier attempt's container went live. One it refuses to read
    (expired, gone) or reports ``EXPIRED`` or ``ERROR`` never went up, so the post starts again.

    Raises:
        meta.MetaError: Meta could not be reached (transient): the next run checks again.
    """
    try:
        code, _detail = meta.status(container_id)
    except meta.MetaError as error:
        if error.transient:
            raise
        return False
    return code == "PUBLISHED"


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


def _up_already(submission: Submission) -> str:
    """For a fresh claim, what to say when the post is on Instagram already, or ``""`` to go on: an earlier
    attempt's container went up, or someone posted it by hand (#39). Meta unreachable raises: nothing goes up."""
    if submission.ig_container_id and not submission.ig_media_id:
        if _old_container_published(submission.ig_container_id):
            return _recover(submission)
        submission.hold_publishing(timezone.now(), ig_container_id="", ig_child_ids=[])
    if submission.ig_media_id:
        return ""
    found = _already_on_instagram(submission)
    if found is None:
        return ""
    return _record_elsewhere(submission, found) or "another run took it over"


def _headline(caption: str) -> str:
    """A caption's first line with words on it, without case: a class post starts with the class name."""
    return next((line.strip().casefold() for line in caption.splitlines() if line.strip()), "")


def _already_on_instagram(submission: Submission) -> dict[str, Any] | None:
    """The post on Instagram with this one's first line that went up from an hour before it was due, or ``None``.
    The same class's post weeks earlier is a different post.

    Raises:
        meta.MetaError: Meta could not be read; the caller publishes nothing and marks nothing on that.
    """
    headline = _headline(submission.caption)
    if not headline:
        return None
    since = submission.due_at - datetime.timedelta(hours=1)
    return next(
        (
            item
            for item in meta.posted_media(instagram_sync.RECENT_LIMIT)
            if datetime.datetime.fromisoformat(item["timestamp"]) >= since
            and _headline(str(item.get("caption", ""))) == headline
        ),
        None,
    )


def _record_elsewhere(submission: Submission, found: dict[str, Any]) -> str:
    """Record the post as put up outside the portal; ``""`` when it left the calendar meanwhile."""
    posted_at = datetime.datetime.fromisoformat(found["timestamp"])
    if not submission.mark_found_on_instagram(found["permalink"], found["id"], posted_at):
        return ""
    return f"already on Instagram, not posting: {found['permalink']}"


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
