"""BDD specs for email and password sign in (#1659, part 1: AC 3, 4 and 5).

Only an account an admin turned password sign in on for gets in with a password, on every path:
the login page's password form and a crafted POST to ``/accounts/login/`` are the same allauth
view. A wrong email, a wrong password and an account without it all answer with one generic
error, and failures count against allauth's ``login_failed`` limit. The first password sign in
on an admin's temporary password goes to Set your password before any other page; a dummy
account (shared iPad) never does.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse

from core.models import SiteConfiguration
from membership.models import Member
from plfog.password_sign_in import PASSWORD_SESSION_KEY
from tests.membership.factories import MembershipPlanFactory, acting_admin

pytestmark = pytest.mark.django_db

BOOK_HOST = "book.pastlives.space"
TEMP = "temp-pw-1659"
GENERIC = "The email address and/or password you specified are not correct."


def _account(username: str, *, password: str | None = None) -> User:
    """A sign in ready account: active member, verified primary email, an optional usable password."""
    MembershipPlanFactory()
    email = f"{username}@example.com"
    user = User.objects.create_user(username=username, email=email, password=password)
    EmailAddress.objects.update_or_create(user=user, email=email, defaults={"verified": True, "primary": True})
    member = user.member
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["status"])
    return user


def _turned_on(username: str, *, shared_device: bool = False) -> User:
    user = _account(username)
    user.member.set_password_sign_in(password=TEMP, shared_device=shared_device, by=acting_admin())
    user.refresh_from_db()
    return user


def _sign_in(client: Client, email: str, password: str):
    return client.post(reverse("account_login"), {"login": email, "password": password})


def _signed_in(client: Client) -> bool:
    return "_auth_user_id" in client.session


def describe_signing_in_by_password():
    def it_signs_in_an_account_with_it_turned_on(client: Client):
        user = _turned_on("pw-on")
        _sign_in(client, user.email, TEMP)
        assert _signed_in(client)
        assert client.session[PASSWORD_SESSION_KEY] is True

    @pytest.mark.parametrize(
        "case",
        ["wrong password", "unknown email", "turned off with a usable password", "no member"],
    )
    def it_refuses_everything_else_with_one_generic_error(client: Client, case: str):
        if case == "wrong password":
            email, password = _turned_on("pw-wrong").email, "not-the-password"
        elif case == "unknown email":
            email, password = "nobody-here@example.com", TEMP
        elif case == "turned off with a usable password":
            # The production accounts that already hold a password: a crafted POST must fail.
            email, password = _account("pw-off", password=TEMP).email, TEMP
        else:
            user = _account("pw-nomember", password=TEMP)
            Member.objects.filter(user=user).delete()
            email, password = user.email, TEMP
        response = _sign_in(client, email, password)
        assert response.status_code == 200
        assert not _signed_in(client)
        assert GENERIC in response.content.decode()

    def it_never_hands_an_inactive_account_without_it_to_the_inactive_page(client: Client):
        # allauth signs in a user whose password matched but who failed user_can_authenticate, to
        # show its inactive page; a refused account must not get that far, or a guess is confirmed.
        user = _account("pw-inactive", password=TEMP)
        user.is_active = False
        user.save(update_fields=["is_active"])
        response = _sign_in(client, user.email, TEMP)
        assert response.status_code == 200
        assert GENERIC in response.content.decode()

    def it_leaves_a_code_sign_in_unmarked(client: Client):
        user = _turned_on("pw-code")
        with patch("allauth.account.adapter.DefaultAccountAdapter.generate_login_code", return_value="ABCDEF"):
            client.post(reverse("account_request_login_code"), {"email": user.email})
        client.post(reverse("account_confirm_login_code"), {"code": "ABCDEF"})
        assert _signed_in(client)
        assert PASSWORD_SESSION_KEY not in client.session

    @override_settings(ACCOUNT_RATE_LIMITS={"request_login_code": "5/m/ip,10/h/key"})
    def it_rate_limits_failures_with_the_production_settings(client: Client):
        # Production's ACCOUNT_RATE_LIMITS (DEBUG off) merges into allauth's defaults, whose
        # login_failed allows 5 failures per email in 5 minutes.
        cache.clear()
        user = _turned_on("pw-limit")
        for _ in range(5):
            assert GENERIC in _sign_in(client, user.email, "wrong").content.decode()
        response = _sign_in(client, user.email, TEMP)
        assert "Too many failed login attempts" in response.content.decode()
        assert not _signed_in(client)
        cache.clear()


def describe_the_backend():
    def it_refuses_an_email_and_password_for_an_account_with_it_off():
        user = _account("pw-backend-off", password=TEMP)
        assert authenticate(None, email=user.email, password=TEMP) is None

    def it_accepts_an_email_and_password_for_an_account_with_it_on():
        user = _turned_on("pw-backend-on")
        assert authenticate(None, email=user.email, password=TEMP) == user


def describe_set_your_password():
    def it_comes_before_any_other_page_after_a_temporary_password(client: Client):
        user = _turned_on("pw-first")
        _sign_in(client, user.email, TEMP)
        for path in (reverse("hub_home"), reverse("hub_user_settings"), "/agreement/"):
            response = client.get(path)
            assert response.status_code == 302
            assert response["Location"] == reverse("account_choose_password")

    def it_lets_the_member_sign_out_instead(client: Client):
        user = _turned_on("pw-out")
        _sign_in(client, user.email, TEMP)
        assert client.get(reverse("account_logout")).get("Location") != reverse("account_choose_password")
        client.post(reverse("account_logout"))
        assert not _signed_in(client)

    def it_skips_a_dummy_account(client: Client):
        user = _turned_on("pw-ipad", shared_device=True)
        _sign_in(client, user.email, TEMP)
        assert client.get(reverse("account_choose_password"))["Location"] != reverse("account_choose_password")
        response = client.get(reverse("hub_home"))
        assert response.get("Location") != reverse("account_choose_password")
        assert PASSWORD_SESSION_KEY not in client.session

    def it_drops_the_mark_once_the_member_no_longer_needs_the_page(client: Client):
        user = _turned_on("pw-stale")
        _sign_in(client, user.email, TEMP)
        # An admin ticks the dummy box mid session (a new password would end the session instead).
        user.member.set_password_sign_in(password="", shared_device=True, by=acting_admin())
        assert client.get(reverse("hub_home")).get("Location") != reverse("account_choose_password")
        assert _signed_in(client)
        assert PASSWORD_SESSION_KEY not in client.session

    def it_does_not_stop_a_code_sign_in_on_a_temporary_password(client: Client):
        user = _turned_on("pw-codeonly")
        client.force_login(user)
        assert client.get(reverse("hub_home")).get("Location") != reverse("account_choose_password")

    def it_renders_the_form(client: Client):
        user = _turned_on("pw-form")
        _sign_in(client, user.email, TEMP)
        response = client.get(reverse("account_choose_password"))
        assert response.status_code == 200
        assert 'name="new_password1"' in response.content.decode()
        assert 'name="new_password2"' in response.content.decode()

    @pytest.mark.parametrize(
        ("first", "second", "error"),
        [
            ("12345678", "12345678", "entirely numeric"),
            ("Member-Picked-77", "Member-Picked-78", "didn"),
            ("short", "short", "too short"),
        ],
    )
    def it_applies_the_password_rules_to_the_members_pick(client: Client, first: str, second: str, error: str):
        user = _turned_on("pw-rules")
        _sign_in(client, user.email, TEMP)
        response = client.post(reverse("account_choose_password"), {"new_password1": first, "new_password2": second})
        assert response.status_code == 200
        assert error in response.content.decode()
        user.member.refresh_from_db()
        assert user.member.password_sign_in == Member.PasswordSignIn.TEMPORARY

    def it_saves_the_pick_and_keeps_them_signed_in(client: Client):
        user = _turned_on("pw-save")
        _sign_in(client, user.email, TEMP)
        response = client.post(
            reverse("account_choose_password"),
            {"new_password1": "Member-Picked-77", "new_password2": "Member-Picked-77"},
        )
        assert response.status_code == 302
        assert response["Location"] != reverse("account_choose_password")
        assert _signed_in(client)
        assert PASSWORD_SESSION_KEY not in client.session
        user.refresh_from_db()
        assert user.check_password("Member-Picked-77")
        assert user.member.password_sign_in == Member.PasswordSignIn.CHOSEN
        assert client.get(reverse("hub_home")).get("Location") != reverse("account_choose_password")

    def it_sends_away_anyone_who_does_not_need_it(client: Client):
        client.force_login(_account("pw-none"))
        assert client.get(reverse("account_choose_password")).status_code == 302

    def it_asks_a_signed_out_visitor_to_sign_in(client: Client):
        response = client.get(reverse("account_choose_password"))
        assert response.status_code == 302
        assert reverse("account_login") in response["Location"]

    def it_lets_the_lockout_keep_a_guest_on_the_members_host_without_a_loop(client: Client):
        user = _turned_on("pw-guest")
        user.member.status = Member.Status.GUEST
        user.member.save(update_fields=["status"])
        config = SiteConfiguration.load()
        config.kiln_tickets_open = True
        config.save(update_fields=["kiln_tickets_open"])
        client.force_login(user)
        session = client.session
        session[PASSWORD_SESSION_KEY] = True
        session.save()
        assert client.get(reverse("hub_home"))["Location"] == reverse("kiln:mine")
        assert client.get(reverse("kiln:mine")).status_code == 200


def describe_login_page():
    @pytest.fixture
    def book_client():
        with override_settings(ALLOWED_HOSTS=["testserver", BOOK_HOST], PUBLIC_HOSTS=[BOOK_HOST]):
            yield Client(HTTP_HOST=BOOK_HOST)

    @pytest.mark.parametrize("look", ["members", "classes"])
    def it_offers_log_in_with_password_on_both_looks(client: Client, book_client: Client, look: str):
        page = (client if look == "members" else book_client).get(reverse("account_login")).content.decode()
        assert "Log in with password" in page
        assert f'action="{reverse("account_login")}"' in page
        assert 'name="password"' in page

    @pytest.mark.parametrize("look", ["members", "classes"])
    def it_opens_the_password_form_with_its_error(client: Client, book_client: Client, look: str):
        response = _sign_in(client if look == "members" else book_client, "nobody-here@example.com", "x")
        page = response.content.decode()
        assert 'password" open>' in page or 'password" open' in page
        assert 'role="alert"' in page
        assert GENERIC in page

    def it_shows_the_classes_look_set_your_password_page(book_client: Client):
        user = _turned_on("pw-book")
        _sign_in(book_client, user.email, TEMP)
        response = book_client.get(reverse("account_choose_password"))
        assert response.status_code == 200
        assert "bk-auth-card" in response.content.decode()
