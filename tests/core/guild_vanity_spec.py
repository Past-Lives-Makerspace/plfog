"""BDD specs for the public vanity redirect: members.pastlives.space/g/<slug> → the guild page.

The vanity route is public (no @login_required), reachable on the member host pre-login,
and 302-redirects to the guild page on MEMBER_BASE_URL, which asks for sign in (#1616).
Temporary, so a browser never caches the target and a move reaches every printed QR.
Unknown or soft-deleted slugs 404 (the default Guild manager hides soft-deleted guilds).
"""

from __future__ import annotations

import pytest
from django.test import Client, override_settings
from django.urls import resolve, reverse

from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

VANITY_SETTINGS = dict(MEMBER_BASE_URL="https://members.pastlives.space")


def describe_guild_vanity_redirect():
    @pytest.fixture(autouse=True)
    def _settings():
        with override_settings(**VANITY_SETTINGS):
            yield

    def it_redirects_an_anonymous_visitor_to_the_members_host_guild_page(client: Client):
        guild = GuildFactory(name="Ceramics")
        resp = client.get(f"/g/{guild.slug}/")
        assert resp.status_code == 302
        assert resp["Location"] == f"https://members.pastlives.space/guilds/{guild.slug}/"

    def it_reaches_the_view_without_login_on_the_member_host(client: Client):
        # Proves the view carries no @login_required — an anonymous GET yields the
        # 302 to the guild page (not a bounce to /accounts/login/; the guild page does that).
        guild = GuildFactory(name="Woodworking")
        resp = client.get(f"/g/{guild.slug}/")
        assert resp.status_code == 302
        assert "/accounts/login/" not in resp["Location"]

    def it_resolves_to_the_named_vanity_route(client: Client):
        guild = GuildFactory(name="Fiber Arts")
        match = resolve(f"/g/{guild.slug}/")
        assert match.url_name == "guild_vanity"
        assert reverse("guild_vanity", args=[guild.slug]) == f"/g/{guild.slug}/"

    def it_404s_for_an_unknown_slug(client: Client):
        assert client.get("/g/does-not-exist/").status_code == 404

    def it_404s_for_a_soft_deleted_guild(client: Client):
        guild = GuildFactory(name="Retired Guild")
        slug = guild.slug
        guild.soft_delete()
        assert client.get(f"/g/{slug}/").status_code == 404
