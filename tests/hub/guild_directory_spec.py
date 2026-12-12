"""BDD specs for the guild directory, members only since #1616."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client

from tests.membership.factories import GuildFactory, MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _get(client: Client, path: str = "/guilds/"):
    if not client.session.get("_auth_user_id"):
        MembershipPlanFactory()
        client.force_login(User.objects.create_user(username="viewer", password="pw", email="viewer@example.com"))
    return client.get(path)


def describe_guild_directory():
    def it_renders_200_for_a_member(client: Client):
        GuildFactory(name="Woodworking")
        assert _get(client).status_code == 200

    def it_lists_active_guilds(client: Client):
        GuildFactory(name="Ceramics Guild")
        assert b"Ceramics Guild" in _get(client).content

    def it_orders_featured_first_then_alphabetical(client: Client):
        GuildFactory(name="Zebra Guild")
        GuildFactory(name="Alpha Guild")
        GuildFactory(name="Featured Guild", is_featured=True)
        body = _get(client).content.decode()
        assert body.index("Featured Guild") < body.index("Alpha Guild") < body.index("Zebra Guild")

    def it_excludes_inactive_and_soft_deleted_guilds(client: Client):
        GuildFactory(name="Inactive Guild", is_active=False)
        gone = GuildFactory(name="Deleted Guild")
        gone.soft_delete()
        body = _get(client).content
        assert b"Inactive Guild" not in body
        assert b"Deleted Guild" not in body

    def it_shows_the_member_count_never_member_names(client: Client):
        # Count-only: the directory card shows the numeric count chip, never a name.
        MembershipPlanFactory()
        guild = GuildFactory(name="Roster Guild", show_members=True)
        member = MemberFactory(full_legal_name="Prudence Privatename", show_in_directory=True)
        from membership.models import GuildMembership

        GuildMembership.objects.create(guild=guild, member=member)
        body = _get(client).content
        assert b"1 member" in body
        assert b"Prudence Privatename" not in body

    def it_shows_an_empty_state_when_no_guilds(client: Client):
        assert b"No guilds are listed yet" in _get(client).content

    def it_renders_in_the_member_chrome(client: Client):
        GuildFactory(name="Chrome Guild")
        body = _get(client).content
        assert b"hub-sidebar" in body
        assert b"cp-topbar" not in body
