"""BDD specs for Guild Tools (#921): the tools page as guild leads and staff see it.

An admin (view as aware) keeps Admin Tools. Anyone else who runs a guild sees the same page as
Guild Tools, with a section for one guild they run and a picker when they run more. Instructors
and capability holders who run no guild keep Admin Tools as it was, and a plain member sees no
entry and is sent home. Every card only links to a page the viewer could already open.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.http import HttpRequest
from django.test import Client, RequestFactory
from django.urls import reverse

from classes.factories import CategoryFactory, ClassOfferingFactory
from hub.guild_tools import ADMIN_TOOLS_TITLE, GUILD_TOOLS_TITLE, GuildToolsGuilds, runs_a_guild
from hub.view_as import ViewAs
from membership.models import AdminCapability, Guild, Member
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db

_TOOLS = reverse("hub_admin_tools")


def _login(client: Client, username: str, *, superuser: bool = False) -> Member:
    """Sign in a fresh user and return the member the signup signal linked to it."""
    if superuser:
        User.objects.create_superuser(username=username, password="pass", email=f"{username}@example.com")
    else:
        User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    client.login(username=username, password="pass")
    return User.objects.get(username=username).member  # type: ignore[attr-defined]


def _view_as(client: Client, role: str) -> None:
    session = client.session
    session["view_as_role"] = role
    session.save()


def _grid(body: str) -> str:
    """The tool sections alone: the changelog rides on every page, so copy checks stay inside the grid."""
    found = re.search(r'<div class="pl-tools-sections".*?\n</div>', body, re.S)
    assert found is not None, "the tools sections did not render"
    return found.group(0)


def _sections(client: Client, query: str = "") -> list[tuple[str, str, list[str]]]:
    """Each rendered section as (key, heading, card titles in order), in page order."""
    grid = _grid(client.get(_TOOLS + query).content.decode())
    found = re.findall(
        r'<section class="pl-tools-section" data-tools-section="(\w+)".*?>([^<]+)</h2>(.*?)</section>', grid, re.S
    )
    return [(key, heading, re.findall(r'pl-tool-card__title">([^<]+)<', cards)) for key, heading, cards in found]


def _sidebar_label(body: str) -> str | None:
    """The tools entry's label in the sidebar, or None when the sidebar has no entry."""
    # The label may carry a New! badge (#1007) before the link closes.
    found = re.search(
        rf'<a href="{_TOOLS}" class="hub-sidebar__link[^"]*">.*?</svg>\s*([^<]+?)\s*(?:<span class="pl-new"[^>]*>New!</span>)?\s*</a>',
        body,
        re.S,
    )
    return found.group(1) if found else None


def _page_title(body: str) -> str:
    found = re.search(r"<h1 class=\"hub-page-title\" data-tools-page-title>([^<]+)</h1>", body)
    assert found is not None, "the tools page title did not render"
    return found.group(1)


def _guild_cards(guild: Guild, *, cubbies: bool = True) -> list[str]:
    """The guild section's targets on ``guild`` itself, in page order: alphabetical by title (#1286).

    Cubbies is there only for whoever runs the guild's cubbies, its lead or staff (#1015).
    """
    edit = reverse("hub_guild_edit", args=[guild.pk])
    return [
        *([reverse("hub_guild_cubbies", args=[guild.pk])] if cubbies else []),
        f"{edit}?tab=events",
        edit,
        reverse("hub_guild_orientations", args=[guild.pk]),
        f"{edit}?tab=reservations",
    ]


def _guild_section_hrefs(client: Client, query: str = "") -> list[str]:
    grid = _grid(client.get(_TOOLS + query).content.decode())
    section = re.search(r'data-tools-section="guild".*?</section>', grid, re.S)
    assert section is not None, "the guild section did not render"
    # Only the cards that open this guild's own pages; Email Members, Mailing Lists and the bookings are site pages (#1291).
    hrefs = re.findall(r'class="hub-card pl-tool-card" href="([^"]+)"', section.group(0))
    return [href for href in hrefs if href.startswith("/guilds/")]


_GUILD_CARDS = [
    "Cubbies",
    "Email Members",
    "Events",
    "Guild Settings",
    "Mailing Lists",
    "Orientation Bookings",
    "Orientations",
    "Payments",
    "Reports",
    "Reservations",
]


def describe_guild_tools():
    def describe_an_admin():
        def it_keeps_admin_tools_in_the_sidebar_and_the_page_title(client: Client):
            _login(client, "gt_admin", superuser=True)
            body = client.get(_TOOLS).content.decode()
            assert _sidebar_label(body) == "Admin Tools"
            assert _page_title(body) == "Admin Tools"
            assert "<title>Admin Tools" in body

        def it_shows_no_guild_section_and_no_guild_reports(client: Client):
            member = _login(client, "gt_admin_cards", superuser=True)
            GuildFactory(guild_lead=member)
            ClassOfferingFactory(category=CategoryFactory(guild=member.led_guilds.get()))
            sections = _sections(client)
            assert [key for key, _, _ in sections] == ["admin"]
            assert "Orientations" in sections[0][2]

    def describe_an_admin_viewing_as_a_guild_lead():
        def it_sees_guild_tools_for_the_guild_they_lead(client: Client):
            member = _login(client, "gt_admin_lead", superuser=True)
            guild = GuildFactory(name="Admin Led Guild", guild_lead=member)
            _view_as(client, "member")
            body = client.get(_TOOLS).content.decode()
            assert _page_title(body) == "Guild Tools"
            assert _sidebar_label(body) == "Guild Tools"
            assert _guild_section_hrefs(client) == _guild_cards(guild)

        def it_sees_exactly_the_sections_that_guild_s_staff_member_sees(client: Client):
            admin = _login(client, "gt_admin_same", superuser=True)
            guild = GuildFactory(name="Shared View Guild", guild_lead=admin)
            _view_as(client, "member")
            as_admin = _sections(client)
            staff_client = Client()
            staffer = _login(staff_client, "gt_same_staffer")
            GuildStaffMembershipFactory(guild=guild, member=staffer)
            assert as_admin == _sections(staff_client)
            assert as_admin[0] == ("guild", "Shared View Guild", _GUILD_CARDS)

        def it_is_still_sent_home_when_leading_no_guild(client: Client):
            _login(client, "gt_admin_nolead", superuser=True)
            _view_as(client, "member")
            response = client.get(_TOOLS)
            assert response.status_code == 302
            assert response.url == reverse("hub_home")

    def describe_an_admin_whose_session_still_holds_guild_officer():
        def it_keeps_admin_tools_because_the_stale_pick_reads_as_no_preview(client: Client):
            # ADR 0004 retired the role; a session picked before the deploy must neither crash
            # nor narrow the admin to a preview.
            _login(client, "gt_admin_stale", superuser=True)
            GuildFactory(name="Aa Stale Guild")
            _view_as(client, "guild_officer")
            response = client.get(_TOOLS)
            assert response.status_code == 200
            body = response.content.decode()
            assert _page_title(body) == "Admin Tools"
            assert _sidebar_label(body) == "Admin Tools"

    def describe_a_guild_lead():
        def it_says_guild_tools_in_the_sidebar_the_home_quick_link_and_the_page(client: Client):
            member = _login(client, "gt_lead")
            GuildFactory(guild_lead=member)
            body = client.get(_TOOLS).content.decode()
            assert _sidebar_label(body) == "Guild Tools"
            assert _page_title(body) == "Guild Tools"
            assert "<title>Guild Tools" in body
            home = client.get(
                reverse("hub_home") + "?tab=mine"
            ).content.decode()  # a lead lands on Guild Officers (#1359)
            assert '<span class="pl-quicklink__label">Guild Tools' in home

        def it_shows_its_guild_s_cards_under_its_name_with_no_picker(client: Client):
            member = _login(client, "gt_lead_cards")
            guild = GuildFactory(name="Lead Only Guild", guild_lead=member)
            body = client.get(_TOOLS).content.decode()
            assert "data-tools-guild-picker" not in body
            assert _sections(client)[0] == ("guild", "Lead Only Guild", _GUILD_CARDS)
            assert _guild_section_hrefs(client) == _guild_cards(guild)

        def it_opens_every_guild_card(client: Client):
            GuildFactory(guild_lead=_login(client, "gt_lead_opens"))
            for href in _guild_section_hrefs(client):
                assert client.get(href).status_code == 200, href

        def it_shows_registrations_only_while_its_guild_has_a_class(client: Client):
            member = _login(client, "gt_lead_regs")
            guild = GuildFactory(guild_lead=member)
            assert "Registrations" not in dict((key, cards) for key, _, cards in _sections(client))["guild"]
            ClassOfferingFactory(category=CategoryFactory(guild=guild))
            cards = dict((key, cards) for key, _, cards in _sections(client))["guild"]
            assert cards == sorted([*_GUILD_CARDS, "Registrations"], key=str.casefold)

        def it_opens_both_reports(client: Client):
            member = _login(client, "gt_lead_reports")
            ClassOfferingFactory(category=CategoryFactory(guild=GuildFactory(guild_lead=member)))
            grid = _grid(client.get(_TOOLS).content.decode())
            for marker in ("data-tool-registrations", "data-tool-orientation-bookings"):
                href = re.search(rf'href="([^"]+)" {marker}', grid)
                assert href is not None, marker
                assert client.get(href.group(1).replace("&amp;", "&")).status_code == 200, marker

        def it_keeps_a_capability_s_cards_beside_the_guild_ones(client: Client):
            # No door closes: a Billing Administrator who also leads a guild still reaches Payments.
            member = _login(client, "gt_lead_biller")
            GuildFactory(guild_lead=member)
            member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
            sections = _sections(client)
            assert sections[0] == ("admin", "Admin", ["Payments"])
            assert [key for key, _, _ in sections] == ["admin", "guild"]
            # Their own Reports is the guild section's scoped card (#1294); Reconciliation stays with admins.
            assert "Reports" in sections[1][2]

    def describe_guild_staff_with_two_guilds():
        def _staff_two(client: Client, username: str) -> tuple[Guild, Guild]:
            member = _login(client, username)
            first = GuildFactory(name=f"Aa {username}")
            second = GuildFactory(name=f"Bb {username}")
            GuildStaffMembershipFactory(guild=second, member=member)
            GuildStaffMembershipFactory(guild=first, member=member)
            return first, second

        def it_offers_a_picker_with_both_guilds_and_opens_the_first(client: Client):
            first, second = _staff_two(client, "gt_two")
            body = client.get(_TOOLS).content.decode()
            options = re.findall(r'<option value="(\d+)"( selected)?>([^<]+)</option>', body)
            assert options == [(str(first.pk), " selected", first.name), (str(second.pk), "", second.name)]
            assert _guild_section_hrefs(client) == _guild_cards(first)

        def it_shows_the_guild_the_picker_names(client: Client):
            _first, second = _staff_two(client, "gt_two_pick")
            assert _sections(client, f"?guild={second.pk}")[0] == ("guild", second.name, _GUILD_CARDS)
            assert _guild_section_hrefs(client, f"?guild={second.pk}") == _guild_cards(second)

        def it_says_guild_tools(client: Client):
            _staff_two(client, "gt_two_title")
            assert _page_title(client.get(_TOOLS).content.decode()) == "Guild Tools"

    def describe_a_lead_beside_other_guilds():
        def it_sees_only_their_own_guild_with_no_picker(client: Client):
            # ADR 0004: leading one guild opens Guild Tools for that guild alone, never every guild.
            member = _login(client, "gt_lead_beside")
            GuildFactory(name="Aa Other Guild")
            mine = GuildFactory(name="Bb Own Guild", guild_lead=member)
            body = client.get(_TOOLS).content.decode()
            assert _sidebar_label(body) == "Guild Tools"
            assert "data-tools-guild-picker" not in body
            assert _sections(client)[0] == ("guild", "Bb Own Guild", _GUILD_CARDS)
            assert _guild_section_hrefs(client) == _guild_cards(mine)

    def describe_an_instructor_who_is_not_guild_staff():
        def it_keeps_admin_tools_exactly_as_before(client: Client):
            member = _login(client, "gt_instructor")
            member.instructor_slug = "gt-instructor"
            member.save(update_fields=["instructor_slug"])
            body = client.get(_TOOLS).content.decode()
            assert _sidebar_label(body) == "Admin Tools"
            assert _page_title(body) == "Admin Tools"
            # A profile without the teaching grant reaches the composer but not the portal (#1291).
            assert _sections(client) == [("classes", "Classes", ["Email Members"])]

    def describe_an_instructor_who_is_guild_staff():
        def it_sees_guild_tools(client: Client):
            member = _login(client, "gt_instructor_staff")
            member.instructor_slug = "gt-instructor-staff"
            member.save(update_fields=["instructor_slug"])
            GuildStaffMembershipFactory(member=member)
            body = client.get(_TOOLS).content.decode()
            assert _sidebar_label(body) == "Guild Tools"
            assert _page_title(body) == "Guild Tools"

    def describe_a_plain_member():
        def it_has_no_sidebar_entry_and_no_quick_link(client: Client):
            _login(client, "gt_member")
            home = client.get(reverse("hub_home")).content.decode()
            assert _sidebar_label(home) is None
            assert f'href="{_TOOLS}"' not in home

        def it_is_sent_home(client: Client):
            _login(client, "gt_member_url")
            response = client.get(_TOOLS)
            assert response.status_code == 302
            assert response.url == reverse("hub_home")

        def it_is_sent_home_when_it_leads_a_guild_but_is_no_longer_active(client: Client):
            # Guild authority follows an active membership (can_edit_guild), so a former member's
            # leftover lead row opens nothing and the page is not offered.
            member = _login(client, "gt_former_lead")
            GuildFactory(guild_lead=member)
            member.status = Member.Status.FORMER
            member.save(update_fields=["status"])
            response = client.get(_TOOLS)
            assert response.status_code == 302


def describe_crafted_requests():
    """A guild staffer cannot reach another guild's tools, through the page or the cards' targets."""

    def _staffer_of(client: Client, username: str) -> tuple[Guild, Guild]:
        member = _login(client, username)
        mine = GuildFactory(name=f"Mine {username}")
        theirs = GuildFactory(name=f"Theirs {username}")
        GuildStaffMembershipFactory(guild=mine, member=member)
        return mine, theirs

    def it_ignores_a_guild_query_naming_a_guild_they_do_not_run(client: Client):
        mine, theirs = _staffer_of(client, "gt_crafted_query")
        grid = _grid(client.get(f"{_TOOLS}?guild={theirs.pk}").content.decode())
        assert _guild_section_hrefs(client, f"?guild={theirs.pk}") == _guild_cards(mine)
        assert f"/guilds/{theirs.pk}/" not in grid
        assert theirs.name not in grid

    def it_ignores_a_guild_query_that_is_not_a_number(client: Client):
        mine, _theirs = _staffer_of(client, "gt_crafted_junk")
        assert _guild_section_hrefs(client, "?guild=abc") == _guild_cards(mine)

    def it_ignores_a_unicode_digit_rather_than_erroring(client: Client):
        mine, _theirs = _staffer_of(client, "gt_crafted_sup")
        assert client.get(f"{_TOOLS}?guild=%C2%B2").status_code == 200
        assert _guild_section_hrefs(client, "?guild=%C2%B2") == _guild_cards(mine)

    def it_refuses_every_card_target_on_another_guild(client: Client):
        _mine, theirs = _staffer_of(client, "gt_crafted_targets")
        for href in _guild_cards(theirs):
            assert client.get(href).status_code == 403, href

    def it_opens_every_card_target_on_their_own_guild(client: Client):
        mine, _theirs = _staffer_of(client, "gt_crafted_own")
        for href in _guild_cards(mine):
            assert client.get(href).status_code == 200, href


def describe_runs_a_guild():
    def _request(member: Member, role: str | None = None) -> HttpRequest:
        request = RequestFactory().get("/")
        request.user = member.user
        request.session = {"view_as_role": role} if role else {}
        request.view_as = ViewAs.for_request(request)
        return request

    def it_is_true_for_an_admin_without_a_query(django_assert_num_queries, client: Client):
        member = _login(client, "gt_runs_admin", superuser=True)
        request = _request(member)
        with django_assert_num_queries(0):
            assert runs_a_guild(request) is True

    def it_is_true_for_guild_staff(client: Client):
        member = _login(client, "gt_runs_staff")
        GuildStaffMembershipFactory(member=member)
        assert runs_a_guild(_request(member)) is True

    def it_is_false_for_a_plain_member(client: Client):
        assert runs_a_guild(_request(_login(client, "gt_runs_member"))) is False


def describe_guild_tools_guilds():
    def _request(member: Member, query: str = "") -> HttpRequest:
        request = RequestFactory().get("/" + query)
        request.user = member.user
        request.session = {}
        request.view_as = ViewAs.for_request(request)
        return request

    def it_has_no_selection_and_no_picker_with_no_guild(client: Client):
        picked = GuildToolsGuilds.for_request(_request(_login(client, "gt_none")))
        assert picked.guilds == []
        assert picked.selected is None
        assert picked.shows_picker is False

    def it_shows_no_picker_for_one_guild(client: Client):
        member = _login(client, "gt_one")
        guild = GuildFactory(guild_lead=member)
        picked = GuildToolsGuilds.for_request(_request(member))
        assert picked.selected == guild
        assert picked.shows_picker is False

    def it_picks_the_asked_guild_from_two(client: Client):
        member = _login(client, "gt_two_model")
        GuildFactory(name="Aa Model", guild_lead=member)
        second = GuildFactory(name="Bb Model", guild_lead=member)
        picked = GuildToolsGuilds.for_request(_request(member, f"?guild={second.pk}"))
        assert picked.selected == second
        assert picked.shows_picker is True


def describe_the_titles():
    def it_names_the_two_pages_in_felix_s_words():
        assert ADMIN_TOOLS_TITLE == "Admin Tools"
        assert GUILD_TOOLS_TITLE == "Guild Tools"
