"""BDD specs for password sign in on the Member (#1659, part 1).

An admin turns it on for one account with a temporary password, which skips Django's password
rules; the member's own pick replaces it. Turning it off leaves an unusable password and the
switch off. Turning it on or off writes one Site Activity row naming the admin, posted to
#member-portal-activity; changing the password or the dummy box while on writes none.

Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from django.contrib.auth.models import User

from core.models import BiometricCredential, SiteActivity, SiteConfiguration
from membership import permission_grants
from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory, acting_admin

pytestmark = pytest.mark.django_db

Mode = Member.PasswordSignIn
Kind = SiteActivity.Kind
WEBHOOK = "https://discord.com/api/webhooks/1659/activity"


@pytest.fixture
def ondine() -> Member:
    """A member with an account whose login codes never arrive."""
    MembershipPlanFactory()
    user = User.objects.create_user(username="ondine-pw", email="ondine-pw@example.com")
    member = user.member
    member.preferred_name = "Ondinette"
    member.save(update_fields=["preferred_name"])
    return member


def _rows(member: Member) -> list[SiteActivity]:
    return list(
        SiteActivity.objects.filter(kind__in=[Kind.PERMISSION_GRANTED, Kind.PERMISSION_REMOVED], target_id=member.pk)
        .filter(payload__grant=permission_grants.PASSWORD_SIGN_IN)
        .order_by("pk")
    )


def describe_password_sign_in_starts_off():
    def it_is_off_with_no_dummy_box(ondine: Member):
        assert ondine.password_sign_in == Mode.OFF
        assert ondine.shared_device is False
        assert ondine.may_sign_in_with_password is False
        assert ondine.needs_password_choice is False


def describe_set_password_sign_in():
    def it_turns_on_with_a_temporary_password_that_skips_the_password_rules(ondine: Member):
        ondine.set_password_sign_in(password="1", shared_device=False, by=acting_admin())
        ondine.refresh_from_db()
        ondine.user.refresh_from_db()
        assert ondine.password_sign_in == Mode.TEMPORARY
        assert ondine.user.check_password("1")
        assert ondine.may_sign_in_with_password is True
        assert ondine.needs_password_choice is True

    def it_writes_one_granted_row_naming_the_admin(ondine: Member):
        admin = acting_admin()
        ondine.set_password_sign_in(password="temp-pw-1", shared_device=False, by=admin)
        [row] = _rows(ondine)
        assert row.kind == Kind.PERMISSION_GRANTED
        assert row.actor == admin
        assert row.payload == {"grant": permission_grants.PASSWORD_SIGN_IN, "change": permission_grants.GRANTED}

    def it_marks_a_dummy_account_that_never_needs_a_password_choice(ondine: Member):
        ondine.set_password_sign_in(password="kiln-ipad", shared_device=True, by=acting_admin())
        ondine.refresh_from_db()
        assert ondine.shared_device is True
        assert ondine.password_sign_in == Mode.TEMPORARY
        assert ondine.needs_password_choice is False

    def describe_when_already_on():
        def it_sets_a_new_temporary_password_without_another_row(ondine: Member):
            ondine.set_password_sign_in(password="first-pw", shared_device=False, by=acting_admin())
            ondine.choose_password("Member-Picked-77")
            ondine.set_password_sign_in(password="second-pw", shared_device=False, by=acting_admin())
            ondine.refresh_from_db()
            ondine.user.refresh_from_db()
            assert ondine.password_sign_in == Mode.TEMPORARY
            assert ondine.user.check_password("second-pw")
            assert len(_rows(ondine)) == 1

        def it_keeps_the_password_when_it_is_left_blank(ondine: Member):
            ondine.set_password_sign_in(password="keep-me", shared_device=False, by=acting_admin())
            ondine.choose_password("Member-Picked-77")
            ondine.set_password_sign_in(password="", shared_device=True, by=acting_admin())
            ondine.refresh_from_db()
            ondine.user.refresh_from_db()
            assert ondine.shared_device is True
            assert ondine.password_sign_in == Mode.CHOSEN
            assert ondine.user.check_password("Member-Picked-77")

    def it_refuses_a_blank_password_while_off(ondine: Member):
        with pytest.raises(ValueError, match="needs a password"):
            ondine.set_password_sign_in(password="", shared_device=False, by=acting_admin())
        ondine.refresh_from_db()
        assert ondine.password_sign_in == Mode.OFF
        assert _rows(ondine) == []

    def it_refuses_a_member_with_no_account():
        member = MemberFactory(_pre_signup_email="nouser@example.com")
        with pytest.raises(ValueError, match="no login account"):
            member.set_password_sign_in(password="x", shared_device=False, by=acting_admin())


def describe_turn_off_password_sign_in():
    def it_leaves_an_unusable_password_the_switch_off_and_the_dummy_box_cleared(ondine: Member):
        ondine.set_password_sign_in(password="temp-pw", shared_device=True, by=acting_admin())
        ondine.turn_off_password_sign_in(by=acting_admin())
        ondine.refresh_from_db()
        ondine.user.refresh_from_db()
        assert ondine.password_sign_in == Mode.OFF
        assert ondine.shared_device is False
        assert ondine.user.has_usable_password() is False

    def it_writes_one_removed_row_naming_the_admin(ondine: Member):
        ondine.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin())
        admin = acting_admin()
        ondine.turn_off_password_sign_in(by=admin)
        granted, removed = _rows(ondine)
        assert removed.kind == Kind.PERMISSION_REMOVED
        assert removed.actor == admin

    def it_writes_no_row_but_still_clears_a_password_when_already_off(ondine: Member):
        ondine.user.set_password("left-over-password")
        ondine.user.save()
        ondine.turn_off_password_sign_in(by=acting_admin())
        ondine.user.refresh_from_db()
        assert ondine.user.has_usable_password() is False
        assert _rows(ondine) == []

    def it_turns_off_a_member_with_no_account():
        member = MemberFactory(_pre_signup_email="nouser2@example.com")
        member.turn_off_password_sign_in(by=acting_admin())
        member.refresh_from_db()
        assert member.password_sign_in == Mode.OFF


def describe_choose_password():
    def it_stores_the_members_pick_and_marks_it_chosen(ondine: Member):
        ondine.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin())
        ondine.choose_password("Member-Picked-77")
        ondine.refresh_from_db()
        ondine.user.refresh_from_db()
        assert ondine.password_sign_in == Mode.CHOSEN
        assert ondine.user.check_password("Member-Picked-77")
        assert ondine.needs_password_choice is False

    def it_turns_password_sign_in_on_for_a_member_who_had_none_and_writes_no_activity(ondine: Member):
        ondine.choose_password("Member-Picked-77")
        ondine.refresh_from_db()
        ondine.user.refresh_from_db()
        assert ondine.password_sign_in == Mode.CHOSEN
        assert ondine.user.check_password("Member-Picked-77")
        assert _rows(ondine) == []

    def it_lets_a_member_set_one_again_after_an_admin_turned_it_off(ondine: Member):
        ondine.choose_password("Member-Picked-77")
        ondine.turn_off_password_sign_in(by=acting_admin())
        ondine.choose_password("Picked-Again-88")
        ondine.refresh_from_db()
        assert ondine.password_sign_in == Mode.CHOSEN

    def it_keeps_phones_on_a_first_password_and_revokes_them_on_a_change(ondine: Member):
        BiometricCredential.objects.issue(ondine.user, device_label="Pixel", platform="android")
        ondine.choose_password("Member-Picked-77")
        assert BiometricCredential.objects.active_for(ondine.user).count() == 1
        ondine.choose_password("Picked-Again-88")
        assert BiometricCredential.objects.active_for(ondine.user).count() == 0

    def it_revokes_phones_when_an_admin_replaces_or_turns_off_a_password_too(ondine: Member):
        ondine.choose_password("Member-Picked-77")
        for act in (
            lambda: ondine.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin()),
            lambda: ondine.turn_off_password_sign_in(by=acting_admin()),
        ):
            BiometricCredential.objects.issue(ondine.user, device_label="Pixel", platform="android")
            act()
            assert BiometricCredential.objects.active_for(ondine.user).count() == 0


def describe_remove_password():
    def it_goes_back_to_login_codes_and_revokes_the_phones_with_no_activity(ondine: Member):
        ondine.choose_password("Member-Picked-77")
        BiometricCredential.objects.issue(ondine.user, device_label="Pixel", platform="android")
        ondine.remove_password()
        ondine.refresh_from_db()
        ondine.user.refresh_from_db()
        assert ondine.password_sign_in == Mode.OFF
        assert ondine.user.has_usable_password() is False
        assert BiometricCredential.objects.active_for(ondine.user).count() == 0
        assert _rows(ondine) == []


def describe_who_picks_their_own():
    def it_refuses_a_shared_ipad(ondine: Member):
        ondine.set_password_sign_in(password="ipad-pw", shared_device=True, by=acting_admin())
        with pytest.raises(ValueError, match="sets its own password"):
            ondine.choose_password("Member-Picked-77")
        with pytest.raises(ValueError, match="sets its own password"):
            ondine.remove_password()
        ondine.user.refresh_from_db()
        assert ondine.user.check_password("ipad-pw")

    def it_refuses_a_member_with_no_account():
        member = MemberFactory(_pre_signup_email="nouser3@example.com")
        with pytest.raises(ValueError, match="sets its own password"):
            member.choose_password("Member-Picked-77")


def describe_site_activity_wording():
    @pytest.mark.parametrize(
        ("change", "line"),
        [
            (permission_grants.GRANTED, "Turned on password sign in for Ondinette"),
            (permission_grants.REMOVED, "Turned off password sign in for Ondinette"),
        ],
    )
    def it_says_what_happened(change: str, line: str):
        payload = {"grant": permission_grants.PASSWORD_SIGN_IN, "change": change}
        assert permission_grants.change_headline(payload, "Ondinette") == line

    @respx.mock
    def it_posts_one_line_to_member_portal_activity_once_the_save_commits(
        ondine: Member, django_capture_on_commit_callbacks
    ):
        config = SiteConfiguration.load()
        config.discord_activity_webhook_url = WEBHOOK
        config.save()
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            ondine.set_password_sign_in(password="temp-pw", shared_device=False, by=acting_admin())
        [call] = route.calls
        assert json.loads(call.request.content)["content"].startswith("Turned on password sign in for Ondinette")
