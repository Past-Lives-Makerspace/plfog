"""End-to-end: the guide, "Reserve or Create an Event" (#1952, part 3), walked on a desktop and a phone.

What a Django client cannot see: the steps, the day and the clash message arriving as the time is picked, a taken
room holding the step back and marking it, Back and a refused save keeping what was typed, and the message of a
save surviving the page it lands on. ``CAPTURE_1952P3_DIR=<dir>`` also saves a picture of each step, desktop and
phone, dark and light, and the walkthrough's steps.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from classes.spec.room_uses import a_class, a_room, an_event, at, label, the_day
from core.models import SiteConfiguration
from membership.models import CommunityEvent, Equipment, EquipmentReservation, Guild, Member
from tests.e2e.guidance import shoot
from tests.e2e.guide_steps import BACK, NEXT, SAVE, pick_time
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
)

CAPTURE_DIR = os.environ.get("CAPTURE_1952P3_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
TAKEN = '[data-room-clash="taken"]'


def _capture(page, name: str) -> None:
    """Save ``name`` desktop and phone, dark and light, whole page; nothing may scroll sideways."""
    if not CAPTURE_DIR:
        return
    before = page.viewport_size
    for suffix, size in (("", DESKTOP), ("-phone", PHONE)):
        page.set_viewport_size(size)
        page.evaluate("(open) => { Alpine.$data(document.body).sidebarOpen = open }", size is DESKTOP)
        for theme in ("dark", "light"):
            page.evaluate("(light) => window.__plSetTheme(light)", theme == "light")
            page.evaluate("window.scrollTo(0, 0)")
            page.wait_for_timeout(700)
            path = Path(CAPTURE_DIR) / f"1952-p3-{name}-{theme}{suffix}.png"
            page.screenshot(path=str(path), full_page=True)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (name, suffix)
    page.evaluate("() => window.__plSetTheme(false)")
    page.set_viewport_size(before)
    page.evaluate("(open) => { Alpine.$data(document.body).sidebarOpen = open }", before == DESKTOP)


def _guide(page, step: int, target: str | None) -> None:
    if CAPTURE_DIR and page.viewport_size == DESKTOP:
        shoot(page, Path(CAPTURE_DIR) / "guidance" / f"step-{step}.png", target=target)
        page.evaluate("() => document.querySelectorAll('style[data-guidance-ring]').forEach((s) => s.remove())")


def _member(username: str, name: str) -> Member:
    email = f"{username}@example.com"
    member = User.objects.create_user(username=email, email=email).member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save()
    member.sync_user_permissions()
    return member


@pytest.fixture
def world(db):
    """A guild whose staffer manages its room, a class on that room, and a member who may reserve the Common Area."""
    MembershipPlanFactory()
    # As production has it: guild staff add events to their own guilds, and nobody proposes one.
    config = SiteConfiguration.load()
    config.member_event_policy = SiteConfiguration.MemberEventPolicy.DISABLED
    config.save()
    guild = GuildFactory(name="Visual Arts Guild", slug="visual-arts-guild")
    studio = LocationFactory(name="Visual Arts", guild=guild)
    common = LocationFactory(name="Common Area")
    GuildStaffMembershipFactory(guild=guild, member=_member("keeper", "Jordan Placeholder"))
    _member("plover", "Robin Sample")
    a_room(studio, name="Visual Arts", guild=guild, who_can_reserve=Equipment.ReserveAccess.OWNING_GUILD)
    a_room(common, name="Common Area", guild=GuildFactory(name="Events Guild"))
    EquipmentFactory(name="Etching Press", guild=guild)
    a_class(studio, at(19), at(21))
    an_event(studio, at(12), at(14), title="Open Studio", space_open=True, guild=guild)
    return guild


@pytest.fixture(params=[DESKTOP, PHONE], ids=["desktop", "phone"])
def sized(request, page):
    page.set_viewport_size(request.param)
    return page


def _pick_time(page, start: str, end: str) -> None:
    pick_time(page, f"{the_day()}T{start}", f"{the_day()}T{end}")


def _step_error(page, step: int):
    return page.locator(f'[data-step-tab="{step}"][aria-invalid="true"]')


def describe_the_guide():
    def it_creates_an_event(live_server, sized, login_via_code, world: Guild):
        page = sized
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_community_calendar"))
        _capture(page, "calendar")
        page.get_by_role("link", name="Reserve or Create an Event").click()
        expect(page.get_by_role("heading", name="Reserve or Create an Event")).to_be_visible()

        # Nothing picked: the step says so and stays.
        page.locator(NEXT).click()
        expect(page.locator('[data-composer-step="1"]')).to_contain_text("This field is required.")
        page.locator('input[name="what"][value="event"]').check()
        page.locator('input[name="google_calendar_target"][value="member"]').check()
        expect(page.locator(NEXT)).to_have_text("Next: Where and When")
        _capture(page, "start")
        _guide(page, 1, "reservations.what")
        page.locator(NEXT).click()

        page.locator("#id_area").select_option(label="Visual Arts (Visual Arts Guild)")
        _pick_time(page, "18:00", "21:00")
        day = page.locator("[data-reserve-day]")
        expect(day).to_contain_text("Open Studio · Open to others")
        expect(day).to_contain_text("7:00 PM to 9:00 PMFigure Drawing · Class")
        expect(page.locator(TAKEN)).to_contain_text("Visual Arts is taken from 7:00 PM to 9:00 PM.")
        _capture(page, "taken")
        page.locator(TAKEN).evaluate("(panel) => panel.scrollIntoView({ block: 'end' })")
        _guide(page, 2, "reservations.when")
        page.locator(NEXT).click()
        expect(_step_error(page, 2)).to_have_count(1)
        expect(page.locator("#id_area")).to_be_visible()

        # Another time clears the message and the mark, and the step lets go.
        page.locator("#reserve-start").select_option("16:00")
        page.locator("#reserve-end").select_option("18:00")
        expect(page.locator(TAKEN)).to_have_count(0)
        expect(_step_error(page, 2)).to_have_count(0)
        _capture(page, "where")
        page.locator(NEXT).click()

        page.locator("#id_title").fill("Visual Arts Guild Meeting")
        page.locator("#id_repeat").select_option("weekly")
        expect(page.locator("#event-repeat-summary")).to_contain_text("Every week")
        expect(page.locator("#event-send-toggles")).to_contain_text("before each date")
        page.wait_for_timeout(100)  # htmx wires the swapped in toggles a moment after they show
        page.locator("#id_repeat").select_option("none")
        expect(page.locator("#event-send-toggles")).not_to_contain_text("before each date")
        page.wait_for_timeout(100)
        page.locator(".pl-toggle-row", has_text="Remind 1d").locator(".pl-toggle").click()
        expect(page.locator("#event-send-toggles")).to_contain_text("1 day before it starts:")
        _capture(page, "details")
        _guide(page, 3, None)
        # Back and on again keeps it all.
        page.locator(BACK).click()
        expect(page.locator("#reserve-start")).to_have_value("16:00")
        page.locator(NEXT).click()
        expect(page.locator("#id_title")).to_have_value("Visual Arts Guild Meeting")
        page.locator(NEXT).click()

        review = page.locator('[data-composer-step="4"]')
        expect(review).to_contain_text("Visual Arts Guild Meeting")
        expect(review).to_contain_text(f"{label()}, 4:00 PM to 6:00 PM")
        expect(review).to_contain_text("Closed to others")
        expect(review).to_contain_text("Members")
        expect(review).to_contain_text("1 day before")
        expect(page.locator(SAVE)).to_have_text("Reserve and Announce")
        assert not CommunityEvent.objects.filter(title="Visual Arts Guild Meeting").exists()
        _capture(page, "review-event")
        _guide(page, 4, "reservations.review")
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("Event saved.")
        expect(page).to_have_url(f"{live_server.url}{reverse('hub_guild_edit', args=[world.pk])}?tab=events")
        event = CommunityEvent.objects.get(title="Visual Arts Guild Meeting")
        assert (event.guild, event.starts_at, event.ends_at) == (world, at(16), at(18))
        assert event.remind_1d and event.google_calendar_target == CommunityEvent.GoogleCalendarTarget.MEMBER

    def it_reserves_a_room(live_server, sized, login_via_code, world: Guild):
        page = sized
        login_via_code("plover@example.com")
        page.goto(live_server.url + reverse("hub_equipment_index"))
        _capture(page, "reservations")
        page.get_by_role("link", name="Reserve or Create an Event").click()
        page.locator('input[name="what"][value="room"]').check()
        page.locator(NEXT).click()
        # The one room they may reserve is picked for them.
        expect(page.locator("#id_item")).to_have_value(str(Equipment.objects.get(name="Common Area").pk))
        _pick_time(page, "18:00", "22:30")
        expect(page.locator(TAKEN)).to_contain_text("outside this equipment's open hours")
        page.locator("#reserve-end").select_option("21:00")
        expect(page.locator(TAKEN)).to_have_count(0)
        expect(page.locator("[data-reserve-day]")).to_contain_text("8:00 AM to 10:00 PM")
        _capture(page, "where-room")
        page.locator(NEXT).click()
        expect(page.locator('[data-step-tab="4"]')).to_contain_text("3. Review")
        # Saving with nothing said about it is refused in the browser, and Enter in the box saves.
        page.locator(SAVE).click()
        expect(page.locator('[data-composer-step="4"]')).to_contain_text("This field is required.")
        expect(_step_error(page, 4)).to_have_count(1)
        page.locator("#id_purpose").fill("Zine Table")
        expect(_step_error(page, 4)).to_have_count(0)
        _capture(page, "review-reservation")
        page.locator("#id_purpose").press("Enter")
        expect(page.locator(".plt-toast")).to_contain_text("Common Area is reserved for Zine Table.")
        expect(page).to_have_url(re.compile(rf"/reservations/[\w-]+/\?day={the_day()}$"))
        held = EquipmentReservation.objects.get(purpose="Zine Table")
        assert (held.starts_at, held.ends_at, held.space_open) == (at(18), at(21), False)

    def it_comes_back_on_the_refused_step_with_everything_typed(live_server, page, login_via_code, world: Guild):
        login_via_code("keeper@example.com")
        page.set_viewport_size(DESKTOP)
        page.goto(live_server.url + reverse("hub_reserve") + "?what=event")
        page.locator(NEXT).click()
        page.locator("#id_area").select_option(label="Visual Arts (Visual Arts Guild)")
        _pick_time(page, "15:00", "16:00")
        page.locator(NEXT).click()
        page.locator("#id_title").fill("Ink Social")
        page.locator(".ql-editor").first.fill("Bring paper.")
        page.locator(NEXT).click()
        expect(page.locator(SAVE)).to_be_visible()
        # Somebody takes the room while Review is open.
        an_event(world.locations.get(), at(15), at(17), title="Glass Night")
        page.locator(SAVE).click()
        expect(_step_error(page, 2)).to_have_count(1)
        expect(page.locator(TAKEN)).to_contain_text("Visual Arts is taken from 3:00 PM to 5:00 PM.")
        expect(page.locator("#reserve-start")).to_have_value("15:00")
        _capture(page, "refused")
        page.locator("#reserve-start").select_option("09:00")
        page.locator("#reserve-end").select_option("10:00")
        expect(page.locator(TAKEN)).to_have_count(0)
        page.locator(NEXT).click()
        expect(page.locator("#id_title")).to_have_value("Ink Social")
        expect(page.locator(".ql-editor").first).to_contain_text("Bring paper.")
        page.locator(NEXT).click()
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("Event saved.")
        assert "Bring paper." in CommunityEvent.objects.get(title="Ink Social").description

    def it_sends_a_later_date_that_clashes_back_to_where_and_when(live_server, page, login_via_code, world: Guild):
        a_class(world.locations.get(), at(9, plus=7), at(11, plus=7), title="Linocut")
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_reserve") + "?what=event")
        page.locator(NEXT).click()
        page.locator("#id_area").select_option(label="Visual Arts (Visual Arts Guild)")
        _pick_time(page, "09:00", "10:00")
        page.locator(NEXT).click()
        page.locator("#id_title").fill("Ink Social")
        page.locator("#id_repeat").select_option("weekly")
        page.locator(NEXT).click()
        expect(page.locator(TAKEN)).to_contain_text("Visual Arts is taken on 1 date of this event.")
        expect(_step_error(page, 2)).to_have_count(1)

    def it_opens_a_tools_own_page_on_the_day(live_server, page, login_via_code, world: Guild):
        login_via_code("plover@example.com")
        page.goto(live_server.url + reverse("hub_reserve") + "?what=tool")
        page.locator(NEXT).click()
        page.locator("#id_tool").select_option(label="Etching Press")
        page.locator("#reserve-day").fill(timezone.localdate().isoformat())
        expect(page.locator(NEXT)).to_have_text("Open Etching Press")
        page.locator(NEXT).click()
        press = Equipment.objects.get(name="Etching Press")
        expect(page).to_have_url(
            f"{live_server.url}{reverse('hub_equipment_detail', args=[press.slug])}?day={timezone.localdate()}"
        )

    def it_reviews_the_date_a_series_really_starts(live_server, page, login_via_code, world: Guild):
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_reserve") + "?what=event&step=where")
        page.locator("#id_area").select_option(label="Somewhere Else")
        _pick_time(page, "18:00", "20:00")
        page.locator(NEXT).click()
        page.locator("#id_title").fill("Night Pour")
        page.locator("#id_repeat").select_option("custom")
        page.locator('select[name="repeat_unit"]').select_option("WEEKLY")
        days = page.locator('input[name="repeat_days"]')
        days.nth(the_day(1).weekday()).check(force=True)
        days.nth(the_day().weekday()).uncheck(force=True)
        expect(page.locator("#event-repeat-summary")).to_contain_text("so the series starts")
        page.locator(NEXT).click()
        expect(page.locator('[data-composer-step="4"]')).to_contain_text(f"{label(1)}, 6:00 PM to 8:00 PM")
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("Event saved.")
        assert CommunityEvent.objects.get(title="Night Pour").starts_at == at(18, plus=1)

    def it_takes_an_event_that_ends_on_another_day(live_server, page, login_via_code, world: Guild):
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_reserve") + "?what=event&step=where")
        page.locator("#id_area").select_option(label="Somewhere Else")
        _pick_time(page, "21:00", "01:00")
        page.locator(NEXT).click()
        # The day is the same one until somebody says otherwise.
        expect(page.locator('[data-composer-step="2"]')).to_contain_text("End time must be after the start.")
        page.locator(".pl-reserve__later .pl-toggle").click()
        page.locator("#reserve-end-day").fill(the_day(1).isoformat())
        page.locator(NEXT).click()
        page.locator("#id_title").fill("Night Pour")
        page.locator(NEXT).click()
        expect(page.locator('[data-composer-step="4"]')).to_contain_text(f"{label()}, 9:00 PM to {label(1)}, 1:00 AM")
        expect(page.locator(SAVE)).to_have_text("Save and Announce")
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("Event saved.")
        event = CommunityEvent.objects.get(title="Night Pour")
        assert (event.starts_at, event.ends_at, event.area) == (at(21), at(1, plus=1), None)
