"""Home's Admin tab in a real browser (#1360): switching tabs, the period chips and Custom, and the phone picker.

Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership.models import Member
from tests.membership.factories import MemberFactory

PHONE = {"width": 390, "height": 844}
NO_H_SCROLL = "() => document.documentElement.scrollWidth === document.documentElement.clientWidth"


def _sign_in_admin(login_via_code, email: str) -> None:
    login_via_code(email)
    user = get_user_model().objects.get(username=email)
    member = Member.objects.filter(user=user).first() or MemberFactory(user=user)
    member.fog_role = Member.FogRole.ADMIN
    member.preferred_name = "Felix"
    member.welcome_dismissed_at = timezone.now()
    member.save(update_fields=["fog_role", "preferred_name", "welcome_dismissed_at"])
    member.sync_user_permissions()


def it_switches_between_the_admin_tab_and_my_home(page, live_server, login_via_code):
    _sign_in_admin(login_via_code, "admin-home-tabs@example.com")
    page.goto(f"{live_server.url}{reverse('hub_home')}")
    expect(page.locator("[data-admin-home]")).to_be_visible()
    expect(page.locator('[data-home-tab="admin"]')).to_have_attribute("aria-current", "page")

    page.locator('[data-home-tab="mine"]').click()
    page.wait_for_url(re.compile(r"tab=mine"))
    expect(page.locator(".pl-quicklinks")).to_be_visible()
    expect(page.locator("[data-admin-home]")).to_have_count(0)
    expect(page.locator('[data-home-tab="mine"]')).to_have_attribute("aria-current", "page")

    page.locator('[data-home-tab="admin"]').click()
    page.wait_for_url(re.compile(r"tab=admin"))
    expect(page.locator("[data-admin-home]")).to_be_visible()


def it_changes_the_period_with_the_chips_and_custom(page, live_server, login_via_code):
    _sign_in_admin(login_via_code, "admin-home-period@example.com")
    page.goto(f"{live_server.url}{reverse('hub_home')}")
    expect(page.locator("[data-admin-period-name]")).to_have_text("Last 7 Days")

    page.locator('[data-admin-period-chip="30"]').click()
    page.wait_for_url(re.compile(r"range=30"))
    expect(page.locator("[data-admin-period-name]")).to_have_text("Last 30 Days")
    expect(page.locator('[data-admin-period-chip="30"]')).to_have_attribute("aria-current", "true")
    expect(page.locator("[data-admin-home-csv]")).to_have_attribute("href", re.compile(r"range=30$"))

    form = page.locator("[data-admin-period-form]")
    expect(form).to_be_hidden()
    page.locator('[data-admin-period-chip="custom"]').click()
    expect(form).to_be_visible()
    today = timezone.localdate()
    page.fill("#admin-home-from", (today - timedelta(days=3)).isoformat())
    page.fill("#admin-home-to", today.isoformat())
    page.locator("[data-admin-period-show]").click()
    page.wait_for_url(re.compile(r"range=custom"))
    expect(page.locator("[data-admin-period-name]")).to_have_text("Custom Range")
    expect(page.locator("[data-admin-period-form]")).to_be_visible()


def it_uses_the_section_picker_on_a_phone(page, live_server, login_via_code):
    _sign_in_admin(login_via_code, "admin-home-phone@example.com")
    page.set_viewport_size(PHONE)
    page.goto(f"{live_server.url}{reverse('hub_home')}")
    expect(page.locator("[data-home-tabs] nav.pl-tabs")).to_be_hidden()
    picker = page.locator("[data-home-tabs] .pl-tab-picker")
    expect(picker).to_be_visible()
    expect(picker.locator(".pl-tab-picker__current")).to_have_text("Admin")
    expect(picker.locator(".pl-tab-picker__count")).to_have_text("1 of 3")  # Admin, Guild Officers (#1359), My Home
    assert page.evaluate(NO_H_SCROLL)

    picker.locator(".pl-tab-picker__summary").click()
    picker.locator(".pl-tab-picker__item", has_text="My Home").click()
    page.wait_for_url(re.compile(r"tab=mine"))
    expect(page.locator("[data-home-tabs] .pl-tab-picker__current")).to_have_text("My Home")
    expect(page.locator("[data-admin-home]")).to_have_count(0)
