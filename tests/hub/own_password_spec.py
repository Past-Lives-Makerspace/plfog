"""BDD specs for Settings > Account > Password: set, change and remove your own (#1844)."""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse

from core.models import BiometricCredential
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory, acting_admin

pytestmark = pytest.mark.django_db

Mode = Member.PasswordSignIn
MINE = "Member-Picked-77"
NEXT = "Picked-Again-88"
ACCOUNT_TAB = "/settings/?tab=account"
CARD = 'data-guidance-target="account.password"'
SEND = "/accounts/reauthenticate/code/"
CONFIRM = "/accounts/reauthenticate/code/confirm/"


@pytest.fixture(autouse=True)
def _fresh_limits() -> None:
    cache.clear()


@pytest.fixture()
def user() -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username="own-pw", email="own-pw@example.com")
    EmailAddress.objects.update_or_create(user=user, email=user.email, defaults={"verified": True, "primary": True})
    user.member.status = Member.Status.ACTIVE
    user.member.save(update_fields=["status"])
    return user


@pytest.fixture()
def signed_in(client: Client, user: User) -> Client:
    client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
    return client


def _prove_by_code(client: Client, user: User, path: str) -> None:
    """Go through Confirm It's You with an emailed code and land back on ``path``."""
    with patch("allauth.account.adapter.DefaultAccountAdapter.generate_login_code", return_value="ABCDEF"):
        sent = client.post(SEND, {"recipient": user.email, "next": path})
    assert sent["Location"].startswith(CONFIRM)
    done = client.post(CONFIRM, {"code": "ABCDEF", "next": path})
    assert done["Location"] == path


def _save(client: Client, password: str, again: str | None = None):
    return client.post(
        reverse("hub_own_password"),
        {"new_password1": password, "new_password2": again if again is not None else password},
    )


def _reload(user: User) -> User:
    return User.objects.select_related("member").get(pk=user.pk)


def describe_the_card():
    def it_offers_set_password_to_a_member_with_none(signed_in: Client):
        html = signed_in.get(ACCOUNT_TAB).content.decode()
        assert CARD in html
        assert ">Set Password</a>" in html
        assert ">Remove Password</a>" not in html

    def it_offers_change_and_remove_once_there_is_one(client: Client, user: User):
        user.member.choose_password(MINE)
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        html = client.get(ACCOUNT_TAB).content.decode()
        assert ">Change Password</a>" in html
        assert ">Remove Password</a>" in html
        assert "Emailed codes still work too." in html

    def it_says_a_password_is_an_admins_temporary_one(client: Client, user: User):
        user.member.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin())
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        assert "An admin gave you a temporary password." in client.get(ACCOUNT_TAB).content.decode()


def describe_a_shared_ipad():
    @pytest.fixture()
    def ipad(client: Client, user: User) -> Client:
        user.member.set_password_sign_in(password="ipad-pw", shared_device=True, by=acting_admin())
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        return client

    def it_never_sees_the_card(ipad: Client):
        assert CARD not in ipad.get(ACCOUNT_TAB).content.decode()

    @pytest.mark.parametrize(
        "path",
        ["/settings/password/", "/settings/password/remove/", "/accounts/reauthenticate/", SEND, CONFIRM],
    )
    def it_gets_a_404_on_every_page(ipad: Client, user: User, path: str):
        assert ipad.get(path).status_code == 404
        assert ipad.post(path, {"password": "ipad-pw", "new_password1": MINE, "new_password2": MINE}).status_code == 404
        assert _reload(user).check_password("ipad-pw")


def describe_who_else_is_refused():
    @pytest.mark.parametrize("path", ["/settings/password/", "/settings/password/remove/", SEND])
    def it_sends_a_signed_out_visitor_to_sign_in(client: Client, path: str):
        assert client.get(path)["Location"].startswith("/accounts/login/")

    def it_is_a_404_for_an_account_with_no_member(signed_in: Client, user: User):
        Member.objects.filter(user=user).delete()
        assert signed_in.get("/settings/password/").status_code == 404

    @override_settings(PUBLIC_HOSTS=["book.pastlives.space"], ALLOWED_HOSTS=["*"])
    @pytest.mark.parametrize("path", ["/settings/password/", "/accounts/reauthenticate/", SEND])
    def it_is_a_404_on_the_classes_host(signed_in: Client, path: str):
        assert signed_in.get(path, headers={"host": "book.pastlives.space"}).status_code == 404

    def it_asks_for_a_verified_email_when_there_is_no_way_to_prove_it(signed_in: Client, user: User):
        EmailAddress.objects.filter(user=user).update(verified=False)
        response = signed_in.get("/settings/password/", follow=True)
        assert response.redirect_chain[-1][0] == ACCOUNT_TAB
        assert "Verify an email address first" in response.content.decode()


def describe_proving_it_is_you():
    def it_asks_for_a_code_when_there_is_no_password(signed_in: Client, user: User):
        response = signed_in.get("/settings/password/")
        assert response["Location"] == f"{SEND}?next=%2Fsettings%2Fpassword%2F"
        page = signed_in.get(response["Location"])
        assert "Email Me a Code" in page.content.decode()
        assert "Use Your Password" not in page.content.decode()

    def it_takes_no_leftover_password_while_password_sign_in_is_off(signed_in: Client, user: User):
        user.set_password("left-over")
        user.save(update_fields=["password"])
        signed_in.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        assert signed_in.get("/settings/password/")["Location"].startswith(SEND)
        assert signed_in.post("/accounts/reauthenticate/", {"password": "left-over"})["Location"].startswith(SEND)
        assert _save(signed_in, MINE)["Location"].startswith(SEND)

    def it_takes_the_current_password_or_a_code_once_there_is_one(client: Client, user: User):
        user.member.choose_password(MINE)
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        response = client.get("/settings/password/")
        assert response["Location"].startswith("/accounts/reauthenticate/?next=")
        html = client.get(response["Location"]).content.decode()
        assert 'autocomplete="current-password"' in html
        assert "Forgot It? Email Me a Code" in html
        wrong = client.post("/accounts/reauthenticate/", {"password": "nope", "next": "/settings/password/"})
        assert wrong.status_code == 200
        assert client.get("/settings/password/").status_code == 302
        right = client.post("/accounts/reauthenticate/", {"password": MINE, "next": "/settings/password/"})
        assert right["Location"] == "/settings/password/"
        assert client.get("/settings/password/").status_code == 200

    def it_refuses_a_wrong_code(signed_in: Client, user: User):
        signed_in.post(SEND, {"recipient": user.email})
        page = signed_in.get(CONFIRM).content.decode()
        assert "Send Another Code" in page
        assert signed_in.post(CONFIRM, {"code": "WRONG1"}).status_code == 200
        assert signed_in.get("/settings/password/").status_code == 302

    def it_words_the_code_email_for_a_password_change(signed_in: Client, user: User):
        signed_in.post(SEND, {"recipient": user.email})
        [message] = mail.outbox
        assert "confirm it's you before your password changes" in message.body
        assert "Don't share this code" in message.body

    def it_does_not_count_a_fresh_sign_in_as_proof(client: Client, user: User):
        with patch("allauth.account.adapter.DefaultAccountAdapter.generate_login_code", return_value="ABCDEF"):
            client.post(reverse("account_request_login_code"), {"email": user.email})
        client.post(reverse("account_confirm_login_code"), {"code": "ABCDEF"})
        assert client.get("/settings/password/").status_code == 302

    def it_expires_after_five_minutes_and_drops_what_was_typed(signed_in: Client, user: User):
        _prove_by_code(signed_in, user, "/settings/password/")
        with patch("time.time", return_value=time.time() + 301):
            response = _save(signed_in, MINE)
        assert response["Location"].startswith(SEND)
        assert MINE not in str(dict(signed_in.session.items()))
        assert not _reload(user).has_usable_password()


def describe_setting_and_changing_it():
    def it_sets_one_that_signs_the_member_in(signed_in: Client, user: User):
        _prove_by_code(signed_in, user, "/settings/password/")
        page = signed_in.get("/settings/password/")
        html = page.content.decode()
        assert html.count('autocomplete="new-password"') == 2
        assert f'value="{user.email}" autocomplete="username"' in html
        assert "no-store" in page["Cache-Control"]
        response = _save(signed_in, MINE)
        assert response["Location"] == ACCOUNT_TAB
        assert _reload(user).member.password_sign_in == Mode.CHOSEN
        other = Client()
        other.post(reverse("account_login"), {"login": user.email, "password": MINE})
        assert "_auth_user_id" in other.session

    def it_keeps_this_session_and_ends_the_others(signed_in: Client, user: User):
        elsewhere = Client()
        elsewhere.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        _prove_by_code(signed_in, user, "/settings/password/")
        _save(signed_in, MINE)
        page = signed_in.get(ACCOUNT_TAB)
        assert page.status_code == 200
        assert 'data-toast-message="Your password is set."' in page.content.decode()
        assert elsewhere.get("/settings/password/")["Location"].startswith("/accounts/login/")

    @pytest.mark.parametrize(
        ("password", "again", "error"),
        [
            ("12345678", "12345678", "entirely numeric"),
            (MINE, "something-else-9", "match"),
            ("own-pw", "own-pw", "too short"),
        ],
    )
    def it_holds_the_new_password_to_djangos_rules(
        signed_in: Client, user: User, password: str, again: str, error: str
    ):
        _prove_by_code(signed_in, user, "/settings/password/")
        response = _save(signed_in, password, again)
        assert response.status_code == 200
        assert error in response.content.decode()
        assert not _reload(user).has_usable_password()

    def it_changes_one_and_turns_off_phones(client: Client, user: User):
        user.member.choose_password(MINE)
        BiometricCredential.objects.issue(user, device_label="Pixel", platform="android")
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        client.post("/accounts/reauthenticate/", {"password": MINE})
        assert "Change Password" in client.get("/settings/password/").content.decode()
        _save(client, NEXT)
        assert _reload(user).check_password(NEXT)
        assert not BiometricCredential.objects.active_for(user).exists()

    @pytest.mark.parametrize("path", ["/settings/password/", "/settings/password/remove/"])
    def it_ends_other_sessions_on_a_change_and_a_removal(client: Client, user: User, path: str):
        user.member.choose_password(MINE)
        elsewhere = Client()
        for browser in (client, elsewhere):
            browser.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        _prove_by_code(client, user, path)
        client.post(path, {"new_password1": NEXT, "new_password2": NEXT})
        assert client.get(ACCOUNT_TAB).status_code == 200
        assert elsewhere.get("/settings/password/")["Location"].startswith("/accounts/login/")

    def it_takes_no_new_password_on_the_temporary_password_page_from_a_code_sign_in(client: Client, user: User):
        user.member.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin())
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        client.post(reverse("account_choose_password"), {"new_password1": MINE, "new_password2": MINE})
        assert _reload(user).check_password("temp-pw")

    def it_replaces_an_admins_temporary_password(client: Client, user: User):
        user.member.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin())
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        _prove_by_code(client, user, "/settings/password/")
        _save(client, MINE)
        assert _reload(user).member.password_sign_in == Mode.CHOSEN


def describe_removing_it():
    def it_asks_first_then_leaves_codes_only(client: Client, user: User):
        user.member.choose_password(MINE)
        client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
        assert client.post("/settings/password/remove/")["Location"].startswith("/accounts/reauthenticate/")
        assert _reload(user).check_password(MINE)
        _prove_by_code(client, user, "/settings/password/remove/")
        assert "Remove Password" in client.get("/settings/password/remove/").content.decode()
        assert client.post("/settings/password/remove/")["Location"] == ACCOUNT_TAB
        assert _reload(user).member.password_sign_in == Mode.OFF
        assert client.get(ACCOUNT_TAB).status_code == 200
        other = Client()
        response = other.post(reverse("account_login"), {"login": user.email, "password": MINE})
        assert "The email address and/or password you specified are not correct." in response.content.decode()

    def it_has_nothing_to_remove_without_one(signed_in: Client):
        assert signed_in.get("/settings/password/remove/")["Location"] == ACCOUNT_TAB


def describe_allauths_own_password_pages():
    @pytest.mark.parametrize("name", ["account_set_password", "account_change_password"])
    def it_sends_set_and_change_to_settings(signed_in: Client, user: User, name: str):
        response = signed_in.post(reverse(name), {"password1": MINE, "password2": MINE})
        assert response["Location"] == "/settings/password/"
        assert not _reload(user).has_usable_password()

    @pytest.mark.parametrize(
        "path", ["/accounts/password/reset/", "/accounts/password/reset/done/", "/accounts/password/reset/key/1a-abc/"]
    )
    def it_sends_reset_to_the_login_page(client: Client, user: User, path: str):
        assert client.post(path, {"email": user.email})["Location"] == "/accounts/login/"
        assert mail.outbox == []


def describe_the_login_page():
    def it_fills_from_a_password_manager_and_says_where_to_set_one(client: Client):
        html = client.get(reverse("account_login")).content.decode()
        assert 'name="login" id="id_password_login" required autocomplete="username"' in html
        assert "then set one in Settings, Account." in html
