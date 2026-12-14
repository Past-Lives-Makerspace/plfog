"""The Social Media tab's submissions and their files (#1457)."""

from __future__ import annotations

from urllib.parse import urlparse

import pytest
from django.utils import timezone

from core.models import SiteActivity

from social.instagram_limits import MAX_RAW_PHOTO_BYTES, MAX_VIDEO_BYTES, InstagramLimitError
from social.models import Asset, FileSpec, Submission
from tests.membership.factories import MemberFactory
from tests.social.factories import AssetFactory, SubmissionFactory

pytestmark = pytest.mark.django_db

PHOTO = FileSpec("IMG_0001.HEIC", "image/heic", 3_000_000)
VIDEO = FileSpec("clip.mov", "video/quicktime", 80_000_000, duration_seconds=42.5)


def describe_Submission_start():
    def it_records_the_submission_and_its_files_in_carousel_order():
        member = MemberFactory()
        submission = Submission.start(
            member=member, caption="Wheel night #ceramics", instagram_handles=["maker.one"], files=[PHOTO, VIDEO]
        )
        assert submission.submitted_by == member
        assert submission.status == Submission.Status.INBOX
        assert submission.instagram_handles == ["maker.one"]
        photo, video = submission.assets.all()
        assert (photo.position, photo.kind, photo.content_type) == (0, Asset.Kind.PHOTO, "image/heic")
        assert (video.position, video.kind, video.duration_seconds) == (1, Asset.Kind.VIDEO, 42.5)
        assert photo.key.startswith("inbox/") and photo.key.endswith(".heic")
        assert photo.key != video.key
        assert photo.uploaded_at is None

    def it_writes_nothing_when_a_file_is_refused():
        too_big = FileSpec("long.mp4", "video/mp4", MAX_VIDEO_BYTES + 1, duration_seconds=30)
        with pytest.raises(InstagramLimitError):
            Submission.start(member=MemberFactory(), caption="", instagram_handles=[], files=[PHOTO, too_big])
        assert not Submission.all_objects.exists()
        assert not Asset.objects.exists()

    def it_refuses_a_caption_before_looking_at_files():
        with pytest.raises(InstagramLimitError, match="characters"):
            Submission.start(member=MemberFactory(), caption="x" * 2201, instagram_handles=[], files=[PHOTO])

    def it_refuses_no_files():
        with pytest.raises(InstagramLimitError, match="text-only"):
            Submission.start(member=MemberFactory(), caption="hi", instagram_handles=[], files=[])

    def it_refuses_a_video_whose_length_the_browser_could_not_read():
        unread = FileSpec("clip.mp4", "video/mp4", 1000)
        with pytest.raises(InstagramLimitError, match="Couldn't read how long 'clip.mp4' is"):
            Submission.start(member=MemberFactory(), caption="", instagram_handles=[], files=[unread])


def describe_Submission():
    def it_names_its_submitter():
        submission = SubmissionFactory()
        assert submission.submitted_by is not None
        assert str(submission) == f"Submission {submission.pk} from {submission.submitted_by.display_name}"

    def it_survives_its_submitter():
        submission = SubmissionFactory(submitted_by=None)
        assert str(submission) == f"Submission {submission.pk} from a former member"

    def it_hides_a_soft_deleted_submission_and_can_restore_it():
        submission = SubmissionFactory()
        submission.delete_softly()
        assert submission.deleted_at is not None
        assert not Submission.objects.filter(pk=submission.pk).exists()
        assert Submission.all_objects.filter(pk=submission.pk).exists()
        submission.restore()
        assert Submission.objects.filter(pk=submission.pk).exists()

    def it_is_complete_only_when_every_file_arrived():
        asset = AssetFactory()
        AssetFactory(submission=asset.submission, position=1, uploaded_at=timezone.now())
        assert not asset.submission.is_complete
        asset.uploaded_at = timezone.now()
        asset.save()
        assert asset.submission.is_complete

    def it_signs_an_upload_form_per_file_in_carousel_order(r2):
        submission = SubmissionFactory()
        second = AssetFactory(submission=submission, position=1)
        first = AssetFactory(submission=submission, position=0)
        forms = submission.upload_forms()
        assert [form["asset"] for form in forms] == [first.pk, second.pk]
        # A signed PUT per file, addressed to its key (#1575: R2 has no presigned POST).
        assert [form["method"] for form in forms] == ["PUT", "PUT"]
        assert [urlparse(form["url"]).path for form in forms] == [
            f"/plfog-social/{first.key}",
            f"/plfog-social/{second.key}",
        ]

    def describe_log_if_complete():
        def _logged() -> list[SiteActivity]:
            return list(SiteActivity.objects.filter(kind=SiteActivity.Kind.SOCIAL_SUBMITTED))

        def it_logs_nothing_while_a_file_is_still_uploading():
            asset = AssetFactory()
            asset.submission.log_if_complete()
            assert _logged() == []

        def it_logs_once_however_often_it_is_asked():
            asset = AssetFactory(uploaded_at=timezone.now())
            asset.submission.log_if_complete()
            asset.submission.log_if_complete()
            (row,) = _logged()
            assert row.target == asset.submission
            assert row.get_kind_display() == "Submitted social media content"

        def it_logs_a_submission_whose_member_has_no_account_or_is_gone():
            for submitter in (MemberFactory(), None):
                asset = AssetFactory(submission=SubmissionFactory(submitted_by=submitter), uploaded_at=timezone.now())
                asset.submission.log_if_complete()
            assert [row.actor for row in _logged()] == [None, None]


def describe_Asset():
    def it_names_its_place_in_the_carousel():
        asset = AssetFactory(position=2)
        assert str(asset) == f"Photo 3 of submission {asset.submission_id}"

    def it_keys_a_file_with_no_extension_as_bin():
        asset = Asset.for_spec(SubmissionFactory(), 0, FileSpec("photo", "image/jpeg", 10), Asset.Kind.PHOTO)
        assert asset.key.endswith(".bin")

    def it_caps_each_kind_at_its_own_limit():
        assert AssetFactory.build(kind=Asset.Kind.PHOTO).max_bytes == MAX_RAW_PHOTO_BYTES
        assert AssetFactory.build(kind=Asset.Kind.VIDEO).max_bytes == MAX_VIDEO_BYTES


def describe_Submission_reschedule_replans():
    def _scheduled(**rule):
        """A scheduled, boosted post: only a boosted post has its boost re-planned when it moves."""
        import datetime

        boost = {
            "boost_budget_cents": 100,
            "boost_starts_on": datetime.date(2027, 1, 3),
            "boost_ends_on": datetime.date(2027, 1, 3),
        }
        submission = SubmissionFactory(
            status=Submission.Status.SCHEDULED, scheduled_for=datetime.date(2027, 1, 3), **{**boost, **rule}
        )
        return submission

    def it_squeezes_a_class_posts_budget_when_it_moves_later():
        import datetime

        submission = _scheduled(plan_kind="single", plan_first_starts_on=datetime.date(2027, 1, 13))
        submission.reschedule(datetime.date(2027, 1, 8))
        submission.refresh_from_db()
        assert submission.boost_budget_cents == 1500
        assert (submission.boost_starts_on, submission.boost_ends_on) == (
            datetime.date(2027, 1, 8),
            datetime.date(2027, 1, 12),
        )
        assert submission.boost_cents_per_day == 300
        assert submission.boost_per_day_dollars == "$3.00/day"

    def it_replans_the_catalog_to_the_day_before_the_next_catalog():
        import datetime

        submission = _scheduled(plan_kind="catalog", plan_month=datetime.date(2027, 1, 1))
        submission.reschedule(datetime.date(2026, 12, 29))
        submission.refresh_from_db()
        assert submission.boost_ends_on == datetime.date(2027, 1, 24)  # February's goes up Jan 25
        assert submission.boost_budget_cents == 6600  # the plan's Dec 23 to Jan 24, 33 days

    def it_replans_the_catalog_to_when_its_last_class_closes():
        import datetime

        closes = datetime.datetime(2027, 1, 20, 6, 0, tzinfo=datetime.UTC)  # Jan 19, 10 PM Pacific
        submission = _scheduled(
            plan_kind="catalog", plan_month=datetime.date(2027, 1, 1), plan_registration_closes_at=closes
        )
        submission.reschedule(datetime.date(2026, 12, 29))
        submission.refresh_from_db()
        assert submission.boost_ends_on == datetime.date(2027, 1, 19)

    def it_leaves_the_boost_alone_on_a_post_no_rule_covers():
        import datetime

        submission = _scheduled(boost_budget_cents=900, boost_starts_on=None, boost_ends_on=None)
        submission.reschedule(datetime.date(2027, 1, 9))
        submission.refresh_from_db()
        assert submission.scheduled_for == datetime.date(2027, 1, 9)
        assert submission.boost_budget_cents == 900
        assert submission.boost_per_day_dollars == ""


def describe_Submission_post_time():
    def _scheduled_on(day):
        return SubmissionFactory(status=Submission.Status.SCHEDULED, scheduled_for=day)

    def it_posts_at_the_days_recommended_time_until_someone_changes_it():
        import datetime

        submission = _scheduled_on(datetime.date(2027, 1, 7))  # a Thursday
        assert submission.post_time == datetime.time(12, 0) and submission.post_time_is_recommended
        submission.set_post_time(datetime.time(18, 30))
        assert submission.post_time == datetime.time(18, 30) and not submission.post_time_is_recommended

    def it_counts_choosing_the_recommended_time_as_recommended():
        import datetime

        submission = _scheduled_on(datetime.date(2027, 1, 7))
        submission.set_post_time(datetime.time(12, 0))
        assert submission.post_at is None and submission.post_time_is_recommended

    def it_takes_the_new_days_recommended_time_when_moved():
        import datetime

        submission = _scheduled_on(datetime.date(2027, 1, 7))
        submission.set_post_time(datetime.time(18, 30))
        submission.reschedule(datetime.date(2027, 1, 6))  # a Wednesday
        assert submission.post_at is None and submission.post_time == datetime.time(12, 0)

    def it_has_no_time_until_it_has_a_day():
        assert SubmissionFactory().post_time is None
        assert not SubmissionFactory().post_time_is_recommended

    def it_only_times_a_scheduled_post():
        import datetime

        from social.models import SubmissionStatusError

        with pytest.raises(SubmissionStatusError):
            SubmissionFactory().set_post_time(datetime.time(9, 0))


def describe_Submission_headline():
    def it_is_the_captions_first_line_with_words_on_it():
        assert SubmissionFactory.build(caption="\n  Glaze night  \nBring an apron.").headline == "Glaze night"

    def it_is_empty_without_a_caption():
        assert SubmissionFactory.build(caption="").headline == ""
