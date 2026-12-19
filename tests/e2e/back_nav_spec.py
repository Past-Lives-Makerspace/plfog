"""End-to-end: the hub's one Back control (#1762, feedback request #79).

The layout draws "‹ Back" at the top of every hub page below a sidebar destination. With a page of
this site behind it in the tab, a click goes back to that page, exactly as the browser's Back; with
none (a fresh tab, a link from an email), it follows its href to the page's parent. Only a browser can
tell the two apart, because the choice is static/js/back_nav.js reading the Navigation API.
"""

from __future__ import annotations

from django.urls import reverse
from playwright.sync_api import expect

from tests.membership.factories import MembershipPlanFactory

EMAIL = "back-nav@example.com"


def _sign_in(login_via_code) -> None:
    MembershipPlanFactory()
    login_via_code(EMAIL)


def describe_the_back_control():
    def it_returns_to_the_page_the_member_came_from(page, live_server, login_via_code):
        _sign_in(login_via_code)
        directory = f"{live_server.url}{reverse('hub_member_directory')}"
        page.goto(directory)
        expect(page.locator("[data-pl-back]")).to_have_count(0)  # a sidebar destination

        # A boosted click from the profile menu, then Back: the Member Directory, not the fallback (Home).
        page.locator(".pl-profile__avatar").click()
        page.locator(".pl-profile__dropdown a", has_text="Settings").click()
        expect(page).to_have_url(f"{live_server.url}{reverse('hub_user_settings')}")
        back = page.locator("[data-pl-back]")
        expect(back).to_have_attribute("href", reverse("hub_home"))
        back.click()

        expect(page).to_have_url(directory)
        expect(page.locator("[data-pl-back]")).to_have_count(0)

    def it_goes_to_the_parent_with_nothing_behind_it(page, live_server, login_via_code):
        _sign_in(login_via_code)
        fresh = page.context.new_page()  # a new tab: no history of this site behind the page
        fresh.goto(f"{live_server.url}{reverse('hub_user_settings')}")

        fresh.locator("[data-pl-back]").click()

        expect(fresh).to_have_url(f"{live_server.url}{reverse('hub_home')}")
