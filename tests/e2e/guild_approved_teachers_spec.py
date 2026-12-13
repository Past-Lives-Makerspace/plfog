"""End to end: a guild where only approved teachers teach (#1677).

A guild lead turns the switch on and adds a teacher on Guild Settings' Teachers tab; a member who
is not approved presses Teach a Class on the guild page and reads the guild's message in a modal,
never the class form. ``GUIDANCE_1677_DIR`` takes the What's New shots and ``CAPTURE_1677_DIR``
the PR screenshots; both are off by default.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse

from membership.models import DEFAULT_TEACHER_REQUEST_MESSAGE, Member
from tests.e2e.guidance import shoot
from tests.membership.factories import GuildFactory, MembershipPlanFactory

GUIDANCE_DIR = os.environ.get("GUIDANCE_1677_DIR")
CAPTURE_DIR = os.environ.get("CAPTURE_1677_DIR")


def _person(email: str, name: str) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=email, email=email)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save(update_fields=["status", "full_legal_name"])
    return member


def _shots(page, step: int, name: str, target: str | None = None) -> None:
    """The What's New step, then the PR pictures: desktop dark and light, and a phone with the sidebar shut."""
    page.evaluate("() => document.querySelectorAll('[data-pl-tour-offer], .plt-toast').forEach((el) => el.remove())")
    if GUIDANCE_DIR:
        shoot(page, Path(GUIDANCE_DIR) / f"step-{step}.png", target=target)
    if CAPTURE_DIR:
        shoot(page, Path(CAPTURE_DIR) / f"1677-{name}-desktop-dark.png")
        page.evaluate("() => document.documentElement.setAttribute('data-theme', 'light')")
        page.screenshot(path=str(Path(CAPTURE_DIR) / f"1677-{name}-desktop-light.png"))
        page.evaluate("() => document.documentElement.removeAttribute('data-theme')")
        page.set_viewport_size({"width": 390, "height": 844})
        page.evaluate("() => { if (window.Alpine) Alpine.$data(document.body).sidebarOpen = false; }")
        page.wait_for_timeout(400)
        page.screenshot(path=str(Path(CAPTURE_DIR) / f"1677-{name}-phone-dark.png"))
        page.set_viewport_size({"width": 1280, "height": 800})


def describe_only_approved_teachers():
    def it_lets_a_lead_restrict_teaching_and_shows_others_the_message(live_server, page, login_via_code):
        lead = _person("lead-1677@example.com", "Ondine Lead")
        guild = GuildFactory(name="Clay Guild", guild_lead=lead)
        _person("potter-1677@example.com", "Wren Potter")

        login_via_code("lead-1677@example.com")
        page.goto(f"{live_server.url}{reverse('hub_guild_edit', args=[guild.pk])}?tab=teachers")
        panel = page.locator("[data-teachers-settings]")
        panel.locator("label.pl-toggle:has(input[name='teachers_approved_only'])").click()
        for _ in range(50):  # the switch autosaves; wait on the saved row, not a spinner
            guild.refresh_from_db()
            if guild.teachers_approved_only:
                break
            page.wait_for_timeout(100)
        panel.locator("select[name='member']").select_option(label="Wren Potter")
        page.get_by_role("button", name="Add Teacher").click()
        page.wait_for_selector("[data-approved-teacher]")
        assert guild.teachers_approved_only is True
        assert [m.full_legal_name for m in guild.approved_teachers.all()] == ["Wren Potter"]
        _shots(page, 1, "teachers-tab", target="guild.teachers")
        if CAPTURE_DIR:
            page.locator("[data-approved-teachers]").scroll_into_view_if_needed()
            page.screenshot(path=str(Path(CAPTURE_DIR) / "1677-approved-teachers-desktop-dark.png"))

        page.context.clear_cookies()
        _person("member-1677@example.com", "Sable Member")
        login_via_code("member-1677@example.com")
        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}")
        page.locator("[data-teach-locked]").click()
        message = page.locator("[data-teach-locked-message]")
        message.wait_for(state="visible")
        assert message.inner_text() == DEFAULT_TEACHER_REQUEST_MESSAGE
        assert "/teach/" not in page.url
        _shots(page, 2, "guild-page-message")
