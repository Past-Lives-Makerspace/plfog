"""The Social Media team's moves on a submission (#1457, part 3): schedule, reschedule, unschedule,
mark posted, decline, reopen, edit, boost, the submitter's own edits and their change requests.

Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import datetime

import pytest
from django.utils import timezone

from core.models import SiteActivity
from membership.models import Member
from social.instagram_limits import InstagramLimitError
from social.models import (
    Asset,
    BoostError,
    DayFullError,
    ChangeRequestStatusError,
    FileOrderError,
    InstagramUrlError,
    NotYourSubmissionError,
    Submission,
    SubmissionChange,
    SubmissionStatusError,
    check_instagram_url,
)
from tests.membership.factories import MemberFactory
from tests.social.factories import AssetFactory, SubmissionFactory, make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
DAY = datetime.date(2031, 3, 14)
LINK = "https://www.instagram.com/p/Qvrntaxl9/"


def _member() -> Member:
    member: Member = MemberFactory(full_legal_name="Ottoline Brackwater")
    return member


def _kinds(submission: Submission) -> list[str]:
    return list(SiteActivity.objects.filter(target_id=submission.pk).values_list("kind", flat=True))


def describe_check_instagram_url():
    @pytest.mark.parametrize("url", [LINK, " https://instagram.com/reel/Abc/ ", "http://www.instagram.com/p/x"])
    def it_keeps_a_link_to_a_post_on_instagram(url):
        assert check_instagram_url(url) == url.strip()

    @pytest.mark.parametrize(
        "url",
        ["", "instagram.com/p/x", "https://www.instagram.com/", "https://evil.example/p/x", "ftp://instagram.com/p"],
    )
    def it_refuses_anything_else(url):
        with pytest.raises(InstagramUrlError, match="Paste the link"):
            check_instagram_url(url)


def describe_the_status_moves():
    def it_schedules_an_inbox_submission_and_logs_who():
        post, manager = make_post(), _member()
        post.schedule(DAY, by=manager)
        post.refresh_from_db()
        assert (post.status, post.scheduled_for) == (S.SCHEDULED, DAY)
        assert _kinds(post) == [SiteActivity.Kind.SOCIAL_SCHEDULED]
        assert SiteActivity.objects.get(target_id=post.pk).payload == {"day": "2031-03-14"}

    def it_reschedules_unschedules_and_keeps_rescheduling_out_of_the_feed():
        post = make_post(status=S.SCHEDULED, scheduled_for=DAY)
        post.reschedule(DAY + datetime.timedelta(days=2))
        post.refresh_from_db()
        assert post.scheduled_for == datetime.date(2031, 3, 16)
        post.unschedule()
        post.refresh_from_db()
        assert (post.status, post.scheduled_for) == (S.INBOX, None)
        assert _kinds(post) == []

    def it_marks_a_scheduled_post_posted_with_who_when_and_the_link():
        post, poster = make_post(status=S.SCHEDULED, scheduled_for=DAY), _member()
        post.mark_posted(f"  {LINK} ", by=poster)
        post.refresh_from_db()
        assert (post.status, post.posted_by, post.instagram_url) == (S.POSTED, poster, LINK)
        assert post.posted_at is not None and post.scheduled_for == DAY
        assert _kinds(post) == [SiteActivity.Kind.SOCIAL_POSTED]

    def it_refuses_a_link_that_is_not_instagram_before_touching_the_post():
        post = make_post(status=S.SCHEDULED, scheduled_for=DAY)
        with pytest.raises(InstagramUrlError):
            post.mark_posted("https://example.com/p/1", by=_member())
        post.refresh_from_db()
        assert post.status == S.SCHEDULED

    def it_declines_softly_and_reopens():
        post = make_post()
        post.decline(by=_member())
        assert Submission.objects.get(pk=post.pk).status == S.DECLINED
        assert _kinds(post) == [SiteActivity.Kind.SOCIAL_DECLINED]
        post.reopen()
        assert Submission.objects.get(pk=post.pk).status == S.INBOX

    @pytest.mark.parametrize(
        ("status", "move"),
        [
            (S.SCHEDULED, lambda post, who: post.schedule(DAY, by=who)),
            (S.POSTED, lambda post, who: post.schedule(DAY, by=who)),
            (S.INBOX, lambda post, who: post.reschedule(DAY)),
            (S.INBOX, lambda post, who: post.unschedule()),
            (S.INBOX, lambda post, who: post.mark_posted(LINK, by=who)),
            (S.DECLINED, lambda post, who: post.decline(by=who)),
            (S.SCHEDULED, lambda post, who: post.decline(by=who)),
            (S.INBOX, lambda post, who: post.reopen()),
            (S.POSTED, lambda post, who: post.edit_caption("x", [])),
            (S.DECLINED, lambda post, who: post.edit_caption("x", [])),
        ],
    )
    def it_refuses_a_move_its_status_does_not_allow(status, move):
        post = make_post(status=status)
        with pytest.raises(SubmissionStatusError, match=f"This post is {S(status).label.lower()} now"):
            move(post, _member())
        assert Submission.objects.get(pk=post.pk).status == status

    def it_reads_the_saved_status_so_a_stale_page_cannot_undo_a_move():
        post = make_post()
        stale = Submission.objects.get(pk=post.pk)
        post.decline(by=_member())
        with pytest.raises(SubmissionStatusError, match="declined now"):
            stale.schedule(DAY, by=_member())


def describe_edit_caption():
    def it_saves_the_teams_copy_while_inbox_or_scheduled():
        for status in (S.INBOX, S.SCHEDULED):
            post = make_post(status=status)
            post.edit_caption("Glaze night #ceramics", ["kiln.crew"])
            post.refresh_from_db()
            assert (post.caption, post.instagram_handles) == ("Glaze night #ceramics", ["kiln.crew"])

    def it_holds_the_copy_to_instagrams_limits():
        with pytest.raises(InstagramLimitError, match="characters"):
            make_post().edit_caption("x" * 2201, [])


def describe_set_boost():
    def it_sets_changes_and_clears_a_boost():
        post = make_post(status=S.SCHEDULED, scheduled_for=DAY)
        post.set_boost(5000, DAY, DAY + datetime.timedelta(days=3))
        post.refresh_from_db()
        assert (post.boost_budget_cents, post.boost_starts_on, post.boost_ends_on) == (
            5000,
            DAY,
            datetime.date(2031, 3, 17),
        )
        assert post.is_boosted and post.boost_budget_dollars == "$50"
        post.set_boost(None, None, None)
        post.refresh_from_db()
        assert not post.is_boosted and post.boost_budget_dollars == ""

    def it_counts_a_schedule_alone_as_boosted_and_shows_cents():
        post = make_post()
        post.set_boost(None, DAY, DAY)
        assert post.is_boosted
        post.set_boost(123456, None, None)
        assert post.boost_budget_dollars == "$1,234.56"

    @pytest.mark.parametrize(
        ("budget", "starts", "ends", "message"),
        [
            (100, DAY, None, "both a first and a last day"),
            (100, None, DAY, "both a first and a last day"),
            (100, DAY, DAY - datetime.timedelta(days=1), "before its first"),
            (-1, None, None, "negative"),
        ],
    )
    def it_refuses_a_broken_boost(budget, starts, ends, message):
        with pytest.raises(BoostError, match=message):
            make_post().set_boost(budget, starts, ends)

    def it_refuses_a_declined_post():
        with pytest.raises(SubmissionStatusError):
            make_post(status=S.DECLINED).set_boost(100, None, None)


def describe_caption_to_copy():
    def it_adds_each_handle_not_already_tagged():
        post = SubmissionFactory(
            caption="Throwing with @Maker.One #wheel ", instagram_handles=["maker.one", "kiln.crew"]
        )
        assert post.caption_to_copy == "Throwing with @Maker.One #wheel\n\n@kiln.crew"

    def it_is_the_caption_alone_with_no_handles_and_the_handles_alone_with_no_caption():
        assert SubmissionFactory(caption="Just words", instagram_handles=[]).caption_to_copy == "Just words"
        assert SubmissionFactory(caption="", instagram_handles=["a.b"]).caption_to_copy == "@a.b"


def describe_the_querysets():
    def it_shows_the_team_only_complete_submissions_in_each_place():
        inbox, declined = make_post(), make_post(status=S.DECLINED)
        scheduled = make_post(status=S.SCHEDULED, scheduled_for=DAY)
        posted = make_post(status=S.POSTED, scheduled_for=DAY, posted_at=timezone.now())
        AssetFactory(submission=SubmissionFactory())  # never finished uploading
        assert list(Submission.objects.inbox()) == [inbox]
        assert list(Submission.objects.declined()) == [declined]
        assert list(Submission.objects.posted()) == [posted]
        assert set(Submission.objects.on_calendar()) == {scheduled, posted}
        assert list(Submission.objects.on_calendar_between(DAY, DAY)) == [scheduled, posted]
        assert not Submission.objects.on_calendar_between(
            DAY + datetime.timedelta(days=1), DAY + datetime.timedelta(days=9)
        )

    def it_flags_a_pending_change_on_the_cards():
        post = make_post(status=S.SCHEDULED, scheduled_for=DAY)
        SubmissionChange.objects.create(submission=post, requested_by=post.submitted_by, asset_order=[])
        [card] = Submission.objects.filter(pk=post.pk).for_cards()
        assert card.has_pending_change
        assert list(Submission.objects.with_pending_change()) == [post]
        assert post.cover == post.assets.first()


def describe_Asset_download_name():
    def it_numbers_the_file_by_its_place_and_keeps_its_name_safe():
        assert AssetFactory(position=0, original_name="IMG 0001 (1).HEIC").download_name == "01-IMG-0001-1-.HEIC"
        assert AssetFactory(position=11, original_name="..").download_name == "12-file"


def describe_edit_by_submitter():
    def _ids(post: Submission) -> list[int]:
        return list(post.assets.order_by("position").values_list("pk", flat=True))

    def it_applies_at_once_in_the_inbox_reordering_and_removing_files():
        post = make_post(files=3)
        first, second, third = _ids(post)
        assert post.edit_by_submitter(post.submitted_by, "New words", ["a.b"], [third, first]) is None
        post.refresh_from_db()
        assert (post.caption, post.instagram_handles, post.status) == ("New words", ["a.b"], S.INBOX)
        assert _ids(post) == [third, first]
        assert list(post.assets.order_by("position").values_list("position", flat=True)) == [0, 1]
        assert not Asset.objects.filter(pk=second).exists()

    def it_resubmits_a_declined_one_to_the_inbox_and_logs_it():
        post = make_post(status=S.DECLINED)
        post.edit_by_submitter(post.submitted_by, "Try again", [], _ids(post))
        post.refresh_from_db()
        assert post.status == S.INBOX
        assert SiteActivity.objects.get(target_id=post.pk).payload == {"files": 1, "resubmitted": True}

    def it_leaves_a_scheduled_post_alone_and_saves_one_pending_change():
        post = make_post(files=2, status=S.SCHEDULED, scheduled_for=DAY, caption="On the calendar")
        first, second = _ids(post)
        older = post.edit_by_submitter(post.submitted_by, "First try", [], [first, second])
        change = post.edit_by_submitter(post.submitted_by, "Second try", ["c.d"], [second])
        post.refresh_from_db()
        assert post.caption == "On the calendar" and _ids(post) == [first, second]
        assert not SubmissionChange.objects.filter(pk=older.pk).exists()
        assert post.pending_change == change
        assert (change.caption, change.instagram_handles, change.asset_order) == ("Second try", ["c.d"], [second])
        assert _kinds(post).count(SiteActivity.Kind.SOCIAL_CHANGE_REQUESTED) == 2

    def it_refuses_a_posted_post():
        post = make_post(status=S.POSTED)
        with pytest.raises(SubmissionStatusError, match="already on Instagram"):
            post.edit_by_submitter(post.submitted_by, "x", [], _ids(post))

    def it_refuses_someone_else():
        post = make_post()
        with pytest.raises(NotYourSubmissionError):
            post.edit_by_submitter(_member(), "x", [], _ids(post))

    def it_refuses_no_files():
        post = make_post()
        with pytest.raises(InstagramLimitError, match="at least one"):
            post.edit_by_submitter(post.submitted_by, "x", [], [])

    def it_refuses_a_file_twice_or_a_file_from_another_submission():
        post, other = make_post(files=2), make_post()
        for order in (_ids(post)[:1] * 2, _ids(other)):
            with pytest.raises(FileOrderError):
                post.edit_by_submitter(post.submitted_by, "x", [], order)

    def it_refuses_a_caption_instagram_would_refuse():
        post = make_post()
        with pytest.raises(InstagramLimitError):
            post.edit_by_submitter(post.submitted_by, "#a " * 31, [], _ids(post))


def describe_SubmissionChange():
    def _proposed(files: int = 2) -> tuple[Submission, SubmissionChange, list[int]]:
        post = make_post(files=files, status=S.SCHEDULED, scheduled_for=DAY, caption="Before")
        ids = list(post.assets.order_by("position").values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, "After", ["e.f"], list(reversed(ids)))
        assert change is not None
        return post, change, ids

    def it_names_itself():
        _post, change, _ids = _proposed()
        assert str(change) == f"Pending change to submission {change.submission_id}"

    def it_applies_on_approve_and_records_who():
        post, change, ids = _proposed()
        manager = _member()
        change.approve(by=manager)
        post.refresh_from_db()
        change.refresh_from_db()
        assert (post.caption, post.instagram_handles, post.status) == ("After", ["e.f"], S.SCHEDULED)
        assert list(post.assets.order_by("position").values_list("pk", flat=True)) == list(reversed(ids))
        assert (change.status, change.decided_by) == (SubmissionChange.Status.APPROVED, manager)
        assert change.decided_at is not None
        assert SiteActivity.Kind.SOCIAL_CHANGE_APPROVED in _kinds(post)

    def it_leaves_the_post_alone_on_decline_with_the_note():
        post, change, ids = _proposed()
        change.decline(by=_member(), note="  Keep the first photo first. ")
        post.refresh_from_db()
        change.refresh_from_db()
        assert post.caption == "Before"
        assert list(post.assets.order_by("position").values_list("pk", flat=True)) == ids
        assert (change.status, change.note) == (SubmissionChange.Status.DECLINED, "Keep the first photo first.")
        assert SiteActivity.Kind.SOCIAL_CHANGE_DECLINED in _kinds(post)

    def it_refuses_a_second_decision():
        _post, change, _ids = _proposed()
        change.decline(by=_member())
        for decide in (lambda: change.approve(by=_member()), lambda: change.decline(by=_member())):
            with pytest.raises(ChangeRequestStatusError, match="already decided"):
                decide()

    def it_refuses_to_apply_to_a_post_already_posted():
        post, change, _ids = _proposed()
        post.mark_posted(LINK, by=_member())
        with pytest.raises(SubmissionStatusError):
            change.approve(by=_member())
        change.refresh_from_db()
        assert change.status == SubmissionChange.Status.PENDING

    def it_skips_a_proposed_file_removed_since():
        post, change, ids = _proposed(files=3)
        Asset.objects.filter(pk=ids[0]).delete()
        assert [asset.pk for asset in change.proposed_assets] == [ids[2], ids[1]]


def describe_two_posts_a_day():
    """A day holds two posts at most (Morlock, 2026-12-05): the calendar draws two slots a day."""

    def _fill(day: datetime.date) -> None:
        make_post(status=S.SCHEDULED, scheduled_for=day)
        make_post(status=S.POSTED, scheduled_for=day)

    def it_refuses_to_schedule_a_third_post_on_a_day():
        _fill(DAY)
        post = make_post()
        with pytest.raises(DayFullError, match="already has two posts"):
            post.schedule(DAY, by=_member())
        post.refresh_from_db()
        assert (post.status, post.scheduled_for) == (S.INBOX, None)

    def it_refuses_to_move_a_post_onto_a_full_day():
        _fill(DAY)
        post = make_post(status=S.SCHEDULED, scheduled_for=DAY + datetime.timedelta(days=1))
        with pytest.raises(DayFullError):
            post.reschedule(DAY)

    def it_lets_a_post_stay_on_its_own_full_day_and_ignores_declined_and_deleted_ones():
        make_post(status=S.SCHEDULED, scheduled_for=DAY)
        post = make_post(status=S.SCHEDULED, scheduled_for=DAY)
        post.reschedule(DAY)
        gone = make_post(status=S.SCHEDULED, scheduled_for=DAY + datetime.timedelta(days=1))
        gone.delete_softly()
        make_post(status=S.DECLINED, scheduled_for=DAY + datetime.timedelta(days=1))
        make_post(status=S.SCHEDULED, scheduled_for=DAY + datetime.timedelta(days=1))
        make_post().schedule(DAY + datetime.timedelta(days=1), by=_member())

    def it_finds_the_first_day_with_room():
        _fill(DAY)
        make_post(status=S.SCHEDULED, scheduled_for=DAY + datetime.timedelta(days=1))
        assert Submission.first_open_day(DAY) == DAY + datetime.timedelta(days=1)
        _fill(DAY + datetime.timedelta(days=1))
        assert Submission.first_open_day(DAY) == DAY + datetime.timedelta(days=2)

    def it_prefers_a_day_of_its_own_within_two_days_then_shares():
        make_post(status=S.SCHEDULED, scheduled_for=DAY)
        assert Submission.best_day(DAY) == DAY + datetime.timedelta(days=1)
        make_post(status=S.SCHEDULED, scheduled_for=DAY + datetime.timedelta(days=1))
        make_post(status=S.SCHEDULED, scheduled_for=DAY + datetime.timedelta(days=2))
        assert Submission.best_day(DAY) == DAY


def describe_the_posted_tick():
    def it_marks_posted_without_a_link_and_unmarks_back_to_scheduled():
        post, who = make_post(status=S.SCHEDULED, scheduled_for=DAY), _member()
        post.mark_posted(by=who)
        post.refresh_from_db()
        assert (post.status, post.instagram_url, post.posted_by) == (S.POSTED, "", who)
        post.unmark_posted()
        post.refresh_from_db()
        assert (post.status, post.posted_at, post.posted_by, post.instagram_url) == (S.SCHEDULED, None, None, "")

    def it_only_unmarks_a_posted_post():
        with pytest.raises(SubmissionStatusError):
            make_post(status=S.SCHEDULED, scheduled_for=DAY).unmark_posted()
