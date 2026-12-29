"""``GET /api/v1/actions/``: who may read the list of portal actions, and its answer (#1899)."""

from __future__ import annotations

from typing import Any

import pytest
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.portal_token import NOT_ADMIN, NOT_LISTED
from membership.models import Member

pytestmark = pytest.mark.django_db

URL = "/api/v1/actions/"


@pytest.fixture
def agent(api_client: APIClient, admin_member: Member) -> APIClient:
    """A client with the admin's token."""
    token = Token.objects.get_or_create(user=admin_member.user)[0]
    api_client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return api_client


@pytest.fixture
def listed(settings: Any, admin_member: Member) -> None:
    settings.PORTAL_TOKEN_USER_IDS = frozenset({admin_member.user_id})


def describe_who_may_read_it():
    def it_opens_for_a_named_admin(agent: APIClient, listed: None):
        assert agent.get(URL).status_code == 200

    def it_refuses_an_admin_who_is_not_named(agent: APIClient):
        response = agent.get(URL)

        assert response.status_code == 403
        assert response.json() == {"detail": NOT_LISTED}

    def it_refuses_a_named_account_that_is_no_longer_an_admin(agent: APIClient, listed: None, admin_member: Member):
        Member.objects.filter(pk=admin_member.pk).update(fog_role=Member.FogRole.MEMBER)

        response = agent.get(URL)

        assert response.status_code == 403
        assert response.json() == {"detail": NOT_ADMIN}

    def it_refuses_a_named_account_the_portal_locks_out(agent: APIClient, listed: None, admin_member: Member):
        Member.objects.filter(pk=admin_member.pk).update(status=Member.Status.SUSPENDED)

        assert agent.get(URL).status_code == 403

    def it_asks_for_a_token(api_client: APIClient):
        assert api_client.get(URL).status_code == 401

    def it_is_read_only(agent: APIClient, listed: None):
        assert agent.post(URL, {}).status_code == 405


def describe_the_answer():
    def it_gives_a_row_an_agent_can_act_on(agent: APIClient, listed: None):
        body = agent.get(URL, {"q": "staff guilds assigns"}).json()

        assert body["count"] == 1
        (row,) = body["results"]
        assert {"name": "member", "where": "form"} in row.pop("fields")
        assert row == {
            "name": "hub_guild_staff_add",
            "surfaces": ["members"],
            "path": "/guilds/<int:pk>/staff/add/",
            "parameters": [{"name": "pk", "type": "int"}],
            "methods": ["POST"],
            "description": row["description"],
            "fields_complete": True,
            "refused": None,
        }
        assert "assigns another member a guild staff role" in row["description"]

    def it_says_why_a_write_is_refused(agent: APIClient, listed: None):
        rows = {row["name"]: row for row in agent.get(URL, {"q": "account delete"}).json()["results"]}
        row = rows["hub_account_delete"]

        assert row["refused"]["when"] == "always"
        assert row["refused"]["reason"]

    def it_is_paged_like_every_list(agent: APIClient, listed: None):
        first = agent.get(URL, {"q": "guild"}).json()
        second = agent.get(first["next"]).json()

        assert len(first["results"]) == 50
        assert "q=guild" in first["next"]
        assert {row["path"] for row in first["results"]}.isdisjoint(row["path"] for row in second["results"])
