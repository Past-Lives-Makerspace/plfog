"""End-to-end: MEMBER10 is already on a member's checkout, and one press takes it off or puts it back.

The buttons re-fetch the price summary and the code box over HTMX, and only a browser proves both
move together and that nothing typed in the form is lost. With ``PL_SCREENSHOT_DIR`` set, the two
steps are saved there at the guidance frame as ``step-1.png`` and ``step-2.png``. Run with
``pytest -m e2e``.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from pathlib import Path

from django.utils import timezone
from playwright.sync_api import expect

from classes.factories import ClassOfferingFactory, ClassSessionFactory, DiscountCodeFactory
from classes.models import ClassOffering, RegistrationQuestion
from tests.e2e.guidance import shoot

CODE_BOX = '#reg-form input[name="discount_code"]'
TARGET = "classes.member-discount"


def _shoot(page, step: int) -> None:
    """Save one guidance step, only when ``PL_SCREENSHOT_DIR`` names a folder."""
    folder = os.environ.get("PL_SCREENSHOT_DIR")
    if folder:
        shoot(page, Path(folder) / f"step-{step}.png", target=TARGET)


def describe_a_signed_in_member():
    def it_starts_with_the_discount_and_can_take_it_off_and_put_it_back(live_server, page, login_via_code):
        offering = ClassOfferingFactory(
            title="Forge Basics", slug="forge-basics", status=ClassOffering.Status.PUBLISHED, price_cents=10000
        )
        starts = timezone.now() + timedelta(days=7)
        ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
        DiscountCodeFactory(code="MEMBER10", discount_pct=10, class_offering=None, members_only=True, auto_apply=True)
        question = RegistrationQuestion.objects.create(prompt="Any allergies?")
        login_via_code("member@example.com")
        expect(page).not_to_have_url(re.compile(r"/accounts/"))
        page.goto(f"{live_server.url}{offering.register_path}")

        notice = page.locator("[data-member-discount]")
        label = page.locator("#reg-submit-label")
        expect(notice).to_contain_text("Since you are a member, MEMBER10 has been applied to your checkout.")
        expect(label).to_have_text(re.compile(r"^\$90(\.00)?$"))
        expect(page.locator(CODE_BOX)).to_have_value("MEMBER10")
        page.fill('#reg-form [name="looking_for"]', "A hook for my coat")
        answer = page.locator(f'#reg-form [name="custom_q_{question.pk}"]')
        answer.fill("Walnut dust")
        page.evaluate("window.scrollTo(0, 0)")
        _shoot(page, 1)

        notice.get_by_role("button", name="Remove Discount").click()
        expect(notice).to_contain_text("Your member discount is off.")
        expect(label).to_have_text(re.compile(r"^\$100(\.00)?$"))
        expect(page.locator(CODE_BOX)).to_have_value("")
        expect(page.locator('#reg-form [name="looking_for"]')).to_have_value("A hook for my coat")
        expect(answer).to_have_value("Walnut dust")
        _shoot(page, 2)

        notice.get_by_role("button", name="Use My Discount").click()
        expect(notice).to_contain_text("MEMBER10 has been applied")
        expect(label).to_have_text(re.compile(r"^\$90(\.00)?$"))
        expect(page.locator(CODE_BOX)).to_have_value("MEMBER10")
        expect(answer).to_have_value("Walnut dust")
