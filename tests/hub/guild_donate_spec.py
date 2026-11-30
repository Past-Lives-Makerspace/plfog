"""BDD specs for guild donations (#1386): the Donate button, the donate QR and flyer, and the Stripe link rule."""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import Client, override_settings
from django.urls import reverse

from hub.forms import GuildEditForm
from membership.models import Guild, GuildStaffMembership, Member
from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

STRIPE_LINK = "https://buy.stripe.com/test_donate123"
VENMO_LINK = "https://venmo.com/u/printmaking-guild"
GUILDS_HOST = "guilds.pastlives.space"
GUILDS_SETTINGS = dict(
    ALLOWED_HOSTS=["guilds.pastlives.space", "members.pastlives.space", "book.pastlives.space", "testserver"],
    GUILDS_HOSTS=["guilds.pastlives.space"],
    GUILDS_BASE_URL="https://guilds.pastlives.space",
    MEMBER_BASE_URL="https://members.pastlives.space",
    BOOK_BASE_URL="https://book.pastlives.space",
)


def _user_with_role(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()
    return user


def _login_lead(client: Client, username: str, **guild_fields: object) -> Guild:
    user = _user_with_role(username)
    guild = GuildFactory(guild_lead=user.member, name="Gardeners Guild", **guild_fields)
    client.login(username=username, password="pass")
    return guild


def describe_Guild_is_stripe_donate_link():
    @pytest.mark.parametrize(
        "url",
        ["https://buy.stripe.com/abc123", "https://donate.stripe.com/abc123"],
    )
    def it_accepts_stripe_payment_links(url: str):
        assert Guild.is_stripe_donate_link(url)

    @pytest.mark.parametrize(
        "url",
        [
            VENMO_LINK,
            "http://buy.stripe.com/abc123",
            "https://buy.stripe.com.example.com/abc123",
            "https://dashboard.stripe.com/payment-links",
            "",
        ],
    )
    def it_refuses_anything_else(url: str):
        assert not Guild.is_stripe_donate_link(url)


def describe_GuildEditForm_donate_url():
    def it_accepts_a_new_stripe_link():
        guild = GuildFactory()
        form = GuildEditForm(data={"name": guild.name, "donate_url": STRIPE_LINK}, instance=guild)
        assert form.is_valid(), form.errors
        assert form.save().donate_url == STRIPE_LINK

    def it_refuses_a_new_link_that_is_not_stripe_naming_the_allowed_links():
        guild = GuildFactory()
        form = GuildEditForm(data={"name": guild.name, "donate_url": VENMO_LINK}, instance=guild)
        assert not form.is_valid()
        assert form.errors["donate_url"] == [GuildEditForm.DONATE_LINK_ERROR]
        assert "buy.stripe.com" in GuildEditForm.DONATE_LINK_ERROR
        assert "donate.stripe.com" in GuildEditForm.DONATE_LINK_ERROR

    def it_refuses_changing_a_saved_venmo_link_to_another_non_stripe_link():
        guild = GuildFactory(donate_url=VENMO_LINK)
        form = GuildEditForm(data={"name": guild.name, "donate_url": "https://paypal.me/someone"}, instance=guild)
        assert not form.is_valid()
        assert "donate_url" in form.errors

    def it_keeps_saving_a_guild_whose_venmo_link_is_unchanged():
        guild = GuildFactory(donate_url=VENMO_LINK)
        form = GuildEditForm(data={"name": guild.name, "donate_url": VENMO_LINK, "about": "New about"}, instance=guild)
        assert form.is_valid(), form.errors
        saved = form.save()
        assert saved.donate_url == VENMO_LINK
        assert saved.about == "New about"

    def it_accepts_clearing_the_link():
        guild = GuildFactory(donate_url=VENMO_LINK)
        form = GuildEditForm(data={"name": guild.name, "donate_url": ""}, instance=guild)
        assert form.is_valid(), form.errors
        assert form.save().donate_url == ""

    def it_carries_help_text_on_making_a_stripe_payment_link():
        help_text = GuildEditForm().fields["donate_url"].help_text
        assert "Stripe" in help_text
        assert "customer chooses amount" in help_text


def describe_guild_edit_page_donate():
    def it_shows_the_field_error_on_the_page_for_a_non_stripe_link(client: Client):
        guild = _login_lead(client, "lead_err")
        resp = client.post(
            reverse("hub_guild_edit", args=[guild.pk]), data={"name": guild.name, "donate_url": VENMO_LINK}
        )
        assert resp.status_code == 200
        assert "https://buy.stripe.com/" in resp.content.decode()
        guild.refresh_from_db()
        assert guild.donate_url == ""

    def it_saves_an_unchanged_venmo_link_through_the_page(client: Client):
        guild = _login_lead(client, "lead_venmo", donate_url=VENMO_LINK)
        resp = client.post(
            reverse("hub_guild_edit", args=[guild.pk]),
            data={"name": guild.name, "about": "Still here", "donate_url": VENMO_LINK},
        )
        assert resp.status_code == 302
        guild.refresh_from_db()
        assert guild.about == "Still here"
        assert guild.donate_url == VENMO_LINK

    def it_shows_the_help_text(client: Client):
        guild = _login_lead(client, "lead_help")
        body = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        assert "customer chooses amount" in body

    def it_shows_the_donate_link_field_inside_the_donate_card(client: Client):
        guild = _login_lead(client, "lead_card")
        body = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        card = body[body.index("data-guild-donate-share") :]
        assert card.index('name="donate_url"') < card.index("data-donate-tools")
        wishlist = body[body.index('data-help-key="guild.wishlist"') : body.index("data-guild-donate-share")]
        assert 'name="donate_url"' not in wishlist

    def it_offers_the_donate_flyer_and_qr_when_a_link_is_set(client: Client):
        guild = _login_lead(client, "lead_ctl", donate_url=STRIPE_LINK)
        body = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        assert reverse("hub_guild_donate_flyer", args=[guild.pk]) in body
        assert reverse("hub_guild_donate_qr", args=[guild.pk, "svg"]) in body
        assert reverse("hub_guild_donate_qr", args=[guild.pk, "png"]) in body
        assert re.search(r"data-donate-tools x-show=\"ready\(\)\">", body)
        assert re.search(r"data-donate-empty x-show=\"!ready\(\)\" x-cloak>", body)

    def it_says_to_add_a_link_first_when_none_is_set(client: Client):
        guild = _login_lead(client, "lead_none")
        body = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        assert "Add a Stripe donate link above" in body
        assert re.search(r"data-donate-tools x-show=\"ready\(\)\" x-cloak>", body)
        assert re.search(r"data-donate-empty x-show=\"!ready\(\)\">", body)


def describe_guild_donate_qr_download():
    def it_serves_an_svg_of_the_donate_link_to_a_lead(client: Client):
        guild = _login_lead(client, "lead_dsvg", donate_url=STRIPE_LINK)
        resp = client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "svg"]))
        assert resp.status_code == 200
        assert resp["Content-Type"] == "image/svg+xml"
        assert resp["Content-Disposition"] == f'attachment; filename="{guild.slug}-donate-qr.svg"'
        assert resp.content.decode() == guild.donate_qr_svg()
        assert guild.donate_qr_svg() != guild.qr_svg()  # the donate link, not the guild page

    def it_serves_a_png_to_a_lead(client: Client):
        guild = _login_lead(client, "lead_dpng", donate_url=STRIPE_LINK)
        resp = client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "png"]))
        assert resp.status_code == 200
        assert resp["Content-Type"] == "image/png"
        assert resp["Content-Disposition"] == f'attachment; filename="{guild.slug}-donate-qr.png"'
        assert resp.content.startswith(b"\x89PNG")

    def it_serves_guild_staff(client: Client):
        user = _user_with_role("staff_dqr")
        guild = GuildFactory(name="Staffed Guild", donate_url=STRIPE_LINK)
        GuildStaffMembership.objects.create(guild=guild, member=user.member, role=GuildStaffMembership.Role.TREASURER)
        client.login(username="staff_dqr", password="pass")
        assert client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "svg"])).status_code == 200

    def it_serves_an_admin(client: Client):
        _user_with_role("admin_dqr", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory(name="Admin Guild", donate_url=STRIPE_LINK)
        client.login(username="admin_dqr", password="pass")
        assert client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "png"])).status_code == 200

    def it_refuses_anyone_else_as_the_guild_qr_does(client: Client):
        _user_with_role("reg_dqr")
        guild = GuildFactory(name="Other Guild", donate_url=STRIPE_LINK)
        client.login(username="reg_dqr", password="pass")
        donate = client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "svg"]))
        plain = client.get(reverse("hub_guild_qr", args=[guild.pk, "svg"]))
        assert (donate.status_code, donate.content) == (plain.status_code, plain.content) == (403, b"Forbidden")

    def it_redirects_anonymous_to_login(client: Client):
        guild = GuildFactory(name="Anon Guild", donate_url=STRIPE_LINK)
        resp = client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "svg"]))
        assert resp.status_code == 302
        assert "/accounts/login/" in resp["Location"]

    def it_404s_without_a_donate_link(client: Client):
        guild = _login_lead(client, "lead_dnone")
        assert client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "svg"])).status_code == 404

    def it_404s_for_an_unknown_format(client: Client):
        guild = _login_lead(client, "lead_dgif", donate_url=STRIPE_LINK)
        assert client.get(reverse("hub_guild_donate_qr", args=[guild.pk, "gif"])).status_code == 404


def describe_guild_donate_flyer():
    def it_shows_the_guild_the_ask_the_qr_and_the_link(client: Client):
        guild = _login_lead(client, "lead_dfly", donate_url=STRIPE_LINK)
        resp = client.get(reverse("hub_guild_donate_flyer", args=[guild.pk]))
        assert resp.status_code == 200
        body = resp.content.decode()
        assert "Donate to Gardeners Guild" in body
        assert 'class="pl-flyer__name">Gardeners Guild<' in body
        assert guild.donate_qr_svg() in body
        assert STRIPE_LINK in body
        assert "css/guild-flyer.css" in body

    def it_leaves_out_the_guild_flyer_s_own_sections(client: Client):
        guild = _login_lead(client, "lead_dsec", donate_url=STRIPE_LINK, essential_rules="Closed-toe shoes.")
        body = client.get(reverse("hub_guild_donate_flyer", args=[guild.pk])).content.decode()
        assert "Closed-toe shoes." not in body
        assert "Next Meeting" not in body
        assert guild.vanity_url not in body

    def it_is_a_standalone_page_without_member_chrome(client: Client):
        guild = _login_lead(client, "lead_dchrome", donate_url=STRIPE_LINK)
        body = client.get(reverse("hub_guild_donate_flyer", args=[guild.pk])).content
        assert b"hub-sidebar" not in body
        assert b"pl-topbar" not in body

    def it_opens_for_an_admin(client: Client):
        _user_with_role("admin_dfly", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory(name="Admin Flyer Guild", donate_url=STRIPE_LINK)
        client.login(username="admin_dfly", password="pass")
        assert client.get(reverse("hub_guild_donate_flyer", args=[guild.pk])).status_code == 200

    def it_refuses_anyone_else(client: Client):
        _user_with_role("reg_dfly")
        guild = GuildFactory(name="Closed Flyer Guild", donate_url=STRIPE_LINK)
        client.login(username="reg_dfly", password="pass")
        assert client.get(reverse("hub_guild_donate_flyer", args=[guild.pk])).status_code == 403

    def it_404s_without_a_donate_link(client: Client):
        guild = _login_lead(client, "lead_dflynone")
        assert client.get(reverse("hub_guild_donate_flyer", args=[guild.pk])).status_code == 404

    def it_leaves_the_guild_flyer_unchanged(client: Client):
        guild = _login_lead(client, "lead_plainfly", donate_url=STRIPE_LINK)
        body = client.get(reverse("hub_guild_flyer", args=[guild.pk])).content.decode()
        assert "Next Meeting" in body
        assert guild.vanity_url in body
        assert "Donate to" not in body


def describe_guild_page_donate_button():
    def it_shows_in_the_action_row_on_the_members_page(client: Client):
        _user_with_role("viewer_btn")
        guild = GuildFactory(name="Button Guild", donate_url=STRIPE_LINK)
        client.login(username="viewer_btn", password="pass")
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        actions = body.split('class="pl-guild-statbar__actions"', 1)[1].split('<nav role="tablist"', 1)[0]
        assert (
            f'<a href="{STRIPE_LINK}" class="pl-btn pl-btn--secondary" target="_blank" rel="noopener noreferrer" data-guild-donate data-guidance-target="guild.donate">'
            in actions
        )

    def it_shows_none_without_a_donate_link(client: Client):
        _user_with_role("viewer_none")
        guild = GuildFactory(name="No Donate Guild")
        client.login(username="viewer_none", password="pass")
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert "data-guild-donate" not in body

    def it_keeps_the_wishlist_tab_s_donate_button(client: Client):
        _user_with_role("viewer_wish")
        guild = GuildFactory(name="Wish Guild", donate_url=STRIPE_LINK, wishlist="A pug mill")
        client.login(username="viewer_wish", password="pass")
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        wishlist = body.split("x-show=\"section === 'wishlist'\"", 1)[1]
        assert f'href="{STRIPE_LINK}"' in wishlist
        assert "Donate to Wish Guild" in wishlist

    def describe_on_the_public_guilds_page():
        @pytest.fixture(autouse=True)
        def _guilds_settings():
            with override_settings(**GUILDS_SETTINGS):
                yield

        def it_shows_for_an_anonymous_guest(client: Client):
            guild = GuildFactory(name="Public Donate Guild", donate_url=STRIPE_LINK)
            body = client.get(f"/guilds/{guild.slug}/", HTTP_HOST=GUILDS_HOST).content.decode()
            assert "data-guild-donate" in body
            assert f'href="{STRIPE_LINK}"' in body

        def it_shows_none_without_a_donate_link(client: Client):
            guild = GuildFactory(name="Public Plain Guild")
            body = client.get(f"/guilds/{guild.slug}/", HTTP_HOST=GUILDS_HOST).content.decode()
            assert "data-guild-donate" not in body
