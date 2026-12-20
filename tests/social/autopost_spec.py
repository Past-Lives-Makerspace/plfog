"""Scheduled posts publish themselves to Instagram (#1545): ``social.autopost`` and the Submission moves it drives.

Meta is the external service: :class:`FakeMeta` stands in for every function of ``social.meta``, and
``uploads.publish_url`` hands back a made-up link, so no spec touches the network or the bucket. The
clock is frozen on a fixed Tuesday (STANDARDS.md section 8: a spec passes on every day it runs).
Names are factory strings no changelog could contain.
"""

from __future__ import annotations

import datetime
import io
import logging
import itertools
import threading
from collections import defaultdict
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.utils import timezone

from core.models import SiteActivity
from core.scheduled_jobs import SCHEDULED_JOBS, Cadence
from social import autopost, meta, uploads
from social.models import PUBLISH_LEASE, Asset, LostPublishClaim, SocialSettings, Submission, SubmissionStatusError
from tests.social.factories import AssetFactory, SubmissionFactory, make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
P = Submission.PublishStatus
DAY = datetime.date(2027, 1, 12)  # a Tuesday in standard time
ELEVEN = datetime.time(11, 0)
LINK = "https://www.instagram.com/p/Zorvathquill/"
CAPTION = "Glowmarrow kiln night"


def _at(day: datetime.date, hour: int, minute: int = 0) -> datetime.datetime:
    """``day`` at ``hour:minute`` Portland time."""
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(hour, minute)))


class FakeMeta:
    """Every Graph API call ``social.autopost`` makes, recorded; ids count up; statuses scripted per id."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.count = 0
        self.statuses: dict[str, list[str]] = defaultdict(lambda: ["FINISHED"])
        self.refuse: dict[str, meta.MetaError] = {}
        self.recent: list[dict[str, Any]] = []
        self.on_status: Any = None
        self.on_call: Any = None
        self.refuse_status_of: dict[str, meta.MetaError] = {}
        self.on_instagram: list[dict[str, Any]] = []

    def _check(self, name: str) -> None:
        if self.on_call:
            self.on_call(name)
        if name in self.refuse:
            raise self.refuse[name]

    def _id(self, prefix: str) -> str:
        self.count += 1
        return f"{prefix}{self.count}"

    def create_child(self, url: str, *, video: bool) -> str:
        self.calls.append(("child", url, video))
        self._check("child")
        return self._id("child")

    def create_carousel(self, children: list[str], caption: str) -> str:
        self.calls.append(("carousel", tuple(children), caption))
        self._check("carousel")
        return self._id("carousel")

    def create_single(self, url: str, *, video: bool, caption: str) -> str:
        self.calls.append(("single", url, video, caption))
        self._check("single")
        return self._id("single")

    def status(self, container_id: str) -> tuple[str, str]:
        self.calls.append(("status", container_id))
        self._check("status")
        if container_id in self.refuse_status_of:
            raise self.refuse_status_of[container_id]
        if self.on_status:
            self.on_status()
        queue = self.statuses[container_id]
        code = queue.pop(0) if len(queue) > 1 else queue[0]
        return code, f"{code} detail"

    def publish(self, container_id: str) -> str:
        self.calls.append(("publish", container_id))
        self._check("publish")
        return "media77"

    def permalink(self, media_id: str) -> str:
        self.calls.append(("permalink", media_id))
        self._check("permalink")
        return LINK

    def recent_media(self, limit: int = 10) -> list[dict[str, Any]]:
        self.calls.append(("recent",))
        return self.recent

    def posted_media(self, limit: int = 25) -> list[dict[str, Any]]:
        self.calls.append(("posted_media",))
        self._check("posted_media")
        return self.on_instagram

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def posting(self) -> list[tuple[Any, ...]]:
        """The calls that make or publish something, leaving out the look at what is on Instagram already."""
        return [call for call in self.calls if call[0] != "posted_media"]


@pytest.fixture
def fake(settings, monkeypatch) -> FakeMeta:
    """Auto posting on, with Meta and the bucket faked."""
    SocialSettings.objects.update_or_create(pk=1, defaults={"auto_publish": True})
    settings.META_SYSTEM_USER_TOKEN = "tok-Sennowhatch-secret"
    settings.META_IG_USER_ID = "17841400000000000"
    stand_in = FakeMeta()
    for name in (
        "create_child",
        "create_carousel",
        "create_single",
        "status",
        "publish",
        "permalink",
        "recent_media",
        "posted_media",
    ):
        monkeypatch.setattr(meta, name, getattr(stand_in, name))
    monkeypatch.setattr(uploads, "publish_url", lambda asset: f"https://r2.test/{asset.key}?signed")
    return stand_in


def _run(at: datetime.datetime) -> list[str]:
    with patch("django.utils.timezone.now", return_value=at):
        # Each read of the stopwatch is a minute on, so a run spends its 240 second wait in four reads.
        ticks = itertools.count(step=60.0)
        return autopost.run(sleep=lambda seconds: None, monotonic=lambda: next(ticks))


def _post(files: int = 1, **fields: object) -> Submission:
    defaults: dict[str, object] = {"status": S.SCHEDULED, "scheduled_for": DAY, "post_at": ELEVEN, "caption": CAPTION}
    return make_post(files=files, **{**defaults, **fields})


def _fresh(post: Submission) -> Submission:
    return Submission.objects.get(pk=post.pk)


def describe_due_at():
    def it_is_the_day_at_post_at_in_portland_standard_time():
        post = _post()
        assert post.due_at == datetime.datetime(2027, 1, 12, 19, 0, tzinfo=datetime.UTC)

    def it_follows_daylight_saving_time():
        post = _post(scheduled_for=datetime.date(2027, 7, 13))
        assert post.due_at == datetime.datetime(2027, 7, 13, 18, 0, tzinfo=datetime.UTC)

    def it_uses_the_recommended_time_when_post_at_is_blank():
        post = _post(post_at=None)
        assert post.due_at == _at(DAY, post.recommended_time.hour, post.recommended_time.minute)

    def it_refuses_a_post_with_no_day():
        with pytest.raises(SubmissionStatusError):
            _ = SubmissionFactory(status=S.INBOX).due_at


def describe_publishing():
    def it_publishes_a_carousel_of_its_files_in_order_with_its_caption(fake):
        post = SubmissionFactory(
            status=S.SCHEDULED, scheduled_for=DAY, post_at=ELEVEN, caption=CAPTION, instagram_handles=["kelvara_glass"]
        )
        for position in (2, 0, 1):
            AssetFactory(submission=post, position=position, key=f"k/{position}.jpg", uploaded_at=_at(DAY, 9))
        post.assets.filter(position=1).update(kind=Asset.Kind.VIDEO, content_type="video/mp4")
        _run(_at(DAY, 11))
        children = [call for call in fake.calls if call[0] == "child"]
        assert [(url, video) for _name, url, video in children] == [
            ("https://r2.test/k/0.jpg?signed", False),
            ("https://r2.test/k/1.jpg?signed", True),
            ("https://r2.test/k/2.jpg?signed", False),
        ]
        [carousel] = [call for call in fake.calls if call[0] == "carousel"]
        assert carousel == ("carousel", ("child1", "child2", "child3"), f"{CAPTION}\n\n@kelvara_glass")
        assert ("publish", "carousel4") in fake.calls

    def it_posts_a_single_photo_as_one_image(fake):
        post = _post()
        _run(_at(DAY, 11))
        [single] = [call for call in fake.calls if call[0] == "single"]
        assert single[2:] == (False, CAPTION)
        assert "child" not in fake.names() and _fresh(post).status == S.POSTED

    def it_posts_a_single_video_as_a_reel(fake):
        post = _post()
        post.assets.update(kind=Asset.Kind.VIDEO, content_type="video/mp4")
        _run(_at(DAY, 11))
        [single] = [call for call in fake.calls if call[0] == "single"]
        assert single[2] is True

    def it_waits_for_its_time(fake):
        post = _post()
        assert _run(_at(DAY, 10, 59)) == [f"post {post.pk}: not due yet"]
        assert fake.calls == [] and _fresh(post).publish_status == P.NONE

    def it_goes_at_the_recommended_time_when_none_was_chosen(fake):
        post = _post(post_at=None)
        recommended = datetime.datetime.combine(DAY, post.recommended_time)
        _run(timezone.make_aware(recommended - datetime.timedelta(minutes=1)))
        assert fake.calls == []
        _run(timezone.make_aware(recommended + datetime.timedelta(minutes=14)))
        assert _fresh(post).status == S.POSTED

    def it_leaves_alone_a_post_off_the_calendar(fake):
        _post(status=S.INBOX, scheduled_for=None)
        _post(deleted_at=_at(DAY, 9))
        unscheduled = _post()
        unscheduled.unschedule()
        assert _run(_at(DAY, 11)) == [] and fake.calls == []

    def it_does_not_touch_a_post_whose_files_have_not_all_arrived(fake):
        post = _post()
        AssetFactory(submission=post, position=1, uploaded_at=None)
        assert _run(_at(DAY, 11)) == []

    def it_runs_from_the_scheduled_tasks_job(fake):
        [job] = [job for job in SCHEDULED_JOBS if job.key == "publish_scheduled_posts"]
        assert job.cadence == Cadence.ALWAYS and job.cadence_choices == (Cadence.ALWAYS,)
        post = _post()
        with patch("django.utils.timezone.now", return_value=_at(DAY, 11)), patch.object(autopost, "POLL_SECONDS", 0):
            call_command(job.command, stdout=(out := io.StringIO()))
        assert f"post {post.pk}: published: {LINK}" in out.getvalue()


def describe_when_published():
    def it_is_posted_with_its_link_by_the_portal_and_no_member(fake):
        post = _post()
        assert _run(_at(DAY, 11, 5)) == [f"post {post.pk}: published: {LINK}"]
        post = _fresh(post)
        assert (post.status, post.instagram_url, post.posted_by, post.ig_media_id) == (S.POSTED, LINK, None, "media77")
        assert post.published_by_portal and post.posted_at == _at(DAY, 11, 5)
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.SOCIAL_POSTED)
        assert row.actor is None and row.payload == {"url": LINK, "by": "portal"}

    def it_can_not_be_unmarked_back_onto_the_calendar(fake):
        post = _post()
        _run(_at(DAY, 11))
        with pytest.raises(SubmissionStatusError, match="posted this one to Instagram itself"):
            _fresh(post).unmark_posted()

    def it_is_recorded_without_a_link_when_meta_wont_give_one(fake):
        post = _post()
        fake.refuse["permalink"] = meta.MetaError("Unsupported get request.", transient=False)
        _run(_at(DAY, 11))
        post = _fresh(post)
        assert post.status == S.POSTED and post.instagram_url == "" and post.ig_media_id == "media77"


def describe_past_due():
    def it_never_publishes_a_post_over_two_hours_past_its_time(fake):
        post = _post()
        assert _run(_at(DAY, 13, 1)) == [f"post {post.pk}: missed, post by hand"]
        assert fake.posting() == []
        post = _fresh(post)
        assert post.publish_status == P.MISSED and post.publish_note == "Missed, post by hand"
        assert _run(_at(DAY, 13, 15)) == [] and fake.posting() == []

    def it_still_publishes_one_just_under_two_hours_late(fake):
        post = _post()
        _run(_at(DAY, 12, 59))
        assert _fresh(post).status == S.POSTED

    def it_marks_the_rows_posted_by_hand_before_it_shipped_missed(fake):
        old = [_post(scheduled_for=DAY - datetime.timedelta(days=ago), post_at=None) for ago in (3, 1)]
        today = _post(post_at=datetime.time(8, 0))
        _run(_at(DAY, 11))
        assert {_fresh(post).publish_status for post in [*old, today]} == {P.MISSED}
        assert fake.posting() == []

    def it_lets_a_post_already_under_way_finish_however_late(fake):
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 11), ig_container_id="single9")
        _run(_at(DAY, 15))
        assert _fresh(post).status == S.POSTED and ("publish", "single9") in fake.calls

    def it_tries_again_once_someone_moves_it(fake):
        post = _post()
        _run(_at(DAY, 14))
        with patch("django.utils.timezone.now", return_value=_at(DAY, 14)):
            _fresh(post).set_post_time(datetime.time(16, 0))
        assert _fresh(post).publish_status == P.NONE
        _run(_at(DAY, 16))
        assert _fresh(post).status == S.POSTED


def describe_idempotency():
    def it_lets_only_one_run_claim_a_post():
        post = _post()
        now = _at(DAY, 11)
        assert _fresh(post).claim_for_publishing(now) is True
        assert _fresh(post).claim_for_publishing(now) is False

    def it_leaves_a_post_another_run_holds(fake):
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 11, 10))
        assert _run(_at(DAY, 11, 15)) == [f"post {post.pk}: another run has it"]
        assert fake.calls == []

    def it_resumes_a_dead_run_from_the_ids_it_saved(fake):
        post = _post(
            files=3,
            publish_status=P.PUBLISHING,
            publish_claimed_at=_at(DAY, 11) - PUBLISH_LEASE,
            ig_child_ids=["childA", "childB"],
        )
        _run(_at(DAY, 11, 1))
        assert [call for call in fake.calls if call[0] == "child"] == [
            ("child", f"https://r2.test/{post.assets.get(position=2).key}?signed", False)
        ]
        assert ("carousel", ("childA", "childB", "child1"), CAPTION) in fake.calls
        assert _fresh(post).status == S.POSTED

    def it_reuses_a_saved_container_without_making_another(fake):
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 10), ig_container_id="single5")
        _run(_at(DAY, 11))
        assert fake.names() == ["status", "publish", "permalink"]
        assert _fresh(post).status == S.POSTED

    def it_never_publishes_a_container_already_published(fake):
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 10), ig_container_id="single5")
        fake.statuses["single5"] = ["PUBLISHED"]
        fake.recent = [
            {"id": "m1", "permalink": "https://www.instagram.com/p/Other/"},
            {"id": "m2", "caption": CAPTION, "permalink": LINK},
        ]
        _run(_at(DAY, 11))
        assert "publish" not in fake.names()
        post = _fresh(post)
        assert (post.status, post.instagram_url, post.ig_media_id) == (S.POSTED, LINK, "m2")

    def it_records_a_published_container_it_cannot_find_with_no_link(fake):
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 10), ig_container_id="single5")
        fake.statuses["single5"] = ["PUBLISHED"]
        _run(_at(DAY, 11))
        assert "publish" not in fake.names()
        assert _fresh(post).status == S.POSTED and _fresh(post).instagram_url == ""

    def it_only_fetches_the_link_when_the_media_id_was_saved(fake):
        post = _post(
            publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 10), ig_container_id="c", ig_media_id="m9"
        )
        _run(_at(DAY, 11))
        assert fake.names() == ["permalink"]
        assert _fresh(post).ig_media_id == "m9"

    def it_stops_before_publishing_when_another_run_took_the_post_over(fake):
        post = _post()

        def taken_over() -> None:
            Submission.objects.filter(pk=post.pk).update(publish_claimed_at=_at(DAY, 11, 30))

        fake.on_status = taken_over
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: another run took it over"]
        assert "publish" not in fake.names()

    def it_leaves_a_container_still_processing_for_the_next_run(fake, monkeypatch):
        post = _post()
        fake.statuses["single1"] = ["IN_PROGRESS"]
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: still processing on Instagram"]
        assert _fresh(post).publish_status == P.PUBLISHING
        fake.statuses["single1"] = ["FINISHED"]
        _run(_at(DAY, 11, 15))
        assert fake.names().count("single") == 1 and _fresh(post).status == S.POSTED

    def it_polls_until_finished_within_the_runs_budget(fake):
        post = _post()
        fake.statuses["single1"] = ["IN_PROGRESS", "IN_PROGRESS", "FINISHED"]
        _run(_at(DAY, 11))
        assert fake.names().count("status") == 3 and _fresh(post).status == S.POSTED

    def it_waits_for_a_video_in_a_carousel_before_making_the_carousel(fake):
        post = _post(files=2)
        post.assets.filter(position=1).update(kind=Asset.Kind.VIDEO, content_type="video/mp4")
        fake.statuses["child2"] = ["IN_PROGRESS"]
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: files still processing on Instagram"]
        assert "carousel" not in fake.names() and _fresh(post).ig_child_ids == ["child1", "child2"]
        fake.statuses["child2"] = ["FINISHED"]
        _run(_at(DAY, 11, 15))
        assert fake.names().count("child") == 2 and _fresh(post).status == S.POSTED

    @pytest.mark.parametrize(
        "move",
        [
            lambda post: post.unschedule(),
            lambda post: post.reschedule(DAY + datetime.timedelta(days=1)),
            lambda post: post.set_post_time(datetime.time(9, 0)),
            lambda post: post.edit_caption("Swapped", []),
        ],
    )
    def it_refuses_a_move_while_a_post_is_going_up(move):
        post = _post(
            publish_status=P.PUBLISHING, publish_claimed_at=timezone.now()
        )  # a live claim whatever day the suite runs
        with pytest.raises(SubmissionStatusError, match="going up on Instagram right now"):
            move(post)

    def it_refuses_a_hand_tick_while_a_post_is_going_up():
        from tests.membership.factories import MemberFactory

        post = _post(
            publish_status=P.PUBLISHING, publish_claimed_at=timezone.now()
        )  # a live claim whatever day the suite runs
        with pytest.raises(SubmissionStatusError):
            post.mark_posted(by=MemberFactory())

    def it_refuses_to_hold_a_post_it_lost():
        post = _post()
        post.claim_for_publishing(_at(DAY, 11))
        Submission.objects.filter(pk=post.pk).update(publish_claimed_at=_at(DAY, 11, 1))
        with pytest.raises(LostPublishClaim):
            post.hold_publishing(_at(DAY, 11, 2))
        with pytest.raises(LostPublishClaim):
            post.mark_publish_failed("x")

    def it_refuses_to_record_one_no_longer_under_way():
        post = _post()
        with pytest.raises(LostPublishClaim):
            post.mark_published_by_portal(LINK, "m1")

    def it_says_so_when_a_post_moved_between_reading_and_marking_missed(fake):
        due = _post()
        late = _post(post_at=datetime.time(8, 0))

        def moved(name: str) -> None:
            # Someone unschedules the late post while the run is busy with the one before it.
            Submission.objects.filter(pk=late.pk).update(status=S.INBOX, scheduled_for=None)

        fake.on_call = moved
        assert _run(_at(DAY, 11)) == [f"post {due.pk}: published: {LINK}", f"post {late.pk}: moved since"]
        assert _fresh(late).publish_status == P.NONE

    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lets_one_of_two_runs_racing_claim_it():
        post = _post()
        barrier = threading.Barrier(2)
        won: list[bool] = []

        def claim() -> None:
            barrier.wait()
            try:
                won.append(Submission.objects.get(pk=post.pk).claim_for_publishing(_at(DAY, 11)))
            finally:
                connection.close()

        threads = [threading.Thread(target=claim) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(won) == [False, True]


def describe_when_meta_refuses():
    def it_fails_with_metas_reason_and_is_not_tried_again(fake):
        post = _post()
        fake.refuse["single"] = meta.MetaError("The aspect ratio is not supported.", transient=False)
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: failed: The aspect ratio is not supported."]
        post = _fresh(post)
        assert (post.status, post.publish_status) == (S.SCHEDULED, P.FAILED)
        assert post.publish_note == "Didn't post: The aspect ratio is not supported."
        fake.calls.clear()
        assert _run(_at(DAY, 11, 15)) == [] and fake.calls == []

    def it_tries_again_once_rescheduled(fake):
        post = _post()
        fake.refuse["single"] = meta.MetaError("Media download failed.", transient=False)
        _run(_at(DAY, 11))
        with patch("django.utils.timezone.now", return_value=_at(DAY, 11, 5)):
            _fresh(post).reschedule(DAY + datetime.timedelta(days=1))
        assert (_fresh(post).publish_status, _fresh(post).publish_error) == (P.NONE, "")
        del fake.refuse["single"]
        _run(timezone.make_aware(datetime.datetime.combine(DAY + datetime.timedelta(days=1), _fresh(post).post_time)))
        assert _fresh(post).status == S.POSTED

    def it_fails_on_a_container_instagram_could_not_process(fake):
        post = _post()
        fake.statuses["single1"] = ["ERROR"]
        _run(_at(DAY, 11))
        assert _fresh(post).publish_error == "ERROR detail"

    def it_fails_on_a_carousel_video_instagram_could_not_process(fake):
        post = _post(files=2)
        post.assets.filter(position=0).update(kind=Asset.Kind.VIDEO, content_type="video/mp4")
        fake.statuses["child1"] = ["EXPIRED"]
        _run(_at(DAY, 11))
        assert _fresh(post).publish_error == "EXPIRED detail" and "carousel" not in fake.names()

    def it_fails_on_a_photo_the_portal_cannot_open(fake, monkeypatch):
        post = _post()

        def unreadable(asset: Asset) -> str:
            raise uploads.PhotoUnreadable("A photo in this post can't be opened (truncated).")

        monkeypatch.setattr(uploads, "publish_url", unreadable)
        _run(_at(DAY, 11))
        assert _fresh(post).publish_error == "A photo in this post can't be opened (truncated)."

    def it_retries_when_meta_is_briefly_unavailable(fake):
        post = _post()
        fake.refuse["single"] = meta.MetaError("Please retry your request later.", transient=True)
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: will retry: Please retry your request later."]
        assert _fresh(post).publish_status == P.PUBLISHING
        del fake.refuse["single"]
        _run(_at(DAY, 11, 15))
        assert _fresh(post).status == S.POSTED

    def it_gives_up_a_day_after_the_posts_time(fake):
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 11))
        fake.refuse["single"] = meta.MetaError("Please retry your request later.", transient=True)
        _run(_at(DAY + datetime.timedelta(days=1), 11, 1))
        assert _fresh(post).publish_status == P.FAILED

    def it_reports_a_failure_another_run_overtook(fake):
        post = _post()
        fake.refuse["single"] = meta.MetaError("Bad image.", transient=False)

        def taken_over(name: str) -> None:
            # Another run takes the post over just as Meta refuses it.
            Submission.objects.filter(pk=post.pk).update(publish_claimed_at=_at(DAY, 11, 30))

        fake.on_call = taken_over
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: another run took it over"]
        assert _fresh(post).publish_status == P.PUBLISHING


def describe_letting_go():
    def it_says_so_when_another_run_took_over_before_it_could_let_go(fake):
        post = _post()
        fake.refuse["single"] = meta.MetaError("Please retry your request later.", transient=True)

        def taken_over(name: str) -> None:
            Submission.objects.filter(pk=post.pk).update(publish_claimed_at=_at(DAY, 11, 30))

        fake.on_call = taken_over
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: another run took it over"]


def _breaks_on(monkeypatch, broken: Submission, error: Exception) -> None:
    """``uploads.publish_url`` raises ``error`` for ``broken``'s files and signs everyone else's."""

    def sign(asset: Asset) -> str:
        if asset.submission_id == broken.pk:
            raise error
        return f"https://r2.test/{asset.key}?signed"

    monkeypatch.setattr(uploads, "publish_url", sign)


def describe_when_something_else_breaks():
    """Not Meta's answer: a missing bucket file, blank R2 keys, a bug. One post never stops the rest."""

    def it_still_publishes_every_other_post(fake, monkeypatch):
        broken, fine = _post(), _post()
        _breaks_on(monkeypatch, broken, uploads.SocialStorageNotConfigured("no bucket"))
        lines = _run(_at(DAY, 11))
        assert (
            lines[0].startswith(f"post {broken.pk}: will retry: ") and lines[1] == f"post {fine.pk}: published: {LINK}"
        )
        assert _fresh(fine).status == S.POSTED
        assert _fresh(broken).publish_status == P.PUBLISHING

    def it_lets_staff_unschedule_a_post_the_run_let_go(fake, monkeypatch):
        broken = _post()
        _breaks_on(monkeypatch, broken, uploads.SocialStorageNotConfigured("no bucket"))
        _run(_at(DAY, 11))
        with patch("django.utils.timezone.now", return_value=_at(DAY, 11, 1)):
            _fresh(broken).unschedule()
        assert _fresh(broken).status == S.INBOX

    def it_fails_a_post_that_keeps_breaking_an_hour_after_its_time(fake, monkeypatch):
        broken = _post()
        _breaks_on(monkeypatch, broken, KeyError("inbox/gone.jpg"))
        _run(_at(DAY, 11))
        assert _fresh(broken).publish_status == P.PUBLISHING
        _run(_at(DAY, 12, 1))
        broken = _fresh(broken)
        assert broken.publish_status == P.FAILED
        assert broken.publish_error == (
            "The portal couldn't get this post ready (KeyError: 'inbox/gone.jpg'). Move it to try again."
        )

    def it_never_logs_or_stores_the_token(fake, monkeypatch, caplog):
        broken = _post()
        _breaks_on(monkeypatch, broken, RuntimeError("leaked tok-Sennowhatch-secret here"))
        caplog.set_level(logging.DEBUG)
        _run(_at(DAY, 11))
        _run(_at(DAY, 12, 1))
        assert "tok-Sennowhatch-secret" not in caplog.text and "RuntimeError" in caplog.text
        assert "tok-Sennowhatch-secret" not in _fresh(broken).publish_error


def describe_a_post_moved_after_a_failure():
    """A failed post keeps its old container when it is moved: the next run checks it on Instagram
    first, so a container Meta did publish is recorded, never published a second time."""

    def _failed(**fields: object) -> Submission:
        post = _post(publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 11), ig_container_id="single5", **fields)
        post.mark_publish_failed("Please retry your request later.")
        with patch("django.utils.timezone.now", return_value=_at(DAY, 12)):
            _fresh(post).reschedule(DAY + datetime.timedelta(days=1))
        return _fresh(post)

    def _due(post: Submission) -> datetime.datetime:
        return timezone.make_aware(datetime.datetime.combine(post.scheduled_for, post.post_time))

    def it_records_a_container_meta_published_after_all(fake):
        post = _failed()
        assert (post.publish_status, post.ig_container_id) == (P.NONE, "single5")
        fake.statuses["single5"] = ["PUBLISHED"]
        fake.recent = [{"id": "m3", "caption": CAPTION, "permalink": LINK}]
        _run(_due(post))
        assert "publish" not in fake.names() and "single" not in fake.names()
        post = _fresh(post)
        assert (post.status, post.instagram_url, post.ig_media_id) == (S.POSTED, LINK, "m3")

    def it_starts_again_when_the_old_container_never_went_up(fake):
        post = _failed()
        fake.statuses["single5"] = ["FINISHED"]
        _run(_due(post))
        assert ("publish", "single5") not in fake.calls
        assert fake.names().count("single") == 1 and ("publish", "single1") in fake.calls
        assert _fresh(post).status == S.POSTED

    def it_records_a_live_post_whose_media_id_was_saved(fake):
        post = _post(
            publish_status=P.PUBLISHING, publish_claimed_at=_at(DAY, 11), ig_container_id="c", ig_media_id="m8"
        )
        post.mark_publish_failed("Unsupported get request.")
        with patch("django.utils.timezone.now", return_value=_at(DAY, 12)):
            _fresh(post).set_post_time(datetime.time(15, 0))
        _run(_at(DAY, 15))
        assert fake.names() == ["permalink"] and _fresh(post).ig_media_id == "m8"

    @pytest.mark.parametrize("code", ["EXPIRED", "ERROR"])
    def it_starts_again_when_the_old_container_expired_or_errored(fake, code):
        post = _failed()
        fake.statuses["single5"] = [code]
        _run(_due(post))
        assert ("publish", "single1") in fake.calls and ("publish", "single5") not in fake.calls
        assert _fresh(post).status == S.POSTED

    def it_starts_again_when_meta_refuses_to_read_the_old_container(fake):
        post = _failed()
        fake.refuse_status_of["single5"] = meta.MetaError("Unsupported get request.", transient=False)
        _run(_due(post))
        assert ("publish", "single1") in fake.calls and ("publish", "single5") not in fake.calls
        post = _fresh(post)
        assert (post.status, post.publish_status) == (S.POSTED, P.PUBLISHED)

    def it_waits_for_the_next_run_when_meta_cannot_be_reached_to_check(fake):
        post = _failed()
        fake.refuse_status_of["single5"] = meta.MetaError("Please retry your request later.", transient=True)
        assert _run(_due(post)) == [f"post {post.pk}: will retry: Please retry your request later."]
        assert "single" not in fake.names() and "publish" not in fake.names()
        post = _fresh(post)
        assert (post.publish_status, post.ig_container_id) == (P.PUBLISHING, "single5")

    def it_keeps_the_old_container_through_unschedule_and_schedule(fake):
        from tests.membership.factories import MemberFactory

        post = _failed()
        post.unschedule()
        _fresh(post).schedule(DAY + datetime.timedelta(days=2), by=MemberFactory())
        assert _fresh(post).ig_container_id == "single5"


def describe_when_unconfigured():
    @pytest.mark.parametrize("blank", ["META_SYSTEM_USER_TOKEN", "META_IG_USER_ID"])
    def it_publishes_nothing_and_says_auto_posting_is_off(fake, settings, blank):
        post = _post()
        setattr(settings, blank, "")
        assert _run(_at(DAY, 11)) == [autopost.OFF]
        assert fake.calls == [] and _fresh(post).publish_status == P.NONE


def describe_when_switched_off():
    """Morlock, 2026-12-19: posts go out from Meta Business Suite; the portal is the calendar and the inbox."""

    def it_is_off_until_someone_turns_it_on():
        assert SocialSettings.current().auto_publish is False

    def it_publishes_nothing_even_with_meta_configured(fake):
        post = _post()
        SocialSettings.objects.filter(pk=1).update(auto_publish=False)
        assert _run(_at(DAY, 11)) == [autopost.SWITCHED_OFF]
        assert fake.calls == [] and _fresh(post).publish_status == P.NONE

    def it_still_files_posts_made_outside_the_portal(fake, monkeypatch):
        from social import instagram_sync

        SocialSettings.objects.filter(pk=1).update(auto_publish=False)
        monkeypatch.setattr(instagram_sync, "run", lambda: ["filed 1"])
        out = io.StringIO()
        call_command("publish_scheduled_posts", stdout=out)
        assert out.getvalue().splitlines() == [f"  {autopost.SWITCHED_OFF}", "  filed 1"]


def describe_publish_note():
    def it_says_nothing_for_an_untried_or_posted_post():
        assert _post().publish_note == ""
        assert _post(status=S.POSTED, publish_status=P.PUBLISHED).publish_note == ""

    def it_says_a_post_is_going_up():
        assert _post(publish_status=P.PUBLISHING).publish_note == "Posting to Instagram now"


def describe_a_post_whose_slides_did_not_draw():
    """A scheduled catalog whose redraw failed keeps stale slides; the portal never posts them (#1551)."""

    REASON = "Glimmerwick is too long for its line on the catalog cover."

    def it_is_never_published_and_says_why(fake):
        post = _post(render_error=REASON)
        assert _run(_at(DAY, 11)) == []
        fresh = _fresh(post)
        assert (fresh.status, fresh.publish_status) == (S.SCHEDULED, P.NONE) and fake.calls == []
        assert fresh.publish_note == "Not posting until its slides redraw" and REASON not in fresh.publish_note

    def it_publishes_once_a_redraw_clears_the_reason(fake):
        post = _post(render_error=REASON)
        _run(_at(DAY, 11))
        Submission.objects.filter(pk=post.pk).update(render_error="")
        [line] = _run(_at(DAY, 11, 30))
        assert line.startswith(f"post {post.pk}: published") and _fresh(post).status == S.POSTED

    def it_lets_a_publish_already_under_way_finish(fake):
        post = _post(render_error=REASON, publish_status=P.PUBLISHING)
        assert [line.split(": ")[0] for line in _run(_at(DAY, 11))] == [f"post {post.pk}"]


def _class_post(capacity: int) -> tuple[Submission, Any]:
    """A scheduled class post for DAY whose one advertised run has ``capacity`` seats, none taken."""
    from classes.factories import ClassOfferingFactory, ClassSessionFactory
    from classes.models import ClassOffering

    run_day = DAY + datetime.timedelta(days=10)
    offering = ClassOfferingFactory(capacity=4)
    ClassSessionFactory(class_offering=offering, starts_at=_at(run_day, 18), ends_at=_at(run_day, 20))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED, capacity=capacity)
    post = _post(
        plan_kind=Submission.PlanKind.SINGLE,
        class_record=offering.class_record,
        plan_key=f"every14:{DAY.isoformat()}",
        plan_first_starts_on=run_day,
        plan_last_starts_on=run_day,
    )
    return post, offering


def describe_a_full_class():
    """A class post is never published while every run it advertises is full (#1551 AC10; Springy Dog, Dec 9)."""

    def it_leaves_the_post_unclaimed_and_never_calls_meta(fake):
        post, _offering = _class_post(capacity=0)
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: class is full, not posting"]
        fresh = _fresh(post)
        assert (fresh.status, fresh.publish_status, fake.calls) == (S.SCHEDULED, P.NONE, [])

    def it_posts_once_a_seat_opens_before_its_time(fake):
        from classes.models import ClassOffering

        post, offering = _class_post(capacity=0)
        _run(_at(DAY, 11))
        ClassOffering.objects.filter(pk=offering.pk).update(capacity=1)
        [line] = _run(_at(DAY, 11, 30))
        assert line.startswith(f"post {post.pk}: published") and _fresh(post).status == S.POSTED

    def it_goes_missed_once_its_time_is_long_past(fake, django_capture_on_commit_callbacks):
        post, _offering = _class_post(capacity=0)
        with django_capture_on_commit_callbacks(execute=False):
            assert _run(_at(DAY, 14)) == [f"post {post.pk}: missed, post by hand"]
        assert _fresh(post).publish_status == P.MISSED

    def it_publishes_a_class_post_with_seats_as_any_other(fake):
        post, _offering = _class_post(capacity=3)
        [line] = _run(_at(DAY, 11))
        assert line.startswith(f"post {post.pk}: published")


def describe_redraw_after_publishing():
    """Once a run lets a post go, its slides are redrawn, since a refresh was refused while it held it (#1551)."""

    @pytest.fixture
    def queued(monkeypatch) -> list[tuple[str, list[object]]]:
        from core import tasks as core_tasks

        seen: list[tuple[str, list[object]]] = []
        monkeypatch.setattr(core_tasks, "_enqueue", lambda task, args, kwargs: seen.append((task.name, args)))
        return seen

    def it_queues_a_redraw_when_a_publish_fails(fake, queued, django_capture_on_commit_callbacks):
        post = _post()
        fake.refuse["single"] = meta.MetaError("The aspect ratio is not supported.", transient=False)
        with django_capture_on_commit_callbacks(execute=True):
            _run(_at(DAY, 11))
        assert _fresh(post).publish_status == P.FAILED
        assert [(name.rsplit(".", 1)[-1], args) for name, args in queued] == [("redraw_post", [post.pk])]

    def it_queues_a_redraw_when_a_publish_is_let_go(fake, queued, django_capture_on_commit_callbacks):
        post = _post()
        fake.refuse["single"] = meta.MetaError("Please retry your request later.", transient=True)
        with django_capture_on_commit_callbacks(execute=True):
            _run(_at(DAY, 11))
        assert [(name.rsplit(".", 1)[-1], args) for name, args in queued] == [("redraw_post", [post.pk])]

    def it_queues_a_redraw_when_a_post_is_missed(fake, queued, django_capture_on_commit_callbacks):
        post = _post()
        with django_capture_on_commit_callbacks(execute=True):
            _run(_at(DAY, 14))
        assert [(name.rsplit(".", 1)[-1], args) for name, args in queued] == [("redraw_post", [post.pk])]


def describe_a_class_with_no_public_run():
    """A class post whose class has no published public run left is never published (#1570 review)."""

    @pytest.mark.parametrize("status", ["cancelled", "draft"])
    def it_leaves_the_post_unclaimed_and_never_calls_meta(fake, status):
        from classes.models import ClassOffering

        post, offering = _class_post(capacity=4)
        ClassOffering.objects.filter(pk=offering.pk).update(status=status)
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: class has no public dates, not posting"]
        fresh = _fresh(post)
        assert (fresh.publish_status, fake.calls) == (P.NONE, [])

    def it_leaves_a_private_one_alone_too(fake):
        from classes.models import ClassOffering

        post, offering = _class_post(capacity=4)
        ClassOffering.objects.filter(pk=offering.pk).update(is_private=True)
        assert _run(_at(DAY, 11)) == [f"post {post.pk}: class has no public dates, not posting"]


def _on_instagram(at: datetime.datetime, caption: str = CAPTION, media_id: str = "hand1") -> dict[str, Any]:
    """One post as Meta lists it, up at ``at``."""
    return {"id": media_id, "caption": caption, "permalink": LINK, "timestamp": at.astimezone(datetime.UTC).isoformat()}


def describe_a_post_already_on_instagram():
    """#39 (Hand Embroidery 101) went up by hand at noon on Dec 8 and was still on the calendar to post again.
    The portal looks at Instagram before it calls a post missed and before it publishes one."""

    def it_records_it_as_posted_outside_the_portal_instead_of_missed(fake):
        post = _post()
        fake.on_instagram = [_on_instagram(_at(DAY, 11, 0), caption=f"{CAPTION}\n\nDec 12 or 19")]
        assert _run(_at(DAY, 14)) == [f"post {post.pk}: already on Instagram, not posting: {LINK}"]
        assert fake.posting() == []
        post = _fresh(post)
        assert (post.status, post.ig_media_id, post.instagram_url, post.posted_by) == (S.POSTED, "hand1", LINK, None)
        assert post.posted_outside_portal and not post.published_by_portal

    def it_still_marks_it_missed_when_nothing_like_it_is_up(fake):
        post = _post()
        fake.on_instagram = [
            _on_instagram(_at(DAY, 11), caption="Some other class\n\nGlowmarrow kiln night"),
            _on_instagram(_at(DAY, 9, 59), media_id="early"),  # over an hour before its time: another post
        ]
        assert _run(_at(DAY, 14)) == [f"post {post.pk}: missed, post by hand"]
        assert _fresh(post).publish_status == P.MISSED

    @pytest.mark.parametrize("transient", [True, False])
    def it_leaves_it_unmarked_when_instagram_cannot_be_read(fake, transient):
        post = _post()
        fake.refuse["posted_media"] = meta.MetaError("Please retry your request later.", transient=transient)
        assert _run(_at(DAY, 14)) == [
            f"post {post.pk}: couldn't check Instagram, will look again: Please retry your request later."
        ]
        assert _fresh(post).publish_status == P.NONE

    def it_does_not_publish_one_already_put_up_by_hand(fake):
        post = _post()
        fake.on_instagram = [_on_instagram(_at(DAY, 10, 30))]
        assert _run(_at(DAY, 11, 5)) == [f"post {post.pk}: already on Instagram, not posting: {LINK}"]
        assert "single" not in fake.names() and "publish" not in fake.names()
        assert _fresh(post).posted_outside_portal

    def it_publishes_nothing_while_instagram_cannot_be_read(fake):
        post = _post()
        fake.refuse["posted_media"] = meta.MetaError("Please retry your request later.", transient=True)
        assert _run(_at(DAY, 11, 5)) == [f"post {post.pk}: will retry: Please retry your request later."]
        assert "single" not in fake.names() and "publish" not in fake.names()
        assert _fresh(post).status == S.SCHEDULED

    def it_marks_a_post_with_no_caption_missed_without_matching_anything(fake):
        post = _post(caption="")
        fake.on_instagram = [_on_instagram(_at(DAY, 11), caption="")]
        assert _run(_at(DAY, 14)) == [f"post {post.pk}: missed, post by hand"]

    def it_leaves_alone_a_post_taken_off_the_calendar_while_it_looked(fake):
        post = _post()
        fake.on_instagram = [_on_instagram(_at(DAY, 11))]

        def unscheduled(name: str) -> None:
            Submission.objects.filter(pk=post.pk).update(status=S.INBOX, scheduled_for=None)

        fake.on_call = unscheduled
        assert _run(_at(DAY, 14)) == [f"post {post.pk}: moved since"]
        assert _fresh(post).status == S.INBOX

    def it_can_not_unmark_one_found_on_instagram(fake):
        post = _post()
        fake.on_instagram = [_on_instagram(_at(DAY, 11))]
        _run(_at(DAY, 14))
        with pytest.raises(SubmissionStatusError, match="already on Instagram"):
            _fresh(post).unmark_posted()

    def it_still_publishes_a_repeat_post_for_the_same_class_weeks_later(fake):
        later = DAY + datetime.timedelta(days=14)
        post = _post(scheduled_for=later)
        fake.on_instagram = [_on_instagram(_at(DAY, 11))]
        _run(_at(later, 11, 5))
        assert _fresh(post).publish_status == P.PUBLISHED
