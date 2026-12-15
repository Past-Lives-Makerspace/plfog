"""End-to-end: an instructor schedules a class email from the Registrations tab (#1724).

The When to send choice is Alpine state inside the composer, the date and time is a native
picker, and Delete on the Registrations tab is a confirm modal teleported to the body, so only
a browser proves the schedule reaches the server and the Delete lands back on the class. Each
step waits on what the arriving page shows, never on the URL alone (``hub/base.html`` boosts the
body). Set ``SHOT_DIR`` to also save the PR screenshots there. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect
from pytest_django.live_server_helper import LiveServer

from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import ClassOffering, Registration
from membership.models import AnnouncementDraft, Member
from tests.e2e.guidance import shoot
from tests.membership.factories import MembershipPlanFactory

INSTRUCTOR_EMAIL = "scheduled-instructor@example.com"
EDITOR = '.pl-rte[data-rte-for="id_body"] .ql-editor'
PHONE = {"width": 375, "height": 812}
# The phone drawer starts open until Alpine closes it and it slides off; a shot waits for it to be gone.
DRAWER_GONE = "document.querySelector('.hub-sidebar').getBoundingClientRect().right <= 0"


def _shot(page: Page, name: str, *, full_page: bool = False) -> None:
    """Save a screenshot when ``SHOT_DIR`` is set (the PR's pictures); a plain run saves nothing."""
    shot_dir = os.environ.get("SHOT_DIR")
    if shot_dir:
        Path(shot_dir).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(shot_dir) / f"{name}.png"), full_page=full_page)


def _guidance(page: Page, step: int, target: str, *, fresh: bool = False) -> None:
    """Take What's New step ``step`` to the standard frame when ``GUIDANCE_DIR`` is set (docs/GUIDANCE.md)."""
    guidance_dir = os.environ.get("GUIDANCE_DIR")
    if guidance_dir:
        if fresh:
            # A reload drops the arrival toast, which would cover the page title in the shot.
            page.reload()
        page.locator(f'[data-guidance-target="{target}"]').scroll_into_view_if_needed()
        shoot(page, Path(guidance_dir) / f"step-{step}.png", target=target)


def _seed(login_via_code: Callable[[str], None]) -> ClassOffering:
    """Sign in an instructor who teaches one published class with two people registered."""
    MembershipPlanFactory()
    login_via_code(INSTRUCTOR_EMAIL)
    member = Member.objects.get(user__username=INSTRUCTOR_EMAIL)
    member.instructor_oriented_at = timezone.now()
    member.instructor_slug = "scheduled-instructor"
    member.save(update_fields=["instructor_oriented_at", "instructor_slug"])
    offering = ClassOfferingFactory(
        instructor=member, status=ClassOffering.Status.PUBLISHED, title="Intro to Enameling"
    )
    for first in ("Robin", "Sasha"):
        RegistrationFactory(class_offering=offering, first_name=first, status=Registration.Status.CONFIRMED)
    return offering


def it_schedules_a_class_email_and_deletes_it_from_the_class(
    page: Page, live_server: LiveServer, login_via_code: Callable[[str], None]
) -> None:
    offering = _seed(login_via_code)
    roster = f"{live_server.url}{reverse('classes:teach_class_registrations', args=[offering.pk])}"
    page.goto(roster)
    page.get_by_role("link", name="Send Email").first.click()
    page.locator(EDITOR).click()
    page.keyboard.type("Bring an apron. Reply with any questions before Saturday.")
    page.get_by_role("button", name="Preview & send →").click()

    when = page.locator("[data-compose-when]")
    expect(when).to_be_visible()
    when.locator('input[name="when"][value="schedule"]').check()
    at = (timezone.localtime() + timedelta(days=3)).replace(hour=9, minute=0, second=0, microsecond=0)
    page.fill('input[name="send_at"]', at.strftime("%Y-%m-%dT%H:%M"))
    expect(page.locator("[data-compose-schedule-label]")).to_be_visible()
    when.scroll_into_view_if_needed()
    _shot(page, "1724-when-to-send")
    _guidance(page, 1, "announcements.when-to-send")

    page.locator("[data-compose-send]").click()
    confirm = page.locator("[data-compose-schedule-confirm]")
    expect(confirm).to_contain_text(f"{at:%a, %b} {at.day} at 9:00 AM Pacific")
    _shot(page, "1724-confirm")
    page.get_by_role("button", name="Yes, schedule it").click()

    row = page.locator("[data-announcement-row]")
    expect(row).to_have_count(1)
    expect(page.locator("[data-send-at]")).to_contain_text("Pacific")
    draft = AnnouncementDraft.objects.get(class_offering=offering)
    assert draft.send_at == at
    assert draft.sent_at is None
    _shot(page, "1724-scheduled-tab")
    _guidance(page, 2, "announcements.scheduled-tab", fresh=True)
    page.set_viewport_size(PHONE)
    page.reload()
    expect(page.locator("[data-send-at]")).to_be_visible()
    page.wait_for_function(DRAWER_GONE)
    _shot(page, "1724-scheduled-tab-phone", full_page=True)
    page.set_viewport_size({"width": 1280, "height": 800})

    page.goto(roster)
    listed = page.locator(f'[data-class-scheduled-email="{draft.pk}"]')
    expect(listed).to_be_visible()
    listed.scroll_into_view_if_needed()
    _shot(page, "1724-registrations-tab")
    _guidance(page, 3, "teach.scheduled-emails")
    page.set_viewport_size(PHONE)
    page.reload()
    expect(listed).to_be_visible()
    page.wait_for_function(DRAWER_GONE)
    _shot(page, "1724-registrations-tab-phone", full_page=True)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.reload()

    listed.locator("[data-class-scheduled-delete]").click()
    page.get_by_role("button", name="Delete email").click()
    expect(page.locator("[data-class-scheduled-emails]")).to_have_count(0)
    assert not AnnouncementDraft.objects.filter(pk=draft.pk).exists()
