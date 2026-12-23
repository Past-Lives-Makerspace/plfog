"""A member deletes their own submission, and a class post its instructor deleted is never filed again (#1841).

A delete follows the edit rule: at once in the Inbox or declined, a request for the team when scheduled. The
refiling specs run the real refresh after each kind of change to the class. Names are factory strings no
changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassSessionFactory
from classes.models import ClassOffering, ClassSession
from core.models import SiteActivity
from membership.models import AdminCapability, Member
from social import class_posts, refile
from social.models import NotYourSubmissionError, Submission, SubmissionChange, SubmissionStatusError
from social.tasks import refresh_class_posts, refresh_every_class
from social.views import DELETE_SENT_MESSAGE, DELETED_MESSAGE
from tests.membership.factories import MemberFactory
from tests.social.cadence_spec import _ahead, _at, _run, _single_days, bucket  # noqa: F401  # bucket is a fixture
from tests.social.conftest import signed_in
from tests.social.factories import make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
SUBMIT = reverse("social:submit")
SINGLE = Submission.PlanKind.SINGLE


def _member(name: str = "Quill Vexmoor") -> Member:
    return MemberFactory(full_legal_name=name, status=Member.Status.ACTIVE)


def _manager() -> Member:
    member = _member("Marlow Thistledown")
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member


def _scheduled(member: Member, **fields: Any) -> Submission:
    return make_post(submitted_by=member, status=S.SCHEDULED, scheduled_for=_ahead(10), **fields)


def _url(post: Submission) -> str:
    return reverse("social:delete_mine", kwargs={"pk": post.pk})


def _toasts(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _kept(post: Submission) -> Submission:
    return Submission.all_objects.get(pk=post.pk)


def describe_deleting_at_once():
    @pytest.mark.parametrize("status", [S.INBOX, S.DECLINED])
    def it_takes_an_inbox_or_declined_post_away_and_keeps_the_row(r2, status):
        me = _member()
        post = make_post(submitted_by=me, status=status)
        client = signed_in(me)
        response = client.post(_url(post))
        assert response["Location"] == f"{SUBMIT}#my-submissions"
        assert _toasts(response) == [DELETED_MESSAGE]
        assert not Submission.objects.exists()
        kept = _kept(post)
        assert kept.deleted_at is not None and kept.deleted_by_submitter
        assert f'data-social-mine-row="{post.pk}"' not in client.get(SUBMIT).content.decode()

    def it_forgets_who_deleted_it_when_restored():
        me = _member()
        post = make_post(submitted_by=me)
        assert post.delete_by_submitter(me) is None
        post.restore()
        assert not Submission.objects.get(pk=post.pk).deleted_by_submitter


def describe_asking_to_delete_a_scheduled_post():
    def it_waits_for_the_team_and_replaces_a_pending_edit(r2):
        me = _member()
        post = _scheduled(me, files=2, caption="As it stands")
        post.edit_by_submitter(me, "An earlier ask", [], [post.assets.first().pk])
        client = signed_in(me)
        response = client.post(_url(post))
        assert _toasts(response) == [DELETE_SENT_MESSAGE]
        change = SubmissionChange.objects.get()
        assert change.asks_delete and change.status == SubmissionChange.Status.PENDING
        assert (change.caption, len(change.asset_order)) == ("As it stands", 2)
        assert Submission.objects.get(pk=post.pk).status == S.SCHEDULED
        content = client.get(SUBMIT).content.decode()
        assert "Your delete is waiting for approval" in content
        assert _url(post) not in content and reverse("social:edit_mine", kwargs={"pk": post.pk}) in content

    def it_becomes_an_edit_again_when_the_member_edits_instead():
        me = _member()
        post = _scheduled(me)
        post.delete_by_submitter(me)
        post.edit_by_submitter(me, "Keep it, with these words", [], [post.assets.get().pk])
        assert not SubmissionChange.objects.get().asks_delete

    def it_shows_the_team_a_delete_request_everywhere_a_change_shows(r2):
        me = _member()
        post = _scheduled(me, plan_kind=SINGLE)
        post.delete_by_submitter(me)
        client = signed_in(_manager())
        inbox = client.get(reverse("social:inbox")).content.decode()
        assert f'data-social-change-request="{post.pk}"' in inbox and "Delete requested" in inbox
        assert "Change requested" not in inbox
        calendar = client.get(reverse("social:calendar"), {"month": f"{post.scheduled_for:%Y-%m}"}).content.decode()
        assert "Delete requested" in calendar
        page = client.get(reverse("social:post", kwargs={"pk": post.pk})).content.decode()
        assert "data-social-delete-asked" in page and "Approve and Delete" in page
        assert "data-social-change-proposed" not in page

    def it_marks_an_unscheduled_one_in_the_inbox_too(r2):
        me = _member()
        post = _scheduled(me)
        post.delete_by_submitter(me)
        post.unschedule()
        content = signed_in(_manager()).get(reverse("social:inbox")).content.decode()
        assert "data-social-change-badge>Delete requested" in content

    def it_can_still_be_deleted_once_the_team_took_it_off_the_calendar_and_declined_it(r2):
        me = _member()
        mine, theirs = _scheduled(me), _scheduled(me)
        change = theirs.delete_by_submitter(me)
        mine.delete_by_submitter(me)
        for post in (mine, theirs):
            post.unschedule()
            post.decline(by=me)
        client = signed_in(me)
        assert _url(mine) in client.get(SUBMIT).content.decode()
        client.post(_url(mine))
        assert change is not None
        change.approve(by=_manager())
        assert not Submission.objects.exists()
        assert not SubmissionChange.objects.filter(status=SubmissionChange.Status.PENDING).exists()

    def it_deletes_on_approve_and_lands_off_the_posts_own_page(r2):
        me = _member()
        post = _scheduled(me)
        change = post.delete_by_submitter(me)
        assert change is not None
        here = reverse("social:post", kwargs={"pk": post.pk})
        response = signed_in(_manager()).post(
            reverse("social:approve_change", kwargs={"pk": change.pk}), {"next": here}
        )
        assert response["Location"] == reverse("social:inbox")
        assert _toasts(response) == ["Deleted. It's off the calendar."]
        assert _kept(post).deleted_by_submitter and not Submission.objects.exists()
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.SOCIAL_CHANGE_APPROVED).count() == 1

    def it_lands_back_on_the_calendar_the_popup_was_opened_from():
        me = _member()
        change = _scheduled(me).delete_by_submitter(me)
        assert change is not None
        calendar = reverse("social:calendar")
        url = reverse("social:approve_change", kwargs={"pk": change.pk})
        assert signed_in(_manager()).post(url, {"next": calendar})["Location"] == calendar

    def it_keeps_the_post_on_decline():
        me = _member()
        post = _scheduled(me)
        change = post.delete_by_submitter(me)
        assert change is not None
        signed_in(_manager()).post(reverse("social:decline_change", kwargs={"pk": change.pk}), {"note": ""})
        assert Submission.objects.get(pk=post.pk).status == S.SCHEDULED
        assert not Submission.objects.for_cards().get().has_pending_change

    def it_cannot_be_approved_once_the_post_is_gone_or_posted():
        me = _member()
        gone, posted = _scheduled(me), _scheduled(me)
        changes = [post.delete_by_submitter(me) for post in (gone, posted)]
        gone.delete_softly()
        Submission.objects.filter(pk=posted.pk).update(status=S.POSTED)
        for change in changes:
            assert change is not None
            with pytest.raises(SubmissionStatusError):
                change.approve(by=_manager())
            change.refresh_from_db()
            assert change.status == SubmissionChange.Status.PENDING


def describe_what_the_server_refuses():
    def it_answers_404_for_anyone_elses_and_403_for_a_guest(r2):
        post = make_post(submitted_by=_member())
        assert signed_in(_member("Other Quillby")).post(_url(post)).status_code == 404
        guest = MemberFactory(full_legal_name="Guest Wrenfield", status=Member.Status.INVITED)
        assert signed_in(guest).post(_url(post)).status_code == 403
        assert _kept(post).deleted_at is None

    def it_refuses_anyone_elses_in_the_model_too():
        with pytest.raises(NotYourSubmissionError):
            make_post(submitted_by=_member()).delete_by_submitter(_member("Other Quillby"))

    def it_answers_only_a_post(r2):
        me = _member()
        assert signed_in(me).get(_url(make_post(submitted_by=me))).status_code == 405

    def it_refuses_a_posted_one_and_one_going_up_right_now(r2):
        me = _member()
        posted = make_post(submitted_by=me, status=S.POSTED)
        publishing = _scheduled(
            me, publish_status=Submission.PublishStatus.PUBLISHING, publish_claimed_at=timezone.now()
        )
        client = signed_in(me)
        assert "posted now, so it can't be deleted" in _toasts(client.post(_url(posted)))[0]
        assert "going up on Instagram right now" in _toasts(signed_in(me).post(_url(publishing)))[0]
        assert Submission.objects.count() == 2 and not SubmissionChange.objects.exists()

    def it_offers_no_delete_on_a_posted_one_or_the_monthly_catalog_and_refuses_the_catalog(r2):
        me = _member()
        posted = make_post(submitted_by=me, status=S.POSTED)
        catalog = make_post(
            submitted_by=me, plan_kind=Submission.PlanKind.CATALOG, plan_month=_ahead(40).replace(day=1)
        )
        mine = make_post(submitted_by=me)
        client = signed_in(me)
        content = client.get(SUBMIT).content.decode()
        assert _url(mine) in content and _url(posted) not in content and _url(catalog) not in content
        assert "covers every class" in _toasts(client.post(_url(catalog)))[0]
        assert _kept(catalog).deleted_at is None

    def it_tells_the_team_a_post_they_had_open_was_deleted():
        me = _member()
        post = make_post(submitted_by=me)
        stale = Submission.objects.get(pk=post.pk)
        post.delete_by_submitter(me)
        with pytest.raises(SubmissionStatusError, match="was deleted"):
            stale.decline(by=me)


def _delete_first(offering: ClassOffering) -> Submission:
    """File the class's posts, then have the member the first was filed under delete it."""
    refresh_class_posts.call(offering.class_record_id)
    post = Submission.objects.filter(class_record=offering.class_record).order_by("plan_post_on", "pk").first()
    assert post is not None and post.submitted_by is not None
    post.delete_by_submitter(post.submitted_by)
    return post


def _live(offering: ClassOffering) -> list[Submission]:
    return list(Submission.objects.filter(class_record=offering.class_record).order_by("plan_post_on", "pk"))


def _move_run(run: ClassOffering, day: datetime.date) -> None:
    ClassSession.objects.filter(class_offering=run).update(starts_at=_at(day), ends_at=_at(day, 20))


def _add_run(offering: ClassOffering, days: list[datetime.date]) -> ClassOffering:
    rerun = ClassOffering.objects.get(pk=offering.pk).duplicate_as_new_run()
    for day in days:
        ClassSessionFactory(class_offering=rerun, starts_at=_at(day), ends_at=_at(day, 20))
    ClassOffering.objects.filter(pk=rerun.pk).update(status=ClassOffering.Status.PUBLISHED)
    return rerun


@pytest.mark.usefixtures("bucket")
def describe_a_deleted_class_post_is_never_filed_again():
    def it_stays_away_through_a_save_the_daily_refresh_and_the_refile():
        offering = _run([_ahead(40)])
        post = _delete_first(offering)
        refresh_class_posts.call(offering.class_record_id)
        refresh_every_class()
        refile.apply(refile.plan())
        assert _live(offering) == []
        assert class_posts.file_post(offering.class_record_id, post.plan_key) == "deleted by its instructor, left alone"

    @pytest.mark.parametrize("days", [3, 13, 45])
    def it_stays_away_when_its_date_moves(days):
        offering = _run([_ahead(40)])
        _delete_first(offering)
        _move_run(offering, _ahead(40 + days))
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_when_a_series_moves_to_another_month():
        first = _ahead(40).replace(day=3)
        offering = _run([first, first + datetime.timedelta(days=1)])
        _delete_first(offering)
        later = (first + datetime.timedelta(days=35)).replace(day=3)
        for session, day in zip(offering.sessions.order_by("starts_at"), (later, later + datetime.timedelta(days=1))):
            ClassSession.objects.filter(pk=session.pk).update(starts_at=_at(day), ends_at=_at(day, 20))
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_when_the_class_turns_from_one_day_into_several_and_back():
        day = _ahead(40).replace(day=10)
        offering = _run([day])
        _delete_first(offering)
        extra = ClassSessionFactory(
            class_offering=offering,
            starts_at=_at(day + datetime.timedelta(days=1)),
            ends_at=_at(day + datetime.timedelta(days=1), 20),
        )
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []
        extra.delete()
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_when_its_first_date_is_cancelled_and_the_post_days_shift():
        first = _ahead(40)
        offering = _single_days([first, first + datetime.timedelta(days=7)])
        _delete_first(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_when_an_earlier_date_is_added():
        first = _ahead(40)
        offering = _run([first])
        _delete_first(offering)
        _add_run(offering, [first - datetime.timedelta(days=5)])
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_when_the_run_it_was_filed_for_is_cancelled_and_the_other_moves():
        first = _ahead(40).replace(day=3)
        offering = _run([first, first + datetime.timedelta(days=1)])
        other = _add_run(offering, [first + datetime.timedelta(days=9), first + datetime.timedelta(days=10)])
        refresh_class_posts.call(offering.class_record_id)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        _delete_first(offering)
        later = (first + datetime.timedelta(days=35)).replace(day=3)
        for session, day in zip(other.sessions.order_by("starts_at"), (later, later + datetime.timedelta(days=1))):
            ClassSession.objects.filter(pk=session.pk).update(starts_at=_at(day), ends_at=_at(day, 20))
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_when_a_later_date_it_named_gets_a_second_day():
        first = _ahead(40).replace(day=10)
        offering = _single_days([first, first + datetime.timedelta(days=3)])
        _delete_first(offering)
        later = first + datetime.timedelta(days=4)
        second = ClassOffering.objects.filter(class_record=offering.class_record).exclude(pk=offering.pk).get()
        ClassSessionFactory(class_offering=second, starts_at=_at(later), ends_at=_at(later, 20))
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    @pytest.mark.parametrize("change", ["moved", "second day"])
    def it_stays_away_when_it_was_a_later_post_an_earlier_one_also_names(change):
        first = _ahead(40)
        later = first + datetime.timedelta(days=14)
        offering = _single_days([first, later])
        refresh_class_posts.call(offering.class_record_id)
        kept, gone = _live(offering)
        assert gone.submitted_by is not None
        gone.delete_by_submitter(gone.submitted_by)
        run = ClassOffering.objects.filter(class_record=offering.class_record).exclude(pk=offering.pk).get()
        assert _kept(gone).deleted_run_ids == [run.pk]
        if change == "moved":
            _move_run(run, later + datetime.timedelta(days=14))
        else:
            second = later + datetime.timedelta(days=1)
            ClassSessionFactory(class_offering=run, starts_at=_at(second), ends_at=_at(second, 20))
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == [kept]

    @pytest.mark.parametrize("days", [3, 45])
    def it_files_no_second_copy_while_the_team_decides(days):
        offering = _run([_ahead(40)])
        refresh_class_posts.call(offering.class_record_id)
        [post] = _live(offering)
        Submission.objects.filter(pk=post.pk).update(status=S.SCHEDULED, scheduled_for=_ahead(30))
        assert post.submitted_by is not None
        change = Submission.objects.get(pk=post.pk).delete_by_submitter(post.submitted_by)
        assert change is not None
        _move_run(offering, _ahead(40 + days))
        refresh_class_posts.call(offering.class_record_id)
        assert [p.pk for p in _live(offering)] in ([post.pk], [])
        if Submission.objects.filter(pk=post.pk).exists():
            SubmissionChange.objects.get().approve(by=_manager())
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []

    def it_stays_away_for_a_post_filed_by_month_before_keys():
        day = _ahead(40).replace(day=10)
        offering = _single_days([day, day + datetime.timedelta(days=3)])
        me = _member()
        legacy = make_post(
            submitted_by=me, class_offering=offering, plan_kind=SINGLE, plan_month=day.replace(day=1), status=S.DECLINED
        )
        legacy.delete_by_submitter(me)
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == []


@pytest.mark.usefixtures("bucket")
def describe_what_is_still_filed():
    def it_files_the_classs_other_posts_and_a_far_off_new_date():
        first = _ahead(40)
        offering = _single_days([first + datetime.timedelta(days=7 * week) for week in range(5)])
        refresh_class_posts.call(offering.class_record_id)
        before = [post.plan_key for post in _live(offering)]
        gone = _delete_first(offering)
        _add_run(offering, [first + datetime.timedelta(days=60)])
        refresh_class_posts.call(offering.class_record_id)
        after = [post.plan_key for post in _live(offering)]
        assert gone.plan_key == before[0] and gone.plan_key not in after
        assert after[: len(before) - 1] == before[1:] and len(after) > len(before)

    def it_files_an_unrelated_single_day_in_a_deleted_series_month():
        first = _ahead(40).replace(day=3)
        offering = _run([first, first + datetime.timedelta(days=1)])
        _delete_first(offering)
        _add_run(offering, [first + datetime.timedelta(days=22)])
        refresh_class_posts.call(offering.class_record_id)
        [post] = _live(offering)
        assert post.plan_key.startswith("every14:")

    def it_files_the_other_posts_again_when_every_post_day_shifts():
        first = _ahead(40)
        offering = _single_days([first + datetime.timedelta(days=7 * week) for week in range(5)])
        _delete_first(offering)
        kept = len(_live(offering))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        refresh_class_posts.call(offering.class_record_id)
        assert kept == 2 and _live(offering)

    def it_files_another_months_series():
        first = _ahead(40).replace(day=3)
        offering = _run([first, first + datetime.timedelta(days=1)])
        _delete_first(offering)
        later = (first + datetime.timedelta(days=35)).replace(day=3)
        _add_run(offering, [later, later + datetime.timedelta(days=1)])
        refresh_class_posts.call(offering.class_record_id)
        assert [post.plan_key for post in _live(offering)] == [f"month:{later:%Y-%m}"]

    def it_files_a_post_the_portal_took_down_itself_once_the_class_comes_back():
        offering = _run([_ahead(40)])
        refresh_class_posts.call(offering.class_record_id)
        [first] = _live(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.DRAFT)
        refresh_class_posts.call(offering.class_record_id)
        assert _live(offering) == [] and not _kept(first).deleted_by_submitter
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        refresh_class_posts.call(offering.class_record_id)
        assert len(_live(offering)) == 1

    def it_leaves_the_mark_when_a_take_down_was_already_under_way():
        offering = _run([_ahead(40)])
        refresh_class_posts.call(offering.class_record_id)
        [stale] = _live(offering)
        post = Submission.objects.get(pk=stale.pk)
        assert post.submitted_by is not None
        post.delete_by_submitter(post.submitted_by)
        assert class_posts._take_down(stale, []) == "deleted since, left alone"
        assert _kept(post).deleted_by_submitter
