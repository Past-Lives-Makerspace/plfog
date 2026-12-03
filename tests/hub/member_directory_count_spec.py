"""Member Directory: the count line says what it counts.

A member sees only the active members who chose to appear (or hold a must-show role), so their
line says how many are listed and that listing is a choice. An admin sees every active member,
so their line says active members and that members see fewer. Before this the line read
"N active members" for everyone, which read as the size of the membership.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

_DIRECTORY = reverse("hub_member_directory")


def _login(client: Client, username: str, role: str) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pw")
    member = user.member
    member.fog_role = role
    member.show_in_directory = False
    member.save(update_fields=["fog_role", "show_in_directory"])
    member.sync_user_permissions()
    client.login(username=username, password="pw")
    return member


def _count_line(client: Client) -> str:
    html = client.get(_DIRECTORY).content.decode()
    match = re.search(r"<p[^>]*data-directory-count[^>]*>([^<]*)</p>", html)
    assert match is not None
    return match.group(1)


def describe_the_directory_count_line():
    def it_tells_a_member_how_many_are_listed_and_that_listing_is_a_choice(client: Client):
        _login(client, "viewer1", Member.FogRole.MEMBER)
        MemberFactory(full_legal_name="Listed One", show_in_directory=True)
        MemberFactory(full_legal_name="Listed Two", show_in_directory=True)
        MemberFactory(full_legal_name="Unlisted", show_in_directory=False)
        assert _count_line(client) == "2 members listed. Members choose whether they appear."

    def it_tells_an_admin_every_active_member_and_that_members_see_fewer(client: Client):
        _login(client, "admin1", Member.FogRole.ADMIN)
        MemberFactory(full_legal_name="Listed One", show_in_directory=True)
        MemberFactory(full_legal_name="Unlisted", show_in_directory=False)
        # Admins are must-show, so the viewer counts too: two others plus themself.
        assert _count_line(client) == "3 active members. Members see only those who choose to appear."

    def it_says_member_in_the_singular_for_one(client: Client):
        _login(client, "viewer2", Member.FogRole.MEMBER)
        MemberFactory(full_legal_name="Only One", show_in_directory=True)
        assert _count_line(client) == "1 member listed. Members choose whether they appear."
