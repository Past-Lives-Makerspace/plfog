"""Home's Guild Officers tab in a real browser (#1359): an officer lands on it, opens and folds the notes (closed on
load since #1514), adds a note, and uses the section picker on a phone.

Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership.models import GuildMeetingNote, Member
from tests.membership.factories import GuildFactory, MemberFactory

PHONE = {"width": 390, "height": 844}
NO_H_SCROLL = "() => document.documentElement.scrollWidth === document.documentElement.clientWidth"


def _sign_in_lead(login_via_code, email: str) -> Member:
    login_via_code(email)
    user = get_user_model().objects.get(username=email)
    member = Member.objects.filter(user=user).first() or MemberFactory(user=user)
    member.preferred_name = "Jordan"
    member.welcome_dismissed_at = timezone.now()
    member.save(update_fields=["preferred_name", "welcome_dismissed_at"])
    GuildFactory(name="Woodshop Guild", guild_lead=member)
    return member


def it_lands_an_officer_on_the_tab_opens_the_notes_and_adds_one(page, live_server, login_via_code):
    _sign_in_lead(login_via_code, "officer-home@example.com")
    page.goto(f"{live_server.url}{reverse('hub_home')}")
    expect(page.locator("[data-officer-home]")).to_be_visible()
    expect(page.locator('[data-home-tab="officers"]')).to_have_attribute("aria-current", "page")

    notes = page.locator("[data-council-notes]")
    add = page.locator("[data-council-notes] [data-council-note-add]")
    expect(notes).not_to_have_attribute("open", "")
    expect(add).to_be_hidden()
    notes.locator("summary").click()
    expect(add).to_be_visible()
    notes.locator("summary").click()
    expect(add).to_be_hidden()
    notes.locator("summary").click()
    expect(add).to_be_visible()

    add.click()
    page.wait_for_url(re.compile(r"/home/council-notes/add/"))
    page.fill("#id_meeting_date", timezone.localdate().isoformat())
    page.fill("#id_title", "November Council Meeting")
    page.fill("#id_body", "- Vendor tables are **22 of 30**")
    page.locator("[data-meeting-note-save]").click()
    page.wait_for_url(re.compile(r"tab=officers"))
    note = GuildMeetingNote.objects.council().get()
    card = page.locator(f'[data-council-note="{note.pk}"]')
    expect(card).to_contain_text("November Council Meeting")
    expect(card.locator("strong")).to_have_text("22 of 30")
    expect(card).to_contain_text("posted by Jordan")


def it_uses_the_section_picker_on_a_phone(page, live_server, login_via_code):
    _sign_in_lead(login_via_code, "officer-home-phone@example.com")
    page.set_viewport_size(PHONE)
    page.goto(f"{live_server.url}{reverse('hub_home')}")
    expect(page.locator("[data-home-tabs] nav.pl-tabs")).to_be_hidden()
    picker = page.locator("[data-home-tabs] .pl-tab-picker")
    expect(picker.locator(".pl-tab-picker__current")).to_have_text("Guild Officers")
    expect(picker.locator(".pl-tab-picker__count")).to_have_text("1 of 2")
    assert page.evaluate(NO_H_SCROLL)

    picker.locator(".pl-tab-picker__summary").click()
    picker.locator(".pl-tab-picker__item", has_text="My Home").click()
    page.wait_for_url(re.compile(r"tab=mine"))
    expect(page.locator("[data-officer-home]")).to_have_count(0)
    expect(page.locator(".pl-quicklinks")).to_be_visible()
