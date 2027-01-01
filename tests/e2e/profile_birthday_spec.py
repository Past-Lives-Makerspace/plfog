"""End-to-end: a member adds a birthday and the preview card matches the directory card (#1956).

Pytest's Django client never runs the page's script, so this walks it in a real browser: the
switch starts Hidden and the preview leaves the birthday out; turned on, the preview shows the
month and day, never the year and never a date the save refuses; after Save Profile the
Member Directory card says the same.

``CAPTURE_1956_SCREENSHOT=1`` also saves the PR's pictures under ``mockups/screenshots/1956/``.
Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse

from membership.models import Member
from tests.e2e.guidance import shoot
from tests.membership.factories import MemberFactory, MembershipPlanFactory

ADMIN_EMAIL = "profile-birthday-admin@example.com"
MEMBER_EMAIL = "profile-birthday@example.com"
CAPTURE = bool(os.environ.get("CAPTURE_1956_SCREENSHOT"))
SHOTS = Path("mockups/screenshots/1956")


def _member(email: str, **fields) -> Member:
    """An active, listed member with an account to sign in with."""
    MembershipPlanFactory()  # so the user signal provisions the member
    member = User.objects.create_user(username=email, email=email).member
    values = {"status": Member.Status.ACTIVE, "show_in_directory": True, **fields}
    for name, value in values.items():
        setattr(member, name, value)
    member.save()
    member.sync_user_permissions()
    return member


def _scroll_to(locator) -> None:
    """Scroll the window alone, so no clipped ancestor moves and shifts the whole page."""
    locator.evaluate("(el) => window.scrollTo(0, el.getBoundingClientRect().top + window.scrollY - 300)")


def _capture(page, name: str, locator) -> None:
    """The control in both themes at desktop and phone widths, when pictures were asked for.

    Each width loads the page afresh: the sidebar decides whether it starts open on load.
    """
    if not CAPTURE:
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    for frame, size in (("desktop", (1280, 800)), ("phone", (390, 844))):
        page.set_viewport_size({"width": size[0], "height": size[1]})
        page.reload()
        locator.wait_for(state="visible")
        for theme in ("dark", "light"):
            page.evaluate("(light) => window.__plSetTheme(light)", theme == "light")
            _scroll_to(locator)
            page.wait_for_timeout(500)
            page.screenshot(path=str(SHOTS / f"1956-{name}-{frame}-{theme}.png"))
    page.set_viewport_size({"width": 1280, "height": 800})


def describe_profile_birthday():
    def it_previews_what_the_directory_card_then_shows(live_server, page, login_via_code):
        _member(MEMBER_EMAIL, full_legal_name="Robin Sample", preferred_name="Robin", pronouns="they/them")
        login_via_code(MEMBER_EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_user_settings')}?tab=profile")
        row = page.locator("[data-guidance-target='account.birthday']")
        row.wait_for(state="visible")
        switch = row.locator(".pl-vis-toggle")
        preview = page.locator("[data-preview-birthday]")
        assert switch.inner_text().strip().lower() == "hidden"

        row.locator("[name=birth_month]").select_option("3")
        row.locator("[name=birth_day]").select_option("14")
        row.locator("[name=birth_year]").fill("1990")
        assert preview.count() == 0
        if CAPTURE:
            _scroll_to(row)
            shoot(page, SHOTS / "step-1.png", target="account.birthday")

        switch.click()
        preview.wait_for(state="visible")
        assert preview.locator("span").last.inner_text() == "March 14"

        # A date the save refuses previews nothing.
        row.locator("[name=birth_month]").select_option("2")
        row.locator("[name=birth_day]").select_option("29")
        preview.wait_for(state="detached")
        row.locator("[name=birth_year]").fill("")
        preview.wait_for(state="visible")
        assert preview.locator("span").last.inner_text() == "February 29"

        row.locator("[name=birth_month]").select_option("3")
        row.locator("[name=birth_day]").select_option("14")
        row.locator("[name=birth_year]").fill("1990")
        if CAPTURE:
            _scroll_to(row)
            shoot(page, SHOTS / "step-2.png", target="account.birthday")

        page.get_by_role("button", name="Save Profile").click()
        page.get_by_text("Profile updated.").wait_for()
        _capture(page, "field", row)
        _capture(page, "preview", preview)

        page.goto(f"{live_server.url}{reverse('hub_member_directory')}")
        card = page.locator(".directory-card").filter(has_text="Robin")
        shown = card.locator("[data-directory-birthday]")
        shown.wait_for(state="visible")
        assert shown.locator("span").last.inner_text() == "March 14"
        assert "1990" not in page.content()
        if CAPTURE:
            shoot(page, SHOTS / "step-3.png")
        _capture(page, "card", card)

    def it_shows_an_admin_the_whole_hidden_birthday(live_server, page, login_via_code):
        _member(ADMIN_EMAIL, full_legal_name="Avery Example", fog_role=Member.FogRole.ADMIN)
        robin = MemberFactory(full_legal_name="Robin Sample", birth_month=3, birth_day=14, birth_year=1990)
        login_via_code(ADMIN_EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_admin_member_edit', args=[robin.pk])}")
        shown = page.locator("[data-member-birthday]")
        shown.wait_for(state="visible")
        assert shown.locator("dd").inner_text() == "March 14, 1990"
        _capture(page, "admin", shown)
