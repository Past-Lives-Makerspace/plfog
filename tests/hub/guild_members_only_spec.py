"""BDD specs for guild pages being members only (#1616).

The guild directory, a guild's page, its Past Announcements, its old numeric address and its
calendar partial all ask a signed out visitor to sign in, carrying the page as ``next``; a
signed in member sees each as before, with the members host links and tools the guest guilds
host once stripped (Teach a Class, the lead's editor, the contact modal, What's New).
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from classes.factories import ClassOfferingFactory
from tests.membership.factories import GuildFactory, MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _login_member(client: Client, *, username: str = "gm", name: str = "Viewer Member") -> tuple[User, object]:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pw", email=f"{username}@example.com")
    member = user.member
    member.full_legal_name = name
    member.save()
    client.force_login(user)
    return user, member


def _sign_in_url(next_path: str) -> str:
    from urllib.parse import quote

    return f"{reverse('account_login')}?next={quote(next_path)}"


def describe_a_signed_out_visitor():
    @pytest.mark.parametrize(
        "path",
        [
            "/guilds/",
            "/guilds/wood/",
            "/guilds/wood/?tab=orientations",
            "/guilds/wood/announcements/",
        ],
    )
    def it_is_sent_to_sign_in_and_back(client: Client, path: str):
        GuildFactory(name="Wood Guild", slug="wood")

        response = client.get(path)

        assert response.status_code == 302
        assert response["Location"] == _sign_in_url(path)

    def it_is_sent_to_sign_in_from_an_old_numeric_address(client: Client):
        guild = GuildFactory(name="Wood Guild", slug="wood")
        path = f"/guilds/{guild.pk}/"

        response = client.get(path)

        assert response.status_code == 302
        assert response["Location"] == _sign_in_url(path)

    def it_gets_no_guild_calendar_partial(client: Client):
        guild = GuildFactory(name="Wood Guild", slug="wood")
        path = reverse("hub_guild_calendar_events", args=[guild.pk])

        response = client.get(path)

        assert response.status_code == 302
        assert response["Location"] == _sign_in_url(path)


def describe_a_signed_in_member():
    def it_sees_the_directory(client: Client):
        GuildFactory(name="Wood Guild", slug="wood")
        _login_member(client)

        response = client.get("/guilds/")

        assert response.status_code == 200
        assert b"Wood Guild" in response.content
        assert b"No login needed" not in response.content

    def it_sees_the_guild_page(client: Client):
        GuildFactory(name="Wood Guild", slug="wood")
        _login_member(client)

        response = client.get("/guilds/wood/")

        assert response.status_code == 200
        assert b"Wood Guild" in response.content

    def it_follows_an_old_numeric_address_to_the_slug(client: Client):
        guild = GuildFactory(name="Wood Guild", slug="wood")
        _login_member(client)

        response = client.get(f"/guilds/{guild.pk}/")

        assert response.status_code == 301
        assert response["Location"] == "/guilds/wood/"

    def it_keeps_class_links_on_this_host_and_the_teach_button(client: Client):
        offering = ClassOfferingFactory(title="Intro to Turning")
        guild = GuildFactory(name="Turners", featured_class=offering)
        _login_member(client)

        body = client.get(f"/guilds/{guild.slug}/").content.decode()

        assert f'href="{offering.register_path}"' in body
        assert "Teach a Class" in body

    def it_shows_the_whats_new_modal(client: Client):
        GuildFactory(name="Wood Guild", slug="wood")
        _login_member(client)

        body = client.get("/guilds/wood/").content.decode()

        assert "$event.detail === 'whats-new'" in body

    def it_shows_the_lead_contact_modal(client: Client):
        lead = MemberFactory(full_legal_name="Lena Lead", phone="503-555-0101")
        guild = GuildFactory(name="Contact Guild", guild_lead=lead)
        _login_member(client)

        body = client.get(f"/guilds/{guild.slug}/").content

        assert b"guild-lead-profile" in body


def describe_a_guild_lead():
    def it_gets_the_editor_and_no_public_page_button(client: Client):
        _, lead = _login_member(client, username="lead", name="Lead Person")
        guild = GuildFactory(name="Led Guild", guild_lead=lead)

        body = client.get(f"/guilds/{guild.slug}/").content.decode()

        assert f"/guilds/{guild.pk}/edit/" in body
        assert "View public page" not in body
        assert "guilds.pastlives.space" not in body


def describe_a_signed_in_account_with_no_member_record():
    def it_sees_the_page_without_the_member_tabs_and_with_the_become_a_member_band(client: Client):
        from membership.models import Member

        guild = GuildFactory(name="Wood Guild", slug="wood", show_reservations_tab=True, show_cubbies_tab=True)
        user, _member = _login_member(client, username="unlinked")
        Member.objects.filter(user=user).update(user=None)

        response = client.get(f"/guilds/{guild.slug}/")

        assert response.status_code == 200
        assert response.context["reservation_cards"] == []
        assert response.context["cubby_tab"] is None
        assert response.context["guild_invite"] is None
        assert b"Not a member yet?" in response.content
