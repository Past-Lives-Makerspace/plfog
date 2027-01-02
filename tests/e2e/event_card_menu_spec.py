"""End-to-end: the "..." menu in the corner of an event card (#1953).

What a Django-client spec cannot see: the menu opening over the card instead of being cut off by it, the
keyboard, the corner staying clear of the title and the Live now pill at both widths, and Delete opening the
confirm of the event it was pressed on. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import io
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image
from playwright.sync_api import expect

from core.integrations.google_calendar import GoogleCalendarClient
from core.models import CalendarFeed, SiteConfiguration
from membership.models import AdminCapability, CalendarEvent, CommunityEvent
from tests.hub.google_takeover_spec import FakeGoogle, _item
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

EMAIL = "event-card-menu@example.com"
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
LIVE = "Open House and Tool Swap in the Main Studio"
GOOGLE = "Community Food Bank"
LAST = "Potluck and Show and Tell"
CALENDAR_ID = "public@group.calendar.google.com"


@pytest.fixture
def seeded(login_via_code, serve_media):
    """A Calendar Administrator who leads a guild, with one of every kind of card on the Events tab."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=EMAIL, email=EMAIL)
    user.member.admin_capabilities.create(capability=AdminCapability.Capability.EVENTS_APPROVER)
    config = SiteConfiguration.load()
    config.google_calendar_sync_enabled = True
    config.public_google_calendar_id = CALENDAR_ID
    config.save()
    feed = CalendarFeed.objects.create(
        name="Public Calendar", ical_url=f"https://calendar.google.com/calendar/ical/{CALENDAR_ID}/public/basic.ics"
    )
    now = timezone.now()
    soon = (timezone.localtime() + timedelta(days=2)).replace(hour=12, minute=0, second=0, microsecond=0)
    CommunityEventFactory(
        community=True,
        title=LIVE,
        location="Main Studio",
        starts_at=now - timedelta(hours=1),
        ends_at=now + timedelta(hours=3),
    )
    picture = io.BytesIO()
    Image.new("RGB", (800, 600), (70, 110, 140)).save(picture, format="JPEG")
    CommunityEventFactory(
        community=True,
        title="Open Mic Night",
        location="Main Studio",
        starts_at=soon + timedelta(hours=6),
        ends_at=soon + timedelta(hours=8),
        photo=ContentFile(picture.getvalue(), name="mic.jpg"),
    )
    for day, title in ((9, "Spring Open House"), (12, "Makers Market")):
        CommunityEventFactory(
            community=True,
            title=title,
            starts_at=soon + timedelta(days=day),
            ends_at=soon + timedelta(days=day, hours=3),
            moderation_state=CommunityEvent.ModerationState.SCHEDULED,
            publish_at=now + timedelta(days=3),
        )
    guild = GuildFactory(name="Textiles Guild", guild_lead=user.member, calendar_url="https://example.com/guild.ics")
    about = "Pick up groceries for the week. Everyone is welcome, bring a bag."
    for source, of, title, start in (
        ("general", {"feed": feed}, GOOGLE, soon),
        ("general", {"feed": feed}, "Busy", soon + timedelta(days=1)),
        ("guild", {"guild": guild}, "Sewing Circle", soon),
    ):
        CalendarEvent.objects.create(
            source=source,
            uid=f"uid-{title}",
            title=title,
            description="" if title == "Busy" else about,
            location="" if title == "Busy" else "Main Studio",
            start_dt=start,
            end_dt=start + timedelta(hours=2),
            fetched_at=now,
            **of,
        )
    CommunityEventFactory(
        community=True,
        title=LAST,
        location="Main Studio",
        starts_at=soon + timedelta(days=3),
        ends_at=soon + timedelta(days=3, hours=2),
    )
    login_via_code(EMAIL)
    return guild


def _events_tab(page, live_server) -> None:
    page.goto(f"{live_server.url}{reverse('hub_community_calendar')}?tab=events")
    expect(_trigger(page, LAST)).to_be_visible()
    _jump_when_scrolling(page)


def _trigger(page, title: str):
    return page.get_by_role("button", name=f"Actions for {title}", exact=True)


def _card(page, title: str):
    return page.locator(".pl-calendar-list__item:visible", has=page.locator(".pl-calendar-list__title", has_text=title))


def _size(page, size: dict[str, int]) -> None:
    page.set_viewport_size(size)
    page.evaluate("(v) => { Alpine.$data(document.body).sidebarOpen = v; }", size is DESKTOP)
    page.wait_for_timeout(400)  # the sidebar slides and the long descriptions measure themselves again


def _jump_when_scrolling(page) -> None:
    """Scroll at once on this page: any scroll closes an open menu, and a smooth one goes on for half a second."""
    page.evaluate("() => document.documentElement.style.setProperty('scroll-behavior', 'auto', 'important')")


def _into_view(page, title: str) -> None:
    """Bring a card's menu button on screen, and let the scroll's own event pass before anything opens."""
    _trigger(page, title).evaluate(
        "(el) => new Promise((done) => { el.scrollIntoView({block: 'center'});"
        " requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(done, 50))); })"
    )
    expect(_trigger(page, title)).to_be_in_viewport()


def _apart(one: dict[str, float], other: dict[str, float]) -> bool:
    """Whether two boxes share no pixel."""
    return (
        one["x"] + one["width"] <= other["x"]
        or other["x"] + other["width"] <= one["x"]
        or one["y"] + one["height"] <= other["y"]
        or other["y"] + other["height"] <= one["y"]
    )


def _text_box(locator) -> dict[str, float]:
    """The box of the words themselves, which a block element's own box runs far past."""
    return locator.evaluate(
        "(el) => { const r = document.createRange(); r.selectNodeContents(el); const b = r.getBoundingClientRect();"
        " return {x: b.x, y: b.y, width: b.width, height: b.height}; }"
    )


def describe_the_event_card_menu():
    @pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
    def it_sits_in_the_corner_clear_of_everything(live_server, page, seeded, size):
        _events_tab(page, live_server)
        _size(page, size)
        for title in (LIVE, "Open Mic Night", GOOGLE, LAST):
            card = _card(page, title)
            corner, whole = _trigger(page, title).bounding_box(), card.bounding_box()
            assert min(corner["width"], corner["height"]) >= (44 if size is PHONE else 36)
            assert corner["y"] - whole["y"] >= 4
            assert corner["y"] - whole["y"] <= 12
            photo = card.locator(".pl-calendar-list__thumb")
            right = photo.bounding_box()["x"] if photo.is_visible() else whole["x"] + whole["width"]
            assert 4 <= right - (corner["x"] + corner["width"]) <= 16
            for other in (".pl-calendar-list__title", ".pl-calendar-list__time-day", ".pl-calendar-list__time-hour"):
                assert _apart(corner, _text_box(card.locator(other)))
        live = _card(page, LIVE)
        pill = live.locator(".pl-calendar-list__live-pill").bounding_box()
        assert _apart(pill, _trigger(page, LIVE).bounding_box())
        for other in (".pl-calendar-list__title", ".pl-calendar-list__time-day", ".pl-calendar-list__time-hour"):
            assert _apart(pill, _text_box(live.locator(other)))
        expect(_trigger(page, "Busy")).to_have_count(0)
        for title in ("Spring Open House", "Makers Market"):
            card = page.locator(".pl-scheduled-events__item", has=page.get_by_text(title, exact=True))
            corner = _trigger(page, title).bounding_box()
            assert corner["y"] - card.bounding_box()["y"] <= 12
            for other in (".pl-scheduled-events__title", ".hub-badge"):
                assert _apart(corner, _text_box(card.locator(other)))

    @pytest.mark.parametrize("size", [DESKTOP, PHONE], ids=["desktop", "phone"])
    def it_opens_whole_on_the_last_card(live_server, page, seeded, size):
        _events_tab(page, live_server)
        _size(page, size)
        _into_view(page, LAST)
        _trigger(page, LAST).click()
        menu = page.get_by_role("menu")
        expect(menu.get_by_role("menuitem")).to_have_text(["Edit", "Delete"])
        box = menu.bounding_box()
        assert box["y"] >= 0
        assert box["y"] + box["height"] <= size["height"]
        for item in menu.get_by_role("menuitem").all():
            # The topmost thing at the middle of each option is the option: no card cuts it off or covers it.
            assert item.evaluate(
                "(el) => { const b = el.getBoundingClientRect();"
                " return el.contains(document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2)); }"
            )

    def it_works_from_the_keyboard(live_server, page, seeded):
        _events_tab(page, live_server)
        _into_view(page, LAST)
        _trigger(page, LAST).focus()
        page.keyboard.press("Enter")
        edit, delete = page.get_by_role("menuitem", name="Edit"), page.get_by_role("menuitem", name="Delete")
        expect(edit).to_be_focused()
        page.keyboard.press("ArrowDown")
        expect(delete).to_be_focused()
        page.keyboard.press("Escape")
        expect(page.get_by_role("menu")).to_have_count(0)
        expect(_trigger(page, LAST)).to_be_focused()

    def it_deletes_the_scheduled_event_it_was_opened_on(live_server, page, seeded):
        _events_tab(page, live_server)
        _into_view(page, "Spring Open House")
        _trigger(page, "Spring Open House").click()
        page.get_by_role("menuitem", name="Delete").click()
        dialog = page.get_by_role("dialog").filter(visible=True)
        expect(dialog).to_have_count(1)  # every parked event once shared one confirm, and all of them opened
        dialog.get_by_role("button", name="Cancel event").click()
        expect(_trigger(page, "Spring Open House")).to_have_count(0)
        expect(_trigger(page, "Makers Market")).to_have_count(1)

    def it_edits_a_google_event_and_nothing_more(live_server, page, seeded):
        _events_tab(page, live_server)
        _into_view(page, GOOGLE)
        _trigger(page, GOOGLE).click()
        expect(page.get_by_role("menuitem")).to_have_text(["Edit"])
        google = FakeGoogle()
        google.master = _item(timezone.now() + timedelta(days=2), summary=GOOGLE, iCalUID=f"uid-{GOOGLE}")
        with patch.object(GoogleCalendarClient, "from_settings", return_value=google.client()):
            page.get_by_role("menuitem", name="Edit").click()
            expect(page.locator("#id_title")).to_have_value(GOOGLE)

    def it_is_on_the_guild_pages_calendar_too(live_server, page, seeded):
        _guild_calendar(page, live_server, seeded)
        _into_view(page, "Sewing Circle")
        _trigger(page, "Sewing Circle").click()
        expect(page.get_by_role("menuitem")).to_have_text(["Edit"])


def _guild_calendar(page, live_server, guild) -> None:
    """The guild page's calendar list, by month, so an event early next week shows."""
    page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}")
    page.locator("[data-guidance-target='guild.calendar-tab']").click()
    page.get_by_role("button", name="Month", exact=True).click()
    # An event this week is in both lists: wait for the week's to go before looking for the month's.
    expect(page.locator("[x-show=\"calView === 'week'\"] .pl-calendar-list")).to_be_hidden()
    expect(_trigger(page, "Sewing Circle")).to_be_visible()
    _jump_when_scrolling(page)
