"""End-to-end: the Calendar tab's Whose and What chips filter together (#512 part 2).

An item shows only while its guild's chip and its kind's chip are both on, and the
toggles saved before the split reset once. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

MEMBER_EMAIL = "calendar-chip-groups@example.com"
CALENDAR_READY = "() => !!(document.querySelector('.pl-calendar-page') || {})._x_dataStack"


def _seed(name: str) -> Any:
    """A guild with one event tomorrow and one class session the day after."""
    guild = GuildFactory(name=name, calendar_url="")
    start = timezone.now() + timedelta(days=1)
    CommunityEventFactory(guild=guild, title=f"{name} Social", starts_at=start, ends_at=start + timedelta(hours=2))
    offering = ClassOfferingFactory(
        category=CategoryFactory(guild=guild), status=ClassOffering.Status.PUBLISHED, title=f"{name} Class"
    )
    session_start = start + timedelta(days=1)
    ClassSessionFactory(class_offering=offering, starts_at=session_start, ends_at=session_start + timedelta(hours=2))
    return guild


def describe_the_calendar_chip_groups():
    def it_filters_by_whose_and_what_together(live_server, page, login_via_code):
        MembershipPlanFactory()
        _seed("Printmaking")
        _seed("Ceramics")

        login_via_code(MEMBER_EMAIL)
        # A toggle saved under the old one-key chips must not carry over.
        page.goto(f"{live_server.url}{reverse('hub_community_calendar')}")
        page.evaluate("localStorage.setItem('calFiltersOff', JSON.stringify(['community', 'classes']))")
        page.reload()
        page.wait_for_function(CALENDAR_READY)
        assert page.evaluate("localStorage.getItem('calFiltersOff')") is None
        page.get_by_role("button", name="Month", exact=True).click()

        def chip(title: str) -> Any:
            return page.locator(".pl-calendar-grid--month .pl-calendar-grid__chip", has_text=title)

        for title in ("Printmaking Social", "Printmaking Class", "Ceramics Social", "Ceramics Class"):
            expect(chip(title)).to_be_visible()

        # Whose: Printmaking's chip takes its own event with its class.
        whose = page.get_by_role("group", name="Whose")
        whose.get_by_role("button", name="Printmaking").click()
        expect(chip("Printmaking Social")).to_be_hidden()
        expect(chip("Printmaking Class")).to_be_hidden()
        expect(chip("Ceramics Social")).to_be_visible()
        expect(chip("Ceramics Class")).to_be_visible()

        # What: Classes off hides Ceramics' class and keeps its event.
        page.get_by_role("group", name="What").get_by_role("button", name="Classes", exact=True).click()
        expect(chip("Ceramics Class")).to_be_hidden()
        expect(chip("Ceramics Social")).to_be_visible()

        # Printmaking back on: its event shows, its class stays off with Classes.
        whose.get_by_role("button", name="Printmaking").click()
        expect(chip("Printmaking Social")).to_be_visible()
        expect(chip("Printmaking Class")).to_be_hidden()

        assert page.evaluate("JSON.parse(localStorage.getItem('calChipsOff'))") == ["class"]
