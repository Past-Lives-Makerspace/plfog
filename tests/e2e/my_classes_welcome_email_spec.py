"""End-to-end (#1838): an instructor sees on My Classes which welcome emails are on, and opens one.

At 390px the pill under each title is inside the screen without scrolling the table sideways, and
pressing it opens that class's Emails tab. With ``PL_SCREENSHOT_DIR`` set, the list in both themes
at both widths and the guidance frames (``step-1.png``, ``step-2.png``) are saved there. Run with
``pytest -m e2e``.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, daytime
from classes.models import ClassOffering
from membership.models import Member
from tests.e2e.guidance import FRAMES, shoot
from tests.membership.factories import MembershipPlanFactory

TEACHER_EMAIL = "welcome-email-teacher@example.com"
TARGET = "classes.welcome-email"


@pytest.fixture(autouse=True)
def _settle_before_the_database_is_truncated(page, live_server, transactional_db):
    """Let the browser go quiet before teardown truncates the tables (class_composer_steps_spec has the why)."""
    yield
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PlaywrightError:
        pass


def _capture_themes(page, folder: str) -> None:
    for frame, size in FRAMES.items():
        page.set_viewport_size(size)
        for theme, light in (("dark", "false"), ("light", "true")):
            page.evaluate(f"() => window.__plSetTheme({light})")
            page.locator("[data-welcome-email]").first.evaluate("(el) => el.scrollIntoView({ block: 'center' })")
            page.wait_for_timeout(400)
            page.screenshot(path=str(Path(folder) / f"1838-my-classes-{frame}-{theme}.png"))


def describe_my_classes_welcome_email():
    def it_shows_on_or_off_at_phone_width_and_opens_the_emails_tab(live_server, page, login_via_code):
        MembershipPlanFactory()
        login_via_code(TEACHER_EMAIL)
        member = Member.objects.get(user__username=TEACHER_EMAIL)
        member.grant_teaching(granted_by=None)
        category = CategoryFactory(name="Woodworking")
        written = {"welcome_email_subject": "See you soon", "welcome_email_body": "<p>Bring an apron.</p>"}
        classes = {}
        for days, title, extra in (
            (21, "Spoon Carving for Beginners", {"welcome_email_enabled": True, **written}),
            (14, "Hand Cut Dovetails", written),
            (7, "Turn a Bowl on the Lathe", {}),
        ):
            offering = ClassOfferingFactory(
                title=title, instructor=member, category=category, status=ClassOffering.Status.PUBLISHED, **extra
            )
            ClassSessionFactory(class_offering=offering, starts_at=daytime(timezone.now() + timedelta(days=days)))
            classes[title] = offering

        page.set_viewport_size(FRAMES["phone"])
        page.goto(f"{live_server.url}{reverse('classes:teach_dashboard')}")
        pills = page.locator("[data-welcome-email]")
        expect(pills).to_have_count(3)
        for pill in pills.all():
            box = pill.bounding_box()
            assert box is not None
            assert box["x"] >= 0 and box["x"] + box["width"] <= FRAMES["phone"]["width"]
            assert box["height"] >= 44

        folder = os.environ.get("PL_SCREENSHOT_DIR")
        if folder:
            _capture_themes(page, folder)
            shoot(page, Path(folder) / "step-1.png", target=TARGET)
            page.set_viewport_size(FRAMES["phone"])

        off = page.get_by_role("row").filter(has_text="Hand Cut Dovetails").locator("[data-welcome-email]")
        expect(off).to_contain_text("Welcome email off")
        on = page.get_by_role("row").filter(has_text="Spoon Carving").locator("[data-welcome-email]")
        expect(on).to_contain_text("Welcome email on")
        off.click()
        page.wait_for_url(f"**{reverse('classes:teach_class_emails', kwargs={'pk': classes['Hand Cut Dovetails'].pk})}")
        expect(page.locator("#id_welcome_email_enabled")).not_to_be_checked()
        if folder:
            shoot(page, Path(folder) / "step-2.png")
