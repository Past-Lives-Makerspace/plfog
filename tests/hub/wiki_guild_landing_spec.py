"""Specs for a guild wiki's landing inside the wiki (#1531 part 1): ``/wiki/g/<slug>/``."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from hub.view_as import ROLE_MEMBER
from membership.models import Member, SetupPermission, WikiPage
from tests.features import hide, turn_on
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    WikiPageFactory,
    WikiSearchMissFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _wiki_on(db):
    return turn_on("wiki")


def _member_user(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    return user


def _login(client: Client, username: str, **kwargs: str) -> User:
    user = _member_user(username, **kwargs)
    client.login(username=username, password="pass")
    return user


def _preview_as(client: Client, role: str) -> None:
    """Put an admin into the view_as preview for ``role``, the shipped session idiom."""
    session = client.session
    session["view_as_role"] = role
    session.save()


def _landing(client: Client, slug: str) -> str:
    response = client.get(reverse("hub_wiki_guild", args=[slug]))
    assert response.status_code == 200
    return response.content.decode()


def _guild_page(client: Client, guild) -> str:
    response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
    assert response.status_code == 200
    return response.content.decode()


def _stale(page: WikiPage) -> WikiPage:
    """Push a page past its kind's review interval by moving its whole clock back."""
    WikiPage.objects.filter(pk=page.pk).update(created_at=timezone.now() - timedelta(days=800))
    page.refresh_from_db()
    return page


def _ceramics(lead=None):
    return GuildFactory(name="Ceramics Guild", guild_lead=lead)


def describe_a_guild_landing():
    def it_renders_the_header_for_a_guild_with_pages(client: Client):
        user = _login(client, "landing_member")
        lead = MemberFactory(full_legal_name="Kate Mizuno", preferred_name="")
        guild = _ceramics(lead)
        GuildMembershipFactory(guild=guild, member=user.member)
        WikiPageFactory(guild=guild, title="Skutt Kiln", kind=WikiPage.Kind.MACHINE)
        WikiPageFactory(guild=guild, title="Reclaiming Clay")
        html = _landing(client, guild.slug)
        assert "Ceramics Guild Wiki</h1>" in html
        assert "2 pages from the Ceramics Guild. Kate M. is the guild lead." in html
        assert f'<a href="{reverse("hub_guild_detail", args=[guild.slug])}">Guild Page' in html
        assert f'href="{reverse("hub_wiki_new")}?guild={guild.slug}" class="pl-btn pl-btn--primary">+ New Page' in html
        assert "guild_logos/ceramics_color.svg" in html
        assert "Wiki</a> / Ceramics Guild</nav>" in html
        # The tab's own body, on the same context: the grouped list and the scoped search.
        assert "Skutt Kiln" in html
        assert "Machines <span" in html
        assert f'<input type="hidden" name="guild" value="{guild.slug}">' in html

    def it_omits_the_lead_sentence_and_the_logo_when_the_guild_has_neither(client: Client):
        _login(client, "landing_plain_guild")
        guild = GuildFactory(name="Quiet Hobby Guild")
        WikiPageFactory(guild=guild, title="One Page")
        html = _landing(client, guild.slug)
        assert "1 page from the Quiet Hobby Guild. <a href=" in html
        assert "is the guild lead" not in html
        assert "pl-wp-guildhead__logo" not in html

    def it_renders_an_empty_landing_for_a_guild_with_no_visible_page(client: Client):
        _login(client, "landing_empty")
        guild = _ceramics()
        html = _landing(client, guild.slug)
        assert "0 pages from the Ceramics Guild." in html
        assert "Nothing here yet." in html
        assert "Start the first page for Ceramics Guild" in html

    def it_leaves_another_members_unpublished_page_out(client: Client):
        _login(client, "landing_no_leak")
        guild = _ceramics()
        WikiPageFactory(guild=guild, title="Live Page")
        WikiPageFactory(guild=guild, title="Held Back Page", is_published=False)
        html = _landing(client, guild.slug)
        assert "Live Page" in html
        assert "Held Back Page" not in html
        assert "1 page from the Ceramics Guild." in html

    def describe_a_hidden_guild():
        # The guild page's rule (can_view_guild): private to admins and its own lead and staff.
        def it_answers_404_to_a_plain_member(client: Client):
            _login(client, "landing_hidden_member")
            guild = GuildFactory(name="Hidden Guild", is_active=False, guild_lead=MemberFactory())
            WikiPageFactory(guild=guild, title="Hidden Page")
            response = client.get(reverse("hub_wiki_guild", args=[guild.slug]))
            assert response.status_code == 404
            assert "Hidden Page" not in response.content.decode()

        def it_renders_for_its_lead(client: Client):
            user = _login(client, "landing_hidden_lead")
            guild = GuildFactory(name="Hidden Guild", is_active=False, guild_lead=user.member)
            WikiPageFactory(guild=guild, title="Hidden Page")
            assert "Hidden Page" in _landing(client, guild.slug)

    def it_answers_404_for_an_unknown_slug(client: Client):
        _login(client, "landing_404")
        response = client.get(reverse("hub_wiki_guild", args=["no-such-guild"]))
        assert response.status_code == 404

    def it_requires_login(client: Client):
        guild = _ceramics()
        response = client.get(reverse("hub_wiki_guild", args=[guild.slug]))
        assert response.status_code == 302
        assert "login" in response["Location"]

    def it_stays_reachable_while_the_wiki_switch_is_off(client: Client, _wiki_on):
        hide("wiki")
        _login(client, "landing_switch_off")
        assert "Ceramics Guild Wiki</h1>" in _landing(client, _ceramics().slug)

    def it_hides_new_page_from_someone_who_cannot_write(client: Client):
        _login(client, "landing_viewas_guest", fog_role=Member.FogRole.ADMIN)
        guild = _ceramics()
        WikiPageFactory(guild=guild, title="One Page")
        _preview_as(client, "guest")
        html = _landing(client, guild.slug)
        assert "+ New Page" not in html
        assert "pl-wp-guildhead__actions" not in html


def describe_the_space_wide_landing():
    def it_titles_itself_from_the_brand_and_counts_the_pages(client: Client):
        _login(client, "landing_space")
        WikiPageFactory(title="Door Codes")
        WikiPageFactory(title="Parking")
        WikiPageFactory(guild=_ceramics(), title="Ceramics Only")
        html = _landing(client, "space-wide")
        assert "Past Lives Makerspace Wiki</h1>" in html
        assert "2 pages about the whole space.</p>" in html
        assert "Wiki</a> / Space wide</nav>" in html
        assert "Ceramics Only" not in html
        assert "Guild Page" not in html
        assert f'href="{reverse("hub_wiki_new")}" class="pl-btn pl-btn--primary">+ New Page' in html
        # The brand mark where a guild's logo goes, and the scoped search sends the space wide slug.
        assert 'class="pl-wp-guildhead__logo" src="/static/img/favicon.png"' in html
        assert '<input type="hidden" name="guild" value="space-wide">' in html
        assert "Search the space wide pages" in html

    def it_groups_the_role_guides_last_and_out_of_how_to(client: Client):
        _login(client, "landing_guides")
        WikiPageFactory(title="Plain Howto")
        WikiPageFactory(title="Instructor Guide", guide_for=SetupPermission.INSTRUCTOR, official=True)
        WikiPageFactory(title="Bench Project", kind=WikiPage.Kind.PROJECT)
        html = _landing(client, "space-wide")
        assert html.index("How-To <span") < html.index("Projects <span") < html.index("Role Guides <span")
        how_to = html.split("How-To <span", 1)[1].split("Projects <span", 1)[0]
        assert "Plain Howto" in how_to
        assert "Instructor Guide" not in how_to
        role_guides = html.split("Role Guides <span", 1)[1].split("pl-wp-tab__col--panels", 1)[0]
        assert "Instructor Guide" in role_guides

    def it_shows_every_role_guide_with_no_see_all_cap(client: Client):
        # The search has no facet for guide pages, so a See all would have nowhere to go.
        _login(client, "landing_guides_all")
        permissions = list(SetupPermission.values)[:13]
        for index, permission in enumerate(permissions):
            WikiPageFactory(title=f"Guide Number {index}", guide_for=permission, official=True)
        html = _landing(client, "space-wide")
        assert all(f"Guide Number {index}" in html for index in range(13))
        assert "See All 13" not in html

    def it_gives_a_guild_landing_no_role_guides_group(client: Client):
        # A guide page is space wide by the Guide For picker's rule; a stray one on a guild
        # stays under its kind rather than growing a group the guild never has.
        _login(client, "landing_guild_no_guides")
        guild = _ceramics()
        WikiPageFactory(guild=guild, title="Stray Guide", guide_for=SetupPermission.INSTRUCTOR, official=True)
        html = _landing(client, guild.slug)
        assert "Role Guides" not in html
        assert "Stray Guide" in html.split("How-To <span", 1)[1]

    def it_searches_the_space_wide_pages_from_the_landings_scope(client: Client):
        _login(client, "landing_space_search")
        WikiPageFactory(title="Door Codes")
        WikiPageFactory(guild=_ceramics(), title="Ceramics Only")
        response = client.get(reverse("hub_wiki_search"), {"guild": "space-wide"})
        html = response.content.decode()
        assert "Door Codes" in html
        assert "Ceramics Only" not in html
        assert "1 page about the whole space." in html
        assert ">Space wide" in html


def describe_the_lead_panels():
    def it_shows_them_to_the_guild_lead(client: Client):
        user = _login(client, "landing_lead")
        guild = _ceramics(user.member)
        _stale(WikiPageFactory(guild=guild, kind=WikiPage.Kind.MACHINE, title="Old Kiln"))
        WikiSearchMissFactory(guild=guild, query="glaze recipe")
        html = _landing(client, guild.slug)
        assert "Overdue For Review" in html
        assert "Searches That Found Nothing" in html
        assert "glaze recipe" in html
        assert "pl-wp-tab__grid--lead" in html
        assert "What members looked for in Ceramics Guild in the last 30 days" in html

    def it_hides_them_from_a_plain_member(client: Client):
        user = _login(client, "landing_member_no_panels")
        guild = _ceramics()
        GuildMembershipFactory(guild=guild, member=user.member)
        _stale(WikiPageFactory(guild=guild, kind=WikiPage.Kind.MACHINE))
        WikiSearchMissFactory(guild=guild)
        html = _landing(client, guild.slug)
        assert "Overdue For Review" not in html
        assert "Searches That Found Nothing" not in html

    def it_hides_them_from_the_lead_of_another_guild(client: Client):
        user = _login(client, "landing_other_lead")
        _ceramics(user.member)
        other = GuildFactory(name="Woodworking Guild")
        _stale(WikiPageFactory(guild=other, kind=WikiPage.Kind.MACHINE, title="Old Saw"))
        WikiSearchMissFactory(guild=other, query="blade change")
        html = _landing(client, other.slug)
        assert "Old Saw" in html
        assert "Overdue For Review" not in html
        assert "Searches That Found Nothing" not in html
        assert "pl-wp-tab__grid--lead" not in html

    def describe_on_space_wide():
        def it_shows_them_to_an_admin(client: Client):
            _login(client, "landing_space_admin", fog_role=Member.FogRole.ADMIN)
            _stale(WikiPageFactory(kind=WikiPage.Kind.MACHINE, title="Old Space Machine"))
            WikiSearchMissFactory(query="where is the mop")
            html = _landing(client, "space-wide")
            assert "Overdue For Review" in html
            assert "Searches That Found Nothing" in html
            assert "What members looked for across the whole wiki in the last 30 days" in html
            assert "where is the mop" in html
            # The miss row's controls work the space wide scope: no guild in the links.
            assert f'<a href="{reverse("hub_wiki_new")}?title=where%20is%20the%20mop"' in html
            assert '<input type="hidden" name="guild" value="">' in html

        def it_hides_them_and_a_held_page_from_an_admin_previewing_as_a_member(client: Client):
            _login(client, "landing_space_admin_preview", fog_role=Member.FogRole.ADMIN)
            _stale(WikiPageFactory(kind=WikiPage.Kind.MACHINE, title="Old Space Machine"))
            WikiSearchMissFactory(query="where is the mop")
            WikiPageFactory(title="Held Space Page", is_published=False)
            _preview_as(client, ROLE_MEMBER)
            html = _landing(client, "space-wide")
            assert "Old Space Machine" in html
            assert "Overdue For Review" not in html
            assert "Searches That Found Nothing" not in html
            assert "Held Space Page" not in html

        def it_hides_them_from_a_guild_lead(client: Client):
            user = _login(client, "landing_space_lead")
            _ceramics(user.member)
            _stale(WikiPageFactory(kind=WikiPage.Kind.MACHINE))
            WikiSearchMissFactory()
            html = _landing(client, "space-wide")
            assert "Overdue For Review" not in html
            assert "Searches That Found Nothing" not in html


def describe_the_links_into_a_landing():
    def it_sends_the_page_breadcrumb_to_the_landing(client: Client):
        _login(client, "landing_breadcrumb")
        guild = _ceramics()
        page = WikiPageFactory(guild=guild, title="Skutt Kiln")
        html = client.get(page.get_absolute_url()).content.decode()
        assert f'<a href="{reverse("hub_wiki_guild", args=[guild.slug])}">Ceramics Guild</a>' in html

    def it_links_the_guild_tab_to_the_landing(client: Client):
        _login(client, "landing_from_tab")
        guild = _ceramics()
        WikiPageFactory(guild=guild, title="Skutt Kiln")
        html = _guild_page(client, guild)
        assert (
            f'<a href="{reverse("hub_wiki_guild", args=[guild.slug])}" class="pl-wp-tab__search-link" data-guidance-target="guild.wiki-browse">Browse the Ceramics Guild Wiki'
            in html
        )
        # Not on the landing itself, where it would point at the page it is on.
        assert "Browse the Ceramics Guild Wiki" not in _landing(client, guild.slug)

    def it_keeps_both_ways_out_of_an_empty_tab(client: Client):
        _login(client, "landing_from_empty_tab")
        guild = _ceramics()
        html = _guild_page(client, guild)
        assert "Browse the Ceramics Guild Wiki" in html
        assert "Browse the Whole Wiki" in html
        assert reverse("hub_wiki_guild", args=[guild.slug]) in html


def describe_the_query_budget():
    def it_stays_flat_between_one_page_and_thirty(client: Client):
        user = _login(client, "landing_budget")
        small = GuildFactory(name="Small Guild", guild_lead=user.member)
        large = GuildFactory(name="Large Guild", guild_lead=user.member)
        WikiPageFactory(guild=small, title="Only Page")
        for index in range(30):
            WikiPageFactory(guild=large, title=f"Large {index}", created_by=MemberFactory())
        _landing(client, small.slug)  # warm any per-process caches first
        with CaptureQueriesContext(connection) as small_ctx:
            _landing(client, small.slug)
        with CaptureQueriesContext(connection) as large_ctx:
            _landing(client, large.slug)
        assert len(large_ctx.captured_queries) == len(small_ctx.captured_queries)

    def it_stays_flat_on_space_wide_too(client: Client):
        _login(client, "landing_budget_space", fog_role=Member.FogRole.ADMIN)
        WikiPageFactory(title="Only Page")
        _landing(client, "space-wide")
        with CaptureQueriesContext(connection) as one_ctx:
            _landing(client, "space-wide")
        for index, permission in enumerate(list(SetupPermission.values)[:10]):
            WikiPageFactory(title=f"Guide {index}", guide_for=permission, official=True, created_by=MemberFactory())
        for index in range(20):
            WikiPageFactory(title=f"Space {index}", created_by=MemberFactory())
        with CaptureQueriesContext(connection) as many_ctx:
            _landing(client, "space-wide")
        assert len(many_ctx.captured_queries) == len(one_ctx.captured_queries)


def describe_one_new_page_button():
    """The landing's header carries + New Page, so the tab's + Start A Page stays on the guild page only."""

    def it_offers_new_page_once_on_a_landing_with_pages(client: Client):
        _login(client, "landing_one_button")
        guild = _ceramics()
        WikiPageFactory(guild=guild, title="Skutt Kiln")
        html = _landing(client, guild.slug)
        assert html.count("+ Start A Page") == 0
        assert html.count("+ New Page") == 1

    def it_offers_new_page_once_on_an_empty_landing(client: Client):
        _login(client, "landing_one_button_empty")
        guild = _ceramics()
        html = _landing(client, guild.slug)
        assert html.count("+ Start A Page") == 0
        assert html.count("+ New Page") == 1

    def it_keeps_the_guild_tab_button(client: Client):
        _login(client, "landing_tab_keeps_button")
        guild = _ceramics()
        assert _guild_page(client, guild).count("+ Start A Page") == 1
