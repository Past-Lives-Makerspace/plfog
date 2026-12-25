"""A caption someone edited by hand is kept when its class post refreshes (#1866).

The slides, dates and plan still follow the class; only the words stay. The rule that a class post names each
instructor's @handle (Morlock, 2026-12-17) holds just as it did when a refresh wrote the handles back itself.
"""

from __future__ import annotations

from typing import Any

import pytest

from classes.models import ClassOffering
from membership.models import MemberContact
from social import class_posts, uploads
from social.models import MonthBuild, Submission, SubmissionChange, SubmissionStatusError
from social.tasks import build_month, refresh_class_posts, refresh_every_class
from tests.membership.factories import MemberFactory
from tests.social.cadence_spec import _ahead, _Bucket, _run
from tests.social.factories import make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
MINE = "Come throw a pot with @quillfeather, bring a friend"


@pytest.fixture
def bucket(r2, monkeypatch) -> _Bucket:
    fake = _Bucket()
    monkeypatch.setattr(uploads, "client", lambda: fake)
    return fake


def _teacher(handle: str) -> Any:
    member = MemberFactory()
    MemberContact.objects.create(member=member, label="Instagram", value=f"@{handle}")
    return member


def _filed(status: str = S.INBOX) -> tuple[ClassOffering, Submission]:
    """A class taught by @quillfeather with its one post filed, moved to ``status``."""
    offering = _run([_ahead(40)], instructor=_teacher("quillfeather"))
    refresh_class_posts.call(offering.class_record_id)
    post = Submission.objects.get(class_record=offering.class_record)
    if status == S.SCHEDULED:
        post.schedule(_ahead(30), by=MemberFactory())
    return offering, post


def _new_price(offering: ClassOffering) -> None:
    ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)


def describe_a_refresh():
    @pytest.mark.parametrize("status", [S.INBOX, S.SCHEDULED])
    def it_keeps_a_caption_the_team_edited_and_still_redraws_the_rest(bucket, status):
        offering, post = _filed(status)
        post.edit_caption(MINE, ["quillfeather"])
        _new_price(offering)
        drawn = dict(bucket.sizes)
        bucket.sizes.clear()

        refresh_class_posts.call(offering.class_record_id)
        refresh_every_class()

        post.refresh_from_db()
        assert (post.caption, post.status) == (MINE, status)
        assert drawn.keys() <= bucket.sizes.keys()  # its slides were drawn again over the same files

    def it_still_updates_a_caption_nobody_edited(bucket):
        offering, post = _filed()
        # Only the tags changed; a browser sends the caption back with its own line endings.
        post.edit_caption(post.caption.replace("\n", "\r\n"), ["quillfeather", "kiln.crew"])
        _new_price(offering)

        refresh_class_posts.call(offering.class_record_id)

        post.refresh_from_db()
        assert "$99" in post.caption and "kiln.crew" in post.instagram_handles

    def it_keeps_an_edit_made_while_the_slides_were_drawing(bucket, monkeypatch):
        offering, post = _filed()
        real = class_posts._png

        def edited_meanwhile(image: Any) -> bytes:
            Submission.objects.get(pk=post.pk).edit_caption(MINE, ["quillfeather", "kiln.crew"])
            return real(image)

        monkeypatch.setattr(class_posts, "_png", edited_meanwhile)

        assert class_posts.file_post(offering.class_record_id, post.plan_key) == "updated"

        post.refresh_from_db()
        assert post.caption == MINE and post.instagram_handles == ["quillfeather", "kiln.crew"]

    def it_keeps_a_caption_its_member_edited(bucket):
        offering, post = _filed()
        order = list(post.assets.values_list("pk", flat=True))
        post.edit_by_submitter(post.submitted_by, MINE, ["quillfeather"], order)

        refresh_class_posts.call(offering.class_record_id)

        post.refresh_from_db()
        assert post.caption == MINE

    def it_keeps_the_catalogs_edited_caption_and_updates_an_unedited_one(bucket):
        offering, _post = _filed()
        month = _ahead(40)
        class_posts.file_catalog(month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        written = catalog.caption
        Submission.objects.filter(pk=catalog.pk).update(caption="Last month's words")
        assert class_posts.file_catalog(month.year, month.month) == "updated"
        catalog.refresh_from_db()
        assert catalog.caption == written

        catalog.edit_caption("All our classes, in one place", [])
        assert class_posts.file_catalog(month.year, month.month) == "updated"

        catalog.refresh_from_db()
        assert catalog.caption == "All our classes, in one place"


def describe_a_build_from_the_newsletter_tab():
    """The catalog is drawn only when someone presses Build (#1865); its caption follows the same rule."""

    @pytest.mark.parametrize("status", [S.INBOX, S.SCHEDULED])
    def it_keeps_the_catalogs_edited_caption_and_its_posts_captions(bucket, status):
        offering, post = _filed()
        post.edit_caption(MINE, ["quillfeather"])
        month = _ahead(40)
        build_month.call(MonthBuild.Kind.CATALOG, month.year, month.month)
        catalog = Submission.objects.get(plan_kind=Submission.PlanKind.CATALOG)
        Submission.objects.filter(pk=catalog.pk).update(status=status, scheduled_for=_ahead(20))
        catalog.edit_caption("All our classes, in one place", [])
        _new_price(offering)
        bucket.sizes.clear()

        build_month.call(MonthBuild.Kind.CATALOG, month.year, month.month)

        assert bucket.sizes  # its pages were drawn again
        build = MonthBuild.objects.get(kind=MonthBuild.Kind.CATALOG)
        assert build.fingerprint and not build.error
        assert Submission.objects.get(pk=catalog.pk).caption == "All our classes, in one place"
        assert Submission.objects.get(pk=post.pk).caption == MINE


def describe_naming_the_instructors():
    """Every class post names its instructors by @handle; an edit that sticks cannot get around it."""

    def it_still_refuses_to_schedule_an_edited_caption_without_the_handle(bucket):
        _offering, post = _filed()
        post.edit_caption("Come throw a pot", ["quillfeather"])

        with pytest.raises(SubmissionStatusError, match="as @quillfeather"):
            post.schedule(_ahead(30), by=MemberFactory())

    def it_refuses_an_edit_that_takes_the_handle_out_of_a_scheduled_post(bucket):
        _offering, post = _filed(S.SCHEDULED)
        before = post.caption

        with pytest.raises(SubmissionStatusError, match="as @quillfeather"):
            post.edit_caption("Come throw a pot", ["quillfeather"])

        post = Submission.objects.get(pk=post.pk)
        assert (post.caption, post.caption_edited, post.status) == (before, False, S.SCHEDULED)

    def it_refuses_an_approved_change_that_takes_it_out_and_keeps_the_change_waiting(bucket):
        offering, post = _filed(S.SCHEDULED)
        order = list(post.assets.values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, "Come throw a pot", [], order)

        with pytest.raises(SubmissionStatusError, match="as @quillfeather"):
            change.approve(by=MemberFactory())
        assert SubmissionChange.objects.get().status == SubmissionChange.Status.PENDING

        change = post.edit_by_submitter(post.submitted_by, MINE, [], order)
        change.approve(by=MemberFactory())
        refresh_class_posts.call(offering.class_record_id)
        assert Submission.objects.get(pk=post.pk).caption == MINE

    def it_does_not_freeze_the_caption_when_the_approved_change_was_only_to_the_tags(bucket):
        offering, post = _filed(S.SCHEDULED)
        order = list(post.assets.values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, post.caption, ["quillfeather", "kiln.crew"], order)
        _new_price(offering)
        refresh_class_posts.call(offering.class_record_id)  # the class changed while it waited

        change.approve(by=MemberFactory())

        post = Submission.objects.get(pk=post.pk)
        assert "$99" in post.caption and "kiln.crew" in post.instagram_handles and not post.caption_edited

    def it_sends_an_edited_post_back_to_the_inbox_when_its_class_gets_a_new_instructor(bucket):
        offering, post = _filed(S.SCHEDULED)
        post.edit_caption(MINE, ["quillfeather"])
        ClassOffering.objects.get(pk=offering.pk).set_instructors([_teacher("emberwren")])

        assert class_posts.file_post(offering.class_record_id, post.plan_key) == "updated"

        post = Submission.objects.get(pk=post.pk)
        assert (post.status, post.scheduled_for, post.caption) == (S.INBOX, None, MINE)
        with pytest.raises(SubmissionStatusError, match="as @emberwren"):
            post.schedule(_ahead(30), by=MemberFactory())

    def it_leaves_the_team_free_to_edit_any_other_scheduled_post():
        post = make_post(status=S.SCHEDULED, scheduled_for=_ahead(3))

        post.edit_caption("Open studio night", [])

        assert Submission.objects.get(pk=post.pk).caption == "Open studio night"
