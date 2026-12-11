"""Submit Content says what went wrong when the connection drops, in a real browser (#1575).

When a request to the portal never completes, fetch() rejects with the browser's own TypeError,
whose message is "Load failed" in Safari and "Failed to fetch" in Chrome. The page showed that
text as is, so a member on the shop's Wi-Fi read "Load failed" with nothing to tell them it was
the connection or what to do. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

EMAIL = "social-network@example.com"
# The smallest valid PNG: one transparent pixel.
PIXEL = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


def describe_a_dropped_connection_on_submit():
    def it_tells_the_member_it_was_the_connection_not_the_browser_text(page, live_server, login_via_code, settings):
        settings.SOCIAL_R2_BUCKET_NAME = "plfog-social"
        settings.R2_ACCOUNT_ID = settings.R2_ACCESS_KEY_ID = settings.R2_SECRET_ACCESS_KEY = "x"
        MembershipPlanFactory()
        login_via_code(EMAIL)
        member = Member.objects.get(user=get_user_model().objects.get(username=EMAIL))
        member.welcome_dismissed_at = timezone.now()
        member.guided_tours_enabled = False
        member.save(update_fields=["welcome_dismissed_at", "guided_tours_enabled"])
        page.goto(f"{live_server.url}{reverse('social:submit')}")
        page.route(f"**{reverse('social:start')}", lambda route: route.abort("internetdisconnected"))

        page.locator("#pl-social-files").set_input_files(
            files=[{"name": "mug.png", "mimeType": "image/png", "buffer": PIXEL}]
        )
        page.locator("textarea").fill("New mugs #ceramics")
        page.locator("[data-social-form] button[type=submit]").click()

        error = page.locator("[data-social-error]")
        expect(error).to_have_text(
            "Your content didn't send because the connection dropped. Check your Wi-Fi or data and press Submit again."
        )
        expect(page.locator("[data-social-form] button[type=submit]")).to_be_enabled()
