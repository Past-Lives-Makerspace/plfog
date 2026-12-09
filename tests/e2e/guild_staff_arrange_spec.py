"""End-to-end: a guild lead arranges the Guild Staff list on Guild Settings > Staff (#1535).

Pytest's Django client never runs the Staff tab's script, so this walks it in a real browser: drag
a row by its grip, move one with an arrow, and find the guild page's Guild Staff card in that order;
then a list changed behind the page's back is refused with the stale list toast and nothing moves.

Waits are on what the page shows, never a fixed sleep: the save pill reads Saved with its
``data-saves`` count past the last one. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import Guild, GuildStaffMembership
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, MembershipPlanFactory

LEAD_EMAIL = "guild-staff-arrange-lead@example.com"
ALPINE_READY = "() => !!(document.querySelector('[data-guild-autosave]') || {})._x_dataStack"
SAVED_PAST = (
    "(n) => { const pill = document.querySelector('[data-save-pill]');"
    " return !!pill && Number(pill.dataset.saves) >= n && pill.textContent.trim() === 'Saved'; }"
)
Role = GuildStaffMembership.Role


def _seed() -> tuple[Guild, list[GuildStaffMembership]]:
    """A guild with three staff rows, Dana holding two of them, read in that order."""
    MembershipPlanFactory()
    guild = GuildFactory(name="Tech Guild")
    dana = MemberFactory(full_legal_name="Dana Whitfield")
    rows = [
        GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.SECRETARY),
        GuildStaffMembershipFactory(
            guild=guild, member=MemberFactory(full_legal_name="Marcus Oyelaran"), role=Role.TREASURER
        ),
        GuildStaffMembershipFactory(guild=guild, member=dana, custom=True, custom_title="3D Printing Orientor"),
    ]
    return guild, rows


def _sign_in_as_lead(login_via_code, guild: Guild) -> None:
    login_via_code(LEAD_EMAIL)
    guild.guild_lead = get_user_model().objects.get(username=LEAD_EMAIL).member
    guild.save(update_fields=["guild_lead"])


def _open_staff_tab(page, live_server, guild: Guild) -> None:
    page.goto(f"{live_server.url}{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff")
    page.wait_for_function(ALPINE_READY)


def _row(page, row: GuildStaffMembership):
    return page.locator(f'[data-staff-item="row:{row.pk}"]')


def _order(guild: Guild) -> list[int]:
    return [row.pk for row in guild.staff_layout()]


def describe_guild_staff_arrange():
    def it_drags_and_arrows_rows_and_the_guild_page_follows(live_server, page, login_via_code):
        guild, (secretary, treasurer, orientor) = _seed()
        _sign_in_as_lead(login_via_code, guild)
        _open_staff_tab(page, live_server, guild)

        # Dana's Orientor row dragged by its grip onto her Secretary row lands above it.
        _row(page, orientor).locator(".pl-slide-grip").drag_to(_row(page, secretary))
        page.wait_for_function(SAVED_PAST, arg=1)
        assert _order(guild) == [orientor.pk, secretary.pk, treasurer.pk]

        # The Treasurer's up arrow moves it above the Secretary.
        _row(page, treasurer).get_by_role("button", name="Move up").click()
        page.wait_for_function(SAVED_PAST, arg=2)
        assert _order(guild) == [orientor.pk, treasurer.pk, secretary.pk]

        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}")
        cards = page.locator("[data-staff-card-row]")
        expect(cards).to_have_count(3)
        assert [cards.nth(i).get_attribute("data-staff-card-row") for i in range(3)] == [
            str(orientor.pk),
            str(treasurer.pk),
            str(secretary.pk),
        ]
        expect(cards.nth(0)).to_contain_text("Dana Whitfield")
        expect(cards.nth(2)).to_contain_text("Dana Whitfield")

    def it_refuses_a_list_changed_behind_the_page_and_moves_nothing(live_server, page, login_via_code):
        guild, (secretary, treasurer, orientor) = _seed()
        _sign_in_as_lead(login_via_code, guild)
        _open_staff_tab(page, live_server, guild)
        added = GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.ORIENTER)

        _row(page, treasurer).get_by_role("button", name="Move up").click()
        expect(page.get_by_text("The list changed since this page loaded. Reload it and try again.")).to_be_visible()
        assert _order(guild) == [secretary.pk, treasurer.pk, orientor.pk, added.pk]
        # The page reloads itself and then shows the row it did not know about.
        expect(_row(page, added)).to_be_visible(timeout=10000)

    def it_adds_a_section_renames_it_in_place_and_drags_a_row_under_it(live_server, page, login_via_code):
        guild, (secretary, treasurer, orientor) = _seed()
        _sign_in_as_lead(login_via_code, guild)
        _open_staff_tab(page, live_server, guild)

        # + Add a section: the modal's one field; the heading lands last.
        page.get_by_role("button", name="+ Add a section").click()
        add_form = page.locator("[data-staff-section-add]")
        add_form.get_by_label("Name").fill("Studies")
        add_form.get_by_role("button", name="Add Section").click()
        expect(page.locator('[data-staff-item^="heading:"]')).to_be_visible()
        page.wait_for_function(ALPINE_READY)
        heading = guild.staff_headings.get()
        assert guild.staff_order_tokens()[-1] == f"heading:{heading.pk}"

        # The pencil renames it in place: Esc puts the old name back, Enter saves.
        row = page.locator(f'[data-staff-item="heading:{heading.pk}"]')
        field = row.get_by_label("Section name")
        row.locator("[data-heading-rename]").click()
        field.fill("Nonsense")
        field.press("Escape")
        expect(row.locator("[data-heading-title]")).to_have_text("Studies")
        row.locator("[data-heading-rename]").click()
        field.fill("Work Studies")
        field.press("Enter")
        page.wait_for_function(SAVED_PAST, arg=1)
        heading.refresh_from_db()
        assert heading.name == "Work Studies"

        # Dana's Secretary row dragged onto the heading lands under it.
        _row(page, secretary).locator(".pl-slide-grip").drag_to(row)
        page.wait_for_function(SAVED_PAST, arg=2)
        assert guild.staff_order_tokens() == [
            f"row:{treasurer.pk}",
            f"row:{orientor.pk}",
            f"heading:{heading.pk}",
            f"row:{secretary.pk}",
        ]

        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}")
        card = page.locator("[data-help-key='guild.staff-roster']")
        expect(card.locator("h4.pl-staff-heading")).to_have_text("Work Studies")
        html = card.inner_html()
        assert html.index(f'data-staff-card-heading="{heading.pk}"') < html.index(
            f'data-staff-card-row="{secretary.pk}"'
        )
        assert html.index(f'data-staff-card-row="{orientor.pk}"') < html.index(
            f'data-staff-card-heading="{heading.pk}"'
        )
