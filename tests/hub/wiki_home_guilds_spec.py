"""Specs for the wiki home as a collection of guild wikis (#1531 part 2).

The Guild Wikis grid (space wide, then the member's guilds, then every other guild with a page),
what one guild card says, the quiet chip row for the guilds nobody has written for, Recently
Updated in the aside, the old ``?guild=`` and ``?kind=`` filters' redirects, the search page's
scope chip, and the query count that must not grow with the wiki.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from membership.models import Guild, Member, SetupPermission, WikiPage
from membership.wiki_guild import _when
from tests.features import turn_on
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    WikiAttachmentFactory,
    WikiPageFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _wiki_on(db):
    return turn_on("wiki")


def _login(
    client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER, status: str = Member.Status.ACTIVE
) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.status = status
    member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return user


def _join(user: User, *guilds: Guild) -> None:
    for guild in guilds:
        GuildMembershipFactory(guild=guild, member=user.member)


def _home(client: Client) -> Any:
    response = client.get(reverse("hub_wiki_home"))
    assert response.status_code == 200
    return response


def _card_names(response: Any) -> list[str]:
    """The grid in order, space wide as "space"."""
    return [
        card["guild"].name if card["guild"] is not None else "space" for card in response.context["wiki_guild_cards"]
    ]


def _card(response: Any, name: str) -> dict[str, Any]:
    return next(
        card
        for card in response.context["wiki_guild_cards"]
        if (card["guild"].name if card["guild"] is not None else "space") == name
    )


def _chip_names(response: Any) -> list[str]:
    return [chip["guild"].name for chip in response.context["wiki_quiet_guilds"]]


def _age(page: WikiPage, days: int) -> WikiPage:
    """Move a page's updated_at back ``days`` days, past the auto_now save."""
    WikiPage.objects.filter(pk=page.pk).update(updated_at=timezone.now() - timedelta(days=days))
    page.refresh_from_db()
    return page


def describe_the_guild_wikis_grid():
    def it_orders_space_wide_then_the_members_guilds_then_every_other_guild_with_a_page(client: Client):
        user = _login(client, "grid_two_guilds")
        ceramics = GuildFactory(name="Ceramics Guild")
        wood = GuildFactory(name="Woodworking Guild")
        _join(user, wood, ceramics)
        WikiPageFactory(guild=ceramics, title="Skutt Kiln")
        WikiPageFactory(guild=GuildFactory(name="Writers Guild"), title="About Writers")
        WikiPageFactory(guild=GuildFactory(name="Art Framing Guild"), title="Mat Cutter")
        GuildFactory(name="Music Guild")
        response = _home(client)
        assert _card_names(response) == [
            "space",
            "Ceramics Guild",
            "Woodworking Guild",
            "Art Framing Guild",
            "Writers Guild",
        ]
        assert [card["is_yours"] for card in response.context["wiki_guild_cards"]] == [
            False,
            True,
            True,
            False,
            False,
        ]
        assert _chip_names(response) == ["Music Guild"]

    def it_shows_a_member_in_no_guild_space_wide_the_guilds_with_pages_then_the_chips(client: Client):
        _login(client, "grid_no_guild")
        WikiPageFactory(guild=GuildFactory(name="Writers Guild"), title="About Writers")
        GuildFactory(name="Tech Guild")
        GuildFactory(name="Glass Guild")
        response = _home(client)
        assert _card_names(response) == ["space", "Writers Guild"]
        assert _chip_names(response) == ["Glass Guild", "Tech Guild"]

    def it_orders_an_admin_the_same_way(client: Client):
        user = _login(client, "grid_admin", fog_role=Member.FogRole.ADMIN)
        ceramics = GuildFactory(name="Ceramics Guild")
        _join(user, ceramics)
        WikiPageFactory(guild=GuildFactory(name="Art Framing Guild"), title="Mat Cutter")
        GuildFactory(name="Music Guild")
        response = _home(client)
        assert _card_names(response) == ["space", "Ceramics Guild", "Art Framing Guild"]
        assert _chip_names(response) == ["Music Guild"]

    def it_links_every_card_to_its_landing(client: Client):
        _login(client, "grid_links")
        guild = GuildFactory(name="Writers Guild")
        WikiPageFactory(guild=guild, title="About Writers")
        response = _home(client)
        html = response.content.decode()
        assert (
            f'<a href="{reverse("hub_wiki_guild", args=["space-wide"])}" class="hub-card pl-wp-guildcard pl-wp-guildcard--space">'
            in html
        )
        assert f'<a href="{reverse("hub_wiki_guild", args=[guild.slug])}" class="hub-card pl-wp-guildcard">' in html
        assert "Browse &rarr;" in html

    def it_rings_the_guild_wikis_card_for_guidance(client: Client):
        _login(client, "grid_guidance")
        assert 'data-guidance-target="wiki.guilds"' in _home(client).content.decode()

    def it_shows_a_guilds_logo_and_none_for_a_guild_without_one(client: Client):
        _login(client, "grid_logos")
        WikiPageFactory(guild=GuildFactory(name="Ceramics Guild"), title="Skutt Kiln")
        WikiPageFactory(guild=GuildFactory(name="Quiet Hobby Guild"), title="One Page")
        html = _home(client).content.decode()
        assert 'class="pl-wp-guildcard__logo" src="/static/img/guild_logos/ceramics_color.svg"' in html
        assert "guild_logos/None" not in html
        assert "guild_logos/_color" not in html

    def describe_a_hidden_guild():
        # The sidebar's rule (sidebar_guilds): admins, and the guild's own lead and staff.
        def it_is_left_out_for_a_member(client: Client):
            _login(client, "hidden_member")
            hidden = GuildFactory(name="Hidden Guild", is_active=False)
            WikiPageFactory(guild=hidden, title="Secret Page")
            GuildFactory(name="Empty Hidden Guild", is_active=False)
            response = _home(client)
            assert "Hidden Guild" not in _card_names(response)
            assert _chip_names(response) == []
            # Recently Updated follows the same rule, so the page is nowhere on the home.
            assert response.context["wiki_recent_rows"] == []
            assert "Secret Page" not in response.content.decode()

        def it_shows_for_an_admin(client: Client):
            _login(client, "hidden_admin", fog_role=Member.FogRole.ADMIN)
            WikiPageFactory(guild=GuildFactory(name="Hidden Guild", is_active=False), title="Secret Page")
            GuildFactory(name="Empty Hidden Guild", is_active=False)
            response = _home(client)
            assert _card_names(response) == ["space", "Hidden Guild"]
            assert _chip_names(response) == ["Empty Hidden Guild"]

        def it_shows_for_its_own_staff(client: Client):
            user = _login(client, "hidden_staff")
            hidden = GuildFactory(name="Hidden Guild", is_active=False)
            GuildStaffMembershipFactory(guild=hidden, member=user.member)
            WikiPageFactory(guild=hidden, title="Secret Page")
            assert _card_names(_home(client)) == ["space", "Hidden Guild"]


def describe_a_guild_card():
    def it_counts_pages_and_files_and_says_what_is_inside(client: Client):
        _login(client, "card_counts")
        guild = GuildFactory(name="Ceramics Guild")
        for title in ("Skutt Kiln", "Wheel"):
            WikiPageFactory(guild=guild, title=title, kind=WikiPage.Kind.MACHINE)
        for title in ("Loading the Kiln", "Reclaiming Clay"):
            WikiPageFactory(guild=guild, title=title, kind=WikiPage.Kind.HOWTO)
        for title in ("Cone Chart", "Glaze Sheet", "Price List"):
            WikiPageFactory(guild=guild, title=title, kind=WikiPage.Kind.DOCUMENT)
        response = _home(client)
        card = _card(response, "Ceramics Guild")
        assert card["count_line"] == "4 pages, 3 files · updated today"
        # Each item stays whole, so "how-tos" never breaks at its hyphen.
        assert (
            '<span class="pl-wp-guildcard__inside-item">2 machines</span>, '
            '<span class="pl-wp-guildcard__inside-item">2 how-tos</span>, '
            '<span class="pl-wp-guildcard__inside-item">3 files</span></span>'
        ) in response.content.decode()
        assert card["inside_parts"] == ["2 machines", "2 how-tos", "3 files"]

    def it_writes_singulars_and_a_guild_of_files_alone(client: Client):
        _login(client, "card_singulars")
        writers = GuildFactory(name="Writers Guild")
        WikiPageFactory(guild=writers, title="About Writers", kind=WikiPage.Kind.GUILD_INFO)
        glass = GuildFactory(name="Glass Guild")
        WikiPageFactory(guild=glass, title="Kiln Chart", kind=WikiPage.Kind.DOCUMENT)
        response = _home(client)
        assert _card(response, "Writers Guild")["count_line"] == "1 page · updated today"
        assert _card(response, "Writers Guild")["inside_parts"] == ["1 guild info page"]
        assert _card(response, "Glass Guild")["count_line"] == "1 file · updated today"

    def it_dates_the_card_from_its_newest_written_page_only(client: Client):
        # A stub's date is the day a command made it, which is no news.
        _login(client, "card_stub_date")
        guild = GuildFactory(name="Wood Guild")
        WikiPageFactory(guild=guild, title="Dust Collection", seeded=True)
        assert _card(_home(client), "Wood Guild")["count_line"] == "1 page"

    def it_shows_the_three_newest_titles_written_ones_first(client: Client):
        _login(client, "card_titles")
        guild = GuildFactory(name="Wood Guild")
        _age(WikiPageFactory(guild=guild, title="Oldest Written"), 9)
        _age(WikiPageFactory(guild=guild, title="Older Written"), 5)
        _age(WikiPageFactory(guild=guild, title="Newer Written"), 3)
        WikiPageFactory(guild=guild, title="Brand New Stub", seeded=True)
        card = _card(_home(client), "Wood Guild")
        assert [row["page"].title for row in card["titles"]] == ["Newer Written", "Older Written", "Oldest Written"]

    def it_fills_up_with_stubs_when_fewer_than_three_are_written(client: Client):
        _login(client, "card_titles_stubs")
        guild = GuildFactory(name="Wood Guild")
        _age(WikiPageFactory(guild=guild, title="Written"), 5)
        WikiPageFactory(guild=guild, title="Stub", seeded=True)
        card = _card(_home(client), "Wood Guild")
        assert [row["page"].title for row in card["titles"]] == ["Written", "Stub"]

    def it_names_a_files_type_where_a_page_shows_its_date(client: Client):
        _login(client, "card_file_type")
        guild = GuildFactory(name="Ceramics Guild")
        document = WikiPageFactory(guild=guild, title="Cone Chart", kind=WikiPage.Kind.DOCUMENT)
        WikiAttachmentFactory(page=document, as_file=True)
        WikiPageFactory(guild=guild, title="Skutt Kiln", kind=WikiPage.Kind.MACHINE)
        response = _home(client)
        whens = {row["page"].title: row["when"] for row in _card(response, "Ceramics Guild")["titles"]}
        assert whens == {"Cone Chart": "PDF", "Skutt Kiln": "today"}
        assert (
            '<span class="pl-wp-guildcard__page">Cone Chart</span><span class="hub-text-muted pl-wp-guildcard__when">PDF</span>'
            in response.content.decode()
        )

    def describe_the_space_wide_card():
        def it_counts_the_role_guides_apart_and_leaves_them_out_of_the_titles(client: Client):
            _login(client, "card_space")
            WikiPageFactory(title="Where Things Are", kind=WikiPage.Kind.HOWTO)
            for permission in list(SetupPermission.values)[:2]:
                WikiPageFactory(title=f"Guide {permission}", guide_for=permission, official=True)
            response = _home(client)
            card = _card(response, "space")
            assert card["count_line"] == "Space wide · 1 page, 2 role guides · updated today"
            assert card["inside_parts"] == ["1 how-to", "2 role guides"]
            assert [row["page"].title for row in card["titles"]] == ["Where Things Are"]
            assert card["url"] == reverse("hub_wiki_guild", args=["space-wide"])

        def it_says_no_pages_yet_on_an_empty_wiki(client: Client):
            _login(client, "card_space_empty")
            card = _card(_home(client), "space")
            assert card["count_line"] == "No pages yet"
            assert card["titles"] == []

    def describe_an_empty_guild_of_the_members_own():
        def it_invites_the_first_page_and_a_file(client: Client):
            user = _login(client, "card_empty_own")
            guild = GuildFactory(name="Tech Guild")
            _join(user, guild)
            html = _home(client).content.decode()
            assert "Nobody has written anything for the Tech Guild yet." in html
            assert (
                f'<a href="{reverse("hub_wiki_new")}?guild={guild.slug}" class="pl-wp-guildcard__action">+ Start the First Page</a>'
                in html
            )
            assert (
                f'<a href="{reverse("hub_wiki_upload")}?guild={guild.slug}" class="pl-wp-guildcard__action">&#8593; Upload A File</a>'
                in html
            )
            assert (
                f'<a href="{reverse("hub_wiki_guild", args=[guild.slug])}" class="pl-wp-guildcard__name">Tech Guild</a>'
                in html
            )

        def it_never_reaches_someone_who_cannot_write(client: Client):
            # Writing takes an active membership, and so does the member role a joined guild is
            # read through: an invited member's guild is a quiet chip, never an empty own card,
            # so the card's two links only ever reach someone who may use them.
            user = _login(client, "card_empty_invited", status=Member.Status.INVITED)
            guild = GuildFactory(name="Tech Guild")
            _join(user, guild)
            response = _home(client)
            html = response.content.decode()
            assert _chip_names(response) == ["Tech Guild"]
            assert "Nobody has written anything for the Tech Guild yet." not in html
            assert "+ Start the First Page" not in html


def describe_the_quiet_chip_row():
    def it_lists_the_guilds_with_nothing_written_as_links_to_their_landings(client: Client):
        _login(client, "chips_present")
        guild = GuildFactory(name="Art Framing Guild")
        GuildFactory(name="Quiet Hobby Guild")
        html = _home(client).content.decode()
        assert "Nothing written yet for these guilds. Open one to start its wiki." in html
        assert (
            f'<a href="{reverse("hub_wiki_guild", args=[guild.slug])}" class="pl-wp-chip"><img src="/static/img/guild_logos/art_framing_color.svg" width="20" height="20" alt="">Art Framing</a>'
            in html
        )
        assert 'class="pl-wp-chip">Quiet Hobby</a>' in html

    def it_is_absent_when_every_guild_has_a_page_or_is_the_members(client: Client):
        user = _login(client, "chips_absent")
        _join(user, GuildFactory(name="Tech Guild"))
        WikiPageFactory(guild=GuildFactory(name="Writers Guild"), title="About Writers")
        response = _home(client)
        assert response.context["wiki_quiet_guilds"] == []
        assert "Nothing written yet for these guilds." not in response.content.decode()


def describe_recently_updated():
    def it_lists_written_pages_newest_first_with_their_scope_and_leaves_out_guides_and_stubs(client: Client):
        _login(client, "recent_rows")
        guild = GuildFactory(name="Ceramics Guild")
        _age(WikiPageFactory(guild=guild, title="Skutt Kiln"), 2)
        WikiPageFactory(title="Where Things Are")
        WikiPageFactory(title="Instructor Guide", guide_for=SetupPermission.INSTRUCTOR, official=True)
        WikiPageFactory(title="Dust Collection", seeded=True)
        response = _home(client)
        rows = response.context["wiki_recent_rows"]
        assert [(row["page"].title, row["scope"]) for row in rows] == [
            ("Where Things Are", "Space wide"),
            ("Skutt Kiln", "Ceramics Guild"),
        ]
        html = response.content.decode()
        assert f'href="{reverse("hub_wiki_search")}" class="pl-wp-home__seeall">See all</a>' in html
        assert "Space wide &middot; today</span>" in html

    def it_caps_the_list_at_eight(client: Client):
        _login(client, "recent_cap")
        for index in range(10):
            WikiPageFactory(title=f"Page {index}")
        assert len(_home(client).context["wiki_recent_rows"]) == 8


def describe_the_old_home_filters():
    def it_sends_a_guild_to_its_landing(client: Client):
        _login(client, "redirect_guild")
        guild = GuildFactory(name="Wood Guild")
        response = client.get(reverse("hub_wiki_home"), {"guild": guild.slug})
        assert response.status_code == 302
        assert response["Location"] == reverse("hub_wiki_guild", args=[guild.slug])

    def it_sends_space_wide_to_its_landing(client: Client):
        _login(client, "redirect_space")
        response = client.get(reverse("hub_wiki_home"), {"guild": "space-wide"})
        assert response.status_code == 302
        assert response["Location"] == reverse("hub_wiki_guild", args=["space-wide"])

    def it_drops_a_guild_the_request_may_not_open(client: Client):
        # A hidden guild's landing is a 404 to a plain member (can_view_guild), so the home drops it.
        _login(client, "redirect_hidden")
        hidden = GuildFactory(name="Hidden Guild", is_active=False)
        response = client.get(reverse("hub_wiki_home"), {"guild": hidden.slug})
        assert response.status_code == 302
        assert response["Location"] == reverse("hub_wiki_home")

    def it_drops_an_unknown_guild(client: Client):
        _login(client, "redirect_unknown")
        response = client.get(reverse("hub_wiki_home"), {"guild": "no-such-guild"})
        assert response.status_code == 302
        assert response["Location"] == reverse("hub_wiki_home")

    def it_sends_a_kind_to_the_search(client: Client):
        _login(client, "redirect_kind")
        response = client.get(reverse("hub_wiki_home"), {"kind": "machine"})
        assert response.status_code == 302
        assert response["Location"] == f"{reverse('hub_wiki_search')}?kind=machine"

    def it_drops_an_unknown_kind(client: Client):
        _login(client, "redirect_badkind")
        response = client.get(reverse("hub_wiki_home"), {"kind": "bogus"})
        assert response.status_code == 302
        assert response["Location"] == reverse("hub_wiki_home")

    def it_sends_a_guild_and_a_kind_together_to_the_landing(client: Client):
        _login(client, "redirect_both")
        guild = GuildFactory(name="Wood Guild")
        response = client.get(reverse("hub_wiki_home"), {"guild": guild.slug, "kind": "machine"})
        assert response["Location"] == reverse("hub_wiki_guild", args=[guild.slug])


def describe_the_search_pages_scope_chip():
    def it_names_a_guild_as_a_link_to_its_landing(client: Client):
        _login(client, "chip_guild")
        guild = GuildFactory(name="Wood Guild")
        html = client.get(reverse("hub_wiki_search"), {"guild": guild.slug}).content.decode()
        assert (
            f'<a href="{reverse("hub_wiki_guild", args=[guild.slug])}" class="pl-wp-chip__scope">Wood Guild</a>' in html
        )

    def it_names_space_wide_as_a_link_to_its_landing(client: Client):
        _login(client, "chip_space")
        html = client.get(reverse("hub_wiki_search"), {"guild": "space-wide"}).content.decode()
        assert (
            f'<a href="{reverse("hub_wiki_guild", args=["space-wide"])}" class="pl-wp-chip__scope">Space wide</a>'
            in html
        )

    def it_leaves_an_unknown_slug_as_text(client: Client):
        _login(client, "chip_unknown")
        html = client.get(reverse("hub_wiki_search"), {"guild": "no-such-guild"}).content.decode()
        assert "pl-wp-chip__scope" not in html
        assert "no-such-guild" in html


def describe_the_query_count():
    def it_costs_the_same_for_one_page_as_for_thirty_across_ten_guilds(client: Client, monkeypatch):
        # Both sides name one file, so both run the attachments read; the sidebar's New! badges
        # are pinned elsewhere, so the changelog is emptied here as in wiki_views_spec.
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        user = _login(client, "queries_flat")
        first = GuildFactory(name="Guild 0")
        _join(user, first)
        document = WikiPageFactory(guild=first, title="Only File", kind=WikiPage.Kind.DOCUMENT)
        WikiAttachmentFactory(page=document, as_file=True)
        _home(client)
        with CaptureQueriesContext(connection) as one:
            _home(client)
        guilds = [first, *(GuildFactory(name=f"Guild {index}") for index in range(1, 10))]
        for index in range(29):
            guild = guilds[index % 10]
            kind = WikiPage.Kind.DOCUMENT if index % 3 == 0 else WikiPage.Kind.HOWTO
            page = WikiPageFactory(guild=guild, title=f"Page {index}", kind=kind, created_by=MemberFactory())
            if kind == WikiPage.Kind.DOCUMENT:
                WikiAttachmentFactory(page=page, as_file=True)
        with CaptureQueriesContext(connection) as thirty:
            response = _home(client)
        assert WikiPage.objects.count() == 30
        assert len(response.context["wiki_guild_cards"]) == 11
        assert len(thirty) == len(one)


def describe_the_date_on_a_row():
    @pytest.fixture
    def _today():
        with patch("membership.wiki_guild.timezone.localdate", return_value=date(2026, 6, 15)):
            yield

    def _at(year: int, month: int, day: int) -> datetime:
        return timezone.make_aware(datetime(year, month, day, 12, 0))

    def it_says_today(_today):
        assert _when(_at(2026, 6, 15)) == "today"

    def it_gives_the_day_and_month_this_year(_today):
        assert _when(_at(2026, 6, 2)) == "2 Jun"

    def it_adds_the_year_for_another_year(_today):
        assert _when(_at(2025, 12, 2)) == "2 Dec 2025"
