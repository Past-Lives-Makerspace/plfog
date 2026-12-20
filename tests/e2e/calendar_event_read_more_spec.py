"""A calendar event's Read More fold in a real browser (#1759).

A Google feed event has no link to open, so a description longer than the old 120 character cut
shows whole inside a fold with a Read More toggle. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership.models import CalendarEvent
from tests.membership.factories import MembershipPlanFactory

TITLE = "Zq Open Studio Night"
LONG_DESCRIPTION = "Zq bring your own gloves, glasses and a project to share with the room. " * 6 + "Zq last line."
CALENDAR_READY = "() => !!(document.querySelector('.pl-calendar-page') || {})._x_dataStack"


def _open(page: Any, live_server: Any, login_via_code: Any, *, width: int) -> Any:
    MembershipPlanFactory()
    # Noon today: the calendar opens on this week (Monday to Sunday), so "tomorrow" fell off the
    # page every Sunday.
    start = timezone.localtime().replace(hour=12, minute=0, second=0, microsecond=0)
    CalendarEvent.objects.create(
        guild=None,
        source="general",
        uid="zq-read-more",
        title=TITLE,
        description=LONG_DESCRIPTION,
        url="",
        start_dt=start,
        end_dt=start + timedelta(hours=2),
        fetched_at=timezone.now(),
    )
    login_via_code("calendar-read-more@example.com")
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{live_server.url}{reverse('hub_community_calendar')}")
    page.wait_for_function(CALENDAR_READY)
    # The calendar opens on this Monday to Sunday week, so on a Sunday tomorrow is next week's.
    if timezone.localdate(start).isocalendar()[:2] != timezone.localdate().isocalendar()[:2]:
        page.get_by_role("button", name="Next week").click()
    return page.locator(".pl-calendar-list__item:visible", has_text=TITLE).first


def _overflows(item: Any) -> bool:
    return item.locator("[data-event-desc]").evaluate("el => el.scrollHeight > el.clientHeight + 1")


def describe_calendar_event_read_more():
    def it_folds_a_long_feed_description_and_opens_it_whole(live_server, page, login_via_code):
        item = _open(page, live_server, login_via_code, width=390)
        more = item.locator("[data-event-desc-more]")

        expect(more).to_have_text("Read More")
        expect(item.locator("[data-event-desc]")).to_contain_text("Zq last line.")
        assert _overflows(item)

        more.click()

        expect(more).to_have_text("Show Less")
        expect(more).to_have_attribute("aria-expanded", "true")
        assert not _overflows(item)

        more.click()

        expect(more).to_have_text("Read More")
        expect(more).to_have_attribute("aria-expanded", "false")
        assert _overflows(item)

    def it_ties_the_toggle_to_its_own_description(live_server, page, login_via_code):
        item = _open(page, live_server, login_via_code, width=1280)

        controls = item.locator("[data-event-desc-more]").get_attribute("aria-controls")

        assert controls
        assert item.locator("[data-event-desc]").get_attribute("id") == controls
        assert page.locator(f"[id='{controls}']").count() == 1
