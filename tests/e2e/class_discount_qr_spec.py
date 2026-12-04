"""End-to-end: Share & Print's Discount QR picker (#1452).

Picking a code swaps the whole card through htmx (``classes:class_qr_discount``), so the QR's
link, both downloads, the flyer and the Instagram pictures all carry ``?code=``; No discount puts
the plain card back. The select has no ``name`` (the card sits inside the composer's form), and
``hx-vals`` reads its value by id, which only a real browser proves. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import cast

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, expect

from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    DiscountCodeFactory,
    InstructorFactory,
    UserFactory,
)
from classes.models import ClassOffering
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

TEACHER = "discount-qr@example.com"
PICKER = "#qr-discount-code"
LINK = ".pl-qr-share-block .pl-qr-share__link input"
FLYER = ".pl-qr-share__flyer"


@pytest.fixture(autouse=True)
def _settle_before_the_database_is_truncated(page, live_server, transactional_db):
    """Let the browser go quiet before teardown truncates (see class_composer_draft_spec)."""
    yield
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PlaywrightError:
        pass


def _open_live_class(page: Page, live_server, login_via_code) -> ClassOffering:
    MembershipPlanFactory()
    user = UserFactory(username=TEACHER, email=TEACHER)
    instructor = cast(Member, InstructorFactory(user=user, full_legal_name="Nia Code", instructor_slug="nia-code"))
    offering = cast(
        ClassOffering,
        ClassOfferingFactory(
            instructor=instructor, status=ClassOffering.Status.PUBLISHED, title="Lathe Night", slug="lathe-night"
        ),
    )
    start = timezone.now() + timedelta(days=3)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    DiscountCodeFactory(code="LATHE10", discount_pct=10, class_offering=offering)
    login_via_code(TEACHER)
    page.goto(f"{live_server.url}{reverse('classes:teach_class_edit', kwargs={'pk': offering.pk})}")
    expect(page.locator(PICKER)).to_be_visible()
    return offering


@pytest.mark.e2e
def describe_the_discount_qr_picker():
    def it_switches_the_whole_card_to_the_code_and_back(page: Page, live_server, login_via_code):
        offering = _open_live_class(page, live_server, login_via_code)
        flyer = reverse("classes:class_flyer", args=[offering.pk])

        page.select_option(PICKER, "LATHE10")
        expect(page.locator(LINK)).to_have_value(f"{offering.qr_url}?discount_code=LATHE10")
        expect(page.locator(FLYER)).to_have_attribute("href", f"{flyer}?code=LATHE10")
        expect(page.locator("[data-share-image]").first).to_have_attribute(
            "data-share-image", f"{reverse('classes:class_instagram', args=[offering.pk, 'story'])}?code=LATHE10"
        )
        expect(page.locator(PICKER)).to_have_value("LATHE10")

        page.select_option(PICKER, "")
        expect(page.locator(LINK)).to_have_value(offering.qr_url)
        expect(page.locator(FLYER)).to_have_attribute("href", flyer)
