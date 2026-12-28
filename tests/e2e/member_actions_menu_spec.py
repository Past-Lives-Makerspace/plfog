"""End-to-end: the standard member Actions menu (#1889) on the Member Directory, Manage Members and a guild page.

The directory and Manage Members fetch a member's menu when it opens, so these drive what no client
test can: the fragment arriving, focus landing on its first item, the menu staying on screen at
390px, Try Again after a failed fetch, the guild choice, a teleported confirm and Mark Oriented
opening for a member who does not follow the guild. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import Member, OrientationRecord
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationRecordFactory,
    OrientationTypeFactory,
)

DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
NO_H_SCROLL = "() => document.documentElement.scrollWidth === document.documentElement.clientWidth"


def _sign_in(login_via_code: Any, email: str, *, admin: bool = False) -> Member:
    MembershipPlanFactory()  # so the user signal provisions the member
    login_via_code(email)
    user = get_user_model().objects.get(username=email)
    if admin:
        user.is_staff = user.is_superuser = True
        user.save(update_fields=["is_staff", "is_superuser"])
    return user.member


def _olive() -> Member:
    return MemberFactory(
        preferred_name="Olive",
        full_legal_name="Olive Testperson",
        _pre_signup_email="olive@example.com",
        show_in_directory=True,
        directory_visibility={"email": False},
    )


def _trigger(page: Any, name: str = "Olive") -> Any:
    return page.get_by_role("button", name=re.compile(rf"^Actions for {name}"))


def _focus_trigger(page: Any) -> None:
    """Focus the row's "..." and wait out the page's smooth scroll to it, since any scroll closes an open menu."""
    _trigger(page).focus()
    page.evaluate(
        """async () => { let last; do { last = window.scrollY; await new Promise((r) => setTimeout(r, 150)); } while (last !== window.scrollY); }"""
    )


def _open_menu(page: Any) -> Any:
    return page.locator('.pl-row-menu__menu:visible:has([role="menuitem"])')


def _assert_on_screen(page: Any, menu: Any, size: dict[str, int]) -> None:
    page.wait_for_function(
        """([w, h]) => [...document.querySelectorAll('.pl-row-menu__menu')].filter((m) => m.offsetParent !== null || m.getClientRects().length)
            .every((m) => { const r = m.getBoundingClientRect(); return r.left >= 0 && r.top >= 0 && r.right <= w && r.bottom <= h; })""",
        arg=[size["width"], size["height"]],
    )
    expect(menu).to_be_visible()
    assert page.evaluate(NO_H_SCROLL)


def describe_member_actions_menu():
    @pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
    def it_opens_by_keyboard_on_the_directory_and_follows_an_item(live_server, page, login_via_code, size):
        page.set_viewport_size(size)
        lead = _sign_in(login_via_code, "menu-lead@example.com")
        guild = GuildFactory(guild_lead=lead)
        olive = _olive()
        page.goto(f"{live_server.url}{reverse('hub_member_directory')}")
        assert "olive@example.com" not in page.content()

        _focus_trigger(page)
        page.keyboard.press("Enter")
        menu = _open_menu(page)
        expect(menu.get_by_role("menuitem", name="Email")).to_be_focused()
        expect(menu.get_by_role("menuitem", name="Email")).to_have_attribute("href", "mailto:olive@example.com")
        expect(menu.get_by_role("menuitem", name="Edit Member")).to_have_count(0)
        _assert_on_screen(page, menu, size)

        page.keyboard.press("Escape")
        expect(menu).to_have_count(0)
        expect(_trigger(page)).to_be_focused()

        page.keyboard.press("Enter")
        expect(menu.get_by_role("menuitem", name="Email")).to_be_focused()
        for name in ("Book an Orientation", "Assign Cubby", "Add to Staff"):
            page.keyboard.press("ArrowDown")
            expect(menu.get_by_role("menuitem", name=name)).to_be_focused()
        page.keyboard.press("Enter")
        page.wait_for_url(f"**{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff&member={olive.pk}")
        expect(page.locator("#id_member")).to_have_value(str(olive.pk))

    def it_marks_a_member_who_does_not_follow_the_guild_then_removes_it_from_the_directory(
        live_server, page, login_via_code
    ):
        page.set_viewport_size(DESKTOP)
        lead = _sign_in(login_via_code, "menu-mark-lead@example.com")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        olive = _olive()
        page.goto(f"{live_server.url}{reverse('hub_member_directory')}")
        _trigger(page).click()
        _open_menu(page).get_by_role("menuitem", name="Mark Oriented").click()

        dialog = page.get_by_role("dialog", name="Mark 1 Member Oriented")
        expect(dialog).to_be_visible()
        expect(dialog.locator("[data-mark-oriented-names]")).to_have_text("Olive")
        dialog.get_by_label("Orientation").select_option(str(bed.pk))
        dialog.get_by_role("button", name="Mark Oriented").click()
        expect(page.locator(".plt-msg", has_text="1 marked oriented")).to_be_visible()
        assert OrientationRecord.objects.filter(member=olive, orientation_type=bed).exists()

        page.goto(f"{live_server.url}{reverse('hub_member_directory')}")
        _trigger(page).click()
        _open_menu(page).get_by_role("menuitem", name="Remove Orientation").click()
        confirm = page.locator(".pl-modal:visible")
        expect(confirm).to_contain_text("Remove Olive's Bed Basics orientation?")
        assert OrientationRecord.objects.count() == 1
        confirm.get_by_role("button", name="Remove Orientation").click()
        expect(page.locator(".plt-msg", has_text="Removed the Bed Basics orientation record")).to_be_visible()
        assert OrientationRecord.objects.count() == 0

    @pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
    def it_asks_an_admin_which_guild_on_manage_members(live_server, page, login_via_code, size):
        page.set_viewport_size(size)
        _sign_in(login_via_code, "menu-admin@example.com", admin=True)
        GuildFactory(name="Aardvark Guild")
        picked = GuildFactory(name="Badger Guild")
        olive = _olive()
        page.goto(f"{live_server.url}{reverse('hub_admin_members')}")
        _focus_trigger(page)
        page.keyboard.press("Enter")
        menu = _open_menu(page)
        expect(menu.get_by_role("menuitem", name="Email")).to_be_focused()
        _assert_on_screen(page, menu, size)
        menu.get_by_role("menuitem", name="Assign Cubby").click()

        dialog = page.get_by_role("dialog", name="Assign Cubby")
        expect(dialog).to_be_visible()
        choice = dialog.get_by_label("Pick the guild for Olive")
        expect(choice).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(_trigger(page)).to_be_focused()
        page.keyboard.press("Enter")
        menu.get_by_role("menuitem", name="Assign Cubby").click()
        expect(choice).to_be_focused()
        choice.select_option(label="Badger Guild")
        dialog.get_by_role("button", name="Continue").click()
        page.wait_for_url(f"**{reverse('hub_guild_cubbies_rentals', args=[picked.pk])}?member={olive.pk}")

    def it_stays_on_screen_on_the_guild_page_at_390px(live_server, page, login_via_code):
        page.set_viewport_size(PHONE)
        lead = _sign_in(login_via_code, "menu-tab-lead@example.com")
        guild = GuildFactory(guild_lead=lead)
        olive = _olive()
        GuildMembershipFactory(guild=guild, member=olive)
        OrientationRecordFactory(member=olive, orientation_type=OrientationTypeFactory(guild=guild))
        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}?tab=members")
        _focus_trigger(page)
        page.keyboard.press("Enter")
        menu = _open_menu(page)
        expect(menu.get_by_role("menuitem", name="Email")).to_be_focused()
        expect(menu.get_by_role("menuitem", name="Remove Orientation")).to_be_visible()
        _assert_on_screen(page, menu, PHONE)

    def it_offers_try_again_when_the_menu_does_not_load(live_server, page, login_via_code):
        page.set_viewport_size(PHONE)
        GuildFactory(guild_lead=_sign_in(login_via_code, "menu-retry-lead@example.com"))
        olive = _olive()
        page.goto(f"{live_server.url}{reverse('hub_member_directory')}")
        # Break the request itself: the service worker would bypass page.route.
        page.evaluate(
            """(path) => { window.__open = XMLHttpRequest.prototype.open;
                XMLHttpRequest.prototype.open = function (verb, url, ...rest) {
                    return window.__open.call(this, verb, url === path ? '/members/0/actions/' : url, ...rest); }; }""",
            reverse("hub_member_actions", args=[olive.pk]),
        )
        _trigger(page).click()
        menu = _open_menu(page)
        expect(menu.get_by_role("alert")).to_have_text("These actions didn't load.")
        retry = menu.get_by_role("menuitem", name="Try Again")
        expect(retry).to_be_focused()
        page.evaluate("() => { XMLHttpRequest.prototype.open = window.__open; }")
        retry.click()
        expect(menu.get_by_role("menuitem", name="Email")).to_be_focused()
        _assert_on_screen(page, menu, PHONE)
