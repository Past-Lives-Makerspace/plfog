"""BDD specs for guest account creation on confirmed registrations."""

from __future__ import annotations

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model

from classes.factories import RegistrationFactory, _MembershipPlanFactory
from classes.models import RegistrationAnswer, RegistrationQuestion
from core.models import SiteConfiguration, UserProfile
from core.services.guest_account import ensure_account_for_registration
from membership.models import Member
from membership.services.provisioning import provision_user_for_member
from tests.membership.factories import MemberEmailFactory, MemberFactory

pytestmark = pytest.mark.django_db

User = get_user_model()


@pytest.fixture
def membership_plan():
    # ``ensure_user_has_member`` needs a MembershipPlan to auto-create a Member.
    return _MembershipPlanFactory()


@pytest.fixture
def open_registration():
    site = SiteConfiguration.load()
    site.registration_mode = SiteConfiguration.RegistrationMode.OPEN
    site.save()
    return site


def describe_ensure_account_for_registration():
    def describe_opt_in_box_checked():
        def it_creates_a_user_and_member_and_links_the_registration(membership_plan, open_registration):
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            member = Member.objects.get(user=user)
            reg.refresh_from_db()
            assert reg.member_id == member.pk

        def it_seeds_the_member_name_from_the_registration(membership_plan, open_registration):
            # Issue #274: the new user carries the registration's first/last name,
            # so the Member's legal name is the real booking name and never the
            # email-derived username.
            reg = RegistrationFactory(
                email="ada@example.com",
                first_name="Ada",
                last_name="Lovelace",
                create_account=True,
                member=None,
            )
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            assert user.first_name == "Ada"
            assert user.last_name == "Lovelace"
            assert Member.objects.get(user=user).full_legal_name == "Ada Lovelace"

        def it_creates_a_verified_primary_email_address(membership_plan, open_registration):
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            address = EmailAddress.objects.get(user=user, email__iexact="ada@example.com")
            assert address.primary is True
            assert address.verified is True

        def it_seeds_profile_pronouns_and_phone(membership_plan, open_registration):
            reg = RegistrationFactory(
                email="ada@example.com",
                create_account=True,
                member=None,
                pronouns="they/them",
                phone="503-555-0100",
            )
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            profile = UserProfile.objects.get(user=user)
            assert profile.pronouns == "they/them"
            assert profile.phone == "503-555-0100"

        def it_seeds_profile_custom_answers(membership_plan, open_registration):
            question = RegistrationQuestion.objects.create(
                prompt="Experience?",
                question_type=RegistrationQuestion.QuestionType.SHORT_TEXT,
            )
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            RegistrationAnswer.objects.create(registration=reg, question=question, answer_text="Beginner")
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            profile = UserProfile.objects.get(user=user)
            assert profile.custom_question_answers[str(question.pk)] == "Beginner"

        def it_stamps_the_profile_when_the_registration_already_subscribed(membership_plan, open_registration):
            # subscribe_registration runs before us and cannot stamp the profile
            # itself: at that point the guest has no account. The stamp is what
            # stops us re-asking for the newsletter opt-in on their next booking.
            reg = RegistrationFactory(
                email="ada@example.com",
                create_account=True,
                member=None,
                wants_newsletter=True,
                subscribed_to_mailchimp=True,
            )
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            assert UserProfile.objects.get(user=user).subscribed_to_mailchimp_at is not None

        def it_does_not_stamp_the_profile_when_the_guest_did_not_opt_in(membership_plan, open_registration):
            reg = RegistrationFactory(
                email="ada@example.com",
                create_account=True,
                member=None,
                wants_newsletter=False,
                subscribed_to_mailchimp=False,
            )
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            assert UserProfile.objects.get(user=user).subscribed_to_mailchimp_at is None

        def it_leaves_an_existing_stamp_untouched(membership_plan, open_registration):
            from datetime import timedelta

            from django.utils import timezone

            user = User.objects.create_user(username="ada@example.com", email="ada@example.com")
            original = timezone.now() - timedelta(days=30)
            UserProfile.objects.create(user=user, subscribed_to_mailchimp_at=original)
            reg = RegistrationFactory(
                email="ada@example.com",
                create_account=True,
                member=None,
                wants_newsletter=True,
                subscribed_to_mailchimp=True,
            )
            ensure_account_for_registration(reg)
            assert UserProfile.objects.get(user=user).subscribed_to_mailchimp_at == original

        def it_backfills_other_guest_registrations_sharing_the_email(membership_plan, open_registration):
            older = RegistrationFactory(email="ada@example.com", create_account=False, member=None)
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            user = User.objects.get(email="ada@example.com")
            member = Member.objects.get(user=user)
            older.refresh_from_db()
            assert older.member_id == member.pk

    def describe_opt_in_box_unchecked():
        def it_creates_no_account(membership_plan, open_registration):
            reg = RegistrationFactory(email="guest@example.com", create_account=False, member=None)
            ensure_account_for_registration(reg)
            assert not User.objects.filter(email="guest@example.com").exists()

        def it_leaves_the_registration_unlinked(membership_plan, open_registration):
            reg = RegistrationFactory(email="guest@example.com", create_account=False, member=None)
            ensure_account_for_registration(reg)
            reg.refresh_from_db()
            assert reg.member_id is None

    def describe_username_collision():
        def it_does_not_raise_and_creates_nothing_new_on_a_username_clash(membership_plan, open_registration):
            # A user already owns this username but under a *different* email, so
            # neither email lookup matches. create_user then hits the username
            # unique constraint; the service swallows it and re-resolves to None
            # rather than 500-ing or duplicating.
            User.objects.create_user(username="ada@example.com", email="different@example.com")
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)  # must not raise
            reg.refresh_from_db()
            assert reg.member_id is None

    def describe_email_already_has_an_account():
        def it_links_without_creating_a_duplicate(membership_plan, open_registration):
            existing = User.objects.create_user(username="ada@example.com", email="ada@example.com")
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            assert User.objects.filter(email__iexact="ada@example.com").count() == 1
            reg.refresh_from_db()
            assert reg.member.user_id == existing.pk

        def it_matches_case_insensitively(membership_plan, open_registration):
            User.objects.create_user(username="ada@example.com", email="ada@example.com")
            reg = RegistrationFactory(email="ADA@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            assert User.objects.filter(email__iexact="ada@example.com").count() == 1

        def it_matches_a_secondary_verified_email_address(membership_plan, open_registration):
            # The registrant typed a verified alias, not their primary email, so
            # only the EmailAddress lookup (not User.email) can find the account.
            user = User.objects.create_user(username="primary@example.com", email="primary@example.com")
            EmailAddress.objects.create(user=user, email="alias@example.com", verified=True, primary=False)
            member = Member.objects.get(user=user)
            reg = RegistrationFactory(email="alias@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            assert User.objects.count() == 1
            reg.refresh_from_db()
            assert reg.member_id == member.pk

    def describe_registration_already_linked_to_a_member():
        def it_links_only_and_creates_no_user(membership_plan, open_registration):
            user = User.objects.create_user(username="bea@example.com", email="bea@example.com")
            member = Member.objects.get(user=user)
            reg = RegistrationFactory(email="bea@example.com", create_account=True, member=member)
            ensure_account_for_registration(reg)
            assert User.objects.filter(email__iexact="bea@example.com").count() == 1
            reg.refresh_from_db()
            assert reg.member_id == member.pk

    def describe_invite_only_mode():
        def it_creates_no_account(membership_plan):
            site = SiteConfiguration.load()
            site.registration_mode = SiteConfiguration.RegistrationMode.INVITE_ONLY
            site.save()
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            assert not User.objects.filter(email="ada@example.com").exists()

    def describe_idempotency():
        def it_is_safe_to_call_twice(membership_plan, open_registration):
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)
            ensure_account_for_registration(reg)
            assert User.objects.filter(email__iexact="ada@example.com").count() == 1

    def describe_failure_path():
        def it_never_raises_when_account_creation_fails(open_registration, monkeypatch):
            # Force the inner worker to blow up; the public entrypoint must swallow it.
            import core.services.guest_account as svc

            def boom(_registration):
                raise RuntimeError("mailchimp/down/etc")

            monkeypatch.setattr(svc, "_ensure_account_for_registration", boom)
            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            ensure_account_for_registration(reg)  # must not raise

        def it_links_nothing_when_the_user_has_no_member(membership_plan):
            # A user with no linked Member (e.g. the auto-create signal couldn't
            # find a MembershipPlan when it was created). The booking stays
            # unlinked but the call doesn't error.
            from core.services.guest_account import _link_registrations_to_user

            reg = RegistrationFactory(email="ada@example.com", create_account=True, member=None)
            user = User.objects.create_user(username="ada@example.com", email="ada@example.com")
            Member.objects.filter(user=user).delete()
            _link_registrations_to_user(user, "ada@example.com")
            reg.refresh_from_db()
            assert reg.member_id is None

    def describe_blank_email():
        def it_creates_no_account(membership_plan, open_registration):
            reg = RegistrationFactory(email="", create_account=True, member=None)
            ensure_account_for_registration(reg)
            assert User.objects.count() == 0


def describe_default_create_account_is_false():
    def it_defaults_to_false_on_a_plain_registration(db):
        reg = RegistrationFactory()
        assert reg.create_account is False


def describe_the_member_a_guest_booking_makes():
    """#654: an account made from a booking is a guest; an existing member keeps their status."""

    def _book(email: str) -> Member:
        reg = RegistrationFactory(email=email, create_account=True, member=None)
        ensure_account_for_registration(reg)
        reg.refresh_from_db()
        return Member.objects.get(pk=reg.member_id)

    def it_makes_a_new_account_a_guest_never_active(membership_plan, open_registration):
        member = _book("newguest@example.com")

        assert member.status == Member.Status.GUEST
        assert member.user.email == "newguest@example.com"

    def it_leaves_an_active_member_with_an_account_active(membership_plan, open_registration):
        existing = MemberFactory(_pre_signup_email="active@example.com", status=Member.Status.ACTIVE)
        provision_user_for_member(existing)

        member = _book("active@example.com")

        assert member.pk == existing.pk
        assert member.status == Member.Status.ACTIVE

    def it_links_a_former_member_without_an_account_and_keeps_them_former(membership_plan, open_registration):
        existing = MemberFactory(_pre_signup_email="former@example.com", status=Member.Status.FORMER)

        member = _book("former@example.com")

        assert member.pk == existing.pk
        assert member.user is not None
        assert member.status == Member.Status.FORMER

    def it_links_an_active_member_without_an_account_and_keeps_them_active(membership_plan, open_registration):
        existing = MemberFactory(_pre_signup_email="unlinked@example.com", status=Member.Status.ACTIVE)

        member = _book("unlinked@example.com")

        assert member.pk == existing.pk
        assert member.status == Member.Status.ACTIVE

    def it_links_a_former_member_by_a_staged_alias_and_keeps_them_former(membership_plan, open_registration):
        existing = MemberFactory(_pre_signup_email="primary@example.com", status=Member.Status.FORMER)
        MemberEmailFactory(member=existing, email="alias@example.com")

        member = _book("alias@example.com")

        assert member.pk == existing.pk
        assert member.status == Member.Status.FORMER

    def it_creates_no_guest_in_invite_only_mode(membership_plan):
        reg = RegistrationFactory(email="inviteonly@example.com", create_account=True, member=None)

        ensure_account_for_registration(reg)

        assert not Member.objects.filter(status=Member.Status.GUEST).exists()
        assert not User.objects.filter(email="inviteonly@example.com").exists()


def describe_finding_the_account_for_an_address():
    """The tour booking's lookup (#948): the account an address already belongs to. Tours make no
    account any more (Morlock, 2026-11-22); one is claimed at sign in (tours.booking.claim_tours)."""

    @pytest.mark.django_db
    def it_finds_nobody_for_a_blank_address():
        from core.services.guest_account import find_user_for_email

        assert find_user_for_email("   ") is None

    @pytest.mark.django_db
    def it_links_an_existing_account_and_keeps_its_status():
        from django.contrib.auth.models import User

        from core.services.guest_account import find_user_for_email
        from membership.models import Member

        user = User.objects.create_user("known", email="known@example.com")
        status = Member.objects.get(user=user).status
        assert find_user_for_email(" Known@example.com ") == user
        assert Member.objects.get(user=user).status == status


def describe_guest_user_for_email():
    """The kiln station's typed email (#1659): the account it belongs to, or a new guest one."""

    def it_makes_a_guest_account_named_by_the_name_typed(membership_plan):
        from core.services.guest_account import guest_user_for_email

        user = guest_user_for_email(" new.potter@example.com ", name="Kit Ottley Rowe")

        assert user.email == "new.potter@example.com"
        assert (user.first_name, user.last_name) == ("Kit", "Ottley Rowe")
        assert Member.objects.get(user=user).status == Member.Status.GUEST
        assert EmailAddress.objects.get(user=user).email == "new.potter@example.com"

    def it_makes_one_even_while_registration_is_invite_only(membership_plan):
        from core.services.guest_account import guest_user_for_email

        site = SiteConfiguration.load()
        site.registration_mode = SiteConfiguration.RegistrationMode.INVITE_ONLY
        site.save()

        user = guest_user_for_email("invited.potter@example.com", name="Kit")

        assert (user.first_name, user.last_name) == ("Kit", "")
        assert Member.objects.get(user=user).status == Member.Status.GUEST

    def it_returns_the_existing_account_and_ignores_the_name(membership_plan):
        from core.services.guest_account import guest_user_for_email

        existing = User.objects.create_user(username="known@example.com", email="known@example.com", first_name="Ada")

        assert guest_user_for_email("KNOWN@example.com", name="Someone Else") == existing
        existing.refresh_from_db()
        assert existing.first_name == "Ada"
        assert User.objects.filter(email__iexact="known@example.com").count() == 1

    def it_raises_when_no_account_can_be_found_or_made(membership_plan):
        from core.services.guest_account import guest_user_for_email

        # The username is taken under another email, so the create clashes and nothing resolves.
        User.objects.create_user(username="clash@example.com", email="different@example.com")

        with pytest.raises(ValueError, match="clash@example.com"):
            guest_user_for_email("clash@example.com", name="Kit")
