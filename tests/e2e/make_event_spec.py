"""End-to-end: Make It an Event (#1952, part 4), from a reservation already made and from the guide's own Review.

What a Django client cannot see: the button opening Event Details filled in, the live check leaving that reservation
out, the line on Review that says what becomes of it, and a room picked but not saved turning into an event.
``CAPTURE_1952P4_DIR=<dir>`` also saves a picture of each screen, desktop and phone, dark and light, and the
walkthrough's steps.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from classes.spec.room_uses import a_booking, a_room, at, label, the_day
from core.models import SiteConfiguration
from membership.models import CommunityEvent, Equipment, EquipmentReservation, Member
from tests.e2e.guidance import shoot
from tests.e2e.guide_steps import BACK, NEXT, SAVE, pick_time
from tests.membership.factories import (
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
)

CAPTURE_DIR = os.environ.get("CAPTURE_1952P4_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
TAKEN = '[data-room-clash="taken"]'
MAKE = "[data-make-event]:visible"


def _capture(page, name: str, *, to: str = "") -> None:
    """Save ``name`` desktop and phone, dark and light, one screen each with ``to`` in view; nothing may scroll sideways."""
    if not CAPTURE_DIR:
        return
    before = page.viewport_size
    for suffix, size in (("", DESKTOP), ("-phone", PHONE)):
        page.set_viewport_size(size)
        page.evaluate("(open) => { Alpine.$data(document.body).sidebarOpen = open }", size is DESKTOP)
        for theme in ("dark", "light"):
            page.evaluate("(light) => window.__plSetTheme(light)", theme == "light")
            page.evaluate("window.scrollTo(0, 0)")
            if to:
                page.locator(to).first.evaluate("(el) => el.scrollIntoView({ block: 'center' })")
            page.wait_for_timeout(700)
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"1952-p4-{name}-{theme}{suffix}.png"))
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
    member.status, member.full_legal_name = Member.Status.ACTIVE, name
    member.save()
    member.sync_user_permissions()
    return member


def _policy(policy: str) -> None:
    config = SiteConfiguration.load()
    config.member_event_policy = policy
    config.save()


@pytest.fixture
def keeper(db) -> Member:
    """On the staff of the guild whose room it is, so they manage it and add events to their guild."""
    MembershipPlanFactory()
    _policy(SiteConfiguration.MemberEventPolicy.DISABLED)
    guild = GuildFactory(name="Visual Arts Guild", slug="visual-arts-guild")
    a_room(LocationFactory(name="Visual Arts", guild=guild), name="Visual Arts", guild=guild)
    member = _member("keeper", "Jordan Placeholder")
    GuildStaffMembershipFactory(guild=guild, member=member)
    return member


@pytest.fixture
def room(keeper) -> Equipment:
    return Equipment.objects.get(name="Visual Arts")


@pytest.fixture(params=[DESKTOP, PHONE], ids=["desktop", "phone"])
def sized(request, page):
    page.set_viewport_size(request.param)
    return page


def describe_make_it_an_event():
    def it_turns_a_reservation_into_an_event(live_server, sized, login_via_code, keeper, room):
        page = sized
        booking = a_booking(room, at(18), at(21), member=keeper, purpose="Visual Arts Guild Meeting")
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_equipment_detail", args=[room.slug]))
        expect(page.locator(MAKE)).to_have_count(1)
        _capture(page, "reservation", to=MAKE)
        page.locator(MAKE).scroll_into_view_if_needed()
        _guide(page, 1, "reservations.make-event")
        page.locator(MAKE).click()

        # Event Details, filled in, with the reservation nowhere in its own event's way.
        expect(page.locator("#id_title")).to_have_value("Visual Arts Guild Meeting")
        expect(page.locator('[data-step-tab="3"]')).to_have_attribute("aria-selected", "true")
        _capture(page, "details")
        _guide(page, 2, None)
        page.locator(BACK).click()
        expect(page.locator("#reserve-day")).to_have_value(the_day().isoformat())
        expect(page.locator("#reserve-start")).to_have_value("18:00")
        expect(page.locator("#reserve-end")).to_have_value("21:00")
        expect(page.locator("#id_area")).to_have_value(str(room.area_id))
        page.locator("#reserve-start").select_option("17:30")
        expect(page.locator("[data-reserve-day]")).to_contain_text("Visual Arts Guild Meeting · Reservation")
        expect(page.locator(TAKEN)).to_have_count(0)
        page.locator("#reserve-start").select_option("18:00")
        page.locator(NEXT).click()
        page.locator(".ql-editor").first.fill("Bring a sketchbook.")
        page.locator(NEXT).click()

        review = page.locator('[data-composer-step="4"]')
        expect(review).to_contain_text(f"{label()}, 6:00 PM to 9:00 PM")
        expect(page.locator('[data-release="now"]')).to_have_text(
            f"This event replaces the reservation of Visual Arts on {label()}, 6:00 PM to 9:00 PM when you save."
        )
        expect(page.locator('[data-release="later"]')).to_be_hidden()
        _capture(page, "review-event")
        _guide(page, 3, "reservations.review")
        assert EquipmentReservation.objects.get(pk=booking.pk).status == EquipmentReservation.Status.CONFIRMED
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("Event saved.")
        event = CommunityEvent.objects.get()
        assert (event.starts_at, event.ends_at, event.area, event.replaces) == (at(18), at(21), room.area, booking)
        assert EquipmentReservation.objects.get(pk=booking.pk).was_made_event

    def it_is_offered_on_the_review_of_a_reservation_not_saved_yet(live_server, sized, login_via_code, room):
        page = sized
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_reserve") + "?what=room&step=where")
        pick_time(page, f"{the_day()}T18:00", f"{the_day()}T21:00")
        page.locator(NEXT).click()
        page.locator("#id_purpose").fill("Visual Arts Guild Meeting")
        expect(page.locator(MAKE)).to_be_visible()
        _capture(page, "review-reservation")
        page.locator(MAKE).click()
        expect(page.locator("#id_title")).to_have_value("Visual Arts Guild Meeting")
        expect(page.locator('[data-step-tab="4"]')).to_contain_text("4. Review")
        # A reminder set here is kept: the times reached this step under the other answer.
        expect(page.locator("#event-send-toggles")).to_contain_text("before it starts:")
        page.locator(NEXT).click()
        expect(page.locator('[data-composer-step="4"]')).to_contain_text(f"{label()}, 6:00 PM to 9:00 PM")
        expect(page.locator("[data-release]")).to_have_count(0)
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("Event saved.")
        assert CommunityEvent.objects.get().area == room.area
        assert not EquipmentReservation.objects.exists()

    def it_turns_a_hold_into_an_event_from_the_manage_page(live_server, page, login_via_code, keeper, room):
        page.set_viewport_size(DESKTOP)
        a_booking(room, at(10), at(12), member=keeper, kind="block", purpose="Kiln Repair")
        a_booking(room, at(18), at(21), member=_member("plover", "Robin Sample"), purpose="Zine Table")
        login_via_code("keeper@example.com")
        page.goto(live_server.url + reverse("hub_equipment_manage", args=[room.slug]) + "?tab=reservations")
        expect(page.locator(MAKE)).to_have_count(2)
        _capture(page, "manage", to="[data-block-list]")
        page.locator("[data-block-row] [data-make-event]").click()
        expect(page.locator("#id_title")).to_have_value("Kiln Repair")

    def it_says_when_the_reservation_stays_until_approval(live_server, page, login_via_code, room):
        page.set_viewport_size(DESKTOP)
        _policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        booking = a_booking(room, at(18), at(21), member=_member("plover", "Robin Sample"), purpose="Zine Table")
        login_via_code("plover@example.com")
        page.goto(live_server.url + reverse("hub_equipment_index") + "?view=bookings")
        page.locator(f'[data-reservation-row="{booking.pk}"]').get_by_role("button").click()
        page.get_by_role("menuitem", name="Make It an Event").click()
        expect(page.locator("#id_title")).to_have_value("Zine Table")
        page.locator(NEXT).click()
        expect(page.locator('[data-release="later"]')).to_contain_text("stays until this event is approved")
        expect(page.locator('[data-release="now"]')).to_be_hidden()
        _capture(page, "review-waiting")
        page.locator(SAVE).click()
        expect(page.locator(".plt-toast")).to_contain_text("submitted for review")
        assert EquipmentReservation.objects.get(pk=booking.pk).status == EquipmentReservation.Status.CONFIRMED
