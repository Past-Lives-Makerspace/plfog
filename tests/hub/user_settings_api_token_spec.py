"""Settings > API (#1792): an admin makes, sees, replaces and revokes their own API token.

Every key check reads the key into a local bool before asserting, so a failing spec never prints
a key into the test output.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.test import Client
from django.urls import reverse
from django.utils import dateformat, timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.models import SiteActivity
from membership.models import Member
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

_SETTINGS = "/settings/"
_API_TAB = "/settings/?tab=api"
_API_PROBE = "/api/v1/guilds/"
_ALL_FORMS = ("api_token_create", "api_token_revoke", "api_token_replace")
_TOKEN_KINDS = (
    SiteActivity.Kind.API_TOKEN_CREATED,
    SiteActivity.Kind.API_TOKEN_REVOKED,
    SiteActivity.Kind.API_TOKEN_REPLACED,
)


def _user(username: str, *, role: str = Member.FogRole.MEMBER) -> User:
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pw12345!")
    Member.objects.filter(user=user).update(fog_role=role, status=Member.Status.ACTIVE)
    return user


def _admin(client: Client, username: str = "apiadmin") -> User:
    user = _user(username, role=Member.FogRole.ADMIN)
    client.force_login(user)
    return user


def _view_as(client: Client, role: str) -> None:
    session = client.session
    session["view_as_role"] = role
    session.save()


def _api_status(key: str) -> int:
    api = APIClient()
    api.credentials(HTTP_AUTHORIZATION=f"Token {key}")
    return api.get(_API_PROBE).status_code


def _post(client: Client, form_id: str):
    return client.post(_API_TAB, {"form_id": form_id})


def _shows(response, text: str) -> bool:
    return text in response.content.decode()


def _instructor(username: str) -> User:
    user = _user(username)
    Member.objects.filter(user=user).update(instructor_slug=username, instructor_oriented_at=timezone.now())
    return user


def _guild_lead(username: str) -> User:
    user = _user(username)
    GuildFactory(guild_lead=Member.objects.get(user=user))
    return user


def describe_api_tab_visibility():
    def it_shows_the_tab_to_an_admin(client: Client):
        _admin(client)
        response = client.get(_API_TAB)
        assert response.context["api_tab"] is True
        assert response.context["active_tab"] == "api"
        assert _shows(response, "data-api-tab")
        assert _shows(response, "go('api')")
        assert _shows(response, "css/api-token.css")

    def it_shows_the_tab_to_a_superuser(client: Client):
        user = User.objects.create_superuser(username="root", email="root@example.com", password="pw12345!")
        client.force_login(user)
        response = client.get(_API_TAB)
        assert response.context["api_tab"] is True
        assert response.context["active_tab"] == "api"

    @pytest.mark.parametrize("make", [_user, _instructor, _guild_lead], ids=["member", "instructor", "guild_lead"])
    def it_hides_the_tab_from_everyone_else(client: Client, make):
        client.force_login(make("someone"))
        response = client.get(_API_TAB)
        assert response.context["api_tab"] is False
        assert response.context["active_tab"] == "guilds"
        assert not _shows(response, "data-api-tab")
        assert not _shows(response, "go('api')")
        assert not _shows(response, "css/api-token.css")

    @pytest.mark.parametrize("role", ["member", "guest"])
    def it_hides_the_tab_from_an_admin_viewing_as_a_lower_role(client: Client, role):
        _admin(client)
        _view_as(client, role)
        response = client.get(_API_TAB)
        assert response.context["api_tab"] is False
        assert response.context["active_tab"] == "guilds"
        assert not _shows(response, "data-api-tab")

    def it_keeps_the_tab_for_an_admin_viewing_as_admin(client: Client):
        _admin(client)
        _view_as(client, "admin")
        assert client.get(_API_TAB).context["api_tab"] is True


def describe_the_empty_tab():
    def it_offers_create_and_the_two_links(client: Client):
        _admin(client)
        response = client.get(_API_TAB)
        assert response.context["api_token_created"] is None
        assert _shows(response, "You don't have a token yet.")
        assert _shows(response, 'value="api_token_create"')
        assert _shows(response, "Create Token")
        assert _shows(response, f'href="{reverse("api-docs")}" class="pl-card-link">API Docs →')
        assert _shows(response, "Guide to Building a Frontend →")
        assert _shows(response, "docs/api/README.md")


def describe_create():
    def it_shows_the_full_key_once_then_only_its_tail(client: Client):
        user = _admin(client)
        response = _post(client, "api_token_create")
        token = Token.objects.get(user=user)
        assert response.status_code == 200
        assert response.context["active_tab"] == "api"
        key_shown = _shows(response, token.key)
        assert key_shown, "the new key is on the create answer"
        assert _shows(response, "Once you leave this page it won't be shown again.")
        assert _shows(response, 'hx-history="false"')
        assert "no-store" in response["Cache-Control"]

        reload = client.get(_API_TAB)
        key_shown_again = _shows(reload, token.key)
        assert not key_shown_again, "the key never shows a second time"
        assert reload.context["api_token_key"] == ""
        assert _shows(reload, f"Token ending in {token.key[-5:]}")
        assert _shows(reload, f"Created {dateformat.format(timezone.localtime(token.created), 'M j, Y')}")
        assert _shows(reload, "Replace Token")
        assert _shows(reload, "Revoke Token")
        assert "no-store" not in reload.get("Cache-Control", "")

    def it_makes_a_key_the_api_accepts(client: Client):
        user = _admin(client)
        _post(client, "api_token_create")
        assert _api_status(Token.objects.get(user=user).key) == 200

    def it_logs_one_created_row_naming_the_admin(client: Client):
        user = _admin(client)
        _post(client, "api_token_create")
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.API_TOKEN_CREATED)
        assert row.actor == user
        assert row.payload == {}

    def it_leaves_an_existing_token_alone_on_a_second_create(client: Client):
        user = _admin(client)
        _post(client, "api_token_create")
        first = Token.objects.get(user=user).key
        response = _post(client, "api_token_create")
        assert response.status_code == 302
        assert response["Location"] == _API_TAB
        unchanged = Token.objects.get(user=user).key == first
        assert unchanged
        assert SiteActivity.objects.filter(kind__in=_TOKEN_KINDS).count() == 1


def describe_revoke():
    def it_deletes_the_token_and_the_old_key_gets_401(client: Client):
        user = _admin(client)
        _post(client, "api_token_create")
        old = Token.objects.get(user=user).key
        response = _post(client, "api_token_revoke")
        assert response.status_code == 302
        assert response["Location"] == _API_TAB
        assert not Token.objects.filter(user=user).exists()
        assert _api_status(old) == 401
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.API_TOKEN_REVOKED)
        assert row.actor == user
        page = client.get(_API_TAB)
        assert _shows(page, "Token revoked.")
        assert _shows(page, "Create Token")

    def it_does_nothing_without_a_token(client: Client):
        _admin(client)
        response = _post(client, "api_token_revoke")
        assert response.status_code == 302
        assert not SiteActivity.objects.filter(kind__in=_TOKEN_KINDS).exists()


def describe_replace():
    def it_issues_a_new_key_shown_once_and_the_old_key_gets_401(client: Client):
        user = _admin(client)
        _post(client, "api_token_create")
        old = Token.objects.get(user=user).key
        response = _post(client, "api_token_replace")
        new = Token.objects.get(user=user).key
        assert response.status_code == 200
        differs = new != old
        assert differs
        new_shown = _shows(response, new)
        assert new_shown, "the new key is on the replace answer"
        assert _api_status(old) == 401
        assert _api_status(new) == 200
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.API_TOKEN_REPLACED)
        assert row.actor == user

    def it_creates_one_when_there_was_none(client: Client):
        user = _admin(client)
        response = _post(client, "api_token_replace")
        assert response.status_code == 200
        assert Token.objects.filter(user=user).exists()
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.API_TOKEN_CREATED).count() == 1


def describe_refused_posts():
    @pytest.mark.parametrize("make", [_user, _instructor, _guild_lead], ids=["member", "instructor", "guild_lead"])
    @pytest.mark.parametrize("form_id", _ALL_FORMS)
    def it_refuses_a_non_admin_and_makes_no_token(client: Client, make, form_id):
        client.force_login(make("crafty"))
        response = _post(client, form_id)
        assert response.status_code == 403
        assert not Token.objects.exists()
        assert not SiteActivity.objects.filter(kind__in=_TOKEN_KINDS).exists()

    def it_never_revokes_or_replaces_a_non_admins_existing_token(client: Client):
        user = _user("hasone")
        token = Token.objects.create(user=user)
        client.force_login(user)
        assert _post(client, "api_token_revoke").status_code == 403
        assert _post(client, "api_token_replace").status_code == 403
        kept = Token.objects.get(user=user).key == token.key
        assert kept

    @pytest.mark.parametrize("form_id", _ALL_FORMS)
    def it_refuses_an_admin_viewing_as_a_member(client: Client, form_id):
        user = _admin(client)
        _view_as(client, "member")
        assert _post(client, form_id).status_code == 403
        assert not Token.objects.filter(user=user).exists()

    def it_requires_csrf():
        client = Client(enforce_csrf_checks=True)
        user = _admin(client)
        response = client.post(_API_TAB, {"form_id": "api_token_create"})
        assert response.status_code == 403
        assert not Token.objects.filter(user=user).exists()


def describe_the_key_stays_out_of_records():
    def it_never_lands_in_logs_activity_rows_or_messages(client: Client, caplog):
        user = _admin(client)
        with caplog.at_level(logging.DEBUG):
            _post(client, "api_token_create")
            first = Token.objects.get(user=user).key
            _post(client, "api_token_replace")
            second = Token.objects.get(user=user).key
            _post(client, "api_token_revoke")
        records = " ".join(f"{row.payload} {row} {row.line.headline}" for row in SiteActivity.objects.all())
        logged = caplog.text
        session_dump = str(dict(client.session.items()))
        leaked = any(key in text for key in (first, second) for text in (logged, records, session_dump))
        assert not leaked, "a key reached a log, an activity row or the session"
        assert SiteActivity.objects.filter(kind__in=_TOKEN_KINDS, actor=user).count() == 3


def describe_the_page_still_works_for_others():
    def it_leaves_other_settings_posts_alone(client: Client):
        _admin(client)
        response = client.post(_SETTINGS, {"form_id": "unknown"})
        assert response.status_code == 200
        assert not Token.objects.exists()


def _non_active_admin(username: str, status: str) -> User:
    user = _user(username, role=Member.FogRole.ADMIN)
    Member.objects.filter(user=user).update(status=status)
    return user


#: Statuses the lockout middleware sends to /accounts/locked/ before any view runs.
_LOCKED_OUT = [Member.Status.FORMER, Member.Status.SUSPENDED, Member.Status.GUEST]


def describe_an_admin_who_is_not_active():
    def it_covers_every_status_but_active():
        assert {Member.Status.INVITED, *_LOCKED_OUT} == set(Member.Status) - {Member.Status.ACTIVE}

    def it_gives_an_invited_admin_no_tab(client: Client):
        client.force_login(_non_active_admin("invitee", Member.Status.INVITED))
        response = client.get(_API_TAB)
        assert response.context["api_tab"] is False
        assert response.context["active_tab"] == "guilds"
        assert not _shows(response, "data-api-tab")

    @pytest.mark.parametrize("form_id", _ALL_FORMS)
    def it_refuses_every_post_from_an_invited_admin(client: Client, form_id):
        client.force_login(_non_active_admin("invitee", Member.Status.INVITED))
        assert _post(client, form_id).status_code == 403
        assert not Token.objects.exists()
        assert not SiteActivity.objects.filter(kind__in=_TOKEN_KINDS).exists()

    @pytest.mark.parametrize("status", _LOCKED_OUT)
    @pytest.mark.parametrize("form_id", _ALL_FORMS)
    def it_never_reaches_the_page_for_a_locked_out_admin(client: Client, status, form_id):
        client.force_login(_non_active_admin("dormant", status))
        page = client.get(_API_TAB)
        assert page.status_code == 302
        assert page["Location"].startswith("/accounts/locked/")
        response = _post(client, form_id)
        assert response.status_code == 302
        assert response["Location"].startswith("/accounts/locked/")
        assert not Token.objects.exists()
        assert not SiteActivity.objects.filter(kind__in=_TOKEN_KINDS).exists()

    def it_still_admits_a_superuser_with_no_member(client: Client):
        user = User.objects.create_superuser(username="root2", email="root2@example.com", password="pw12345!")
        Member.objects.filter(user=user).delete()
        client.force_login(user)
        assert client.get(_API_TAB).context["api_tab"] is True
        assert _post(client, "api_token_create").status_code == 200
        assert Token.objects.filter(user=user).exists()


def describe_a_concurrent_create():
    @pytest.mark.parametrize("form_id", ["api_token_create", "api_token_replace"])
    def it_redirects_to_the_tab_when_the_insert_loses_the_race(client: Client, form_id):
        user = _admin(client)
        with patch.object(Token.objects, "create", side_effect=IntegrityError("duplicate key")):
            response = _post(client, form_id)
        assert response.status_code == 302
        assert response["Location"] == _API_TAB
        assert not Token.objects.filter(user=user).exists()
        assert not SiteActivity.objects.filter(kind__in=_TOKEN_KINDS).exists()


def describe_double_submit_guard():
    def it_marks_create_and_both_confirms_busy(client: Client):
        _admin(client)
        empty = client.get(_API_TAB).content.decode()
        assert 'data-pl-busy-submit data-pl-busy-label="Creating..."' in empty
        assert "window.plBusySubmitBound" in empty
        _post(client, "api_token_create")
        active = client.get(_API_TAB).content.decode()
        assert 'data-pl-busy-label="Replacing..."' in active
        assert 'data-pl-busy-label="Revoking..."' in active


def _context_items(response) -> list[tuple[str, object]]:
    """Every name and value in every template context the response rendered with."""
    return [item for context in response.context for item in context.flatten().items()]


def describe_the_key_stays_out_of_error_reports():
    def it_holds_no_token_instance_or_full_key_in_a_later_context(client: Client):
        user = _admin(client)
        _post(client, "api_token_create")
        key = Token.objects.get(user=user).key
        values = [value for _name, value in _context_items(client.get(_API_TAB))]
        holds_token = any(isinstance(value, Token) for value in values)
        holds_key = any(isinstance(value, str) and key in value for value in values)
        assert not holds_token
        assert not holds_key, "a later Settings render carries the live key"

    def it_names_the_fresh_key_only_under_a_denylisted_name(client: Client):
        from hub.api_token import KEY_NAME

        user = _admin(client)
        response = _post(client, "api_token_create")
        key = Token.objects.get(user=user).key
        items = _context_items(response)
        names = {name for name, value in items if isinstance(value, str) and value == key}
        assert names == {KEY_NAME}
        assert not any(isinstance(value, Token) for _name, value in items)
