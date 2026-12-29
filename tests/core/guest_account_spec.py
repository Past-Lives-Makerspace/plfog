"""Finding or making the person behind an email (``core.services.guest_account``, #1893).

Someone on file is found by every address they have and returned as they are. A new person is a guest
from the first save, so nothing that greets, credits or tags a new member runs for them.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User

from classes.factories import RegistrationFactory
from core.services.guest_account import (
    ensure_account_for_registration,
    guest_user_for_email,
    is_minting_guest,
    member_for_email,
)
from membership.models import Member
from membership.services.provisioning import provision_user_for_member
from tests.membership.factories import MemberEmailFactory, MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

EVERY_STATUS = [
    Member.Status.ACTIVE,
    Member.Status.FORMER,
    Member.Status.GUEST,
    Member.Status.INVITED,
    Member.Status.SUSPENDED,
]


@pytest.fixture(autouse=True)
def _plan() -> None:
    MembershipPlanFactory()


def _linked(email: str, status: str) -> Member:
    member = MemberFactory(_pre_signup_email=email)
    provision_user_for_member(member)
    Member.objects.filter(pk=member.pk).update(status=status)
    return member


def _found(email: str) -> Member:
    """``member_for_email``'s answer for someone on file, checked to have made and changed nothing."""
    before = (Member.objects.count(), User.objects.count(), dict(Member.objects.values_list("pk", "status")))
    member, is_new = member_for_email(email, name="Typed Differently")
    assert is_new is False
    after = (Member.objects.count(), User.objects.count(), dict(Member.objects.values_list("pk", "status")))
    assert after == before
    return member


def describe_member_for_email():
    @pytest.mark.parametrize("status", EVERY_STATUS)
    def it_finds_someone_with_an_account_in_any_letter_case(status: str):
        member = _linked("ona@example.com", status)
        assert _found("  ONA@Example.com ") == member

    @pytest.mark.parametrize("status", EVERY_STATUS)
    def it_finds_someone_with_an_account_by_another_address(status: str):
        member = _linked("ona@example.com", status)
        EmailAddress.objects.create(user=member.user, email="Ona.Other@example.com", verified=True)
        assert _found("ona.other@example.com") == member

    @pytest.mark.parametrize("status", [Member.Status.FORMER, Member.Status.INVITED, Member.Status.GUEST])
    def it_finds_someone_with_no_account_and_makes_them_none(status: str):
        member = MemberFactory(_pre_signup_email="Pia@example.com", status=status)
        assert _found("pia@EXAMPLE.com") == member
        member.refresh_from_db()
        assert member.user is None

    @pytest.mark.parametrize("status", [Member.Status.FORMER, Member.Status.INVITED])
    def it_finds_someone_with_no_account_by_a_staged_address(status: str):
        member = MemberFactory(_pre_signup_email="pia@example.com", status=status)
        MemberEmailFactory(member=member, email="Pia.Alias@example.com")
        assert _found("pia.alias@example.com") == member

    def it_makes_a_guest_with_the_name_typed():
        member, is_new = member_for_email("New.Person@example.com", name=" Kit van Rowe ")
        assert is_new is True
        assert (member.status, member.full_legal_name) == (Member.Status.GUEST, "Kit van Rowe")
        assert member.primary_email == "new.person@example.com"
        assert member.user.has_usable_password() is False

    def it_refuses_an_account_with_no_member():
        user = User.objects.create_user(username="rowless", email="rowless@example.com")
        Member.objects.filter(user=user).delete()
        with pytest.raises(ValueError, match="No member could be found or made"):
            member_for_email("rowless@example.com", name="Row Less")

    def it_refuses_an_email_whose_username_is_someone_elses():
        # Nobody has the address, yet its username is taken, so no account can be made or found.
        User.objects.create_user(username="taken@example.com", email="other@example.com")
        with pytest.raises(ValueError, match="No member could be found or made"):
            member_for_email("taken@example.com", name="Ta Ken")


def describe_a_new_guest():
    def _queued(make: Any, capture: Any) -> list[str]:
        with (
            patch("core.tasks.enqueue_on_commit", side_effect=lambda task, *args: queued.append(task.name)),
            capture(execute=True),
        ):
            queued: list[str] = []
            make()
        return queued

    def it_is_a_guest_from_its_first_save_and_never_became_a_member(django_capture_on_commit_callbacks):
        queued = _queued(
            lambda: guest_user_for_email("first@example.com", name="Fay First"), django_capture_on_commit_callbacks
        )
        member = Member.objects.get(user__email="first@example.com")
        assert member.status == Member.Status.GUEST
        assert member.became_member_at is None
        assert queued == []

    def it_counts_as_joining_when_they_become_a_member_later(django_capture_on_commit_callbacks):
        member = guest_user_for_email("later@example.com", name="Lee Later").member
        member.status = Member.Status.ACTIVE
        queued = _queued(lambda: member.save(update_fields=["status"]), django_capture_on_commit_callbacks)
        member.refresh_from_db()
        assert member.became_member_at is not None
        assert "record_tour_credits" in " ".join(queued)

    def it_is_the_same_for_a_class_booking():
        registration = RegistrationFactory(email="class@example.com", create_account=True, member=None)
        ensure_account_for_registration(registration, despite_invite_only=True)
        registration.refresh_from_db()
        assert registration.member.status == Member.Status.GUEST
        assert registration.member.became_member_at is None
        assert EmailAddress.objects.get(email="class@example.com").verified is True

    def it_still_links_a_class_booking_to_a_former_member_unchanged():
        former = MemberFactory(_pre_signup_email="former@example.com", status=Member.Status.FORMER)
        registration = RegistrationFactory(email="former@example.com", create_account=True, member=None)
        ensure_account_for_registration(registration, despite_invite_only=True)
        former.refresh_from_db()
        assert former.user is not None
        assert former.status == Member.Status.FORMER

    def it_leaves_every_other_new_account_active():
        guest_user_for_email("one@example.com", name="One")
        assert is_minting_guest() is False
        assert User.objects.create_user(username="two", email="two@example.com").member.status == Member.Status.ACTIVE
