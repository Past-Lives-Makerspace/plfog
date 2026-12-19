"""End-to-end (#1142 part 3, #1764 part 2): the poll's Ready to Send counts members and mailing list addresses, in plain plurals.

A guild poll reaches its members and, with its email on, its mailing list addresses (#1764), so
the confirm counts both, "1 member", "2 members", "1 mailing list address", and leaves the
address clause out when there is none. With the email off an address cannot take part, and the
confirm says it is left out. Drives the real composer from a guild's New Poll; sends nothing.
Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import Guild, Member
from tests.membership.factories import (
    GuildFactory,
    GuildMailingListEmailFactory,
    GuildMembershipFactory,
    MembershipPlanFactory,
)

LEAD_EMAIL = "zorblax-lead@example.com"
#: Its rendered text: a hidden clause (x-show) stays in the DOM, so read innerText, never textContent.
CONFIRM = "[data-compose-poll-confirm]"


def _member(email: str) -> Member:
    user = get_user_model().objects.create_user(username=email, email=email)
    member = Member.objects.get(user=user)
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["status"])
    return member


def _guild(login_via_code, members: tuple[str, ...], addresses: tuple[str, ...]) -> Guild:
    MembershipPlanFactory()
    guild = GuildFactory(name="Zorblax Guild")
    for email in members:
        GuildMembershipFactory(guild=guild, member=_member(email))
    for email in addresses:
        GuildMailingListEmailFactory(guild=guild, email=email)
    login_via_code(LEAD_EMAIL)
    guild.guild_lead = Member.objects.get(user__username=LEAD_EMAIL)
    guild.save(update_fields=["guild_lead"])
    return guild


def _open_new_poll(page, live_server, guild: Guild) -> None:
    """The guild page's New Poll: the composer on Poll, locked to the guild."""
    page.goto(f"{live_server.url}{reverse('hub_compose')}?audience=guild:{guild.pk}&lock=1&kind=poll")


def _send(page) -> None:
    page.locator("[data-compose-poll-send]").click()


def _cancel(page) -> None:
    page.locator("button:has-text('Cancel')").click()


def describe_the_poll_confirm():
    def it_counts_members_and_addresses_in_plain_plurals(live_server, page, login_via_code):
        guild = _guild(
            login_via_code,
            ("ann-zorblax@example.com", "ben-zorblax@example.com"),
            ("list-one-zorblax@example.com", "list-two-zorblax@example.com"),
        )
        _open_new_poll(page, live_server, guild)
        expect(page.locator('input[name=recipients][value^="custom:"]')).to_have_count(2)

        _send(page)
        expect(page.locator(CONFIRM)).to_contain_text(
            "This opens the poll for 2 members and 2 mailing list addresses and emails each their own link",
            use_inner_text=True,
        )
        expect(page.locator("[data-compose-poll-email-only]")).to_be_hidden()

        _cancel(page)
        page.locator('input[name=recipients][value^="custom:"]').first.uncheck()
        page.locator('input[name=recipients][value^="user:"]').first.uncheck()
        _send(page)
        expect(page.locator(CONFIRM)).to_contain_text(
            "This opens the poll for 1 member and 1 mailing list address and emails each their own link",
            use_inner_text=True,
        )

        _cancel(page)
        page.locator('input[name=recipients][value^="custom:"]').last.uncheck()
        _send(page)
        expect(page.locator(CONFIRM)).to_contain_text(
            "This opens the poll for 1 member and emails each their own link", use_inner_text=True
        )
        expect(page.locator("[data-compose-poll-addresses-line]")).to_be_hidden()
        expect(page.locator(CONFIRM)).not_to_contain_text("address", use_inner_text=True)

    def it_leaves_the_addresses_out_with_the_email_off(live_server, page, login_via_code):
        guild = _guild(login_via_code, ("ann-zorblax@example.com",), ("list-only-zorblax@example.com",))
        _open_new_poll(page, live_server, guild)
        page.locator("label.pl-toggle:has(input[name='poll-send_email'])").click()

        _send(page)

        expect(page.locator(CONFIRM)).to_contain_text("This opens the poll for 1 member right now", use_inner_text=True)
        expect(page.locator("[data-compose-poll-addresses-line]")).to_be_hidden()
        expect(page.locator("[data-compose-poll-email-only]")).to_have_text(
            "1 email-only address is left out: polls reach members only."
        )
