"""BDD specs for top bar search (#1477): the served index per role and the box on every hub page.

The index is served whole as JSON and matched in the browser (``tests/e2e/search_spec.py``), so
what a viewer may see is decided here, on the server: these specs read the served list per role,
and under a View As preview.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from classes.factories import ClassOfferingFactory
from membership.models import GuildStaffMembership, Member
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _login(client: Client, username: str = "viewer", **fields: Any) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    for name, value in fields.items():
        setattr(member, name, value)
    if fields:
        member.save(update_fields=list(fields))
    client.login(username=username, password="pass")
    return member


def _served(client: Client) -> dict[str, dict[str, Any]]:
    response = client.get(reverse("hub_search_index"))
    assert response.status_code == 200
    assert "no-cache" in response["Cache-Control"]
    return {entry["key"]: entry for entry in response.json()["entries"]}


def describe_hub_search_index():
    def it_serves_a_member_no_admin_or_guild_staff_entries(client):
        _login(client)
        served = _served(client)
        assert served["home.door-code"]["where"] == "Home"
        assert not [key for key in served if key.startswith("admin.")]
        assert "guild.staff" not in served

    def it_serves_an_admin_the_admin_entries(client):
        _login(client, fog_role=Member.FogRole.ADMIN)
        GuildFactory(is_active=True)
        served = _served(client)
        assert {"admin.manage-members", "admin.discord-settings", "guild.staff"} <= set(served)

    def it_serves_an_admin_previewing_as_a_member_the_member_index(client):
        _login(client, fog_role=Member.FogRole.ADMIN)
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        served = _served(client)
        assert "home.door-code" in served
        assert not [key for key in served if key.startswith("admin.")]

    def describe_help_keys_and_tools_cards():
        def it_serves_a_member_member_help_keys_and_no_staff_help_or_tools_cards(client):
            _login(client)
            served = _served(client)
            assert served["settings.skills"]["url"].endswith("?tab=profile&show=settings.skills")
            assert not {"admin.invite-member", "guild.edit-page", "announcements.compose"} & set(served)
            assert not [key for key in served if key.startswith("tools.")]

        def it_serves_an_instructor_the_classes_cards_and_no_admin_ones(client):
            _login(client, instructor_slug="ada")
            served = _served(client)
            assert {"teach.create-class", "tools.classes-announcements"} <= set(served)
            assert not {"tools.manage-members", "admin.invite-member", "guild.edit-page"} & set(served)

        def it_serves_a_guild_lead_the_guild_cards_and_settings_help_and_no_admin_ones(client):
            member = _login(client)
            GuildFactory(guild_lead=member)
            served = _served(client)
            assert {"guild.edit-page", "tools.guild-settings"} <= set(served)
            assert not {"tools.manage-members", "admin.invite-member"} & set(served)

        def it_serves_an_admin_the_admin_cards_and_admin_help(client):
            _login(client, fog_role=Member.FogRole.ADMIN)
            served = _served(client)
            assert {"tools.manage-members", "admin.invite-member"} <= set(served)
            assert served["tools.manage-members"]["where"] == "Admin Tools › Admin"

        def it_serves_an_admin_previewing_as_a_member_neither(client):
            _login(client, fog_role=Member.FogRole.ADMIN)
            session = client.session
            session[SESSION_ROLE_KEY] = ROLE_MEMBER
            session.save()
            served = _served(client)
            assert "settings.skills" in served
            assert not {"admin.invite-member", "guild.edit-page"} & set(served)
            assert not [key for key in served if key.startswith("tools.")]

    def describe_scoped_payments_viewers():
        def it_serves_a_member_teaching_a_class_no_refund_or_reconciliation_entry(client):
            member = _login(client)
            ClassOfferingFactory().instructors.add(member)
            served = _served(client)
            assert "billing.payments" in served
            assert not {"admin.refunds", "admin.reconciliation"} & set(served)

        def it_serves_a_guild_orientor_no_refund_or_reconciliation_entry(client):
            member = _login(client)
            GuildStaffMembershipFactory(
                member=member, guild=GuildFactory(is_active=True), role=GuildStaffMembership.Role.ORIENTER
            )
            served = _served(client)
            assert "billing.payments" in served
            assert not {"admin.refunds", "admin.reconciliation"} & set(served)

    def it_sends_a_signed_out_visitor_to_log_in(client):
        response = client.get(reverse("hub_search_index"))
        assert response.status_code == 302

    def it_refuses_a_post(client):
        _login(client)
        assert client.post(reverse("hub_search_index")).status_code == 405


def describe_the_top_bar():
    def it_puts_the_search_button_and_box_on_a_hub_page(client):
        _login(client)
        html = client.get(reverse("hub_home")).content.decode()
        assert html.count("data-search-open") == 1
        assert 'class="pl-modal-backdrop pl-search-backdrop"' in html
        assert f'data-index-url="{reverse("hub_search_index")}"' in html
        assert '<script defer src="/static/js/search.js"></script>' in html
        # The search button sits left of the bell.
        assert html.index("data-search-open") < html.index("pl-bell")

    def it_links_no_match_to_help_search_only_while_help_is_on(client):
        from core.models import SiteConfiguration

        _login(client)
        html = client.get(reverse("hub_home")).content.decode()
        config = SiteConfiguration.load()
        expected = reverse("hub_help_search") if config.help_page_enabled else ""
        assert f'data-help-url="{expected}"' in html
        config.help_page_enabled = not config.help_page_enabled
        config.save()
        flipped = reverse("hub_help_search") if config.help_page_enabled else ""
        assert f'data-help-url="{flipped}"' in client.get(reverse("hub_home")).content.decode()
