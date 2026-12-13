"""BDD specs for the Password Sign In section on the member edit Permissions tab (#1659, AC 1, 2, 6).

Off by default. An admin types a temporary password and presses Turn On, with a "Dummy account
(shared iPad)" box beside it; while on, Save changes the box or sets a new temporary password, and
Turn Off (through a confirm modal) leaves login codes only. Each turn on or off is one Site
Activity row naming the admin.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.models import SiteActivity
from membership import permission_grants
from membership.models import Member
from tests.membership.factories import MemberFactory, acting_admin

pytestmark = pytest.mark.django_db

PASSWORD = "pw12345!"


@pytest.fixture
def admin(client: Client) -> User:
    user = User.objects.create_user(username="pw-admin", email="pw-admin@example.com", password=PASSWORD)
    member = user.member
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    client.login(username="pw-admin", password=PASSWORD)
    return user


@pytest.fixture
def target() -> Member:
    user = User.objects.create_user(username="pw-target", email="pw-target@example.com")
    member = user.member
    member.full_legal_name = "Pellucida Target"
    member.save(update_fields=["full_legal_name"])
    return member


def _edit_page(client: Client, member: Member) -> str:
    return client.get(reverse("hub_admin_member_edit", args=[member.pk])).content.decode()


def _post(client: Client, member: Member, data: dict[str, str]):
    return client.post(reverse("hub_admin_member_password_sign_in", args=[member.pk]), data, follow=True)


def _rows(member: Member) -> list[SiteActivity]:
    return list(
        SiteActivity.objects.filter(target_id=member.pk, payload__grant=permission_grants.PASSWORD_SIGN_IN).order_by(
            "pk"
        )
    )


def describe_the_section():
    def it_starts_off_with_a_password_field_the_dummy_box_and_turn_on(client: Client, admin: User, target: Member):
        page = _edit_page(client, target)
        assert 'id="password-sign-in"' in page
        assert "Dummy account (shared iPad)" in page
        assert 'name="password"' in page
        assert ">Turn On</button>" in page
        assert "turn-off-password-sign-in" not in page

    def it_shows_on_with_save_and_a_confirmed_turn_off(client: Client, admin: User, target: Member):
        target.set_password_sign_in(password="temp", shared_device=False, by=acting_admin())
        page = _edit_page(client, target)
        assert 'hub-pill--ok">On</span>' in page
        assert "They pick their own password the next time they use it." in page
        assert ">Save</button>" in page
        assert "$dispatch('open-confirm', 'turn-off-password-sign-in')" in page
        assert "Turn off password sign in?" in page

    @pytest.mark.parametrize(
        ("shared_device", "chosen", "line"),
        [
            (True, False, "Uses the password you set."),
            (False, True, "They picked their own password."),
        ],
    )
    def it_says_whose_password_it_is(
        client: Client, admin: User, target: Member, shared_device: bool, chosen: bool, line: str
    ):
        target.set_password_sign_in(password="temp", shared_device=shared_device, by=acting_admin())
        if chosen:
            target.choose_password("Member-Picked-77")
        assert line in _edit_page(client, target)

    def it_asks_for_an_email_first_when_the_member_has_no_account(client: Client, admin: User):
        member = MemberFactory(_pre_signup_email="pw-nouser@example.com")
        page = _edit_page(client, member)
        assert "this member has no account to sign in to" in page
        assert reverse("hub_admin_member_password_sign_in", args=[member.pk]) not in page


def describe_turning_it_on():
    def it_sets_the_temporary_password_and_logs_the_admin(client: Client, admin: User, target: Member):
        response = _post(client, target, {"password": "temp-1659", "shared_device": "on"})
        target.refresh_from_db()
        target.user.refresh_from_db()
        assert target.password_sign_in == Member.PasswordSignIn.TEMPORARY
        assert target.shared_device is True
        assert target.user.check_password("temp-1659")
        assert "Turned on password sign in for" in response.content.decode()
        [row] = _rows(target)
        assert row.kind == SiteActivity.Kind.PERMISSION_GRANTED
        assert row.actor == admin

    def it_refuses_turn_on_without_a_password(client: Client, admin: User, target: Member):
        response = _post(client, target, {"password": ""})
        target.refresh_from_db()
        assert target.password_sign_in == Member.PasswordSignIn.OFF
        assert "Type a temporary password to turn on password sign in." in response.content.decode()
        assert _rows(target) == []

    def it_refuses_a_member_with_no_account(client: Client, admin: User):
        member = MemberFactory(_pre_signup_email="pw-nouser2@example.com")
        response = _post(client, member, {"password": "temp"})
        assert "this member has no account to sign in to" in response.content.decode()

    def it_saves_the_dummy_box_while_on_and_keeps_the_password(client: Client, admin: User, target: Member):
        target.set_password_sign_in(password="keep-me", shared_device=False, by=acting_admin())
        response = _post(client, target, {"password": "", "shared_device": "on"})
        target.refresh_from_db()
        target.user.refresh_from_db()
        assert target.shared_device is True
        assert target.user.check_password("keep-me")
        assert "Saved password sign in for" in response.content.decode()
        assert len(_rows(target)) == 1


def describe_turning_it_off():
    def it_leaves_login_codes_only_and_logs_the_admin(client: Client, admin: User, target: Member):
        target.set_password_sign_in(password="temp", shared_device=True, by=acting_admin())
        response = _post(client, target, {"action": "off"})
        target.refresh_from_db()
        target.user.refresh_from_db()
        assert target.password_sign_in == Member.PasswordSignIn.OFF
        assert target.shared_device is False
        assert target.user.has_usable_password() is False
        assert "Turned off password sign in for" in response.content.decode()
        assert _rows(target)[-1].actor == admin


def describe_who_may_use_it():
    def it_turns_away_a_member_who_is_not_an_admin(client: Client, target: Member):
        User.objects.create_user(username="pw-plain", email="pw-plain@example.com", password=PASSWORD)
        client.login(username="pw-plain", password=PASSWORD)
        response = client.post(reverse("hub_admin_member_password_sign_in", args=[target.pk]), {"password": "sneaky"})
        assert response.status_code in (302, 403)
        target.refresh_from_db()
        assert target.password_sign_in == Member.PasswordSignIn.OFF

    def it_accepts_only_post(client: Client, admin: User, target: Member):
        assert client.get(reverse("hub_admin_member_password_sign_in", args=[target.pk])).status_code == 405
