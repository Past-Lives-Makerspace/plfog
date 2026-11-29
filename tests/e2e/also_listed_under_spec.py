"""End-to-end (#1375): an instructor lists a Woodworking class under Art Framing too.

The Basics step shows Also listed under, collapsed to "None yet" and Edit. Edit opens the Class
Types as pills, the class's own Class Type among them hidden; ticking Art Framing and pressing Done
shows it as a chip, and the save lists the class under Art Framing. The catalog filtered to Art
Framing then shows it. With ``PL_SCREENSHOT_DIR`` set, the open field and the filtered catalog are
saved there at the guidance frame (``tests/e2e/guidance.py``) as ``step-1.png`` and
``step-2.png``. Run with ``pytest -m e2e``.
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

from classes.factories import ClassOfferingFactory, daytime
from classes.models import ClassOffering
from membership.models import Member
from tests.e2e.guidance import FRAMES, shoot
from tests.membership.factories import GuildFactory, MembershipPlanFactory

TEACHER_EMAIL = "also-listed-teacher@example.com"
TARGET = "classes.also-listed-under"


@pytest.fixture(autouse=True)
def _settle_before_the_database_is_truncated(page, live_server, transactional_db):
    """Let the browser go quiet before teardown truncates the tables (class_composer_steps_spec has the why)."""
    yield
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PlaywrightError:
        pass


def _shoot(page, step: int, selector: str, target: str | None) -> None:
    folder = os.environ.get("PL_SCREENSHOT_DIR")
    if not folder:
        return
    page.set_viewport_size(FRAMES["desktop"])
    page.locator(selector).first.evaluate("(el) => el.scrollIntoView({ block: 'center' })")
    shoot(page, Path(folder) / f"step-{step}.png", target=target)


def describe_also_listed_under():
    def it_lists_a_woodworking_class_under_art_framing_too(live_server, page, login_via_code):
        MembershipPlanFactory()
        login_via_code(TEACHER_EMAIL)
        member = Member.objects.get(user__username=TEACHER_EMAIL)
        member.grant_teaching(granted_by=None)
        Member.objects.filter(pk=member.pk).update(full_legal_name="Robin Example", preferred_name="")
        # A guild makes its own Class Type ("Woodworking Guild" gets "Woodworking").
        woodworking = GuildFactory(name="Woodworking Guild").ensure_class_type()
        art_framing = GuildFactory(name="Art Framing Guild").ensure_class_type()
        GuildFactory(name="Ceramics Guild").ensure_class_type()
        offering = ClassOfferingFactory(
            title="Picture Framing",
            slug="picture-framing",
            instructor=member,
            category=woodworking,
            status=ClassOffering.Status.DRAFT,
            ready=True,
        )

        page.goto(f"{live_server.url}{reverse('classes:teach_class_edit', kwargs={'pk': offering.pk})}")
        field = page.locator("[data-also-listed]")
        expect(field.locator("[data-also-listed-chosen]")).to_contain_text("None yet")
        expect(field.get_by_role("checkbox", name="Art Framing")).to_be_hidden()

        field.locator("[data-also-listed-edit]").click()
        expect(field.get_by_role("checkbox", name="Art Framing")).to_be_visible()
        expect(field.get_by_role("checkbox", name="Woodworking")).to_have_count(0)
        field.get_by_role("checkbox", name="Art Framing").check()
        _shoot(page, 1, "[data-also-listed]", TARGET)

        folder = os.environ.get("PL_SCREENSHOT_DIR")
        field.locator("[data-also-listed-edit]").click()
        expect(field.locator(".pl-also-listed__chip", has_text="Art Framing")).to_be_visible()
        expect(field.locator(".pl-also-listed__none")).to_be_hidden()
        if folder:
            page.set_viewport_size(FRAMES["desktop"])
            field.evaluate("(el) => el.scrollIntoView({ block: 'center' })")
            page.screenshot(path=str(Path(folder) / "collapsed.png"))

        page.get_by_role("button", name="Save Draft").click()
        expect(page.get_by_text("Draft saved.")).to_be_visible()
        assert list(ClassOffering.objects.get(pk=offering.pk).also_listed_under.all()) == [art_framing]

        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        # Ten days out, so the card reads open for sign up rather than past its cutoff.
        starts = daytime(timezone.now() + timedelta(days=10))
        offering.sessions.update(starts_at=starts, ends_at=starts + timedelta(hours=2))
        page.goto(f"{live_server.url}{reverse('classes:public_list')}?category=art-framing")
        expect(page.locator(".cls-grid")).to_contain_text("Picture Framing")
        _shoot(page, 2, ".cls-grid", None)
