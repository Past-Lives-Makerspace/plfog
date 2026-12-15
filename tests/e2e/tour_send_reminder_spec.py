"""End-to-end: a guide sends the visitor's tour reminder now from an Upcoming tour's menu (#1722).

Gina's visitor Sam booked a tour for later today, too late for the morning run. Gina opens the tour's
"..." menu on Upcoming and presses Send Reminder: Sam gets the reminder, the row comes back with a toast,
and the menu now offers Send Reminder Again, which asks first. ``CAPTURE_1722_DIR=<dir>`` saves the menu
and the confirm, dark, at desktop (1280x800). Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from membership.models import AdminCapability, Member
from tests.e2e.guidance import _DARK_JS, FRAMES, shoot
from tests.membership.factories import MembershipPlanFactory
from tests.tours.factories import TourBookingFactory

GINA_EMAIL = "tour-guide-reminder-gina@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1722_DIR")
GUIDANCE_DIR = os.environ.get("GUIDANCE_1722_DIR")


def _frame(page) -> None:
    """The standard desktop frame, dark, set before a menu opens: resizing closes an open menu."""
    page.set_viewport_size(FRAMES["desktop"])
    page.evaluate(_DARK_JS)


def _capture(page, name: str) -> None:
    """The page as it stands, menus and modals open, when CAPTURE_1722_DIR is set."""
    if CAPTURE_DIR:
        Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(350)
        page.screenshot(path=str(Path(CAPTURE_DIR) / f"1722-{name}-desktop-dark.png"))


def _guidance_shot(page, step: int, target: str | None = None) -> None:
    """Step ``step`` of the fragment's shots, ``target`` ringed in gold, when GUIDANCE_1722_DIR is set."""
    if GUIDANCE_DIR:
        shoot(page, Path(GUIDANCE_DIR) / f"step-{step}.png", target=target)


def _settled(page, selector: str) -> None:
    """Wait for ``selector`` in an htmx swap and for htmx to finish settling it (see tours_upcoming_spec)."""
    page.locator(selector).first.wait_for()
    page.wait_for_function("() => !document.querySelector('.htmx-settling, .htmx-swapping, .htmx-request')")


def _make_guide(email: str, name: str) -> Member:
    MembershipPlanFactory()  # so the user signal provisions the member
    user = User.objects.create_user(username=email, email=email)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save(update_fields=["status", "full_legal_name"])
    member.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
    member.admin_capabilities.create(capability=AdminCapability.Capability.FULL_TOUR_GUIDE)
    return member


def _reminders() -> list:
    return [m for m in mail.outbox if m.subject.startswith("Reminder: your Past Lives tour is")]


def describe_send_reminder():
    def it_reminds_the_visitor_now_and_asks_before_a_second(live_server, page, login_via_code):
        gina = _make_guide(GINA_EMAIL, "Gina Guide")
        starts = timezone.now() + timedelta(hours=3)
        sam = TourBookingFactory(
            guide=gina,
            starts_at=starts,
            ends_at=starts + timedelta(hours=1),
            visitor_name="Sam Rivera",
            visitor_email="sam@example.com",
        )
        row = f'[data-tour-booking="{sam.pk}"]'

        login_via_code(GINA_EMAIL)
        page.goto(f"{live_server.url}{reverse('tours:upcoming')}")
        page.locator(row).wait_for()
        _frame(page)
        page.locator(row).scroll_into_view_if_needed()
        page.locator(f"{row} .pl-row-menu__trigger").click()
        send = page.locator(f'[data-tour-reminder="{sam.pk}"]')
        send.wait_for()
        _capture(page, "menu")
        _guidance_shot(page, 1, "tours.send-reminder")
        send.click()
        page.locator(".plt-toast", has_text="Reminder sent to Sam Rivera.").first.wait_for()
        _settled(page, row)
        (sent,) = _reminders()
        assert sent.to == ["sam@example.com"]

        page.locator(f"{row} .pl-row-menu__trigger").click()
        page.locator(f'[data-tour-reminder-again="{sam.pk}"]').click()
        confirm = page.get_by_role("button", name="Send Again")
        confirm.wait_for()
        assert page.get_by_text("Send the Reminder Again?").is_visible()
        _capture(page, "again-confirm")
        _guidance_shot(page, 2)
        with page.expect_response(lambda response: response.url.endswith(f"/bookings/{sam.pk}/reminder/")):
            confirm.click()
        _settled(page, f"{row} [data-tour-booking-status]")
        assert len(_reminders()) == 2
