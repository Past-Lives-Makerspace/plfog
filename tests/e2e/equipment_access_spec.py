"""End-to-end: a guild's staff choose who can reserve their room and approve a member (#1952, part 1).

Staff of the guild Site Settings names open their room's Who Can Reserve tab, pick approved members and save,
which brings up the Approved Members card; they add a member from the window's list, and that member books what
everyone else only sees; then they remove them from the row's "..." menu. ``CAPTURE_1952_DIR=<dir>`` also saves
pictures of every page the part changes, desktop and phone, dark and light, and the walkthrough's steps.
"""

from __future__ import annotations

import os
from datetime import time
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse

from core.models import SiteConfiguration
from membership.models import AdminCapability, Equipment, Member
from tests.e2e.guidance import shoot
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
)

CAPTURE_DIR = os.environ.get("CAPTURE_1952_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}


def _capture(page, name: str, at: str | None = None) -> None:
    """Save ``name`` desktop and phone, dark and light, scrolled to ``at``, and check nothing scrolls sideways."""
    if not CAPTURE_DIR:
        return
    for suffix, size in (("", DESKTOP), ("-phone", PHONE)):
        page.set_viewport_size(size)
        # As a page loaded at this size has it; a click on the sidebar's own controls would close an open window.
        page.evaluate("(open) => { Alpine.$data(document.body).sidebarOpen = open }", size is DESKTOP)
        for theme in ("dark", "light"):
            page.evaluate("(light) => window.__plSetTheme(light)", theme == "light")
            page.wait_for_timeout(600)  # the theme's colours and the sidebar settle before anything scrolls
            if at is not None:
                page.locator(at).first.evaluate("(element) => element.scrollIntoView({ block: 'center' })")
                page.wait_for_timeout(200)
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"1952-p1-{name}-{theme}{suffix}.png"))
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (name, suffix)
    page.evaluate("() => window.__plSetTheme(false)")
    page.set_viewport_size(DESKTOP)
    page.evaluate("() => { Alpine.$data(document.body).sidebarOpen = true }")


def _guide(page, step: int, target: str) -> None:
    if CAPTURE_DIR:
        shoot(page, Path(CAPTURE_DIR) / "1952-guidance" / f"step-{step}.png", target=target)
        page.evaluate("() => document.querySelectorAll('style[data-guidance-ring]').forEach((s) => s.remove())")


def _member(username: str, name: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    user = User.objects.create_user(username=f"{username}@example.com", email=f"{username}@example.com")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = name
    member.save()
    member.sync_user_permissions()
    return member


def describe_who_can_reserve():
    def it_opens_a_room_to_approved_members_and_manages_the_list(live_server, page, login_via_code):
        MembershipPlanFactory()
        guild = GuildFactory(name="Events Guild", slug="events-guild")
        area = LocationFactory(name="Common Area", guild=guild)
        room = EquipmentFactory(
            name="Common Area", kind=Equipment.Kind.ROOM, guild=guild, area=area, reserves_location=True
        )
        for weekday in range(7):
            EquipmentHoursFactory(equipment=room, weekday=weekday, start_time=time(9), end_time=time(22))
        config = SiteConfiguration.load()
        config.reservation_approver_guild = guild
        config.save()
        keeper = _member("keeper", "Jordan Placeholder")
        GuildStaffMembershipFactory(guild=guild, member=keeper)
        robin = _member("robin", "Robin Sample")
        _member("alex", "Alex Example").set_admin_capability(
            AdminCapability.Capability.RESERVE_LOCATIONS, True, granted_by=keeper.user
        )
        manage = f"{live_server.url}{reverse('hub_equipment_manage', args=[room.slug])}"

        login_via_code("keeper@example.com")
        page.set_viewport_size(DESKTOP)
        page.goto(f"{manage}?tab=access")
        assert page.locator("[data-approved-members]").count() == 0
        page.get_by_text("All guild leads and staff, and approved members").click()
        with page.expect_navigation():
            page.locator("[data-who-can-reserve]").get_by_role("button", name="Save").click()

        page.get_by_role("button", name="+ Add a Member").click()
        form = page.locator("[data-approved-member-add]")
        form.get_by_role("combobox").fill("robin")
        form.locator('[data-member-option="Robin Sample"]').click()
        _capture(page, "add-member")
        with page.expect_navigation():
            form.get_by_role("button", name="Add", exact=True).click()
        row = page.locator(f'[data-approved-member="{robin.pk}"]')
        row.get_by_text("Robin Sample").wait_for()
        assert robin.has_admin_capability(AdminCapability.Capability.RESERVE_LOCATIONS)
        page.goto(f"{manage}?tab=access")  # without the saved toast
        _capture(page, "access")
        _guide(page, 1, "reservations.who-can-reserve")
        _capture(page, "approved-members", at="[data-approved-members]")
        page.locator("[data-approved-members]").evaluate("(element) => element.scrollIntoView({ block: 'center' })")
        _guide(page, 2, "reservations.approved-members")
        page.goto(f"{manage}?tab=details")
        _capture(page, "details", at="[data-whole-location]")
        page.locator("[data-whole-location]").evaluate("(element) => element.scrollIntoView({ block: 'center' })")
        _guide(page, 3, "reservations.whole-location")

        page.goto(f"{manage}?tab=access")
        row.get_by_role("button", name="Actions for Robin Sample").click()
        row.locator("[data-approved-member-remove]").click()
        _capture(page, "remove-member")
        with page.expect_navigation():
            page.get_by_role("button", name="Remove", exact=True).locator("visible=true").click()
        page.locator("[data-approved-members]").wait_for()
        assert row.count() == 0
        assert not robin.has_admin_capability(AdminCapability.Capability.RESERVE_LOCATIONS)

    def it_shows_someone_left_out_the_schedule_and_who_can_reserve(live_server, page, login_via_code):
        MembershipPlanFactory()
        guild = GuildFactory(name="Events Guild", slug="events-guild")
        room = EquipmentFactory(
            name="Common Area", kind=Equipment.Kind.ROOM, guild=guild, who_can_reserve=Equipment.ReserveAccess.APPROVED
        )
        for item in (room, EquipmentFactory(name="Etching Press", guild=guild)):
            for weekday in range(7):
                EquipmentHoursFactory(equipment=item, weekday=weekday, start_time=time(9), end_time=time(22))
        _member("robin", "Robin Sample")
        login_via_code("robin@example.com")
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_equipment_detail', args=[room.slug])}")
        page.get_by_text("Only guild leads and staff, and approved members, can reserve this.").wait_for()
        assert page.locator(".pl-equip-timeline").is_visible()
        assert page.locator("#equip-reserve-form").count() == 0
        _capture(page, "left-out")
        page.goto(f"{live_server.url}{reverse('hub_equipment_index')}")
        page.locator("[data-equip-card-not-allowed]").wait_for()
        _capture(page, "reservations")

    def it_refuses_a_second_room_for_a_location_beside_the_switch(live_server, page, login_via_code):
        MembershipPlanFactory()
        guild = GuildFactory(name="Events Guild", slug="events-guild")
        area = LocationFactory(name="Common Area", guild=guild)
        EquipmentFactory(name="Common Area", kind=Equipment.Kind.ROOM, guild=guild, area=area, reserves_location=True)
        boss = _member("boss", "Jordan Placeholder", fog_role=Member.FogRole.ADMIN)
        login_via_code("boss@example.com")
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_equipment_add')}")
        page.locator("#id_name").fill("Back Half")
        page.locator("#id_kind").select_option("room")
        page.locator("#id_guild").select_option(str(guild.pk))
        page.locator("#id_area").select_option(str(area.pk))
        page.locator("[data-whole-location] .pl-toggle").click()
        page.get_by_role("button", name="Save", exact=True).click()
        page.get_by_text("Common Area already reserves the whole of Common Area.").wait_for()
        _capture(page, "second-room", at="[data-whole-location]")
        page.goto(f"{live_server.url}{reverse('hub_admin_site_settings')}?tab=general")
        page.locator("#id_reservation_approver_guild").select_option(str(guild.pk))
        _capture(page, "site-settings", at="#id_reservation_approver_guild")
        page.goto(f"{live_server.url}{reverse('hub_admin_member_edit', args=[boss.pk])}?tab=permissions")
        _capture(page, "permission", at="#id_cap_reserve_locations")
