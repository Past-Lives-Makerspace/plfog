"""Delete in My Submissions, through its confirm, in a real browser (#1841). Run with ``pytest -m e2e``."""

from __future__ import annotations

import datetime

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership.models import Member
from social.models import Submission, SubmissionChange
from tests.membership.factories import MembershipPlanFactory
from tests.social.factories import make_post

EMAIL = "social-delete@example.com"


@pytest.fixture
def member(login_via_code, settings) -> Member:
    settings.SOCIAL_R2_BUCKET_NAME = "plfog-social"
    settings.R2_ACCOUNT_ID = settings.R2_ACCESS_KEY_ID = settings.R2_SECRET_ACCESS_KEY = "x"
    MembershipPlanFactory()
    login_via_code(EMAIL)
    member = Member.objects.get(user=get_user_model().objects.get(username=EMAIL))
    member.guided_tours_enabled = False
    member.save(update_fields=["guided_tours_enabled"])
    return member


def describe_delete_in_my_submissions():
    def it_deletes_one_in_review_and_leaves_the_others(page, live_server, member):
        gone, kept = make_post(submitted_by=member), make_post(submitted_by=member)
        page.goto(f"{live_server.url}{reverse('social:submit')}")
        page.locator(f'[data-social-mine-row="{gone.pk}"] [data-social-mine-delete]').click()
        confirm = page.locator(".pl-modal:visible").filter(has_text="Delete This Post?")
        confirm.get_by_role("button", name="Delete").click()
        expect(page.locator(".plt-toast")).to_contain_text("Deleted. It won't be posted.")
        expect(page.locator(f'[data-social-mine-row="{gone.pk}"]')).to_have_count(0)
        expect(page.locator(f'[data-social-mine-row="{kept.pk}"]')).to_be_visible()
        assert list(Submission.objects.all()) == [kept]

    def it_asks_the_team_about_a_scheduled_one(page, live_server, member):
        day = timezone.localdate() + datetime.timedelta(days=5)
        post = make_post(submitted_by=member, status=Submission.Status.SCHEDULED, scheduled_for=day)
        page.goto(f"{live_server.url}{reverse('social:submit')}")
        row = page.locator(f'[data-social-mine-row="{post.pk}"]')
        row.locator("[data-social-mine-delete]").click()
        confirm = page.locator(".pl-modal:visible").filter(has_text="Ask to Delete This Post?")
        confirm.get_by_role("button", name="Ask to Delete").click()
        expect(page.locator(".plt-toast")).to_contain_text("Sent to the social media team.")
        expect(row).to_contain_text("Your delete is waiting for approval")
        expect(row.locator("[data-social-mine-delete]")).to_have_count(0)
        assert SubmissionChange.objects.get().asks_delete
