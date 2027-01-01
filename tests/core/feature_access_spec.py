"""The Admins and chosen people state (#1815): the decision, the per visitor features, the owned
pages, and the one write path (``core.feature_access``)."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory
from django.urls import get_resolver
from django.urls.resolvers import URLPattern, URLResolver

from core import feature_access
from core.features import (
    FEATURES,
    FeatureState,
    FeatureView,
    feature_owning,
    features_for,
    is_on,
    user_may_use,
    visitor_has,
)
from core.models import FeatureAccess, FeatureSwitch, SiteActivity
from hub.view_as import ViewAs
from membership.models import Member
from tests.features import set_feature
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _member(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="p")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = username.title()
    member.save()
    return member


def _admin_user(username: str = "fa-admin") -> User:
    return User.objects.create_superuser(username=username, email=f"{username}@x.com", password="p")


def _request(user: Any = None, *, admin: bool = False) -> Any:
    request = RequestFactory().get("/")
    request.user = user if user is not None else AnonymousUser()
    roles = frozenset({"admin", "member"}) if admin else frozenset({"member"})
    request.view_as = ViewAs(roles, None)
    return request


def _all_routes() -> list[tuple[str, str]]:
    """Every named URL as (its route, its view name), namespaces included."""
    routes: list[tuple[str, str]] = []

    def walk(patterns: list[Any], prefix: str, namespace: str) -> None:
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                inner = f"{namespace}{pattern.namespace}:" if pattern.namespace else namespace
                walk(pattern.url_patterns, prefix + str(pattern.pattern), inner)
            elif isinstance(pattern, URLPattern) and pattern.name:
                routes.append((prefix + str(pattern.pattern), f"{namespace}{pattern.name}"))

    walk(get_resolver().url_patterns, "", "")
    return routes


def _all_view_names() -> set[str]:
    return {name for _route, name in _all_routes()}


# Path prefixes that belong wholly to one feature: every page under one is that feature's.
_PREFIXES = {
    "spaces/": "spaces",
    "orientation/": "orientations",
    "orientations/": "orientations",
    "reservations/": "equipment",
    "equipment/": "equipment",
    "wiki/": "wiki",
    "tab/": "my_tab",
    "leadership/": "leadership",
    "members/": "directory",
    "guilds/voting/": "voting",
}


def describe_visitor_has():
    @pytest.mark.parametrize(
        ("state", "is_admin", "is_chosen", "expected"),
        [
            (FeatureState.ON, False, False, True),
            (FeatureState.SOON, True, True, False),
            (FeatureState.HIDDEN, True, True, False),
            (FeatureState.CHOSEN, True, False, True),
            (FeatureState.CHOSEN, False, True, True),
            (FeatureState.CHOSEN, False, False, False),
        ],
    )
    def it_answers_admin_or_chosen_or_on(state: str, is_admin: bool, is_chosen: bool, expected: bool):
        assert visitor_has(state, is_admin=is_admin, is_chosen=is_chosen) is expected


def describe_FeatureView_for_a_visitor():
    def it_keeps_the_stored_state_as_the_site_state():
        view = FeatureView(key="k", name="K", state=FeatureState.SOON, message="m")
        assert view.site_state == FeatureState.SOON
        assert view.site_is_on is False

    def it_turns_the_chosen_state_into_on_for_someone_who_has_it():
        view = FeatureView(key="k", name="K", state=FeatureState.CHOSEN, message="m").for_visitor(True)
        assert view.is_on and view.site_state == FeatureState.CHOSEN and not view.site_is_on

    def it_turns_the_chosen_state_into_hidden_for_everyone_else():
        view = FeatureView(key="k", name="K", state=FeatureState.CHOSEN, message="m").for_visitor(False)
        assert view.is_hidden and view.site_state == FeatureState.CHOSEN


def describe_is_on():
    def it_is_false_in_the_chosen_state():
        set_feature("my_tab", FeatureState.CHOSEN)
        assert is_on("my_tab") is False


def describe_features_for():
    def it_reads_one_query_while_no_feature_is_in_the_chosen_state(django_assert_num_queries):
        member = _member("fa-plain")
        with django_assert_num_queries(1):
            views = features_for(_request(member.user))
        assert views["spaces"].is_on

    def it_gives_a_chosen_member_the_feature_in_two_queries(django_assert_num_queries):
        set_feature("spaces", FeatureState.CHOSEN)
        member = _member("fa-chosen")
        FeatureAccess.objects.create(member=member, feature_key="spaces")
        with django_assert_num_queries(2):
            views = features_for(_request(member.user))
        assert views["spaces"].is_on
        assert views["spaces"].site_state == FeatureState.CHOSEN

    def it_hides_the_feature_from_a_member_who_is_not_chosen():
        set_feature("spaces", FeatureState.CHOSEN)
        assert features_for(_request(_member("fa-other").user))["spaces"].is_hidden

    def it_gives_an_admin_the_feature_without_reading_chosen_people(django_assert_num_queries):
        set_feature("spaces", FeatureState.CHOSEN)
        request = _request(_admin_user(), admin=True)
        with django_assert_num_queries(1):
            views = features_for(request)
        assert views["spaces"].is_on

    def it_hides_the_feature_from_a_signed_out_visitor(django_assert_num_queries):
        set_feature("spaces", FeatureState.CHOSEN)
        with django_assert_num_queries(1):
            views = features_for(_request())
        assert views["spaces"].is_hidden

    def it_hides_it_on_a_request_with_no_user_or_view_as():
        set_feature("spaces", FeatureState.CHOSEN)
        assert features_for(RequestFactory().get("/"))["spaces"].is_hidden

    def it_leaves_the_other_states_alone_for_everyone():
        set_feature("wiki", FeatureState.HIDDEN)
        set_feature("voting", FeatureState.SOON)
        set_feature("spaces", FeatureState.CHOSEN)
        views = features_for(_request(_admin_user(), admin=True))
        assert views["wiki"].is_hidden and views["voting"].is_soon and views["directory"].is_on

    def it_answers_once_per_request(django_assert_num_queries):
        request = _request(_member("fa-twice").user)
        first = features_for(request)
        with django_assert_num_queries(0):
            assert features_for(request) is first


def describe_owned_pages():
    def it_names_only_url_names_that_exist():
        from fnmatch import fnmatchcase

        names = _all_view_names()
        for feature in FEATURES:
            for pattern in feature.pages:
                assert any(fnmatchcase(name, pattern) for name in names), f"{feature.key}: {pattern}"

    def it_never_gives_a_page_to_two_features():
        from fnmatch import fnmatchcase

        for name in _all_view_names():
            owners = [f.key for f in FEATURES if any(fnmatchcase(name, p) for p in f.pages)]
            assert len(owners) <= 1, f"{name}: {owners}"

    @pytest.mark.parametrize(("prefix", "key"), sorted(_PREFIXES.items()))
    def it_owns_every_page_under_a_features_own_path(prefix: str, key: str):
        under = [(route, name) for route, name in _all_routes() if route.startswith(prefix)]
        assert under, prefix
        for route, name in under:
            owner = feature_owning(name)
            assert owner is not None and owner.key == key, f"{route} ({name})"

    @pytest.mark.parametrize(
        ("view_name", "key"),
        [
            ("hub_orientation_block_book", "orientations"),
            ("hub_orientation_info", "orientations"),
            ("hub_orientation_type_permalink", "orientations"),
            ("hub_orientation_add_member", "orientations"),
            ("hub_spaces", "spaces"),
            ("hub_org_map_edit", "spaces"),
            ("hub_map_hotspot_detail", "spaces"),
            ("hub_guild_voting", "voting"),
            ("hub_guild_detail", "guilds"),
            ("classes:public_list", "catalog"),
            ("hub_tab_history", "my_tab"),
        ],
    )
    def it_finds_the_owner_of_a_page(view_name: str, key: str):
        owner = feature_owning(view_name)
        assert owner is not None and owner.key == key

    def it_owns_no_other_page():
        assert feature_owning("hub_home") is None

    def it_owns_nothing_for_the_knowledge_base_which_lives_elsewhere():
        assert next(f for f in FEATURES if f.key == "knowledge_base").pages == ()


def describe_set_state():
    def it_saves_the_state_and_records_the_admin():
        admin = _admin_user()
        switch = feature_access.set_state("spaces", FeatureState.CHOSEN, by=admin)
        switch.refresh_from_db()
        assert switch.state == FeatureState.CHOSEN and switch.updated_by == admin
        activity = SiteActivity.objects.get(kind=SiteActivity.Kind.FEATURE_SWITCHED)
        assert activity.payload == {"from": FeatureState.ON, "to": FeatureState.CHOSEN}
        assert switch.describe_activity(activity).headline == "Spaces switched from On to Admins and chosen people"

    def it_keeps_the_message_unless_given_one():
        admin = _admin_user()
        FeatureSwitch.objects.update_or_create(
            feature_key="wiki", defaults={"state": FeatureState.SOON, "message": "Spring"}
        )
        assert feature_access.set_state("wiki", FeatureState.HIDDEN, by=admin).message == "Spring"
        assert feature_access.set_state("wiki", FeatureState.SOON, by=admin, message="Summer").message == "Summer"

    def it_refuses_an_unknown_feature():
        with pytest.raises(feature_access.UnknownFeatureError):
            feature_access.set_state("nope", FeatureState.ON, by=_admin_user())

    def it_refuses_an_unknown_state():
        with pytest.raises(ValueError, match="No feature state"):
            feature_access.set_state("spaces", "sideways", by=_admin_user())


def describe_grant_and_revoke():
    def it_adds_a_member_and_records_who_added_them():
        admin, member = _admin_user(), _member("fa-grant")
        access = feature_access.grant("spaces", member, by=admin)
        assert access.granted_by == admin and access.member == member
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by == admin
        assert str(access) == f"spaces: member {member.pk}"
        assert FeatureAccess.objects.keys_for_user(member.user) == {"spaces"}

    def it_changes_nothing_when_they_are_already_chosen():
        first, second, member = _admin_user("fa-a1"), _admin_user("fa-a2"), _member("fa-again")
        feature_access.grant("spaces", member, by=first)
        access = feature_access.grant("spaces", member, by=second)
        assert access.granted_by == first
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by == first
        assert FeatureAccess.objects.count() == 1

    def it_removes_a_member_and_records_who_removed_them():
        first, second, member = _admin_user("fa-r1"), _admin_user("fa-r2"), _member("fa-revoke")
        feature_access.grant("spaces", member, by=first)
        assert feature_access.revoke("spaces", member, by=second) is True
        assert not FeatureAccess.objects.exists()
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by == second

    def it_answers_false_for_someone_not_on_the_list():
        admin, member = _admin_user(), _member("fa-absent")
        assert feature_access.revoke("spaces", member, by=admin) is False
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by is None

    def it_keeps_the_people_through_a_state_change():
        admin, member = _admin_user(), _member("fa-keep")
        feature_access.set_state("spaces", FeatureState.CHOSEN, by=admin)
        feature_access.grant("spaces", member, by=admin)
        feature_access.set_state("spaces", FeatureState.HIDDEN, by=admin)
        feature_access.set_state("spaces", FeatureState.CHOSEN, by=admin)
        assert features_for(_request(member.user))["spaces"].is_on

    def it_refuses_an_unknown_feature():
        member = _member("fa-unknown")
        with pytest.raises(feature_access.UnknownFeatureError):
            feature_access.grant("nope", member, by=_admin_user())
        with pytest.raises(feature_access.UnknownFeatureError):
            feature_access.revoke("nope", member, by=_admin_user("fa-a3"))


def describe_user_may_use():
    def it_refuses_nobody_outside_the_chosen_state():
        set_feature("wiki", FeatureState.HIDDEN)
        assert user_may_use(AnonymousUser(), "wiki")

    def it_lets_admins_and_chosen_members_through_and_refuses_the_rest():
        set_feature("wiki", FeatureState.CHOSEN)
        chosen, plain = _member("um-chosen"), _member("um-plain")
        FeatureAccess.objects.create(member=chosen, feature_key="wiki")
        assert user_may_use(_admin_user("um-admin"), "wiki")
        assert user_may_use(chosen.user, "wiki")
        assert not user_may_use(plain.user, "wiki")
        assert not user_may_use(AnonymousUser(), "wiki")


def describe_the_api_permission():
    def it_refuses_a_caller_left_out_with_the_features_name():
        from types import SimpleNamespace

        from api.permissions import feature_open_to_caller

        set_feature("wiki", FeatureState.CHOSEN)
        permission = feature_open_to_caller("wiki")()
        assert permission.message == "You don't have access to Member Wiki."
        assert not permission.has_permission(SimpleNamespace(user=_member("ap-plain").user), None)
        assert permission.has_permission(SimpleNamespace(user=_admin_user("ap-admin")), None)
