"""End-to-end: the Bookings tab's Add a Member window (#1893) in a real browser.

A guild lead opens it, searches the list by name and by email, switches between Someone on File and
Someone New, sees a bad email's problem beside its field with what they typed kept, then books a
visitor whose row says "Not a member". At 390px the window fits with no sideways scroll. Waits are on
what the page shows. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Locator, expect

from membership.models import Member, OrientationBooking, OrientationSlot
from tests.membership.factories import (
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

LEAD_EMAIL = "add-nonmember-lead@example.com"
NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"


def _world(login_via_code: Any) -> OrientationSlot:
    MembershipPlanFactory()
    login_via_code(LEAD_EMAIL)
    lead = get_user_model().objects.get(username=LEAD_EMAIL).member
    guild = GuildFactory(name="Visiting Woodshop", guild_lead=lead)
    starts = timezone.now() + timedelta(days=2)
    for name in ("Fia Filed", "Otto Onfile"):
        MemberFactory(
            full_legal_name=name, _pre_signup_email=f"{name.split()[0].lower()}@example.com", show_in_directory=True
        )
    return OrientationSlotFactory(
        guild=guild,
        orientation_type=OrientationTypeFactory(guild=guild, name="Bench Basics"),
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
    )


def _open(live_server: Any, page: Any) -> Locator:
    page.goto(f"{live_server.url}{reverse('hub_orientations')}?view=bookings")
    page.locator("[data-bookings-add-member]").click()
    window = page.get_by_role("dialog").filter(has_text="Add a Member")
    expect(window).to_be_visible()
    return window


def describe_add_a_member():
    def it_adds_someone_new_after_a_bad_email_and_shows_their_badge(live_server, page, login_via_code):
        slot = _world(login_via_code)
        window = _open(live_server, page)
        expect(window.get_by_label("Person")).to_be_visible()
        expect(window.get_by_label("Email")).to_be_hidden()

        window.get_by_role("button", name="Someone New").click()
        expect(window.get_by_label("Person")).to_be_hidden()
        window.get_by_label("Name").fill("Nia Newcomer")
        window.get_by_label("Email").fill("nia at example")
        window.get_by_label("Slot").select_option(str(slot.pk))
        window.get_by_role("button", name="Add to Orientation").click()

        expect(window.get_by_text("Enter a valid email address.")).to_be_visible()
        expect(window.get_by_label("Name")).to_have_value("Nia Newcomer")
        expect(window.get_by_label("Email")).to_have_value("nia at example")
        expect(window.get_by_label("Slot")).to_have_value(str(slot.pk))
        expect(window.get_by_role("button", name="Someone New")).to_have_attribute("aria-pressed", "true")
        assert not OrientationBooking.objects.exists()

        window.get_by_label("Email").fill("nia@example.com")
        window.get_by_role("button", name="Add to Orientation").click()

        row = page.locator("[data-booking-row]").filter(has_text="Nia Newcomer")
        expect(row.locator("[data-booking-nonmember]")).to_have_text("Not a member")
        expect(page.locator("#plt-container").get_by_text("Added Nia Newcomer. We emailed them.")).to_be_visible()
        assert OrientationBooking.objects.get().member.status == Member.Status.GUEST

    def it_finds_someone_on_file_by_email_and_books_them_at_phone_width(live_server, page, login_via_code):
        page.set_viewport_size({"width": 390, "height": 844})
        slot = _world(login_via_code)
        window = _open(live_server, page)
        page.wait_for_function(NO_SIDEWAYS_SCROLL)

        window.get_by_role("button", name="Someone New").click()
        window.get_by_role("button", name="Someone on File").click()
        window.get_by_label("Person").fill("otto@")
        expect(window.get_by_role("option", name="Fia Filed")).to_be_hidden()
        window.get_by_role("option", name="Otto Onfile").click()
        expect(window.get_by_label("Person")).to_have_value("Otto Onfile")
        window.get_by_label("Slot").select_option(str(slot.pk))
        window.get_by_role("button", name="Add to Orientation").click()

        row = page.locator("[data-booking-row]").filter(has_text="Otto Onfile")
        expect(row).to_be_visible()
        expect(row.locator("[data-booking-nonmember]")).to_have_count(0)
        page.wait_for_function(NO_SIDEWAYS_SCROLL)
