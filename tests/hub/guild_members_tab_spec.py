"""BDD specs for the guild page's Members tab (#1723).

Shown to the guild's lead, its staff and admins (the Cubbies rule, view_as aware), never to a plain
member or a follower. Lists every follower with photo or initials, name, how and when they joined,
Discord linked or not, a status pill for an account that is not Active, and the guild's orientation
types each one holds, with All, Oriented and Not Oriented chips. Read only: no email, no Discord.
Assertions anchor on markup and factory strings (STANDARDS.md, section 8).
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.urls import reverse

from membership.models import GuildMembership, Member
from tests.membership.factories import (
    CubbyFactory,
    CubbyRentalFactory,
    EquipmentFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationRecordFactory,
    OrientationTypeFactory,
    ShelfUnitFactory,
)

pytestmark = pytest.mark.django_db


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["fog_role", "status"])
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return member


def _page(client: Client, guild) -> str:
    response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
    assert response.status_code == 200
    return response.content.decode()


def _pane(content: str) -> str:
    return content.split("data-guild-members-pane>", 1)[1].split("data-guild-members-pane", 1)[0]


def describe_who_sees_the_tab():
    def it_shows_the_tab_and_its_deep_link_to_the_lead(client: Client):
        lead = _login(client, "gm_lead")
        guild = GuildFactory(guild_lead=lead)
        content = _page(client, guild)
        assert (
            '@click="section = \'members\'" data-guild-tab="members" data-guidance-target="guild.members-tab">Members</button>'
            in content
        )
        assert "if (t === 'members') section = 'members';" in content
        assert "css/guild-members.css" in content

    def it_shows_the_tab_to_staff_and_admins(client: Client):
        guild = GuildFactory()
        staffer = _login(client, "gm_staff")
        GuildStaffMembershipFactory(guild=guild, member=staffer)
        assert 'data-guild-tab="members"' in _page(client, guild)
        client.logout()
        _login(client, "gm_admin", fog_role=Member.FogRole.ADMIN)
        assert 'data-guild-tab="members"' in _page(client, guild)

    def it_hides_the_tab_from_a_follower_and_another_guilds_lead(client: Client):
        guild = GuildFactory()
        follower = _login(client, "gm_follower")
        GuildMembershipFactory(guild=guild, member=follower)
        GuildFactory(guild_lead=follower)
        content = _page(client, guild)
        assert 'data-guild-tab="members"' not in content
        assert "data-guild-members-pane" not in content
        assert "if (t === 'members')" not in content
        assert "css/guild-members.css" not in content

    def it_hides_the_tab_from_an_admin_previewing_as_a_member(client: Client):
        guild = GuildFactory()
        _login(client, "gm_preview", fog_role=Member.FogRole.ADMIN)
        session = client.session
        session["view_as_role"] = "member"
        session.save()
        assert 'data-guild-tab="members"' not in _page(client, guild)


def describe_the_list():
    def it_lists_each_follower_with_joined_discord_and_status(client: Client):
        lead = _login(client, "gm_list_lead")
        guild = GuildFactory(guild_lead=lead)
        active = MemberFactory(preferred_name="Wren", pronouns="she/her", discord_handle="wren_makes")
        Member.objects.filter(pk=active.pk).update(discord_user_id="123456789012345678")
        lapsed = MemberFactory(preferred_name="Ash", status=Member.Status.FORMER)
        GuildMembershipFactory(guild=guild, member=active, source=GuildMembership.Source.DISCORD)
        GuildMembershipFactory(guild=guild, member=lapsed, source=GuildMembership.Source.INVITE)
        GuildMembershipFactory(guild=GuildFactory(), member=MemberFactory(preferred_name="Elsewhere"))
        pane = _pane(_page(client, guild))
        assert pane.count('data-testid="guild-member-row"') == 2
        assert "Elsewhere" not in pane
        assert "2 members follow this guild" in pane
        assert "Wren" in pane and "she/her" in pane and "wren_makes" in pane
        assert "Discord reaction" in pane and "Accepted an invite" in pane
        assert '<span class="hub-pill hub-pill--ok">Linked</span>' in pane
        assert '<span class="hub-pill hub-pill--neutral">Not Linked</span>' in pane
        assert 'data-fact="status">Former</span>' in pane
        assert pane.count('data-fact="status"') == 1
        assert mail.outbox == []

    def it_shows_photo_pronouns_and_discord_handle_whatever_the_directory_privacy(client: Client):
        lead = _login(client, "gm_privacy_lead")
        guild = GuildFactory(guild_lead=lead)
        hidden = MemberFactory(
            preferred_name="Private Pat",
            pronouns="xe/xem",
            discord_handle="pat_private",
            show_in_directory=False,
            directory_visibility={"profile_photo": False, "pronouns": False, "discord_handle": False},
        )
        Member.objects.filter(pk=hidden.pk).update(profile_photo="members/profile/pat.jpg")
        GuildMembershipFactory(guild=guild, member=hidden)
        pane = _pane(_page(client, guild))
        assert "Private Pat" in pane and "xe/xem" in pane and "pat_private" in pane
        assert "members/profile/pat.jpg" in pane
        assert "pl-guild-members-table__avatar--initials" not in pane

    def it_marks_oriented_and_not_oriented_with_chip_counts(client: Client):
        lead = _login(client, "gm_orient_lead")
        guild = GuildFactory(guild_lead=lead)
        lathe = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=guild), name="Lathe Checkout")
        oriented = MemberFactory(preferred_name="Oriented Olive")
        GuildMembershipFactory(guild=guild, member=oriented)
        GuildMembershipFactory(guild=guild, member=MemberFactory(preferred_name="New Nell"))
        OrientationRecordFactory(member=oriented, orientation_type=lathe)
        pane = _pane(_page(client, guild))
        assert f'data-orientation-type="{lathe.pk}">Lathe Checkout</span>' in pane
        assert '<span class="hub-pill hub-pill--warn">Not Oriented</span>' in pane
        assert 'data-members-filter="oriented">Oriented <span class="pl-guild-members__chip-count">1</span>' in pane
        assert 'data-members-filter="not">Not Oriented <span class="pl-guild-members__chip-count">1</span>' in pane
        assert 'data-oriented="yes"' in pane and 'data-oriented="no"' in pane
        assert 'data-guidance-target="guild.members-filter"' in pane
        assert 'data-testid="guild-members-filter-empty"' not in pane

    def it_says_when_a_filter_would_show_nobody(client: Client):
        lead = _login(client, "gm_filter_lead")
        guild = GuildFactory(guild_lead=lead)
        GuildMembershipFactory(guild=guild, member=MemberFactory())
        pane = _pane(_page(client, guild))
        assert "Nobody who follows this guild is oriented yet." in pane
        assert "Everyone who follows this guild is oriented." not in pane

    def it_shows_the_empty_state_when_nobody_follows(client: Client):
        lead = _login(client, "gm_empty_lead")
        guild = GuildFactory(guild_lead=lead)
        pane = _pane(_page(client, guild))
        assert "Nobody follows this guild yet." in pane
        assert "0 members follow this guild" in pane
        assert "data-members-filter" not in pane

    def it_offers_email_and_admin_only_manage_members(client: Client):
        lead = _login(client, "gm_menu_lead")
        guild = GuildFactory(guild_lead=lead)
        follower = MemberFactory(_pre_signup_email="follower@example.com")
        GuildMembershipFactory(guild=guild, member=follower)
        GuildMembershipFactory(guild=guild, member=MemberFactory(_pre_signup_email=""))
        pane = _pane(_page(client, guild))
        assert 'href="mailto:follower@example.com"' in pane
        assert "No email on file" in pane
        assert 'data-testid="guild-member-manage"' not in pane
        client.logout()
        _login(client, "gm_menu_admin", fog_role=Member.FogRole.ADMIN)
        pane = _pane(_page(client, guild))
        assert reverse("hub_admin_member_edit", args=[follower.pk]) in pane


def describe_query_count():
    def it_renders_in_the_same_number_of_queries_for_two_or_six_followers(client: Client):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        lead = _login(client, "gm_queries_lead")
        guild = GuildFactory(guild_lead=lead)
        shop = OrientationTypeFactory(guild=guild, name="Shop Basics")
        unit = ShelfUnitFactory(guild=guild, rows=6, columns=6)

        def add_followers(count: int) -> None:
            for _ in range(count):
                member = MemberFactory(pronouns="they/them", discord_handle="handle")
                GuildMembershipFactory(guild=guild, member=member)
                OrientationRecordFactory(member=member, orientation_type=shop)
                GuildStaffMembershipFactory(guild=guild, member=member)
                guild.approved_teachers.add(member)
                CubbyRentalFactory(member=member, cubby=CubbyFactory(unit=unit))

        add_followers(2)
        _page(client, guild)
        with CaptureQueriesContext(connection) as two:
            _page(client, guild)
        add_followers(4)
        with CaptureQueriesContext(connection) as six:
            content = _page(client, guild)
        assert _pane(content).count('data-testid="guild-member-row"') == 6
        assert _pane(content).count('data-role="cubby"') == 6
        assert len(six) == len(two)
