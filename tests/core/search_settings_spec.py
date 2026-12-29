"""BDD specs for the settings in top bar search (#1477 part 3): admins alone find them, and an arrival rings the field.

Each setting an admin changes is an entry (``core.settings_search``) opening its portal page and tab, or its Django
admin change page. Nobody else gets one: not a member, an instructor teaching a class, a guild Orientor, guild staff,
a Billing Administrator, nor an admin previewing as a member, and ``ring_payload`` rings nothing for them.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory
from django.urls import reverse

from classes.factories import ClassOfferingFactory
from classes.models import ClassSettings
from core.models import SiteConfiguration
from core.search import SearchEntry, index_for, ring_payload, settings_entries
from core.settings_search import indexed_settings
from hq.models import HubCard
from hub.view_as import ROLE_MEMBER, ViewAs, compute_actual_roles
from membership.models import AdminCapability, GuildStaffMembership, Member
from social.models import SocialSettings
from tests.hq.factories import EventHubFactory, HubCardFactory
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

SWITCH = "siteconfiguration.help-page-enabled"
ADMIN_ONLY = "classsettings.waitlist-claim-window-hours"
WELCOME = "guildorientationsettings.welcome-email-enabled"


def _member(username: str, **fields: Any) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(
        username=username, password="pass", email=f"{username}@example.com", first_name="Ada", last_name="Spec"
    )
    member = user.member
    for name, value in fields.items():
        setattr(member, name, value)
    if fields:
        member.save(update_fields=list(fields))
    return member


def _admin(username: str = "admin") -> Member:
    member = _member(username, fog_role=Member.FogRole.ADMIN)
    member.sync_user_permissions()  # an admin is a Django superuser, as every sign in makes them
    return member


def _world() -> None:
    """Everything a settings page opens on: a guild, an HQ with a PL Ledger, the singletons' rows, and the two switches
    a settings form draws under (guild welcome emails, late cancel fees) on."""
    GuildFactory(is_active=True)
    HubCardFactory(hub=EventHubFactory(), kind=HubCard.Kind.LEDGER)
    ClassSettings.load()
    SocialSettings.current()
    SiteConfiguration.objects.filter(pk=SiteConfiguration.load().pk).update(
        guild_welcome_email_enabled=True, late_cancel_fees_enabled=True
    )


def _request(member: Member, picked: str | None = None) -> Any:
    request = RequestFactory().get("/search/index/")
    request.user = User.objects.get(pk=member.user_id)
    request.view_as = ViewAs(actual=compute_actual_roles(request.user), picked=picked)
    return request


def _setting_keys(member: Member, picked: str | None = None) -> set[str]:
    every = {setting.key for setting in indexed_settings()}
    return {entry.key for entry in index_for(_request(member, picked))} & every


def describe_who_finds_settings():
    def it_gives_an_admin_every_setting():
        _world()
        assert _setting_keys(_admin()) == {setting.key for setting in indexed_settings()}

    def it_gives_a_member_none():
        _world()
        assert _setting_keys(_member("member")) == set()

    def it_gives_an_instructor_teaching_a_class_none():
        _world()
        member = _member("instructor", instructor_slug="ada")
        ClassOfferingFactory().instructors.add(member)
        assert _setting_keys(member) == set()

    def it_gives_a_guild_orientor_none():
        _world()
        member = _member("orientor")
        GuildStaffMembershipFactory(member=member, role=GuildStaffMembership.Role.ORIENTER)
        assert _setting_keys(member) == set()

    def it_gives_guild_staff_none():
        _world()
        member = _member("lead")
        GuildFactory(guild_lead=member, is_active=True)
        GuildStaffMembershipFactory(member=member)
        assert _setting_keys(member) == set()

    def it_gives_a_billing_administrator_none():
        _world()
        member = _member("billing")
        AdminCapability.objects.create(member=member, capability=AdminCapability.Capability.BILLING_APPROVER)
        assert _setting_keys(member) == set()

    def it_gives_an_admin_previewing_as_a_member_none():
        _world()
        assert _setting_keys(_admin(), picked=ROLE_MEMBER) == set()

    def it_keeps_the_django_admin_ones_from_an_admin_the_admin_site_refuses():
        _world()
        admin = _admin()
        User.objects.filter(pk=admin.user_id).update(is_staff=False)
        keys = _setting_keys(admin)
        assert SWITCH in keys
        assert ADMIN_ONLY not in keys

    def it_leaves_out_the_welcome_email_while_guild_settings_does_not_draw_it():
        _world()
        SiteConfiguration.objects.update(guild_welcome_email_enabled=False)
        assert WELCOME not in _setting_keys(_admin())

    def it_leaves_out_a_setting_whose_page_has_nothing_to_open():
        ClassSettings.objects.all().delete()
        admin = _admin()  # no HQ has a PL Ledger and no Class Settings row exists, so neither has a page to open
        keys = _setting_keys(admin)
        assert "ledgersettings.ipa-cents" not in keys
        assert ADMIN_ONLY not in keys
        assert SWITCH in keys


def describe_the_entries():
    def it_opens_a_portal_setting_on_its_page_and_tab_and_rings_its_field():
        _world()
        by_key = {entry.key: entry for entry in settings_entries(_request(_admin()))}
        switch = by_key[SWITCH]
        assert switch.url == f"{reverse('hub_admin_features')}?show={SWITCH}"
        assert switch.where == "Admin Tools › Manage Features"
        assert switch.field == "id_help_page_enabled"
        assert "switch" in switch.keywords
        sync = by_key["siteconfiguration.google-calendar-sync-enabled"]
        assert (
            sync.url
            == f"{reverse('hub_admin_site_settings')}?tab=calendar&show=siteconfiguration.google-calendar-sync-enabled"
        )
        assert sync.where == "Admin Tools › Site Settings › Calendar"

    def it_opens_a_django_admin_setting_on_its_change_page():
        _world()
        entry = {entry.key: entry for entry in settings_entries(_request(_admin()))}[ADMIN_ONLY]
        change = reverse("admin:classes_classsettings_change", args=[ClassSettings.load().pk])
        assert entry.url == f"{change}?show={ADMIN_ONLY}"
        assert entry.where == "Django Admin › Class Settings"
        assert entry.field == "id_waitlist_claim_window_hours"
        assert entry.what.startswith("When a waitlisted person is notified")

    def it_rings_the_door_code_change_button_rather_than_a_field_in_its_modal():
        _world()
        entry = {entry.key: entry for entry in settings_entries(_request(_admin()))}["siteconfiguration.door-code"]
        assert entry.url == f"{reverse('hub_home')}?tab=mine&show=siteconfiguration.door-code"
        assert entry.field == ""

    def it_serves_the_field_to_no_one_through_the_index():
        entry = SearchEntry("k.k", "T", "W", "w", ("a",), "", "/", "k.k", "id_k")
        assert "field" not in entry.as_json()


def describe_ring_payload_for_a_setting():
    def it_names_the_field_for_an_admin(monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        _world()
        payload = ring_payload(_request(_admin()), SWITCH)
        assert payload is not None
        assert payload["field"] == "id_help_page_enabled"
        assert payload["target"] == SWITCH

    def it_rings_nothing_for_anyone_else(monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        _world()
        orientor = _member("orientor")
        GuildStaffMembershipFactory(member=orientor, role=GuildStaffMembership.Role.ORIENTER)
        billing = _member("billing")
        AdminCapability.objects.create(member=billing, capability=AdminCapability.Capability.BILLING_APPROVER)
        for member in (_member("member"), orientor, billing):
            assert ring_payload(_request(member), SWITCH) is None
            assert ring_payload(_request(member), ADMIN_ONLY) is None
        assert ring_payload(_request(_admin(), picked=ROLE_MEMBER), SWITCH) is None


def describe_query_counts():
    def it_builds_an_admins_index_in_a_bounded_number_of_queries(django_assert_max_num_queries: Any):
        _world()
        for _ in range(3):  # more guilds and HQs cost nothing more
            GuildFactory(is_active=True)
            HubCardFactory(hub=EventHubFactory(), kind=HubCard.Kind.LEDGER)
        request = _request(_admin())
        # 26 measured: the settings add a fixed few (the guild, the HQ, two change pages' rows, the switches), and
        # Reconciliation's gate reads the viewer's own standing since it needs Financials (#1892).
        with django_assert_max_num_queries(27):
            index_for(request)

    def it_lands_a_show_arrival_in_a_bounded_number_of_queries(client: Client, django_assert_max_num_queries: Any):
        _world()
        client.force_login(_admin().user)
        client.get(reverse("hub_admin_features"))  # the first view warms the session and the singletons
        with django_assert_max_num_queries(53):  # 52 measured, the page and its ring; Financials is a few (#1892)
            response = client.get(f"{reverse('hub_admin_features')}?show={SWITCH}")
        assert response.context["guidance_show"]["field"] == "id_help_page_enabled"


def describe_the_django_admin_ring():
    def it_loads_the_ring_on_a_show_arrival_and_nothing_otherwise(client: Client):
        _world()
        client.force_login(_admin().user)
        change = reverse("admin:classes_classsettings_change", args=[ClassSettings.load().pk])
        plain = client.get(change).content.decode()
        assert "pl_tour.js" not in plain and "pl-guidance-show" not in plain
        html = client.get(f"{change}?show={ADMIN_ONLY}").content.decode()
        assert 'id="pl-guidance-show"' in html and "id_waitlist_claim_window_hours" in html
        assert "js/pl_tour.js" in html and "js/guidance.js" in html and "css/admin-ring.css" in html
        assert "js/search.js" not in html  # no search box on admin pages, so Ctrl+K and / stay the page's
