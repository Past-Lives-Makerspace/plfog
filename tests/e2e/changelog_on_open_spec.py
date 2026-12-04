"""End-to-end: the changelog loads when it opens (#1436) and shows the same entries as when every page carried it.

The login page's plain modal and a member's Spotlight panel start with an empty container and fetch nothing with the
page; hovering or focusing a trigger warms it, and opening either fetches changelog_pages once if it is not there yet, and pages it five at a time, and a #changelog-<slug> link still opens on the right page.
Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

from django.urls import reverse
from playwright.sync_api import expect

from plfog.version import CHANGELOG
from tests.membership.factories import MembershipPlanFactory

QUIET = ".hub-sidebar__spotlight [data-spotlight-state='quiet']"


def describe_the_plain_changelog():
    def it_loads_every_entry_on_open_newest_first(page, live_server):
        page.goto(f"{live_server.url}/accounts/login/")
        expect(page.locator("#changelog-modal-pages [data-changelog-entry]")).to_have_count(0)

        page.locator(".site-version-badge").first.click()

        expect(page.locator("#changelog-modal")).to_be_visible()
        expect(page.locator("#changelog-modal-pages [data-changelog-entry]")).to_have_count(len(CHANGELOG))
        visible = page.locator("#changelog-modal-pages [data-changelog-entry]:visible .changelog-entry__title")
        expect(visible).to_have_text([entry["title"] for entry in CHANGELOG[:5]])

    def it_fetches_once_however_often_it_opens(page, live_server):
        fetches: list[str] = []
        page.on("request", lambda request: fetches.append(request.url) if "/changelog/" in request.url else None)
        page.goto(f"{live_server.url}/accounts/login/")

        page.locator(".site-version-badge").first.click()
        expect(page.locator("#changelog-modal-pages [data-changelog-label]")).to_contain_text("Page 1 of")
        page.locator(".changelog-modal__close").click()
        page.locator(".site-version-badge").first.click()
        expect(page.locator("#changelog-modal")).to_be_visible()

        assert len(fetches) == 1

    def it_fetches_nothing_with_the_page_and_warms_on_hover_before_any_click(page, live_server):
        fetches: list[str] = []
        page.on("request", lambda request: fetches.append(request.url) if "/changelog/" in request.url else None)
        page.goto(f"{live_server.url}/accounts/login/")
        page.wait_for_load_state("networkidle")
        assert fetches == []

        page.locator(".site-version-badge").first.hover()

        expect(page.locator("#changelog-modal-pages [data-changelog-entry]")).to_have_count(len(CHANGELOG))
        expect(page.locator("#changelog-modal")).to_be_hidden()
        assert len(fetches) == 1

    def it_warms_on_keyboard_focus_too(page, live_server):
        page.goto(f"{live_server.url}/accounts/login/")

        page.locator(".site-version-badge").first.focus()

        expect(page.locator("#changelog-modal-pages [data-changelog-entry]")).to_have_count(len(CHANGELOG))
        expect(page.locator("#changelog-modal")).to_be_hidden()

    def it_stays_closed_when_the_entries_fail_and_opens_filled_on_the_next_press(page, live_server):
        page.route("**/changelog/**", lambda route: route.fulfill(status=500, body="no"))
        page.goto(f"{live_server.url}/accounts/login/")

        with page.expect_response(lambda response: "/changelog/" in response.url):
            page.locator(".site-version-badge").first.click()
        page.wait_for_function("() => document.getElementById('changelog-modal-pages').plLoaded === null")

        expect(page.locator("#changelog-modal")).to_be_hidden()
        expect(page.locator("#changelog-modal-pages [data-changelog-entry]")).to_have_count(0)

        page.unroute("**/changelog/**")
        page.locator(".site-version-badge").first.click()

        expect(page.locator("#changelog-modal")).to_be_visible()
        expect(page.locator("#changelog-modal-pages [data-changelog-entry]")).to_have_count(len(CHANGELOG))

    def it_opens_a_deep_link_on_the_page_holding_the_entry(page, live_server):
        slug = [entry["slug"] for entry in CHANGELOG if entry.get("slug")][7]

        page.goto(f"{live_server.url}/accounts/login/#changelog-{slug}")

        expect(page.locator("#changelog-modal")).to_be_visible()
        expect(page.locator(f"#changelog-{slug}")).to_be_visible()
        expect(page.locator("#changelog-modal-pages [data-changelog-label]")).to_contain_text("Page 2 of")


def describe_the_spotlight_changelog():
    def it_loads_the_entries_when_what_changed_opens(page, live_server, login_via_code):
        MembershipPlanFactory()
        login_via_code("changelog-open-e2e@example.com")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(f"{live_server.url}{reverse('hub_home')}")
        expect(page.locator("#spotlight-changelog [data-changelog-entry]")).to_have_count(0)

        page.locator(f"{QUIET} [data-spotlight-details]").hover()
        expect(page.locator("#spotlight-changelog [data-changelog-entry]")).to_have_count(len(CHANGELOG))
        expect(page.locator("[data-spotlight-panel]")).to_be_hidden()

        page.locator(f"{QUIET} [data-spotlight-details]").click()
        page.locator("[data-spotlight-panel] [data-spotlight-version]").click()

        expect(page.locator("#spotlight-changelog [data-changelog-entry]")).to_have_count(len(CHANGELOG))
        visible = page.locator("#spotlight-changelog [data-changelog-entry]:visible .changelog-entry__title")
        expect(visible).to_have_text([entry["title"] for entry in CHANGELOG[:5]])

    def it_opens_a_deep_link_in_one_modal_with_one_fetch(page, live_server, login_via_code):
        MembershipPlanFactory()
        login_via_code("changelog-link-e2e@example.com")
        page.set_viewport_size({"width": 1280, "height": 900})
        slug = [entry["slug"] for entry in CHANGELOG if entry.get("slug")][7]
        fetches: list[str] = []
        page.on("request", lambda request: fetches.append(request.url) if "/changelog/" in request.url else None)

        page.goto("about:blank")
        page.goto(f"{live_server.url}{reverse('hub_home')}#changelog-{slug}")

        expect(page.locator(f"#changelog-{slug}")).to_be_visible()
        expect(page.locator("#spotlight-changelog [data-changelog-label]")).to_contain_text("Page 2 of")
        expect(page.locator(".pl-modal-backdrop:visible, .changelog-overlay:visible")).to_have_count(1)
        assert len(fetches) == 1
