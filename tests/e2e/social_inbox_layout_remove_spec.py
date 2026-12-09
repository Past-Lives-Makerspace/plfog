"""Edit Layout from an Inbox card, and Remove behind a confirm, in a real browser (#1551, AC1 and AC6).

The post popup is a native <dialog>, which sits in the browser's top layer: a confirm moved to <body> would
open behind it and could not be clicked. Playwright refuses to click an element another one covers, so
pressing Confirm here is the proof that the confirm opens inside the popup. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from membership.models import AdminCapability, Member
from social import class_posts, uploads
from social.models import SocialSettings, Submission
from tests.membership.factories import MembershipPlanFactory
from tests.social.factories import make_post

EMAIL = "social-remove@example.com"
TZ = timezone.get_current_timezone()


class _Bucket:
    """Stands in for R2 inside the live server's process: remembers sizes, sends nothing."""

    def __init__(self) -> None:
        self.sizes: dict[str, int] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.sizes[kwargs["Key"]] = len(kwargs["Body"])

    def generate_presigned_url(self, *args: Any, **kwargs: Any) -> str:
        return "https://r2.invalid/signed"


@pytest.fixture
def manager(login_via_code, settings) -> Member:
    settings.SOCIAL_R2_BUCKET_NAME = "plfog-social"
    settings.R2_ACCOUNT_ID = settings.R2_ACCESS_KEY_ID = settings.R2_SECRET_ACCESS_KEY = "x"
    MembershipPlanFactory()
    login_via_code(EMAIL)
    member = Member.objects.get(user=get_user_model().objects.get(username=EMAIL))
    member.guided_tours_enabled = False
    member.save(update_fields=["guided_tours_enabled"])
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member


def describe_remove():
    def it_removes_a_post_from_the_calendar_through_a_confirm_inside_the_popup(page, live_server, manager):
        day = timezone.localdate() + datetime.timedelta(days=3)
        post = make_post(status=Submission.Status.SCHEDULED, scheduled_for=day)
        page.goto(f"{live_server.url}{reverse('social:calendar')}?month={day:%Y-%m}")
        page.locator(f'[data-social-list-post="{post.pk}"] .pl-btn').click()
        dialog = page.locator("dialog[data-social-dialog]")
        dialog.get_by_role("button", name="Remove from Calendar").click()
        confirm = dialog.locator(".pl-modal")
        expect(confirm).to_contain_text("It goes back to the Inbox")
        confirm.get_by_role("button", name="Remove from Calendar").click()
        expect(page.locator(".plt-toast")).to_contain_text("Back in the Inbox.")
        post.refresh_from_db()
        assert post.status == Submission.Status.INBOX

    def it_removes_an_inbox_post_to_declined_through_a_confirm(page, live_server, manager):
        post = make_post()
        page.goto(f"{live_server.url}{reverse('social:inbox')}")
        page.locator(f'[data-social-item="{post.pk}"] [data-social-decline]').click()
        page.locator(".pl-modal").filter(has_text="Remove This Post?").get_by_role("button", name="Remove").click()
        expect(page.locator(".plt-toast")).to_contain_text("Declined. It's kept under Declined")
        post.refresh_from_db()
        assert post.status == Submission.Status.DECLINED


def describe_edit_layout_from_the_inbox():
    def it_opens_the_layout_popup_and_a_save_lands_back_on_the_inbox(page, live_server, manager, monkeypatch):
        monkeypatch.setattr(uploads, "client", lambda: _Bucket())
        day = (timezone.localdate().replace(day=1) + datetime.timedelta(days=70)).replace(day=10)
        offering = ClassOfferingFactory(title="Glimmerwick Torchcraft", price_cents=6000)
        start = datetime.datetime.combine(day, datetime.time(18), tzinfo=TZ)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + datetime.timedelta(hours=2))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        offering.refresh_from_db()
        offering.class_record.set_square_photo(None, 0, 0, 4)
        SocialSettings.turn_cadence_on()  # filing by the cadence is on, as once the refile has run (#1551)
        class_posts.file_class_post(offering.class_record_id, day.year, day.month)
        post = Submission.objects.get(plan_kind=Submission.PlanKind.SINGLE)

        page.goto(f"{live_server.url}{reverse('social:inbox')}")
        page.locator(f'[data-social-item="{post.pk}"] [data-social-edit-layout]').click()
        dialog = page.locator("dialog[data-social-dialog]")
        expect(dialog.locator("[data-square-layout]")).to_be_visible()
        # The popup was opened on the Inbox, so the URL already matches: wait for the navigation itself. The
        # save redraws the slides first, which can take seconds on a slow runner.
        with page.expect_navigation(url=f"{live_server.url}{reverse('social:inbox')}", timeout=30_000):
            dialog.get_by_role("button", name="Save Layout").click()
        expect(page.locator(".plt-toast")).to_contain_text("Layout saved.")
        expect(page.locator(f'[data-social-item="{post.pk}"]')).to_be_visible()
