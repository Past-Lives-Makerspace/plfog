"""BDD spec for the virtual "[Guild] Classes" link injected into guild_detail.

The link is prepended to the Links card's ``links`` context so it always leads — present
even on a bare guild with zero GuildLinks and zero classes — with real GuildLink rows
following it. The page is members only (#1616), so its URL is always root-relative.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from membership.models import VirtualLink
from tests.membership.factories import GuildFactory, GuildLinkFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def client(client: Client) -> Client:
    """A member's client: guild pages ask anyone signed out to sign in (#1616)."""
    MembershipPlanFactory()
    client.force_login(User.objects.create_user(username="viewer", password="pw", email="viewer@example.com"))
    return client


def describe_guild_detail_classes_link():
    def it_prepends_the_virtual_classes_link_to_links(client: Client):
        guild = GuildFactory(name="Ceramics")
        GuildLinkFactory(guild=guild, label="Discord", url="https://discord.example")

        response = client.get(f"/guilds/{guild.slug}/")

        links = response.context["links"]
        assert isinstance(links[0], VirtualLink)
        assert links[0].label == "Ceramics Classes"
        assert links[0].url == f"/classes/?guild={guild.slug}"

    def it_shows_the_link_with_zero_guildlinks_and_zero_classes(client: Client):
        # A brand-new guild: no GuildLink rows, no classes. The Links card must still
        # render because `links` is never empty, and the virtual link must appear.
        guild = GuildFactory(name="Bare Guild")

        body = client.get(f"/guilds/{guild.slug}/").content.decode()

        assert '<h3 class="hub-detail-label">Links</h3>' in body
        assert f'<a href="/classes/?guild={guild.slug}" target="_blank" rel="noopener">Bare Guild Classes</a>' in body

    def it_still_renders_real_guild_links_after_the_virtual_one(client: Client):
        guild = GuildFactory(name="Ceramics")
        GuildLinkFactory(guild=guild, label="Discord", url="https://discord.example", sort_order=0)

        response = client.get(f"/guilds/{guild.slug}/")

        links = response.context["links"]
        assert links[0].label == "Ceramics Classes"
        assert links[1].label == "Discord"
