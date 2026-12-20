"""The Content Calendar files posts made outside the portal (#1605): ``social.instagram_sync``.

Meta and the bucket are the external services: ``meta.posted_media`` and ``meta.download`` are faked,
and the bucket client records what it was given. Names are factory strings no changelog could contain.
"""

from __future__ import annotations

import datetime
import io
from typing import Any
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from core.models import SiteActivity
from membership.models import AdminCapability, Member
from social import autopost, instagram_sync, meta, uploads
from social.models import Submission
from tests.social.conftest import signed_in
from tests.social.factories import SubmissionFactory
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

S = Submission.Status
NOW = timezone.make_aware(datetime.datetime(2027, 1, 12, 15, 0))  # a Tuesday afternoon, Portland
REEL = "https://www.instagram.com/reel/Kvellornix/"
CAPTION = "Quorbish glass night with Tamsel. Melt glass at the torch."


def _post(**overrides: Any) -> dict[str, Any]:
    """One post as Meta lists it: a Reel made at noon on NOW's day, unless told otherwise."""
    post = {
        "id": "17900000000000001",
        "caption": CAPTION,
        "permalink": REEL,
        "timestamp": "2027-01-12T20:01:08+0000",
        "media_type": "VIDEO",
        "media_url": "https://cdn.test/reel.mp4",
    }
    return {**post, **overrides}


class FakeBucket:
    def __init__(self) -> None:
        self.puts: list[dict[str, Any]] = []
        self.refuse = False

    def put_object(self, **kwargs: Any) -> None:
        if self.refuse:
            raise OSError("bucket refused")
        self.puts.append(kwargs)


@pytest.fixture
def instagram(r2, settings, monkeypatch) -> dict[str, Any]:
    """Meta and the bucket on, both faked: set ``["posts"]``; ``["bucket"]`` records what was stored."""
    settings.META_SYSTEM_USER_TOKEN = "tok-Brennowick-secret"
    settings.META_IG_USER_ID = "17841400000000002"
    state: dict[str, Any] = {"posts": [], "bucket": FakeBucket(), "downloads": [], "real_client": uploads.client}
    monkeypatch.setattr(meta, "posted_media", lambda limit=25: state["posts"])

    def download(url: str) -> bytes:
        state["downloads"].append(url)
        return f"bytes of {url}".encode()

    monkeypatch.setattr(meta, "download", download)
    monkeypatch.setattr(uploads, "client", lambda: state["bucket"])
    return state


def _run() -> list[str]:
    return instagram_sync.run(now=NOW)


def describe_run():
    def it_files_a_reel_made_outside_the_portal_as_posted_on_its_day(instagram):
        instagram["posts"] = [_post()]
        [line] = _run()
        post = Submission.objects.get()
        assert line == f"Filed {REEL} as post {post.pk}, posted outside the portal."
        assert (post.status, post.scheduled_for, post.post_at) == (S.POSTED, NOW.date(), datetime.time(12, 1))
        assert (post.instagram_url, post.ig_media_id, post.caption) == (REEL, "17900000000000001", CAPTION)
        assert post.posted_at == timezone.make_aware(datetime.datetime(2027, 1, 12, 12, 1, 8))
        assert post.submitted_by is None and post.posted_by is None
        assert post.posted_outside_portal and not post.published_by_portal
        [asset] = post.assets.all()
        assert (asset.kind, asset.content_type, asset.original_name) == ("video", "video/mp4", "Kvellornix-1.mp4")
        assert asset.size_bytes == len(b"bytes of https://cdn.test/reel.mp4") and asset.uploaded_at is not None
        [put] = instagram["bucket"].puts
        assert (put["Key"], put["Body"], put["ContentType"]) == (
            asset.key,
            b"bytes of https://cdn.test/reel.mp4",
            "video/mp4",
        )
        assert Submission.objects.complete().filter(pk=post.pk).exists()
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.SOCIAL_POSTED)
        assert row.actor is None and row.payload == {"url": REEL, "by": "outside"}

    def it_copies_a_carousels_pieces_in_order(instagram):
        children = [
            {"media_type": "IMAGE", "media_url": "https://cdn.test/one.jpg"},
            {"media_type": "VIDEO", "media_url": "https://cdn.test/two.mp4"},
        ]
        instagram["posts"] = [_post(media_type="CAROUSEL_ALBUM", children={"data": children}, media_url="x")]
        _run()
        assets = list(Submission.objects.get().assets.order_by("position"))
        assert [(a.kind, a.original_name) for a in assets] == [
            ("photo", "Kvellornix-1.jpg"),
            ("video", "Kvellornix-2.mp4"),
        ]
        assert instagram["downloads"] == ["https://cdn.test/one.jpg", "https://cdn.test/two.mp4"]

    def it_files_a_reel_whose_video_instagram_holds_back_with_its_cover_picture(instagram):
        # Instagram leaves media_url off a Reel with licensed music and sends only its cover (thumbnail_url).
        # The sync read media_url outright, so one such Reel failed every run and posted "Couldn't copy" to Discord.
        post = _post(thumbnail_url="https://cdn.test/cover.jpg")
        del post["media_url"]
        instagram["posts"] = [post]
        [line] = _run()
        filed = Submission.objects.get()
        assert line == f"Filed {REEL} as post {filed.pk}, posted outside the portal."
        [asset] = filed.assets.all()
        assert (asset.kind, asset.content_type, asset.original_name) == ("photo", "image/jpeg", "Kvellornix-1.jpg")
        assert instagram["downloads"] == ["https://cdn.test/cover.jpg"]
        assert filed.instagram_url == REEL

    def it_files_a_carousel_video_instagram_holds_back_with_its_cover_picture(instagram):
        children = [
            {"media_type": "IMAGE", "media_url": "https://cdn.test/one.jpg"},
            {"media_type": "VIDEO", "thumbnail_url": "https://cdn.test/two-cover.jpg"},
        ]
        instagram["posts"] = [_post(media_type="CAROUSEL_ALBUM", children={"data": children}, media_url="x")]
        _run()
        assets = list(Submission.objects.get().assets.order_by("position"))
        assert [(a.kind, a.original_name) for a in assets] == [
            ("photo", "Kvellornix-1.jpg"),
            ("photo", "Kvellornix-2.jpg"),
        ]
        assert instagram["downloads"] == ["https://cdn.test/one.jpg", "https://cdn.test/two-cover.jpg"]

    def it_files_a_photo_with_no_caption(instagram):
        post = _post(
            media_type="IMAGE", media_url="https://cdn.test/p.jpg", permalink="https://www.instagram.com/p/Wobblestane/"
        )
        del post["caption"]
        instagram["posts"] = [post]
        _run()
        filed = Submission.objects.get()
        assert filed.caption == "" and filed.assets.get().kind == "photo"

    def it_skips_a_post_the_portal_published_itself(instagram):
        SubmissionFactory(status=S.POSTED, ig_media_id="17900000000000001", instagram_url="")
        instagram["posts"] = [_post()]
        assert _run() == [] and Submission.objects.count() == 1

    def it_skips_a_post_already_filed_by_its_link_whatever_the_path(instagram):
        SubmissionFactory(status=S.POSTED, instagram_url="https://www.instagram.com/p/Kvellornix/")
        instagram["posts"] = [_post()]
        assert _run() == [] and instagram["downloads"] == []

    def it_never_brings_back_a_post_the_team_took_off_the_calendar(instagram):
        SubmissionFactory(status=S.POSTED, instagram_url=REEL, deleted_at=NOW)
        instagram["posts"] = [_post()]
        assert _run() == [] and Submission.all_objects.count() == 1

    def it_leaves_posts_older_than_two_weeks_out(instagram):
        instagram["posts"] = [_post(timestamp="2026-12-28T20:00:00+0000")]
        assert _run() == [] and not Submission.all_objects.exists()

    def it_links_a_post_the_team_ticked_posted_without_a_link(instagram):
        ticked = SubmissionFactory(
            status=S.POSTED, instagram_url="", caption=f"  {CAPTION}\n", scheduled_for=NOW.date()
        )
        instagram["posts"] = [_post()]
        assert _run() == [f"Linked {REEL} to post {ticked.pk}, ticked posted without a link."]
        ticked.refresh_from_db()
        assert (ticked.instagram_url, ticked.ig_media_id) == (REEL, "17900000000000001")
        assert Submission.objects.count() == 1 and instagram["downloads"] == []

    def it_files_its_own_copy_when_the_ticked_posts_caption_is_different(instagram):
        SubmissionFactory(
            status=S.POSTED, instagram_url="", caption="Something else entirely", scheduled_for=NOW.date()
        )
        instagram["posts"] = [_post()]
        _run()
        assert Submission.objects.filter(ig_media_id="17900000000000001").exists()

    def it_files_its_own_copy_for_an_outside_post_with_no_caption_to_match(instagram):
        SubmissionFactory(status=S.POSTED, instagram_url="", caption="", scheduled_for=NOW.date())
        instagram["posts"] = [_post(caption="")]
        _run()
        assert Submission.objects.filter(ig_media_id="17900000000000001").exists()

    def it_takes_back_a_half_filed_post_and_carries_on_with_the_rest(instagram, caplog):
        second = _post(id="17900000000000002", permalink="https://www.instagram.com/reel/Plimmerdash/")
        instagram["posts"] = [_post(), second]
        calls = {"n": 0}
        real = instagram["bucket"].put_object

        def flaky(**kwargs: Any) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("bucket refused")
            real(**kwargs)

        instagram["bucket"].put_object = flaky
        lines = _run()
        assert lines[0] == f"Couldn't copy {REEL}; trying again next run."
        assert lines[1].startswith("Filed https://www.instagram.com/reel/Plimmerdash/")
        assert list(Submission.all_objects.values_list("ig_media_id", flat=True)) == ["17900000000000002"]
        assert "Couldn't copy Instagram post 17900000000000001" in caplog.text
        assert "tok-Brennowick-secret" not in caplog.text

    @pytest.mark.parametrize("blank", ["META_SYSTEM_USER_TOKEN", "SOCIAL_R2_BUCKET_NAME"])
    def it_is_off_while_meta_or_the_bucket_is_not_set(instagram, settings, blank):
        setattr(settings, blank, "")
        instagram["posts"] = [_post()]
        assert _run() == ["Instagram sync is off: the Meta keys or the social bucket are not set."]


def describe_posted_outside_portal():
    def it_is_false_for_one_a_member_ticked_or_the_portal_published(db):
        member = MemberFactory()
        ticked = SubmissionFactory(status=S.POSTED, ig_media_id="m1", posted_by=member)
        published = SubmissionFactory(
            status=S.POSTED, ig_media_id="m2", publish_status=Submission.PublishStatus.PUBLISHED
        )
        no_id = SubmissionFactory(status=S.POSTED, ig_media_id="")
        scheduled = SubmissionFactory(status=S.SCHEDULED, ig_media_id="m3", scheduled_for=NOW.date())
        assert not any(p.posted_outside_portal for p in (ticked, published, no_id, scheduled))


def describe_the_publishing_job():
    def it_files_outside_posts_after_publishing(instagram):
        instagram["posts"] = [_post()]
        with (
            patch.object(autopost, "run", return_value=["post 9: published"]),
            patch("django.utils.timezone.now", return_value=NOW),
        ):
            call_command("publish_scheduled_posts", stdout=(out := io.StringIO()))
        text = out.getvalue()
        assert text.index("post 9: published") < text.index("posted outside the portal")

    def it_still_finishes_when_instagram_cannot_list_its_posts(instagram, monkeypatch, caplog):
        def unreachable(limit: int = 25) -> list[dict[str, Any]]:
            raise meta.MetaError("Meta unreachable", transient=True)

        monkeypatch.setattr(meta, "posted_media", unreachable)
        with patch.object(autopost, "run", return_value=[]):
            call_command("publish_scheduled_posts", stdout=(out := io.StringIO()))
        assert "Couldn't read Instagram's recent posts; trying again next run." in out.getvalue()
        assert "Couldn't read Instagram's recent posts for the Content Calendar" in caplog.text


def describe_the_calendar():
    def it_says_posted_outside_the_portal_on_the_post_page_archive_and_calendar(instagram, monkeypatch):
        instagram["posts"] = [_post()]
        _run()
        monkeypatch.setattr(uploads, "client", instagram["real_client"])  # the pages sign view links offline
        post = Submission.objects.get()
        manager = _manager()
        page = signed_in(manager).get(reverse("social:post", kwargs={"pk": post.pk})).content.decode()
        assert "data-social-outside>Posted outside the portal" in page and "a former member" not in page
        assert "Found on Instagram by the portal" in page
        archive = signed_in(manager).get(reverse("social:archive")).content.decode()
        assert "data-social-outside>outside the portal" in archive
        calendar = signed_in(manager).get(f"{reverse('social:calendar')}?month=2027-01").content.decode()
        assert "Posted outside the portal" in calendar and "From Instagram" in calendar
        assert "a former member" not in calendar


def _manager() -> Member:
    member: Member = MemberFactory(full_legal_name="Fenwick Sallowmere")
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member
