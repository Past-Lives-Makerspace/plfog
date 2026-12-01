"""End-to-end: an admin adds Priority Hours on Tour Settings, it saves itself, and Delete asks first (#1393).

Run with ``pytest -m e2e`` on PostgreSQL. With ``CAPTURE_1393_DIR`` set it also writes the PR's
screenshots there (desktop and phone, light and dark) and the two guidance shots.
"""

from __future__ import annotations

import os
from datetime import time
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse

from membership.models import AdminCapability, Member
from tests.e2e.guidance import shoot
from tests.membership.factories import MemberFactory, MembershipPlanFactory
from tours.models import TourPriorityHours

ADMIN_EMAIL = "tour-priority-admin@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1393_DIR")
DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}
CARD = "[data-tour-settings-priority]"


def _make_admin() -> Member:
    MembershipPlanFactory()  # so the user signal provisions the member
    user = User.objects.create_user(username=ADMIN_EMAIL, email=ADMIN_EMAIL)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Ada Admin"
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["status", "full_legal_name", "fog_role"])
    return member


def _make_guide(name: str) -> Member:
    member = MemberFactory(full_legal_name=name)
    member.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
    return member


def _settled(page) -> None:
    page.wait_for_function("() => document.querySelector('[data-guild-autosave]').plGuildAutosave.pending === 0")


def _capture(page, name: str) -> None:
    """The card in each theme at the current viewport, into CAPTURE_1393_DIR."""
    assert CAPTURE_DIR is not None
    for theme, light in (("light", "true"), ("dark", "false")):
        page.evaluate(f"() => window.__plSetTheme && window.__plSetTheme({light})")
        page.locator(CARD).scroll_into_view_if_needed()
        page.locator(CARD).screenshot(path=str(Path(CAPTURE_DIR) / f"1393-{name}-{theme}.png"))


def describe_priority_hours_card():
    def it_adds_a_row_that_saves_itself_and_deletes_it_behind_a_confirm(live_server, page, login_via_code):
        _make_admin()
        morgan = _make_guide("Morgan Lock")
        _make_guide("Dayzie Dee")
        login_via_code(ADMIN_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('tours:settings')}")
        page.wait_for_function("() => !!document.querySelector('[data-guild-autosave]').plGuildAutosave")
        card = page.locator(CARD)
        assert card.locator("[data-tour-priority-empty]").is_visible()

        # + Add Priority Hours, then Guide, Day, From and Until: the row saves once the last is picked.
        card.locator("[data-tour-priority-add]").click()
        row = card.locator("[data-tour-priority-row]").last
        row.locator('select[name$="-guide"]').select_option(str(morgan.pk))
        row.locator('select[name$="-weekday"]').select_option("0")
        row.locator('select[name$="-start_time"]').select_option("10:00")
        with page.expect_response(lambda r: r.request.method == "POST" and "priority-hours" in r.url and r.ok):
            row.locator('select[name$="-end_time"]').select_option("16:00")
        _settled(page)
        saved = TourPriorityHours.objects.get()
        assert (saved.guide_id, saved.weekday, saved.start_time, saved.end_time) == (morgan.pk, 0, time(10), time(16))
        card.get_by_text("Saved").wait_for()
        if CAPTURE_DIR:
            page.set_viewport_size({"width": 1280, "height": 800})
            page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
            shoot(page, Path(CAPTURE_DIR) / "step-1.png", target="tours.priority-hours")
            page.set_viewport_size(DESKTOP)

        # A second row for Tuesday, the way Morlock's will be set after the deploy.
        card.locator("[data-tour-priority-add]").click()
        second = card.locator("[data-tour-priority-row]").last
        second.locator('select[name$="-guide"]').select_option(str(morgan.pk))
        second.locator('select[name$="-weekday"]').select_option("1")
        second.locator('select[name$="-start_time"]').select_option("10:00")
        with page.expect_response(lambda r: r.request.method == "POST" and "priority-hours" in r.url and r.ok):
            second.locator('select[name$="-end_time"]').select_option("16:00")
        _settled(page)
        assert TourPriorityHours.objects.count() == 2

        if CAPTURE_DIR:
            page.reload()
            page.wait_for_function("() => !!document.querySelector('[data-guild-autosave]').plGuildAutosave")
            _capture(page, "desktop")
            page.set_viewport_size(PHONE)
            page.reload()
            page.wait_for_function("() => !!document.querySelector('[data-guild-autosave]').plGuildAutosave")
            _capture(page, "phone")
            page.set_viewport_size(DESKTOP)
            page.goto(f"{live_server.url}{reverse('tours:settings')}")
            page.wait_for_function("() => !!document.querySelector('[data-guild-autosave]').plGuildAutosave")

        # Delete asks first, then removes the row.
        first = page.locator(CARD).locator("[data-tour-priority-row]").first
        first.locator("[data-tour-priority-delete]").click()
        dialog = page.get_by_role("dialog").filter(has_text="Delete these Priority Hours?")
        dialog.wait_for()
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-2.png")
        with page.expect_response(lambda r: r.request.method == "POST" and "priority-hours" in r.url and r.ok):
            dialog.get_by_role("button", name="Delete").click()
        _settled(page)
        assert TourPriorityHours.objects.count() == 1
        assert page.locator(CARD).locator("[data-tour-priority-row]").count() == 1
