"""Submit Content's post preview shows a caption's punctuation as typed, in a real browser (#1457).

The preview escapes the caption, then colours #tags and @tags. An apostrophe escaped as ``&#39;``
read as the hashtag ``#39`` and was wrapped in a link span, breaking the entity, so "Saturday's"
showed as "Saturday&#39;s". Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

EMAIL = "social-preview@example.com"


def describe_the_post_preview_caption():
    def it_shows_apostrophes_quotes_and_ampersands_as_typed(page, live_server, login_via_code, settings):
        settings.SOCIAL_R2_BUCKET_NAME = "plfog-social"
        settings.R2_ACCOUNT_ID = settings.R2_ACCESS_KEY_ID = settings.R2_SECRET_ACCESS_KEY = "x"
        MembershipPlanFactory()
        login_via_code(EMAIL)
        member = Member.objects.get(user=get_user_model().objects.get(username=EMAIL))
        member.welcome_dismissed_at = timezone.now()
        member.guided_tours_enabled = False
        member.save(update_fields=["welcome_dismissed_at", "guided_tours_enabled"])
        page.goto(f"{live_server.url}{reverse('social:submit')}")

        page.locator("textarea").fill("Saturday's mugs & \"cups\" #ceramics @pastlives")

        caption = page.locator(".pl-ig__caption")
        expect(caption).to_contain_text("Saturday's mugs & \"cups\" #ceramics @pastlives")
        expect(caption.locator(".pl-ig__link")).to_have_text(["#ceramics", "@pastlives"])
