"""End-to-end: an admin adds Priority Hours on Tour Settings, it saves itself, and Delete asks first (#1393).

Then the windows shown to guides (Felix, 2026-11-30): a band labelled "Morlock priority" on the
Calendar tab's hour grid, a note on another guide's My Hours, and a point in Give Tours' tutorial.

Run with ``pytest -m e2e`` on PostgreSQL. With ``CAPTURE_1393_DIR`` set it also writes the PR's
screenshots there (desktop and phone, light and dark) and the two guidance shots.
"""

from __future__ import annotations

import os
from datetime import time, timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from membership.models import AdminCapability, Member, PermissionSetup
from tests.e2e.guidance import shoot
from tests.membership.factories import MemberFactory, MembershipPlanFactory
from tests.tours.factories import TourHoursFactory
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
    member.admin_capabilities.create(
        capability=AdminCapability.Capability.FULL_TOUR_GUIDE
    )  # offered to visitors (#1451)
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

        # A row added on the page offers Remove; Delete is a saved row's, so open the tab again
        # and wait for the server's two saved rows before pressing it.
        page.goto(f"{live_server.url}{reverse('tours:settings')}")
        page.wait_for_function("() => !!document.querySelector('[data-guild-autosave]').plGuildAutosave")
        delete = page.locator(CARD).locator("[data-tour-priority-row] [data-tour-priority-delete]")
        delete.nth(1).wait_for(state="visible")

        # Delete asks first, then removes the row.
        delete.first.click()
        dialog = page.get_by_role("dialog").filter(has_text="Delete these Priority Hours?")
        dialog.wait_for()
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-2.png")
        with page.expect_response(lambda r: r.request.method == "POST" and "priority-hours" in r.url and r.ok):
            dialog.get_by_role("button", name="Delete").click()
        _settled(page)
        assert TourPriorityHours.objects.count() == 1
        assert page.locator(CARD).locator("[data-tour-priority-row]").count() == 1


GUIDE_EMAIL = "tour-priority-guide@example.com"
HOUR_PX = 64


def _make_signed_in_guide() -> Member:
    """Amber, who gives tours Monday 1:00 to 5:00 PM, inside Morlock's priority afternoon. Her Get Set Up card is hidden."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=GUIDE_EMAIL, email=GUIDE_EMAIL)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Amber Capwell"
    member.save(update_fields=["status", "full_legal_name"])
    member.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
    member.admin_capabilities.create(
        capability=AdminCapability.Capability.FULL_TOUR_GUIDE
    )  # offered to visitors (#1451)
    PermissionSetup.objects.update_or_create(
        member=member, permission=AdminCapability.Capability.TOUR_GUIDE, defaults={"hidden_at": timezone.now()}
    )
    TourHoursFactory(guide=member, weekday=0, start_time=time(13), end_time=time(17))
    return member


def _seed_morlock() -> Member:
    """Morlock gives tours Monday and Tuesday 10 to 4 and has priority over the same hours, as Felix sets after the deploy."""
    morlock = MemberFactory(full_legal_name="Morgan Lockwood", preferred_name="Morlock", pronouns="he/him")
    morlock.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
    morlock.admin_capabilities.create(
        capability=AdminCapability.Capability.FULL_TOUR_GUIDE
    )  # offered to visitors (#1451)
    for weekday in (0, 1):
        TourHoursFactory(guide=morlock, weekday=weekday, start_time=time(10), end_time=time(16))
        TourPriorityHours.objects.create(guide=morlock, weekday=weekday, start_time=time(10), end_time=time(16))
    return morlock


def _phone(page) -> None:
    """The phone frame with the sidebar drawer closed, as a phone opens a page."""
    page.set_viewport_size(PHONE)
    page.evaluate("() => { Alpine.$data(document.body).sidebarOpen = false; }")
    page.wait_for_timeout(300)


#: An element picture taken under the fixed top bar loses its top; pin the bar to the page and hide the feedback button.
_STILL_CHROME = ".pl-topbar { position: static !important; } .hub-feedback-fab { display: none !important; }"


def _shoot_both_themes(page, selector: str, name: str) -> None:
    assert CAPTURE_DIR is not None
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    page.add_style_tag(content=_STILL_CHROME)
    for theme, light in (("light", "true"), ("dark", "false")):
        page.evaluate(f"() => window.__plSetTheme && window.__plSetTheme({light})")
        page.wait_for_timeout(300)
        page.locator(selector).scroll_into_view_if_needed()
        page.locator(selector).screenshot(path=str(Path(CAPTURE_DIR) / f"1393-{name}-{theme}.png"))


def describe_priority_hours_shown_to_guides():
    def it_shades_the_calendar_notes_my_hours_and_names_them_in_give_tours(live_server, page, login_via_code):
        _make_signed_in_guide()
        morlock = _seed_morlock()
        login_via_code(GUIDE_EMAIL)
        today = timezone.localdate()
        monday = (today - timedelta(days=today.weekday())).isoformat()

        # The Calendar tab's Week: Monday's band starts at 10 AM, an hour under the grid's 9 AM top, labelled.
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('tours:calendar')}")
        page.evaluate("() => localStorage.removeItem('guildCalView')")
        page.reload()
        band = page.locator(f'[data-hourgrid-day="{monday}"] [data-hourgrid-priority="{morlock.pk}"]')
        band.wait_for(state="visible")
        assert band.inner_text().strip() == "Morlock priority"
        column = page.locator(f'[data-hourgrid-day="{monday}"]').bounding_box()
        box = band.bounding_box()
        assert abs(box["y"] - (column["y"] + HOUR_PX)) <= 2
        assert abs(box["height"] - 6 * HOUR_PX) <= 2
        assert page.locator("[data-hourgrid-priority-key]").is_visible()
        if CAPTURE_DIR:
            _shoot_both_themes(page, "[data-tours-hour-grid]", "calendar-desktop")
        _phone(page)
        page.locator(f'[data-hourgrid-day-button="{monday}"]').click()
        band.wait_for(state="visible")
        if CAPTURE_DIR:
            _shoot_both_themes(page, "[data-tours-hour-grid]", "calendar-phone")

        # My Hours: Amber's Monday afternoon sits inside Morlock's window, so the note names him.
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hours:my_hours')}")
        note = page.locator(f'[data-hours-priority-line="{morlock.pk}"]')
        note.wait_for(state="visible")
        assert note.inner_text() == (
            "Morlock has priority Mondays and Tuesdays, 10 AM to 4 PM: when he's free, tour bookings in those hours go to him."
        )
        if CAPTURE_DIR:
            _shoot_both_themes(page, "[data-hours-week]", "myhours-desktop")
            _phone(page)
            page.reload()
            note.wait_for(state="visible")
            _phone(page)
            _shoot_both_themes(page, "[data-hours-week]", "myhours-phone")
            page.set_viewport_size(DESKTOP)

        # Give Tours: When Someone Books names the windows set now.
        page.goto(f"{live_server.url}{reverse('tours:give')}")
        page.locator("[data-give-start]:visible").first.click()
        page.locator("[data-tutorial-next]").click()
        step = page.locator('[data-tutorial-step="2"]')
        step.wait_for(state="visible")
        point = step.locator("li").nth(1)
        assert point.inner_text().startswith(
            "Priority Hours, set by admins: Morlock has priority Mondays and Tuesdays, 10 AM to 4 PM"
        )
        if CAPTURE_DIR:
            _shoot_both_themes(page, "[data-tutorial]", "give-desktop")
            _phone(page)
            step.scroll_into_view_if_needed()
            _shoot_both_themes(page, "[data-tutorial]", "give-phone")
