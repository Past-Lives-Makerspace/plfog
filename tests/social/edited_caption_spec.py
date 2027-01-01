"""A caption someone edited by hand still names each instructor's @handle (#1866).

The rule that a class post names each instructor's @handle (Morlock, 2026-12-17) holds for every edit: the
team's, and a member's change the team approves.
"""

from __future__ import annotations

from typing import Any

import pytest

from classes.models import ClassOffering
from membership.models import MemberContact
from social.models import Submission, SubmissionChange, SubmissionStatusError
from tests.membership.factories import MemberFactory
from tests.social.class_runs import ahead as _ahead
from tests.social.class_runs import class_post, run
from tests.social.factories import make_post

pytestmark = pytest.mark.django_db

S = Submission.Status
MINE = "Come throw a pot with @quillfeather, bring a friend"


def _teacher(handle: str) -> Any:
    member = MemberFactory()
    MemberContact.objects.create(member=member, label="Instagram", value=f"@{handle}")
    return member


def _filed(status: str = S.INBOX) -> tuple[ClassOffering, Submission]:
    """A class taught by @quillfeather with its one post, its caption naming them, moved to ``status``."""
    offering = run([_ahead(40)], instructor=_teacher("quillfeather"))
    post = class_post(offering, "month:x", caption="Glimmerwick Torchcraft\n\nTaught by Quill (@quillfeather) · $60")
    if status == S.SCHEDULED:
        post.schedule(_ahead(30), by=MemberFactory())
    return offering, post


def describe_naming_the_instructors():
    """Every class post names its instructors by @handle; an edit that sticks cannot get around it."""

    def it_still_refuses_to_schedule_an_edited_caption_without_the_handle():
        _offering, post = _filed()
        post.edit_caption("Come throw a pot", ["quillfeather"])

        with pytest.raises(SubmissionStatusError, match="as @quillfeather"):
            post.schedule(_ahead(30), by=MemberFactory())

    def it_refuses_an_edit_that_takes_the_handle_out_of_a_scheduled_post():
        _offering, post = _filed(S.SCHEDULED)
        before = post.caption

        with pytest.raises(SubmissionStatusError, match="as @quillfeather"):
            post.edit_caption("Come throw a pot", ["quillfeather"])

        post = Submission.objects.get(pk=post.pk)
        assert (post.caption, post.caption_edited, post.status) == (before, False, S.SCHEDULED)

    def it_refuses_an_approved_change_that_takes_it_out_and_keeps_the_change_waiting():
        offering, post = _filed(S.SCHEDULED)
        order = list(post.assets.values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, "Come throw a pot", [], order)

        with pytest.raises(SubmissionStatusError, match="as @quillfeather"):
            change.approve(by=MemberFactory())
        assert SubmissionChange.objects.get().status == SubmissionChange.Status.PENDING

        change = post.edit_by_submitter(post.submitted_by, MINE, [], order)
        change.approve(by=MemberFactory())
        assert Submission.objects.get(pk=post.pk).caption == MINE

    def it_does_not_freeze_the_caption_when_the_approved_change_was_only_to_the_tags():
        _offering, post = _filed(S.SCHEDULED)
        order = list(post.assets.values_list("pk", flat=True))
        change = post.edit_by_submitter(post.submitted_by, post.caption, ["quillfeather", "kiln.crew"], order)

        change.approve(by=MemberFactory())

        post = Submission.objects.get(pk=post.pk)
        assert "kiln.crew" in post.instagram_handles and not post.caption_edited

    def it_leaves_the_team_free_to_edit_any_other_scheduled_post():
        post = make_post(status=S.SCHEDULED, scheduled_for=_ahead(3))

        post.edit_caption("Open studio night", [])

        assert Submission.objects.get(pk=post.pk).caption == "Open studio night"
