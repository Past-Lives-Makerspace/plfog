"""BDD spec for the guild page <head> (#1616).

Guild pages are members only, so the page names no guilds host anywhere: its canonical is the
members host page's own address, and it carries no Open Graph tags (no link to it is public).
The child's ``extra_head`` still adds to the base's through ``{{ block.super }}``.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings

from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _member_head(client: Client, guild) -> str:
    MembershipPlanFactory()
    client.force_login(User.objects.create_user(username="reader", password="pw", email="reader@example.com"))
    return client.get(f"/guilds/{guild.slug}/").content.decode()


def describe_guild_page_head():
    @pytest.fixture(autouse=True)
    def _hosts():
        with override_settings(MEMBER_BASE_URL="https://members.pastlives.space"):
            yield

    def it_names_no_guilds_host(client: Client):
        guild = GuildFactory(name="Head Guild", about="We turn bowls and spoons.")
        head = _member_head(client, guild)
        assert "guilds.pastlives.space" not in head

    def it_carries_no_open_graph_url_or_title(client: Client):
        guild = GuildFactory(name="Head Guild")
        head = _member_head(client, guild)
        assert 'property="og:url"' not in head
        assert 'property="og:title"' not in head

    def it_keeps_the_base_canonical_on_its_own_address(client: Client):
        guild = GuildFactory(name="Head Guild")
        head = _member_head(client, guild)
        assert f'<link rel="canonical" href="http://testserver/guilds/{guild.slug}/">' in head

    def it_keeps_the_childs_extra_head_via_block_super(client: Client):
        guild = GuildFactory(name="Head Guild")
        head = _member_head(client, guild)
        assert "calendar.css" in head
