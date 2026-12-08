"""Signing up on the class site never makes a stranger a member.

The class site (the public surface) is always open for sign-up, and its session cookie is
shared with the members site. A Member minted by that form starts as a guest, which the
lockout keeps off the members site. A members site sign-up makes a member only because an
admin opened registration to everyone or invited the email; a User created by code (a roster
member being provisioned, a spec) keeps the active default, since those paths are the roster's.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from allauth.account.signals import user_signed_up
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory
from django.urls import reverse

from core.models import Invite, Notification, SiteConfiguration
from membership.models import Member
from membership.services.provisioning import provision_user_for_member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

User = get_user_model()

BOOK_HOST = "book.pastlives.space"
MEMBER_HOST = "members.pastlives.space"


@pytest.fixture(autouse=True)
def _plan():
    return MembershipPlanFactory()


@pytest.fixture(autouse=True)
def _hosts(settings):
    settings.PUBLIC_HOSTS = [BOOK_HOST]
    settings.ALLOWED_HOSTS = [BOOK_HOST, MEMBER_HOST, "testserver"]
    settings.MEMBER_HOST = MEMBER_HOST


@pytest.fixture()
def book_client():
    """A client on the class site."""
    return Client(HTTP_HOST=BOOK_HOST)


@pytest.fixture()
def members_client():
    """A client on the members site."""
    return Client(HTTP_HOST=MEMBER_HOST)


def _set_registration_mode(mode: str) -> None:
    config = SiteConfiguration.load()
    config.registration_mode = mode
    config.save()


def _sign_up(client: Client, email: str) -> object:
    return client.post(reverse("account_signup"), {"email": email, "full_name": "Sam Example"})


def _sign_in_by_code(client: Client, email: str) -> object:
    with patch("allauth.account.adapter.DefaultAccountAdapter.generate_login_code", return_value="ABCDEF"):
        client.post(reverse("account_request_login_code"), {"email": email})
    return client.post(reverse("account_confirm_login_code"), {"code": "ABCDEF"})


def _admin_user():
    admin = MemberFactory(fog_role=Member.FogRole.ADMIN, _pre_signup_email="boss@example.com")
    return provision_user_for_member(admin)


def describe_signing_up_on_the_class_site():
    def describe_with_an_email_nobody_knows():
        def it_makes_a_guest_not_a_member(book_client):
            _sign_up(book_client, "stranger@example.com")

            member = Member.objects.get(user__email="stranger@example.com")
            assert member.status == Member.Status.GUEST

        def it_still_signs_them_in_on_the_class_site(book_client):
            response = _sign_up(book_client, "stranger1@example.com")

            assert response.status_code == 302
            assert book_client.get(reverse("account:overview")).status_code == 200

        def it_keeps_them_off_the_members_site_with_the_shared_session(book_client):
            _sign_up(book_client, "stranger2@example.com")

            response = book_client.get(reverse("hub_home"), HTTP_HOST=MEMBER_HOST)

            assert response.status_code == 302
            assert response["Location"] == f"{reverse('account_locked')}?reason={Member.Status.GUEST}"

        def it_makes_a_guest_even_when_the_members_site_is_open(book_client):
            _set_registration_mode(SiteConfiguration.RegistrationMode.OPEN)

            _sign_up(book_client, "stranger3@example.com")

            assert Member.objects.get(user__email="stranger3@example.com").status == Member.Status.GUEST

        def it_does_not_tell_the_admins_a_member_joined(book_client):
            admin_user = _admin_user()

            _sign_up(book_client, "stranger4@example.com")

            assert not Notification.objects.filter(user=admin_user, trigger="new_member_joined").exists()

    def describe_with_a_roster_email():
        @pytest.mark.parametrize("status", [Member.Status.ACTIVE, Member.Status.FORMER])
        def it_links_the_roster_member_and_keeps_its_status(book_client, status):
            roster = MemberFactory(_pre_signup_email="roster@example.com", status=status)

            _sign_up(book_client, "roster@example.com")

            roster.refresh_from_db()
            assert roster.user is not None
            assert roster.user.email == "roster@example.com"
            assert roster.status == status
            assert Member.objects.filter(user=roster.user).count() == 1


def describe_requesting_a_login_code_for_a_roster_email():
    def it_links_the_roster_member_and_keeps_it_active(book_client):
        roster = MemberFactory(_pre_signup_email="coded@example.com", status=Member.Status.ACTIVE)

        _sign_in_by_code(book_client, "coded@example.com")

        roster.refresh_from_db()
        assert roster.user is not None
        assert roster.status == Member.Status.ACTIVE


def describe_signing_up_on_the_members_site():
    def it_refuses_a_stranger_while_invite_only(members_client):
        _sign_up(members_client, "stranger5@example.com")

        assert not User.objects.filter(email="stranger5@example.com").exists()

    def it_makes_an_invited_person_active(members_client):
        placeholder = MemberFactory(_pre_signup_email="invited@example.com", status=Member.Status.INVITED)
        Invite.objects.create(email="invited@example.com", member=placeholder)

        _sign_up(members_client, "invited@example.com")

        placeholder.refresh_from_db()
        assert placeholder.user is not None
        assert placeholder.status == Member.Status.ACTIVE
        assert members_client.get(reverse("hub_home")).status_code == 200

    def it_makes_an_invited_person_active_with_no_placeholder(members_client):
        Invite.objects.create(email="bare-invite@example.com")

        _sign_up(members_client, "bare-invite@example.com")

        assert Member.objects.get(user__email="bare-invite@example.com").status == Member.Status.ACTIVE

    def it_makes_a_member_when_an_admin_opened_signup_to_everyone(members_client):
        _set_registration_mode(SiteConfiguration.RegistrationMode.OPEN)

        _sign_up(members_client, "openjoin@example.com")

        assert Member.objects.get(user__email="openjoin@example.com").status == Member.Status.ACTIVE

    def it_tells_the_admins_a_member_joined(members_client):
        admin_user = _admin_user()
        _set_registration_mode(SiteConfiguration.RegistrationMode.OPEN)

        _sign_up(members_client, "openjoin2@example.com")

        assert Notification.objects.filter(user=admin_user, trigger="new_member_joined").exists()


def describe_an_account_made_by_code():
    def it_keeps_the_active_default():
        user = User.objects.create_user(username="loose", email="loose@example.com")

        assert user.member.status == Member.Status.ACTIVE

    def it_still_tells_the_admins_when_an_invited_member_signs_up():
        admin_user = _admin_user()
        MemberFactory(_pre_signup_email="joined@example.com", status=Member.Status.INVITED)
        joined = User.objects.create_user(username="joined", email="joined@example.com")

        user_signed_up.send(sender=User, request=RequestFactory().get("/"), user=joined)

        assert Notification.objects.filter(user=admin_user, trigger="new_member_joined").exists()
