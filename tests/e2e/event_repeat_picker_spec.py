"""End-to-end: the event composer's repeat picker (#1780 part 2).

What a Django-client spec cannot see: the quick picks re-named by htmx as the start is typed,
Alpine opening the Custom builder and showing its weekly or monthly controls, the summary
swapped in as the builder changes (without stealing focus), and the saved event reopening on
the same builder. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import CommunityEvent
from tests.e2e.guide_steps import NEXT, SAVE, open_event_details
from tests.membership.factories import GuildFactory, MembershipPlanFactory

LEAD_EMAIL = "repeat-picker-lead@example.com"
PICK = "#id_repeat"
SUMMARY = "#event-repeat-summary"
BUILDER = "[data-repeat-builder]"


def _seed_lead() -> int:
    MembershipPlanFactory()  # so the user signal provisions the member this then makes a lead
    user = User.objects.create_user(username=LEAD_EMAIL, email=LEAD_EMAIL)
    return GuildFactory(guild_lead=user.member).pk


def _open_picker(page) -> None:
    """Event Details of a new event on December 30 2037, 6 PM; the picker re-draws once the start settles."""
    open_event_details(page, "2037-12-30T18:00", "2037-12-30T20:00")
    page.wait_for_load_state("networkidle")


def describe_the_repeat_picker():
    def it_builds_a_custom_rule_saves_it_and_reopens_on_it(live_server, page, login_via_code):
        guild_pk = _seed_lead()
        login_via_code(LEAD_EMAIL)
        page.goto(live_server.url + reverse("hub_guild_event_add", args=[guild_pk]))
        _open_picker(page)
        page.fill("#id_title", "Woodshop Guild meeting")
        # The quick picks name the start's day: the last Wednesday of December.
        expect(page.locator(f"{PICK} option[value='monthly_last']")).to_have_text("Monthly on the last Wednesday")
        expect(page.locator(f"{PICK} option[value='weekly']")).to_have_text("Weekly on Wednesday")

        page.select_option(PICK, "weekly")
        expect(page.locator(SUMMARY)).to_contain_text("Every week on Wednesday")
        expect(page.locator(BUILDER)).to_be_hidden()

        page.select_option(PICK, "custom")
        expect(page.locator(BUILDER)).to_be_visible()
        page.fill("#id_repeat_interval", "2")
        page.locator("#id_repeat_interval").dispatch_event("change")
        expect(page.locator("#id_repeat_unit option[value='WEEKLY']")).to_have_text("weeks")
        page.locator(".pl-repeat__day", has=page.locator("input[aria-label='Wednesday']")).click()
        page.locator(".pl-repeat__day", has=page.locator("input[aria-label='Monday']")).click()
        page.locator(".pl-repeat__day", has=page.locator("input[aria-label='Thursday']")).click()
        expect(page.locator(SUMMARY)).to_contain_text("Every 2 weeks on Monday and Thursday")
        expect(page.locator(SUMMARY)).to_contain_text("so the series starts Thu, Dec 31.")

        page.locator(NEXT).click()
        page.locator(SAVE).click()
        page.wait_for_url(lambda url: "/reserve/" not in url)
        event = CommunityEvent.objects.get(guild_id=guild_pk)
        assert event.rrule == "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"

        page.goto(live_server.url + reverse("hub_guild_event_edit", args=[guild_pk, event.pk]))
        expect(page.locator(PICK)).to_have_value("custom")
        expect(page.locator(BUILDER)).to_be_visible()
        expect(page.locator("#id_repeat_interval")).to_have_value("2")
        expect(page.locator("input[aria-label='Monday']")).to_be_checked()
        expect(page.locator("input[aria-label='Thursday']")).to_be_checked()
        expect(page.locator(SUMMARY)).to_contain_text("Every 2 weeks on Monday and Thursday")

    def it_switches_to_the_month_controls_and_refuses_a_bad_day(live_server, page, login_via_code):
        guild_pk = _seed_lead()
        login_via_code(LEAD_EMAIL)
        page.goto(live_server.url + reverse("hub_guild_event_add", args=[guild_pk]))
        _open_picker(page)
        expect(page.locator(f"{PICK} option[value='weekly']")).to_have_text("Weekly on Wednesday")
        page.select_option(PICK, "custom")
        page.select_option("#id_repeat_unit", "MONTHLY")
        day = page.locator("input[name='repeat_month_day']")
        expect(day).to_be_visible()
        expect(page.locator(".pl-repeat__days")).to_be_hidden()
        day.fill("15")
        day.dispatch_event("change")
        expect(page.locator(SUMMARY)).to_contain_text("Every month on the 15th")
        expect(page.locator(SUMMARY)).to_contain_text("Dec 30 is not the 15th, so the series starts Fri, Jan 15.")

        page.locator("input[name='repeat_monthly'][value='weekday']").check()
        expect(day).to_be_disabled()
        expect(page.locator(SUMMARY)).to_contain_text("Every month on the last Wednesday")

        page.locator("input[name='repeat_monthly'][value='day']").check()
        day.fill("40")
        day.dispatch_event("change")
        expect(page.locator(SUMMARY)).to_contain_text("Pick a day of the month from 1 to 31.")
