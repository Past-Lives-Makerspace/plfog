"""A login lasts 90 days from the last visit, for everyone (#1845).

Drives the real sign in flows and the middleware through the Django test client. The length is read
in both places it lives: the session row's ``expire_date`` and the cookie's ``Max-Age``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user
from django.contrib.auth.models import User
from django.contrib.sessions.backends.base import SessionBase
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core import signing
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token

from core.login_sessions import RENEWED_ON_KEY, LoginSessionMiddleware
from core.models import BiometricCredential
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from kiln.access import Station
from membership.models import Member
from membership.services.provisioning import provision_user_for_member
from tests.membership.factories import MemberFactory, acting_admin

pytestmark = pytest.mark.django_db

DAY = 60 * 60 * 24
NINETY_DAYS = 90 * DAY
TWO_WEEKS = 14 * DAY
PASSWORD = "temp-pw-1845"
#: Midday Pacific, so a few hours either way stay on the same local day.
NOON = datetime.fromisoformat("2027-03-10T20:00:00+00:00")
HOME = "/"
COOKIE = settings.SESSION_COOKIE_NAME


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """The sign in limiters count in the cache, which outlives a single test."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user() -> User:
    """An active member who can sign in: a verified primary email, a linked account."""
    member = MemberFactory(_pre_signup_email="stays@example.com")
    provision_user_for_member(member)
    return member.user


def _at(moment: datetime) -> AbstractContextManager[Any]:
    return patch("django.utils.timezone.now", return_value=moment)


def _row(client: Client) -> Session:
    return Session.objects.get(session_key=client.cookies[COOKIE].value)


def _lasts(client: Client, moment: datetime) -> float:
    """Seconds from ``moment`` until the client's session row expires."""
    return (_row(client).expire_date - moment).total_seconds()


def _logged_in(client: Client) -> bool:
    return "_auth_user_id" in client.session


def _older_login(client: Client, user: User, *, expiry: int | datetime | None) -> None:
    """Log in, then make the session what the release before #1845 stored: no renewal day, ``expiry`` as its length."""
    client.force_login(user)
    session = client.session
    del session[RENEWED_ON_KEY]
    session.set_expiry(expiry)
    session.save()


def _by_code(client: Client, user: User) -> Any:
    with patch("allauth.account.adapter.DefaultAccountAdapter.generate_login_code", return_value="ABCDEF"):
        client.post(reverse("account_request_login_code"), {"email": user.email})
    return client.post(reverse("account_confirm_login_code"), {"code": "ABCDEF"})


def _by_password(client: Client, user: User) -> Any:
    user.member.set_password_sign_in(password=PASSWORD, shared_device=True, by=acting_admin())
    return client.post(reverse("account_login"), {"login": user.email, "password": PASSWORD})


def _by_biometric(client: Client, user: User) -> Any:
    _credential, secret = BiometricCredential.objects.issue(
        user, device_label="Phone", platform=BiometricCredential.Platform.IOS
    )
    return client.post(reverse("biometric_unlock"), json.dumps({"secret": secret}), content_type="application/json")


def _by_relay(client: Client, user: User) -> Any:
    token = signing.dumps(user.pk, salt="session-relay")
    return client.get(reverse("relay_accept"), {"token": token, "next": "/"})


def _slow_page(client: Client, meanwhile: Callable[[SessionBase], None]) -> HttpRequest:
    """Run the middleware over a view during which ``meanwhile`` happens to the stored session."""
    key = client.cookies[COOKIE].value

    def view(request: HttpRequest) -> HttpResponse:
        meanwhile(SessionStore(key))
        return HttpResponse()

    request = RequestFactory().get(HOME)
    request.session = SessionStore(key)
    request.user = get_user(request)
    LoginSessionMiddleware(view)(request)
    return request


def describe_logging_in():
    @pytest.mark.parametrize("sign_in", [_by_code, _by_password, _by_biometric, _by_relay])
    def it_lasts_90_days_in_the_database_and_the_cookie(client: Client, user: User, sign_in: Any):
        with _at(NOON):
            response = sign_in(client, user)
            assert _logged_in(client)
            assert _lasts(client, NOON) == NINETY_DAYS
        assert response.cookies[COOKIE]["max-age"] == NINETY_DAYS

    def it_lasts_90_days_for_an_admin_too(client: Client, user: User):
        Member.objects.filter(pk=user.member.pk).update(fog_role=Member.FogRole.ADMIN)
        with _at(NOON):
            _by_code(client, user)
            assert _lasts(client, NOON) == NINETY_DAYS


def describe_visiting():
    def it_moves_the_end_to_90_days_from_a_visit_on_a_later_day(client: Client, user: User):
        with _at(NOON):
            client.force_login(user)
        later = NOON + timedelta(days=80)
        with _at(later):
            response = client.get(HOME)
            assert _lasts(client, later) == NINETY_DAYS
        assert response.cookies[COOKIE]["max-age"] == NINETY_DAYS
        # 160 days after logging in: past the first 90, inside the second.
        with _at(later + timedelta(days=80)):
            client.get(HOME)
            assert _logged_in(client)

    def it_writes_nothing_to_the_session_again_the_same_day(client: Client, user: User):
        with _at(NOON):
            client.force_login(user)
        later = NOON + timedelta(days=1)
        with _at(later):
            client.get(HOME)
        with (
            _at(later + timedelta(hours=2)),
            CaptureQueriesContext(
                connection,
            ) as queries,
        ):
            response = client.get(HOME)
        assert COOKIE not in response.cookies
        assert not [q for q in queries if q["sql"].startswith("UPDATE") and "django_session" in q["sql"]]

    def it_logs_out_someone_who_stays_away_longer_than_90_days(client: Client, user: User):
        with _at(NOON):
            client.force_login(user)
        with _at(NOON + timedelta(days=91)):
            client.get(HOME)
            assert not _logged_in(client)


def describe_a_login_from_before_this_change():
    @pytest.mark.parametrize("expiry", [None, TWO_WEEKS], ids=["by code", "by password"])
    def it_moves_to_90_days_on_its_next_visit_and_stays_logged_in(client: Client, user: User, expiry: int | None):
        with _at(NOON):
            _older_login(client, user, expiry=expiry)
            assert _lasts(client, NOON) == TWO_WEEKS
        later = NOON + timedelta(days=13)
        with _at(later):
            client.get(HOME)
            assert _logged_in(client)
            assert _lasts(client, later) == NINETY_DAYS


def describe_a_length_chosen_on_purpose():
    @pytest.mark.parametrize("expiry", [3 * DAY, NOON + timedelta(days=3)], ids=["seconds", "a date"])
    def it_is_kept(client: Client, user: User, expiry: int | datetime):
        with _at(NOON):
            _older_login(client, user, expiry=expiry)
        with _at(NOON + timedelta(days=1)):
            client.get(HOME)
            assert _lasts(client, NOON) == 3 * DAY

    def it_is_kept_when_it_ends_with_the_browser(client: Client, user: User):
        with _at(NOON):
            _older_login(client, user, expiry=0)
        with _at(NOON + timedelta(days=1)):
            response = client.get(HOME)
            assert client.session.get_expire_at_browser_close()
        assert COOKIE not in response.cookies


def describe_who_is_left_alone():
    def it_keeps_two_weeks_for_a_visitor_who_is_not_logged_in(client: Client):
        with _at(NOON):
            response = client.get("/classes/?utm_source=newsletter")
            assert _lasts(client, NOON) == TWO_WEEKS
        assert response.cookies[COOKIE]["max-age"] == TWO_WEEKS

    def it_starts_no_session_for_a_token(client: Client, user: User):
        Member.objects.filter(pk=user.member.pk).update(fog_role=Member.FogRole.ADMIN)
        token = Token.objects.create(user=user)
        response = client.get("/api/v1/classes/manage/", HTTP_AUTHORIZATION=f"Token {token.key}")
        assert response.status_code == 200
        assert COOKIE not in response.cookies
        assert not Session.objects.exists()

    @pytest.mark.parametrize("cache_control", ["public", "public, max-age=300", "max-age=3600"])
    def it_never_renews_on_a_response_a_shared_cache_may_keep(client: Client, user: User, cache_control: str):
        _older_login(client, user, expiry=None)
        request = RequestFactory().get(HOME)
        request.session, request.user = client.session, user
        LoginSessionMiddleware(lambda _: HttpResponse(headers={"Cache-Control": cache_control}))(request)
        assert not request.session.modified

    def it_sets_no_cookie_on_the_public_classes_feed(client: Client, user: User):
        _older_login(client, user, expiry=None)
        response = client.get("/classes/feed/open.json")
        assert "public" in response["Cache-Control"]
        assert COOKIE not in response.cookies


def describe_a_slow_page_that_renews():
    """What another tab did while the page was being built stands."""

    def it_keeps_what_another_tab_changed(client: Client, user: User):
        def view_as_member(session: SessionBase) -> None:
            session[SESSION_ROLE_KEY] = ROLE_MEMBER
            session.save()

        _older_login(client, user, expiry=None)
        request = _slow_page(client, view_as_member)
        assert request.session[SESSION_ROLE_KEY] == ROLE_MEMBER
        assert request.session.get_expiry_age() == NINETY_DAYS

    def it_leaves_a_login_that_another_tab_ended(client: Client, user: User):
        _older_login(client, user, expiry=None)
        request = _slow_page(client, lambda session: session.flush())
        assert not request.session.modified
        assert not Session.objects.exists()


def describe_what_still_works():
    def it_ends_the_login_on_log_out(client: Client, user: User):
        _older_login(client, user, expiry=None)
        key = client.cookies[COOKIE].value
        client.post(reverse("account_logout"))
        assert not _logged_in(client)
        assert not Session.objects.filter(session_key=key).exists()

    def it_ends_the_accounts_other_logins_on_a_password_change(client: Client, user: User):
        client.force_login(user)
        user.set_password("a-new-one-1845")
        user.save()
        with _at(timezone.now() + timedelta(days=1)):
            client.get(HOME)
        assert not _logged_in(client)

    def it_still_shows_a_suspended_member_only_the_lockout_page(client: Client, user: User):
        client.force_login(user)
        Member.objects.filter(pk=user.member.pk).update(status=Member.Status.SUSPENDED)
        with _at(timezone.now() + timedelta(days=1)):
            response = client.get(HOME)
        assert response["Location"].startswith(reverse("account_locked"))

    def it_keeps_view_as_and_a_shared_ipads_chosen_maker(client: Client, user: User):
        _older_login(client, user, expiry=None)
        chosen = {"maker": user.member.pk, "tickets": []}
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session[Station.SESSION_KEY] = chosen
        session.save()
        client.get(HOME)
        assert client.session.get_expiry_age() == NINETY_DAYS
        assert client.session[SESSION_ROLE_KEY] == ROLE_MEMBER
        assert client.session[Station.SESSION_KEY] == chosen


def describe_the_expired_login_cleanup():
    def it_deletes_expired_sessions_and_keeps_live_ones(client: Client, user: User):
        client.force_login(user)
        Session.objects.create(session_key="gone", session_data="", expire_date=timezone.now() - timedelta(days=1))
        call_command("clearsessions")
        assert list(Session.objects.values_list("session_key", flat=True)) == [client.cookies[COOKIE].value]
