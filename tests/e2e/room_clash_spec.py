"""End-to-end: a taken Location shows as it is picked, and a refused save keeps what was typed (#1952, part 2).

An instructor building a class and a guild's staffer moving an event see the panel under Location without
saving; the staffer's refused save comes back with the new title still there; the room's schedule shows the
class. ``CAPTURE_1952_DIR=<dir>`` also saves a picture of each, desktop and phone, dark and light, and the
walkthrough's steps.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from classes.factories import CategoryFactory
from membership.models import CommunityEvent, Member
from tests.e2e.guidance import shoot
from tests.e2e.guide_steps import NEXT, SAVE, pick_time
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, LocationFactory, MembershipPlanFactory
from classes.spec.room_uses import a_class, a_room, an_event, at, the_day

CAPTURE_DIR = os.environ.get("CAPTURE_1952_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}


def _capture(page, name: str, target: str) -> None:
    """Save ``name`` desktop and phone, dark and light, with ``target`` in the middle; nothing may scroll sideways."""
    if not CAPTURE_DIR:
        return
    for suffix, size in (("", DESKTOP), ("-phone", PHONE)):
        page.set_viewport_size(size)
        page.evaluate("(open) => { Alpine.$data(document.body).sidebarOpen = open }", size is DESKTOP)
        for theme in ("dark", "light"):
            page.evaluate("(light) => window.__plSetTheme(light)", theme == "light")
            page.wait_for_timeout(600)
            page.locator(target).first.evaluate("(element) => element.scrollIntoView({ block: 'center' })")
            page.wait_for_timeout(700)  # a shot taken mid scroll draws the page's fixed bars off their place
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"{name}-{theme}{suffix}.png"))
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (name, suffix)
    page.evaluate("() => window.__plSetTheme(false)")
    page.set_viewport_size(DESKTOP)
    page.evaluate("() => { Alpine.$data(document.body).sidebarOpen = true }")


def _guide(page, step: int, target: str) -> None:
    if CAPTURE_DIR:
        page.locator("[data-room-clash]").evaluate("(element) => element.scrollIntoView({ block: 'center' })")
        page.wait_for_timeout(700)
        shoot(page, Path(CAPTURE_DIR) / "guidance" / f"step-{step}.png", target=target)
        page.evaluate("() => document.querySelectorAll('style[data-guidance-ring]').forEach((s) => s.remove())")


def _member(username: str, name: str) -> Member:
    user = User.objects.create_user(username=f"{username}@example.com", email=f"{username}@example.com")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.instructor_slug = username
    member.instructor_oriented_at = timezone.now()
    member.save()
    member.sync_user_permissions()
    return member


@pytest.fixture
def world(db):
    MembershipPlanFactory()
    guild = GuildFactory(name="Visual Arts Guild", slug="visual-arts-guild")
    studio = LocationFactory(name="Visual Arts", guild=guild)
    common = LocationFactory(name="Common Area")
    keeper = _member("keeper", "Jordan Placeholder")
    GuildStaffMembershipFactory(guild=guild, member=keeper)
    a_class(studio, at(19), at(21))
    an_event(common, at(17, plus=7), at(19, plus=7), title="Small Business Coworking", space_open=True, guild=guild)
    return {"guild": guild, "studio": studio, "common": common, "keeper": keeper}


def describe_a_staffers_event():
    def it_says_the_location_is_taken_and_keeps_what_was_typed(live_server, page, login_via_code, world):
        event = an_event(world["studio"], at(10), at(12), title="Ink Social", guild=world["guild"])
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_guild_event_edit", args=[world["guild"].pk, event.pk]))
        page.locator("#id_title").fill("Ink Social, Evening")
        page.locator("#id_ends_at").fill(f"{at(21):%Y-%m-%dT%H:%M}")
        page.locator("#id_starts_at").fill(f"{at(18):%Y-%m-%dT%H:%M}")
        page.locator("#id_starts_at").dispatch_event("change")
        taken = page.locator('[data-room-clash="taken"]')
        expect(taken).to_contain_text("Visual Arts is taken from 7:00 PM to 9:00 PM.")
        expect(taken).to_contain_text("Figure Drawing")
        _capture(page, "event-edit-taken", "[data-room-clash]")
        _guide(page, 1, "calendar.event-location")
        page.locator("#event-save").click()
        expect(page.locator("[data-form-errors]")).to_contain_text("Visual Arts is taken")
        expect(page.locator("#id_title")).to_have_value("Ink Social, Evening")
        event.refresh_from_db()
        assert event.starts_at == at(10)
        # A free time clears the panel, with no save.
        page.locator("#id_ends_at").fill(f"{at(18, 30):%Y-%m-%dT%H:%M}")
        page.locator("#id_ends_at").dispatch_event("change")
        expect(page.locator("[data-room-clash]")).to_have_count(0)

    def it_warns_on_a_new_event_and_still_saves_it(live_server, page, login_via_code, world):
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_guild_event_add", args=[world["guild"].pk]))
        page.locator(NEXT).click()
        pick_time(page, f"{at(18, plus=7):%Y-%m-%dT%H:%M}", f"{at(20, plus=7):%Y-%m-%dT%H:%M}")
        page.locator("#id_area").select_option(str(world["common"].pk))
        expect(page.locator('[data-room-clash="open"]')).to_contain_text("You would share the Common Area")
        _capture(page, "event-new-open", "[data-room-clash]")
        page.locator(NEXT).click()
        page.locator("#id_title").fill("Zine Table")
        page.locator(NEXT).click()
        page.locator(SAVE).click()
        expect(page).to_have_url(f"{live_server.url}{reverse('hub_guild_edit', args=[world['guild'].pk])}?tab=events")
        assert CommunityEvent.objects.filter(title="Zine Table", area=world["common"]).exists()


def describe_an_instructors_class():
    def it_counts_the_dates_that_are_taken_as_they_are_added(live_server, page, login_via_code, world):
        CategoryFactory(name="Visual Arts", guild=world["guild"])
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("classes:teach_class_create") + "?step=3")
        for plus in (0, 7, 14):
            page.locator("#session-add-date").fill(the_day(plus).isoformat())
            page.locator("#session-add-time").select_option("18:00")
            page.locator("#session-add-duration").select_option("3")
            page.get_by_role("button", name="Add", exact=True).first.click()
        page.locator("#id_area").select_option(str(world["studio"].pk))
        taken = page.locator('[data-room-clash="taken"]')
        expect(taken).to_contain_text("Visual Arts is taken on 1 of your 3 dates.")
        expect(taken).to_contain_text("You can still save a draft.")
        _capture(page, "class-taken", "[data-room-clash]")
        _guide(page, 2, "classes.location")
        page.locator("#id_area").select_option(str(world["common"].pk))
        shared = page.locator('[data-room-clash="open"]')
        expect(shared).to_contain_text("You would share the Common Area on 1 of your 3 dates.")
        _capture(page, "class-open", "[data-room-clash]")
        _guide(page, 3, "classes.location")
        # Taking the shared date off clears it, with nothing saved.
        page.locator(".session-cal__list-remove").nth(1).click()
        expect(page.locator("[data-room-clash]")).to_have_count(0)


def describe_a_rooms_schedule():
    def it_shows_the_class_as_taken(live_server, page, login_via_code, world):
        room = a_room(world["studio"], name="Visual Arts Studio", guild=world["guild"])
        an_event(world["studio"], at(12), at(14), title="Open Studio", space_open=True, guild=world["guild"])
        week = (the_day() - timezone.localdate()).days // 7
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_equipment_detail", args=[room.slug]))
        page.evaluate(
            "(url) => htmx.ajax('GET', url, { target: '#equipment-schedule', swap: 'outerHTML' })",
            f"{reverse('hub_equipment_schedule', args=[room.slug])}?day={the_day().isoformat()}&week={week}",
        )
        expect(page.locator("[data-room-slot]")).to_contain_text("Figure Drawing · Class")
        expect(page.locator("[data-room-shared]")).to_contain_text("Open Studio")
        _capture(page, "room-schedule", "[data-room-slot]")
