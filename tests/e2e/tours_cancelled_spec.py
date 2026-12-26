"""End-to-end: a guide marks a late visitor from Upcoming and reads the Cancelled tab (#1885).

``CAPTURE_1885_DIR=<dir>`` also saves dark and light pictures at desktop and phone widths, and the two
What's New shots. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from membership.models import AdminCapability, Member, PermissionSetup
from tests.e2e.guidance import shoot
from tests.membership.factories import MembershipPlanFactory
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking

GUIDE_EMAIL = "tour-guide-late@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1885_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
Reason = TourBooking.CancelReason


def _frame(page, size: dict[str, int]) -> None:
    page.set_viewport_size(size)
    page.evaluate("(open) => { Alpine.$data(document.body).sidebarOpen = open; }", size is DESKTOP)
    page.wait_for_timeout(300)


def _capture(page, name: str) -> None:
    if not CAPTURE_DIR:
        return
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    for size_name, size in (("desktop", DESKTOP), ("phone", PHONE)):
        _frame(page, size)
        for theme in ("dark", "light"):
            page.evaluate("(light) => window.__plSetTheme(light)", theme == "light")
            page.wait_for_timeout(400)
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"{name}-{size_name}-{theme}.png"), full_page=True)
    page.evaluate("() => window.__plSetTheme(false)")
    _frame(page, DESKTOP)


def _no_sideways_scroll(page) -> None:
    _frame(page, PHONE)
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
    _frame(page, DESKTOP)


def _make_guide() -> Member:
    MembershipPlanFactory()  # so the user signal provisions the member
    member = User.objects.create_user(username=GUIDE_EMAIL, email=GUIDE_EMAIL).member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Gina Guide"
    member.save(update_fields=["status", "full_legal_name"])
    for capability in (AdminCapability.Capability.TOUR_GUIDE, AdminCapability.Capability.FULL_TOUR_GUIDE):
        member.admin_capabilities.create(capability=capability)
        # Get Set Up fills the first screen; hidden, the table is what the pictures show.
        PermissionSetup.objects.update_or_create(
            member=member, permission=capability, defaults={"hidden_at": timezone.now()}
        )
    return member


def describe_a_late_visitor():
    def it_is_marked_from_upcoming_and_cancelled_tours_have_a_tab(live_server, page, login_via_code):
        guide = _make_guide()
        now = timezone.now()

        def tour(name: str, starts, **kwargs) -> TourBooking:  # noqa: ANN001, ANN003
            return TourBookingFactory(
                guide=guide,
                starts_at=starts,
                ends_at=starts + timedelta(hours=1),
                visitor_name=name,
                visitor_email=f"{name.split()[0].lower()}@example.com",
                **kwargs,
            )

        late = tour("Sam Rivera", now - timedelta(minutes=10))
        tour("Lee Park", now + timedelta(days=2))
        for days, name, reason, by in (
            (1, "Ada Finch", Reason.LAPSED, None),
            (2, "Kit Moran", Reason.VISITOR, None),
            (4, "Noa Reyes", Reason.DECLINED, guide.user),
            (6, "Wes Tolan", Reason.STAFF, guide.user),
        ):
            tour(
                name,
                now + timedelta(days=3 - days),
                status=TourBooking.Status.CANCELLED,
                cancel_reason=reason,
                cancelled_by=by,
                cancelled_at=now - timedelta(days=days),
            )

        login_via_code(GUIDE_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('tours:upcoming')}")
        row = page.locator(f'[data-tour-booking="{late.pk}"]')
        row.locator("[data-tour-mark-hint]").wait_for()
        _capture(page, "upcoming-started")
        _no_sideways_scroll(page)

        row.locator(".pl-row-menu__trigger").click()
        mark = row.locator('[data-tour-mark="attended"]')
        mark.wait_for(state="visible")
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-1.png", target="tours.mark-attended")
            if not mark.is_visible():  # taking the picture may dismiss the menu
                row.locator(".pl-row-menu__trigger").click()
        mark.click()
        page.locator(".plt-msg", has_text="Sam Rivera marked attended.").first.wait_for()
        row.locator('[data-tour-booking-status="attended"]').wait_for()
        late.refresh_from_db()
        assert late.status == TourBooking.Status.ATTENDED
        _capture(page, "upcoming-marked")

        page.locator('nav.pl-tabs [data-tours-tab="cancelled"]').click()
        page.wait_for_url(f"**{reverse('tours:cancelled')}")
        page.locator('[data-tours-list="cancelled"] [data-tour-cancelled-label]').first.wait_for()
        assert page.locator("[data-tour-cancelled-label]").count() == 4
        _no_sideways_scroll(page)
        _capture(page, "cancelled")
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-2.png", target="tours.cancelled")
