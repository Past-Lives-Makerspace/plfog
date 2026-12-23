"""BDD specs for the email that says a password was set, changed or removed (#1844)."""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache

from core.models import TransactionalEmailLog
from membership import password_notices
from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory, acting_admin

pytestmark = pytest.mark.django_db


@pytest.fixture()
def member() -> Member:
    cache.clear()
    MembershipPlanFactory()
    user = User.objects.create_user(username="notice", email="notice@example.com")
    EmailAddress.objects.filter(user=user).delete()
    EmailAddress.objects.create(user=user, email="notice@example.com", verified=True, primary=True)
    EmailAddress.objects.create(user=user, email="second@example.com", verified=True)
    EmailAddress.objects.create(user=user, email="typo@example.com", verified=False)
    return user.member


def _notices() -> list[mail.EmailMultiAlternatives]:
    return [message for message in mail.outbox if "Past Lives password was" in message.subject]


def describe_the_members_own_change():
    def it_tells_every_verified_address_each_time(member: Member, django_capture_on_commit_callbacks):
        for act, change in [
            (lambda: member.choose_password("Member-Picked-77"), "set"),
            (lambda: member.choose_password("Picked-Again-88"), "changed"),
            (member.remove_password, "removed"),
        ]:
            mail.outbox.clear()
            with django_capture_on_commit_callbacks(execute=True):
                act()
            sent = _notices()
            assert sorted(address for message in sent for address in message.to) == [
                "notice@example.com",
                "second@example.com",
            ]
            for message in sent:
                assert message.subject == f"Your Past Lives password was {change}"
                assert f"The password on your Past Lives account was {change}." in message.body
                assert "/settings/?tab=account" in message.body
                html = message.alternatives[0][0]
                assert "Wasn't you?" in html
                assert "/settings/?tab=account" in html
                for secret in ("Member-Picked-77", "Picked-Again-88"):
                    assert secret not in message.body + html
        assert TransactionalEmailLog.objects.filter(trigger_kind=password_notices.TRIGGER_KIND).count() == 6


def describe_an_admins_change():
    def it_says_an_admin_did_it(member: Member, django_capture_on_commit_callbacks):
        for act, change, words in [
            (
                lambda: member.set_password_sign_in(password="temp-1", shared_device=False, by=acting_admin()),
                "set",
                "An admin put a temporary password on",
            ),
            (
                lambda: member.set_password_sign_in(password="temp-2", shared_device=False, by=acting_admin()),
                "changed",
                "An admin put a temporary password on",
            ),
            (
                lambda: member.turn_off_password_sign_in(by=acting_admin()),
                "removed",
                "An admin removed the password on",
            ),
        ]:
            mail.outbox.clear()
            with django_capture_on_commit_callbacks(execute=True):
                act()
            sent = _notices()
            assert len(sent) == 2
            assert sent[0].subject == f"Your Past Lives password was {change}"
            assert words in sent[0].body
            assert "temp-" not in sent[0].body

    def it_sends_nothing_when_the_password_did_not_change(member: Member, django_capture_on_commit_callbacks):
        member.choose_password("Member-Picked-77")
        with django_capture_on_commit_callbacks(execute=True):
            member.set_password_sign_in(password="", shared_device=False, by=acting_admin())
        assert _notices() == []

    def it_sends_nothing_for_a_shared_ipad_or_an_account_already_off(
        member: Member, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            member.turn_off_password_sign_in(by=acting_admin())
            member.set_password_sign_in(password="ipad-pw", shared_device=True, by=acting_admin())
            member.turn_off_password_sign_in(by=acting_admin())
        assert _notices() == []


def describe_the_task():
    def it_sends_nothing_the_second_time_it_runs(member: Member):
        for _ in range(2):
            password_notices.send_password_notice.call(member.user_id, "set", False, "one-batch")
        assert len(_notices()) == 2

    def it_refuses_an_unknown_change_and_a_member_with_no_account(member: Member):
        with pytest.raises(ValueError, match="Unknown password change"):
            password_notices.notify(member, "guessed", by_admin=False)
        nobody = MemberFactory(_pre_signup_email="nobody@example.com")
        with pytest.raises(ValueError, match="no login account"):
            password_notices.notify(nobody, password_notices.SET, by_admin=False)
