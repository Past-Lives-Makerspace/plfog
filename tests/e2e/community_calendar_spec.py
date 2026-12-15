"""End-to-end: the Community Calendar colors a guild's events with its own color.

Guild-colored chips come from the guild's own Community Events; a guild's synced Google
Calendar feed stays on its guild page and never reaches this calendar (#1719). Seeding one
guild event exercises the whole pipeline: ``source_colors`` maps the guild's pk to its
``calendar_color``, the legend grows a filter chip, and the grid chip renders in
that color. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

MEMBER_EMAIL = "calendar-member@example.com"
GUILD_COLOR = "#aa3366"


def describe_community_calendar_guild_colors():
    def it_renders_the_guild_filter_chip_and_event_in_the_guild_color(live_server, page, login_via_code):
        # A plan must exist so the login signal auto-creates the member.
        MembershipPlanFactory()
        guild = GuildFactory(name="Ceramics Guild", calendar_color=GUILD_COLOR)
        CommunityEventFactory(
            guild=guild,
            title="Glaze Night",
            starts_at=timezone.now() + timedelta(days=2),
            ends_at=timezone.now() + timedelta(days=2, hours=2),
        )

        login_via_code(MEMBER_EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_community_calendar')}")

        # The guild's filter chip renders, carrying its color (--filter-color drives
        # both the dot and the active state; known guild names render a logo instead
        # of the dot, so assert the button's own style).
        chip = page.locator(".pl-calendar-filter", has_text=guild.name)
        expect(chip).to_be_visible()
        assert GUILD_COLOR in (chip.get_attribute("style") or "")

        # The event's grid chip carries the guild's color. Assert attachment, not
        # visibility: the chip renders in the week and/or month grid depending on
        # which week +2 days lands in, and only one grid view is shown at a time.
        colored_chip = page.locator(f'.pl-calendar-grid__chip[style*="{GUILD_COLOR}"][title*="Glaze Night"]')
        expect(colored_chip.first).to_be_attached()
