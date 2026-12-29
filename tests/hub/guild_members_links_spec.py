"""BDD specs for the Members tab's row menu links landing on existing pages with the member preselected (#1735).

Book an Orientation opens the Orientations page's Bookings tab with Add Member open and the member
picked; Assign Cubby opens the Cubbies Rentals tab with Assign a Cubby open and the member typed in;
Add to Staff and Approve to Teach open Guild Settings with the member picked in the Staff and Teachers
add forms. Every one takes ``?member=<pk>`` and takes a listed member who does not
follow the guild (#1889), and ignores one the lead cannot find.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from membership.models import Member
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationSlotFactory,
)

pytestmark = pytest.mark.django_db

ADD_MEMBER_OPEN = "data-add-member-preselected"
CUBBY_ASSIGN_OPEN = "x-init=\"$nextTick(() => $dispatch('open-modal', 'cubby-assign'))\""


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


def _setup(client: Client, username: str):
    lead = _login(client, username)
    guild = GuildFactory(guild_lead=lead)
    follower = MemberFactory(preferred_name="Followme", full_legal_name="Followme Person", status=Member.Status.ACTIVE)
    GuildMembershipFactory(guild=guild, member=follower)
    # Hidden from the directory and following no guild the lead runs, so out of the lead's reach.
    stranger = MemberFactory(preferred_name="Stranger", status=Member.Status.ACTIVE, show_in_directory=False)
    return guild, follower, stranger


def _get(client: Client, url: str, params: dict) -> str:
    response = client.get(url, params)
    assert response.status_code == 200
    return response.content.decode()


def describe_book_an_orientation():
    def _bookings(client: Client, guild, member) -> str:
        return _get(client, reverse("hub_orientations"), {"view": "bookings", "guild": guild.pk, "member": member.pk})

    def it_opens_add_member_with_the_follower_picked(client: Client):
        guild, follower, _stranger = _setup(client, "ml_book_lead")
        OrientationSlotFactory(guild=guild, starts_at=timezone.now() + timedelta(days=3))
        content = _bookings(client, guild, follower)
        assert ADD_MEMBER_OPEN in content
        assert f'name="member" value="{follower.staff_label}"' in content

    def it_ignores_a_stranger_another_guild_or_a_guild_the_viewer_does_not_run(client: Client):
        guild, follower, stranger = _setup(client, "ml_book_ignore")
        OrientationSlotFactory(guild=guild, starts_at=timezone.now() + timedelta(days=3))
        assert ADD_MEMBER_OPEN not in _bookings(client, guild, stranger)
        elsewhere = GuildFactory()
        GuildMembershipFactory(guild=elsewhere, member=follower)
        assert ADD_MEMBER_OPEN not in _bookings(client, elsewhere, follower)
        assert ADD_MEMBER_OPEN not in _get(
            client, reverse("hub_orientations"), {"view": "bookings", "guild": "x", "member": follower.pk}
        )

    def it_opens_nothing_without_a_slot_to_add_to(client: Client):
        guild, follower, _stranger = _setup(client, "ml_book_noslot")
        assert ADD_MEMBER_OPEN not in _bookings(client, guild, follower)


def describe_assign_cubby():
    def it_opens_assign_a_cubby_with_the_follower_typed_in(client: Client):
        guild, follower, _stranger = _setup(client, "ml_cubby_lead")
        content = _get(client, reverse("hub_guild_cubbies_rentals", args=[guild.pk]), {"member": follower.pk})
        assert CUBBY_ASSIGN_OPEN in content
        assert 'value="Followme' in content

    def it_ignores_a_stranger(client: Client):
        guild, _follower, stranger = _setup(client, "ml_cubby_ignore")
        content = _get(client, reverse("hub_guild_cubbies_rentals", args=[guild.pk]), {"member": stranger.pk})
        assert CUBBY_ASSIGN_OPEN not in content

    def it_opens_with_an_empty_box_for_a_follower_the_list_leaves_out(client: Client):
        guild, follower, _stranger = _setup(client, "ml_cubby_hidden")
        Member.objects.filter(pk=follower.pk).update(status=Member.Status.FORMER)
        content = _get(client, reverse("hub_guild_cubbies_rentals", args=[guild.pk]), {"member": follower.pk})
        assert CUBBY_ASSIGN_OPEN in content
        assert 'value="Followme' not in content


def describe_add_to_staff_and_approve_to_teach():
    def it_picks_the_follower_in_both_add_forms(client: Client):
        guild, follower, _stranger = _setup(client, "ml_staff_lead")
        content = _get(client, reverse("hub_guild_edit", args=[guild.pk]), {"tab": "staff", "member": follower.pk})
        assert content.count(f'<option value="{follower.pk}" selected>') == 2

    def it_ignores_a_stranger(client: Client):
        guild, _follower, stranger = _setup(client, "ml_staff_ignore")
        content = _get(client, reverse("hub_guild_edit", args=[guild.pk]), {"tab": "teachers", "member": stranger.pk})
        assert f'<option value="{stranger.pk}" selected>' not in content
