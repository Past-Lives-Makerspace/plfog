"""BDD specs for ``/api/v1/features/``: feature states and chosen people through the FOG API (#1815).

Lists every registry feature with its state and chosen people; ``PATCH`` sets a state and
``POST people/`` and ``DELETE people/<member>/`` add and remove a chosen person, all through
``core.feature_access``, the code Manage Features uses, recording the token's account as the
admin. Fog admins only, reads included.
"""

from __future__ import annotations

import pytest
from django.utils.dateparse import parse_datetime
from rest_framework import status

from core.api_views import NOT_CHOSEN
from core.features import FEATURES, FeatureState, user_may_use
from core.models import FeatureAccess, FeatureSwitch
from membership.models import Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

URL = "/api/v1/features/"
SPACES = f"{URL}spaces/"
PEOPLE = f"{SPACES}people/"


def _remove_url(member: Member, key: str = "spaces") -> str:
    return f"{URL}{key}/people/{member.pk}/"


def _chosen(member: Member, key: str = "spaces") -> FeatureAccess:
    return FeatureAccess.objects.create(feature_key=key, member=member)


def _switch(key: str = "spaces") -> FeatureSwitch:
    return FeatureSwitch.objects.get(feature_key=key)


def _set(key: str, state: str, message: str = "") -> None:
    FeatureSwitch.objects.update_or_create(feature_key=key, defaults={"state": state, "message": message})


def _untouched(key: str = "spaces") -> bool:
    """No admin has changed ``key``'s switch: absent, or as the migration seeded it."""
    switch = FeatureSwitch.objects.filter(feature_key=key).first()
    return switch is None or (switch.state == FeatureState.ON and switch.updated_by is None)


def describe_permissions():
    def _calls(member: Member) -> list[tuple[str, str, dict]]:
        return [
            ("get", URL, {}),
            ("get", SPACES, {}),
            ("patch", SPACES, {"state": FeatureState.HIDDEN}),
            ("post", PEOPLE, {"member": member.pk}),
            ("delete", _remove_url(member), {}),
        ]

    def it_refuses_a_member_token_on_every_route(member_client, member_member):
        _chosen(member_member)
        for method, url, payload in _calls(member_member):
            response = getattr(member_client, method)(url, payload, format="json")
            assert response.status_code == status.HTTP_403_FORBIDDEN, (method, url)
        assert _untouched()
        assert FeatureAccess.objects.count() == 1

    def it_refuses_a_caller_with_no_token_on_every_route(api_client):
        member = MemberFactory()
        for method, url, payload in _calls(member):
            response = getattr(api_client, method)(url, payload, format="json")
            assert response.status_code == status.HTTP_401_UNAUTHORIZED, (method, url)

    def it_offers_no_put(admin_client):
        response = admin_client.put(SPACES, {"state": FeatureState.ON}, format="json")
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


def describe_list():
    def it_lists_every_feature_in_manage_features_order_on_with_nobody_by_default(admin_client):
        body = admin_client.get(URL).json()

        assert body["count"] == len(FEATURES)
        assert [row["key"] for row in body["results"]] == [feature.key for feature in FEATURES]
        first = body["results"][0]
        assert first == {
            "key": FEATURES[0].key,
            "name": FEATURES[0].name,
            "state": FeatureState.ON,
            "message": "",
            "people": [],
        }

    def it_shows_each_saved_state_and_chosen_person(admin_client):
        member = MemberFactory(preferred_name="", full_legal_name="Quinn Example")
        _set("spaces", FeatureState.CHOSEN)
        _set("wiki", FeatureState.SOON, "Launching soon")
        access = _chosen(member)

        rows = {row["key"]: row for row in admin_client.get(URL).json()["results"]}

        assert rows["spaces"]["state"] == FeatureState.CHOSEN
        [person] = rows["spaces"]["people"]
        assert (person["member"], person["name"]) == (member.pk, "Quinn Example")
        assert parse_datetime(person["added_at"]) == access.created_at
        assert rows["wiki"]["state"] == FeatureState.SOON
        assert rows["wiki"]["message"] == "Launching soon"
        assert rows["wiki"]["people"] == []


def describe_retrieve():
    def it_reads_one_feature(admin_client):
        member = MemberFactory()
        _chosen(member)

        body = admin_client.get(SPACES).json()

        assert body["key"] == "spaces"
        assert [person["member"] for person in body["people"]] == [member.pk]

    def it_answers_404_for_a_key_the_registry_does_not_have(admin_client):
        response = admin_client.get(f"{URL}nonesuch/")
        assert response.status_code == status.HTTP_404_NOT_FOUND


def describe_set_state():
    def it_sets_the_state_and_records_the_acting_admin(admin_client, admin_member):
        response = admin_client.patch(SPACES, {"state": FeatureState.CHOSEN}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["state"] == FeatureState.CHOSEN
        switch = _switch()
        assert switch.state == FeatureState.CHOSEN
        assert switch.updated_by == admin_member.user

    def it_saves_a_message_when_sent_and_keeps_it_when_left_out(admin_client):
        admin_client.patch(SPACES, {"state": FeatureState.SOON, "message": "Next month"}, format="json")
        admin_client.patch(SPACES, {"state": FeatureState.HIDDEN}, format="json")

        assert _switch().message == "Next month"

    def it_keeps_the_chosen_people_whatever_the_state(admin_client):
        member = MemberFactory()
        _chosen(member)

        body = admin_client.patch(SPACES, {"state": FeatureState.ON}, format="json").json()

        assert [person["member"] for person in body["people"]] == [member.pk]

    @pytest.mark.parametrize(
        "payload", [{"state": "sometimes"}, {}, {"state": FeatureState.SOON, "message": "x" * 201}]
    )
    def it_refuses_a_bad_state_or_message_with_400_and_saves_nothing(admin_client, payload):
        response = admin_client.patch(SPACES, payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert _untouched()

    def it_answers_404_for_an_unknown_key(admin_client):
        response = admin_client.patch(f"{URL}nonesuch/", {"state": FeatureState.ON}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND


def describe_add_person():
    def it_adds_the_member_and_records_the_acting_admin(admin_client, admin_member):
        member = MemberFactory()

        response = admin_client.post(PEOPLE, {"member": member.pk}, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        assert [person["member"] for person in response.json()["people"]] == [member.pk]
        access = FeatureAccess.objects.get()
        assert (access.feature_key, access.member, access.granted_by) == ("spaces", member, admin_member.user)
        assert _switch().updated_by == admin_member.user

    def it_opens_the_feature_to_them_in_the_chosen_state(admin_client, member_member):
        _set("spaces", FeatureState.CHOSEN)
        assert not user_may_use(member_member.user, "spaces")

        admin_client.post(PEOPLE, {"member": member_member.pk}, format="json")

        assert user_may_use(member_member.user, "spaces")

    def it_answers_200_and_changes_nothing_when_already_chosen(admin_client):
        member = MemberFactory()
        _chosen(member)

        response = admin_client.post(PEOPLE, {"member": member.pk}, format="json")

        assert response.status_code == status.HTTP_200_OK
        assert FeatureAccess.objects.count() == 1

    @pytest.mark.parametrize(
        "payload",
        [
            lambda: {},
            lambda: {"member": 999999},
            lambda: {"member": MemberFactory(status=Member.Status.FORMER).pk},
            lambda: {"member": MemberFactory(hide_from_directory=True).pk},
        ],
        ids=["missing", "unknown", "former", "hidden"],
    )
    def it_refuses_anyone_the_manage_features_search_does_not_offer_with_400(admin_client, payload):
        response = admin_client.post(PEOPLE, payload(), format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "member" in response.json()
        assert not FeatureAccess.objects.exists()

    def it_answers_404_for_an_unknown_key(admin_client):
        response = admin_client.post(f"{URL}nonesuch/people/", {"member": MemberFactory().pk}, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND


def describe_remove_person():
    def it_removes_the_member_and_records_the_acting_admin(admin_client, admin_member):
        member = MemberFactory()
        _chosen(member)

        response = admin_client.delete(_remove_url(member))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not FeatureAccess.objects.exists()
        assert _switch().updated_by == admin_member.user

    def it_closes_the_feature_to_them_on_their_next_request(admin_client, member_member):
        _set("spaces", FeatureState.CHOSEN)
        _chosen(member_member)
        assert user_may_use(member_member.user, "spaces")

        admin_client.delete(_remove_url(member_member))

        assert not user_may_use(member_member.user, "spaces")

    def it_answers_404_for_a_member_not_chosen(admin_client):
        member = MemberFactory()
        _chosen(member, key="wiki")

        response = admin_client.delete(_remove_url(member))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert response.json() == {"detail": NOT_CHOSEN}
        assert FeatureAccess.objects.count() == 1

    def it_answers_404_for_an_unknown_member(admin_client):
        response = admin_client.delete(f"{PEOPLE}999999/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def it_answers_404_for_an_unknown_key(admin_client):
        member = MemberFactory()
        _chosen(member)

        response = admin_client.delete(_remove_url(member, key="nonesuch"))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert FeatureAccess.objects.count() == 1
