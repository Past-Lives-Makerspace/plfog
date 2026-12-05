"""BDD specs for ``core.search`` (#1477): the index one viewer may search, and what an arrival rings.

Who sees what is What's New's audiences by the effective role, so the requests here are built the
way ``tests/core/whats_new_spec.py`` builds them, with a ``ViewAs`` for the preview.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import RequestFactory
from django.urls import reverse

from core.guidance import GUIDANCE
from core.search import GATES, SearchEntry, index_for, ring_payload
from hub.view_as import ROLE_GUEST, ROLE_MEMBER, ViewAs, compute_actual_roles
from membership.models import AdminCapability, Member
from tests.membership.factories import GuildFactory, GuildMembershipFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _member(username: str = "viewer", **fields: Any) -> Member:
    """A linked member (the signal builds it from the user, once a plan exists)."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    for name, value in fields.items():
        setattr(member, name, value)
    if fields:
        member.save(update_fields=list(fields))
    return member


def _keys(member: Member, picked: str | None = None) -> set[str]:
    request = RequestFactory().get("/search/index/")
    request.user = member.user
    request.view_as = ViewAs(actual=compute_actual_roles(member.user), picked=picked)
    return {entry.key for entry in index_for(request)}


def _for(*audiences: str) -> set[str]:
    return {key for key, guidance in GUIDANCE.items() if set(guidance.audiences) & set(audiences)}


def describe_index_for():
    def it_gives_a_member_the_member_features_and_no_admin_or_guild_staff_ones():
        keys = _keys(_member())
        assert "home.door-code" in keys and "account.notifications" in keys
        assert not keys & (_for("admins", "guild-staff", "instructors") - _for("members"))
        assert not [key for key in keys if key.startswith("admin.")]

    def it_leaves_out_a_guild_tab_for_a_member_in_no_guild():
        member = _member()
        assert "guild.orientations" not in _keys(member)
        GuildMembershipFactory(member=member, guild=GuildFactory(is_active=True))
        assert "guild.orientations" in _keys(member)

    def it_adds_the_guild_staff_features_for_a_guild_lead():
        member = _member()
        GuildFactory(guild_lead=member)
        keys = _keys(member)
        assert {"guild.staff", "guild.orientation-settings", "orientations.bookings"} <= keys
        assert "admin.manage-members" not in keys

    def it_adds_the_teaching_features_for_an_instructor():
        assert {"classes.teach", "classes.personal-code"} <= _keys(_member(instructor_slug="ada"))

    def it_gives_an_admin_every_feature_whatever_its_audience():
        member = _member(fog_role=Member.FogRole.ADMIN)
        GuildFactory(is_active=True)
        keys = _keys(member)
        assert {"admin.manage-members", "admin.discord-settings", "classes.teach", "guild.staff"} <= keys
        assert keys == set(GUIDANCE)

    def describe_view_as():
        def it_gives_an_admin_previewing_as_a_member_the_member_index():
            member = _member(fog_role=Member.FogRole.ADMIN)
            keys = _keys(member, picked=ROLE_MEMBER)
            assert "home.door-code" in keys
            assert not [key for key in keys if key.startswith("admin.")]

        def it_gives_an_admin_previewing_as_a_guest_nothing():
            assert _keys(_member(fog_role=Member.FogRole.ADMIN), picked=ROLE_GUEST) == set()

    def it_gives_a_former_member_nothing():
        assert _keys(_member(status=Member.Status.FORMER)) == set()

    def it_gives_a_request_with_no_view_as_nothing():
        request = RequestFactory().get("/search/index/")
        request.user = _member().user
        assert index_for(request) == []

    def it_opens_a_feature_that_names_a_control_with_show():
        request = RequestFactory().get("/search/index/")
        member = _member()
        request.user = member.user
        request.view_as = ViewAs(actual=compute_actual_roles(member.user), picked=None)
        by_key = {entry.key: entry for entry in index_for(request)}
        assert by_key["account.profile"].url == f"{reverse('hub_user_settings')}?tab=profile&show=account.name-shown"
        assert "show=" not in by_key["home.door-code"].url


def describe_SearchEntry():
    def it_carries_what_search_draws_and_matches_on():
        guidance = GUIDANCE["account.notifications"]
        entry = SearchEntry.from_guidance(guidance, "/settings/?tab=notifications")
        assert entry.as_json() == {
            "key": "account.notifications",
            "title": "Notification Settings",
            "where": "Settings › Notifications",
            "what": guidance.summary,
            "keywords": list(guidance.keywords),
            "text": " ".join(guidance.steps),
            "url": "/settings/?tab=notifications",
        }
        assert "stop emails" in entry.as_json()["keywords"]


TOUR_PAGES = {"tours.hours", "tours.add-tour", "tours.trade", "tours.calendar", "tours.follow-up", "tours.get-set-up"}


def describe_the_tours_gate():
    def it_names_only_gates_search_knows():
        assert {g.requires for g in GUIDANCE.values() if g.requires} <= set(GATES)
        assert {key for key, g in GUIDANCE.items() if g.requires == "tour-guide"} == TOUR_PAGES

    def it_keeps_the_tours_pages_from_a_member_who_gives_no_tours():
        keys = _keys(_member())
        assert not keys & TOUR_PAGES
        assert "tours.give" in keys  # Give Tours is where a member becomes a guide

    def it_lists_the_tours_pages_for_a_tour_guide():
        member = _member()
        AdminCapability.objects.create(member=member, capability=AdminCapability.Capability.TOUR_GUIDE)
        assert TOUR_PAGES <= _keys(member)


def _request(member: Member) -> Any:
    request = RequestFactory().get("/")
    request.user = member.user
    request.view_as = ViewAs(actual=compute_actual_roles(member.user), picked=None)
    return request


def describe_ring_payload():
    def it_rings_a_features_target_under_its_title_and_one_line(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        assert ring_payload(_request(_member()), "account.name-shown") == {
            "target": "account.name-shown",
            "title": "Your Profile",
            "body": GUIDANCE["account.profile"].what,
        }

    def it_gives_a_member_nothing_for_an_admin_features_key(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        assert ring_payload(_request(_member()), "admin.discord-role-ids") is None

    def it_gives_an_admin_any_whats_new_entry(monkeypatch):
        entry = {
            "date": "2026-12-01",
            "title": "For instructors only",
            "changes": ["First bullet."],
            "slug": "members-only",
            "audiences": ["instructors"],
            "feature": "home.door-code",
            "guidance": "link",
            "target": "home.door-x",
        }
        monkeypatch.setattr("plfog.version.CHANGELOG", [entry])
        admin = _member(fog_role=Member.FogRole.ADMIN)
        assert ring_payload(_request(admin), "home.door-x") == {
            "target": "home.door-x",
            "title": "For instructors only",
            "body": "First bullet.",
        }

    def it_gives_nothing_for_a_key_nothing_names(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        assert ring_payload(_request(_member()), "home.nothing-here") is None


#: Admin role pages: their views are fog admin (or Django staff, which is the admin role) only.
ADMIN_ONLY = {"admin.manage-members", "admin.site-activity", "admin.discord-settings", "admin.guilds", "home.admin"}

#: The entries a permission opens, by the capability that opens them (each page's own decorator).
BY_CAPABILITY = {
    AdminCapability.Capability.CLASS_APPROVER: {"classes.review"},
    AdminCapability.Capability.EVENTS_APPROVER: {"admin.events"},
    AdminCapability.Capability.BILLING_APPROVER: {"billing.payments", "admin.reconciliation"},
    AdminCapability.Capability.TOUR_GUIDE: TOUR_PAGES,
}

#: Every entry a gate or the admin role decides, which a member previewed by an admin never gets.
GATED = ADMIN_ONLY | {key for keys in BY_CAPABILITY.values() for key in keys} | {"admin.payment-report"}


def describe_admin_entries_mirror_each_pages_gate():
    def it_keeps_the_admin_pages_from_a_tour_guide(monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        member = _member()
        AdminCapability.objects.create(member=member, capability=AdminCapability.Capability.TOUR_GUIDE)
        assert not _keys(member) & ADMIN_ONLY
        for key in ("admin.discord-role-ids", "activity.email-search", "activity.new-members"):
            assert ring_payload(_request(member), key) is None, key

    def it_keeps_an_admins_whats_new_entry_from_a_capability_holder(monkeypatch):
        entry = {
            "date": "2026-12-01",
            "title": "For admins",
            "changes": ["First bullet."],
            "slug": "for-admins",
            "audiences": ["admins"],
            "feature": "admin.manage-members",
            "guidance": "link",
            "target": "admin.members-x",
        }
        monkeypatch.setattr("plfog.version.CHANGELOG", [entry])
        member = _member()
        AdminCapability.objects.create(member=member, capability=AdminCapability.Capability.TOUR_GUIDE)
        assert ring_payload(_request(member), "admin.members-x") is None

    @pytest.mark.parametrize("capability", list(BY_CAPABILITY))
    def it_gives_a_capability_holder_the_pages_it_opens_and_no_others(capability):
        member = _member()
        AdminCapability.objects.create(member=member, capability=capability)
        keys = _keys(member)
        assert BY_CAPABILITY[capability] <= keys
        assert not keys & ADMIN_ONLY
        others = {key for other, opened in BY_CAPABILITY.items() if other != capability for key in opened}
        assert not keys & (others - BY_CAPABILITY[capability])

    def it_gives_an_admin_every_gated_entry():
        member = _member(fog_role=Member.FogRole.ADMIN)
        GuildFactory(is_active=True)
        assert GATED <= _keys(member)

    def it_gives_an_admin_previewing_as_a_member_none_of_them():
        member = _member(fog_role=Member.FogRole.ADMIN)
        GuildFactory(is_active=True)
        assert not _keys(member, picked=ROLE_MEMBER) & GATED
