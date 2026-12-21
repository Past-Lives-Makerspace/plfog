"""Manage Features' Admins and chosen people state and its chosen people (#1815): the fourth state on
every card, adding a member by the house picker, and Remove behind a confirm."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.features import FEATURES, FeatureState
from core.models import FeatureAccess, FeatureSwitch
from membership.models import Member
from tests.features import for_chosen_people, hide
from tests.hub.site_settings_features_spec import _settings_post
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

URL = reverse("hub_admin_features")


def _member(username: str, name: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="p")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = name
    member.preferred_name = ""
    member.save()
    return member


@pytest.fixture
def admin(client: Client) -> User:
    user = User.objects.create_superuser(username="people-admin", email="people-admin@x.com", password="p")
    client.force_login(user)
    return user


def _add_url(key: str = "spaces") -> str:
    return reverse("hub_admin_feature_people_add", args=[key])


def _remove_url(member: Member, key: str = "spaces") -> str:
    return reverse("hub_admin_feature_people_remove", args=[key, member.pk])


def describe_the_state_on_the_form():
    def it_offers_admins_and_chosen_people_on_every_card(client: Client, admin: User):
        body = client.get(URL).content.decode()
        assert body.count('value="chosen"') == len(FEATURES)
        assert "Admins and chosen people" in body

    def it_saves_the_state_and_records_the_admin(client: Client, admin: User):
        response = client.post(URL, _settings_post(states={"spaces": FeatureState.CHOSEN}))
        assert response.status_code == 302
        switch = FeatureSwitch.objects.get(feature_key="spaces")
        assert switch.state == FeatureState.CHOSEN and switch.updated_by == admin


def describe_a_card_in_the_chosen_state():
    def it_offers_the_member_picker_without_those_already_chosen(client: Client, admin: User):
        for_chosen_people("spaces")
        picked, other = _member("pp-picked", "Ada Picked"), _member("pp-other", "Bo Other")
        FeatureAccess.objects.create(member=picked, feature_key="spaces")
        body = client.get(URL).content.decode()
        assert 'id="feature-add-spaces"' in body
        assert 'data-member-option="Bo Other"' in body
        assert 'data-member-option="Ada Picked"' not in body
        assert 'data-feature-person="%d"' % picked.pk in body
        assert "Remove Ada Picked?" in body
        assert other.pk not in FeatureAccess.objects.values_list("member_id", flat=True)

    def it_says_nobody_is_chosen_yet(client: Client, admin: User):
        for_chosen_people("spaces")
        assert "data-feature-people-none" in client.get(URL).content.decode()

    def it_asks_to_save_first_on_a_card_in_another_state(client: Client, admin: User):
        hide("spaces")
        body = client.get(URL).content.decode()
        assert 'id="feature-add-spaces"' not in body
        assert "data-feature-people-save-first" in body


def describe_adding_a_member():
    def it_adds_the_picked_member_and_records_the_admin(client: Client, admin: User):
        for_chosen_people("spaces")
        member = _member("pp-add", "Cy Added")
        response = client.post(_add_url(), {"people-spaces-member": "Cy Added"})
        assert response.status_code == 302 and response["Location"] == URL
        access = FeatureAccess.objects.get(feature_key="spaces")
        assert access.member == member and access.granted_by == admin
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by == admin

    def it_shows_the_page_again_with_an_error_for_a_name_that_matches_nobody(client: Client, admin: User):
        for_chosen_people("spaces")
        response = client.post(_add_url(), {"people-spaces-member": "Nobody At All"})
        assert response.status_code == 200
        assert "Pick a member from the list." in response.content.decode()
        assert not FeatureAccess.objects.exists()

    def it_refuses_someone_already_chosen(client: Client, admin: User):
        for_chosen_people("spaces")
        member = _member("pp-twice", "Di Twice")
        FeatureAccess.objects.create(member=member, feature_key="spaces")
        response = client.post(_add_url(), {"people-spaces-member": "Di Twice"})
        assert response.status_code == 200
        assert FeatureAccess.objects.count() == 1

    def it_404s_for_an_unknown_feature(client: Client, admin: User):
        assert client.post(_add_url("nope"), {"people-nope-member": "x"}).status_code == 404

    def it_is_post_only(client: Client, admin: User):
        assert client.get(_add_url()).status_code == 405


def describe_removing_a_member():
    def it_removes_them_and_records_the_admin(client: Client, admin: User):
        member = _member("pp-remove", "Ed Removed")
        FeatureAccess.objects.create(member=member, feature_key="spaces")
        response = client.post(_remove_url(member))
        assert response.status_code == 302 and response["Location"] == URL
        assert not FeatureAccess.objects.exists()
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by == admin

    def it_changes_nothing_for_someone_not_chosen(client: Client, admin: User):
        member = _member("pp-absent", "Fay Absent")
        assert client.post(_remove_url(member)).status_code == 302
        assert FeatureSwitch.objects.get(feature_key="spaces").updated_by is None

    def it_404s_for_an_unknown_member_or_feature(client: Client, admin: User):
        member = _member("pp-404", "Gus Missing")
        assert client.post(reverse("hub_admin_feature_people_remove", args=["spaces", 999999])).status_code == 404
        assert client.post(_remove_url(member, "nope")).status_code == 404

    def it_is_post_only(client: Client, admin: User):
        assert client.get(_remove_url(_member("pp-get", "Hal Get"))).status_code == 405


def describe_who_may_change_the_people():
    def it_refuses_a_member(client: Client):
        member = _member("pp-member", "Ivy Member")
        client.force_login(member.user)
        assert client.post(_add_url(), {"people-spaces-member": "Ivy Member"}).status_code == 403
        assert client.post(_remove_url(member)).status_code == 403
        assert not FeatureAccess.objects.exists()

    def it_sends_a_signed_out_visitor_to_sign_in(client: Client):
        assert client.post(_add_url()).status_code == 302


def describe_the_people_through_a_state_change():
    def it_keeps_them_when_the_state_leaves_and_comes_back(client: Client, admin: User):
        for_chosen_people("spaces")
        member = _member("pp-kept", "Jo Kept")
        client.post(_add_url(), {"people-spaces-member": "Jo Kept"})
        client.post(URL, _settings_post(states={"spaces": FeatureState.HIDDEN}))
        client.post(URL, _settings_post(states={"spaces": FeatureState.CHOSEN}))
        assert list(FeatureAccess.objects.values_list("member_id", flat=True)) == [member.pk]
        assert 'data-feature-person="%d"' % member.pk in client.get(URL).content.decode()
