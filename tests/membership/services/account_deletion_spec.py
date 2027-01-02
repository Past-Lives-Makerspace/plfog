"""BDD specs for the self-service account-deletion service.

ANONYMIZE + LOCK, never a hard delete. These specs prove the routine scrubs every
PII field, frees the email AND username so the address can be re-invited, deactivates
the linked User, strips every elevated authority, clears device/notification state,
is idempotent, wraps everything in one transaction, and leaves the finance-owned and
audit rows (billing.Tab, ClassOffering.instructor) untouched.
"""

from __future__ import annotations

from io import BytesIO
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from PIL import Image

from core.events.discord_leadership_directory import _SyncWhenCommitted
from core.models import (
    BiometricCredential,
    FcmDevice,
    Invite,
    Notification,
    NotificationPreference,
    PushSubscription,
    SiteActivity,
    UserProfile,
)
from membership.models import AdminCapability, GuildStaffMembership, Member, MemberContact, MemberEmail
from membership.services.account_deletion import delete_own_account
from membership.services.provisioning import provision_user_for_member
from tests.membership.factories import (
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberContactFactory,
    MemberEmailFactory,
    MemberFactory,
)

pytestmark = pytest.mark.django_db


def _png_upload() -> SimpleUploadedFile:
    """A genuine (tiny) PNG the ImageField accepts, for profile-photo tests."""
    buf = BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, "PNG")
    return SimpleUploadedFile("me.png", buf.getvalue(), content_type="image/png")


def _linked_member(**overrides) -> Member:
    """A fully-populated Member with a linked, active User (via the provisioning service)."""
    defaults = dict(
        full_legal_name="Jane Doe",
        preferred_name="Janey",
        phone="555-1111",
        discord_handle="janey#1",
        discord_user_id="123456789",
        discord_linked_at=timezone.now(),
        pronouns="she/her",
        about_me="I make things.",
        billing_name="Jane Q. Doe",
        emergency_contact_name="John Doe",
        emergency_contact_phone="555-2222",
        emergency_contact_relationship="spouse",
        instructor_bio="Teaches pottery.",
        commission_note="Open for pottery commissions.",
        open_for_commissions=True,
    )
    defaults.update(overrides)
    member = MemberFactory(**defaults)
    provision_user_for_member(member)
    return member


def describe_delete_own_account():
    def it_raises_when_the_member_has_no_linked_user():
        member = MemberFactory()

        with pytest.raises(ValueError, match="no linked User"):
            delete_own_account(member)

    def describe_idempotency():
        def it_is_a_silent_noop_when_already_deleted():
            member = _linked_member()
            delete_own_account(member)
            first_deleted_at = member.deleted_at

            delete_own_account(member)

            member.refresh_from_db()
            assert member.deleted_at == first_deleted_at
            assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ACCOUNT_DELETED).count() == 1

    def it_deactivates_the_linked_user():
        member = _linked_member()

        delete_own_account(member)

        member.user.refresh_from_db()
        assert member.user.is_active is False

    def it_frees_the_users_email_and_username():
        member = _linked_member()
        user = member.user
        old_email, old_username = user.email, user.username

        delete_own_account(member)

        user.refresh_from_db()
        placeholder = f"deleted-user-{user.pk}@deleted.pastlives.invalid"
        assert user.email == placeholder
        assert user.username == placeholder
        assert not User.objects.filter(email=old_email).exists()
        assert not User.objects.filter(username=old_username).exists()

    def describe_pii_scrub():
        @pytest.mark.parametrize(
            "field",
            [
                "preferred_name",
                "_pre_signup_email",
                "phone",
                "discord_handle",
                "discord_user_id",
                "pronouns",
                "about_me",
                "billing_name",
                "emergency_contact_name",
                "emergency_contact_phone",
                "emergency_contact_relationship",
                "instructor_bio",
                "commission_note",
            ],
        )
        def it_blanks_each_free_text_field(field):
            member = _linked_member()

            delete_own_account(member)

            member.refresh_from_db()
            assert getattr(member, field) == ""

        def it_replaces_the_legal_name_with_a_placeholder():
            member = _linked_member()

            delete_own_account(member)

            member.refresh_from_db()
            assert member.full_legal_name == "Deleted Member"

        def it_keeps_the_name_finance_shows():
            member = _linked_member()

            delete_own_account(member)

            member.refresh_from_db()
            assert member.name_at_deletion == "Janey"
            assert member.full_legal_name == "Deleted Member"
            assert member.finance_name == "Janey (account deleted)"

        def it_keeps_the_legal_name_when_there_is_no_preferred_name():
            member = _linked_member(preferred_name="")

            delete_own_account(member)

            member.refresh_from_db()
            assert member.name_at_deletion == "Jane Doe"

        def it_clears_the_birthday():
            member = _linked_member(birth_month=3, birth_day=14, birth_year=1990)

            delete_own_account(member)

            member.refresh_from_db()
            assert (member.birth_month, member.birth_day, member.birth_year) == (None, None, None)

        def it_clears_the_discord_link_timestamp():
            member = _linked_member()

            delete_own_account(member)

            member.refresh_from_db()
            assert member.discord_linked_at is None

        def it_turns_off_open_for_commissions():
            member = _linked_member()

            delete_own_account(member)

            member.refresh_from_db()
            assert member.open_for_commissions is False

    def describe_profile_photo():
        def it_deletes_the_photo_file_and_clears_the_field():
            member = _linked_member(profile_photo=_png_upload())
            storage = member.profile_photo.storage
            path = member.profile_photo.name
            assert storage.exists(path)

            delete_own_account(member)

            member.refresh_from_db()
            assert not member.profile_photo
            assert not storage.exists(path)

        def it_does_not_raise_when_there_is_no_photo():
            member = _linked_member()

            delete_own_account(member)

            member.refresh_from_db()
            assert not member.profile_photo

    def it_sets_status_former_and_stamps_deleted_at():
        member = _linked_member()

        delete_own_account(member)

        member.refresh_from_db()
        assert member.status == Member.Status.FORMER
        assert member.deleted_at is not None

    def it_hides_even_a_force_listed_member_from_the_directory():
        member = _linked_member(fog_role=Member.FogRole.ADMIN, instructor_slug="jane-doe")
        GuildFactory(guild_lead=member)
        assert member.must_be_listed_in_directory is True

        delete_own_account(member)

        member.refresh_from_db()
        assert member.hide_from_directory is True
        assert member.must_be_listed_in_directory is False
        assert member.instructor_slug == ""

    def describe_instructor_scrub():
        def it_clears_the_public_instructor_slug_and_teaching_orientation():
            member = _linked_member(instructor_slug="jane-doe", instructor_oriented_at=timezone.now())

            delete_own_account(member)

            member.refresh_from_db()
            assert member.instructor_slug == ""
            assert member.instructor_oriented_at is None

    def it_resets_fog_role_and_strips_staff_and_superuser():
        member = _linked_member(fog_role=Member.FogRole.ADMIN)
        member.sync_user_permissions()
        assert member.user.is_staff and member.user.is_superuser

        delete_own_account(member)

        member.refresh_from_db()
        member.user.refresh_from_db()
        assert member.fog_role == Member.FogRole.MEMBER
        assert member.user.is_staff is False
        assert member.user.is_superuser is False

    def it_deletes_every_allauth_email_address():
        member = _linked_member()
        EmailAddress.objects.create(user=member.user, email="alias@example.com", verified=True, primary=False)

        delete_own_account(member)

        assert not EmailAddress.objects.filter(user=member.user).exists()

    def it_deletes_every_member_email_alias():
        member = _linked_member()
        MemberEmailFactory(member=member, email="staged@example.com")

        delete_own_account(member)

        assert not MemberEmail.objects.filter(member=member).exists()

    def it_deletes_every_member_contact_method():
        member = _linked_member()
        MemberContactFactory(member=member, label="Website", value="https://jane.example")
        MemberContactFactory(member=member, label="Instagram", value="@jane")

        delete_own_account(member)

        assert not MemberContact.objects.filter(member=member).exists()

    def it_clears_push_fcm_notifications_and_preferences():
        member = _linked_member()
        user = member.user
        PushSubscription.objects.create(user=user, endpoint="https://push/1", p256dh="k", auth="a")
        FcmDevice.objects.create(user=user, token="fcm-token-1")
        Notification.objects.create(user=user, trigger="t", title="Hi", body="there")
        NotificationPreference.objects.create(user=user, event_key="e", channel="email", enabled=True)

        delete_own_account(member)

        assert not PushSubscription.objects.filter(user=user).exists()
        assert not FcmDevice.objects.filter(user=user).exists()
        assert not Notification.objects.filter(user=user).exists()
        assert not NotificationPreference.objects.filter(user=user).exists()

    def it_deletes_every_biometric_credential():
        """A credential left behind is a live key to a deleted member's account."""
        member = _linked_member()
        user = member.user
        BiometricCredential.objects.issue(user, device_label="iPhone", platform=BiometricCredential.Platform.IOS)
        BiometricCredential.objects.issue(user, device_label="iPad", platform=BiometricCredential.Platform.IOS)

        delete_own_account(member)

        assert not BiometricCredential.objects.filter(user=user).exists()

    def it_leaves_another_members_biometric_credential_alone():
        member = _linked_member()
        bystander = _linked_member()
        BiometricCredential.objects.issue(member.user, device_label="iPhone", platform=BiometricCredential.Platform.IOS)
        BiometricCredential.objects.issue(
            bystander.user, device_label="Pixel", platform=BiometricCredential.Platform.ANDROID
        )

        delete_own_account(member)

        assert BiometricCredential.objects.filter(user=bystander.user).count() == 1

    def describe_user_profile():
        def it_clears_the_user_profile_pii():
            member = _linked_member()
            UserProfile.objects.create(
                user=member.user,
                preferred_name="Janey",
                pronouns="she/her",
                phone="555-1111",
                first_attendance_status=UserProfile.FirstAttendance.FIRST_TIME,
                accessibility_note="Please use the ramp entrance.",
                custom_question_answers={"3": "shop safety"},
            )

            delete_own_account(member)

            profile = UserProfile.objects.get(user=member.user)
            assert profile.preferred_name == ""
            assert profile.pronouns == ""
            assert profile.phone == ""
            assert profile.first_attendance_status == ""
            assert profile.accessibility_note == ""
            assert profile.custom_question_answers == {}

        def it_does_not_raise_when_there_is_no_user_profile():
            member = _linked_member()

            delete_own_account(member)

            assert not UserProfile.objects.filter(user=member.user).exists()

    def it_nulls_the_guild_lead_fk_when_the_member_led_a_guild():
        member = _linked_member()
        guild = GuildFactory(guild_lead=member)

        delete_own_account(member)

        guild.refresh_from_db()
        assert guild.guild_lead_id is None

    def it_syncs_the_discord_leadership_directory_post(django_capture_on_commit_callbacks):
        # The lead and staff rows go by bulk writes that skip the model methods (#1149).
        with django_capture_on_commit_callbacks(execute=True):
            member = _linked_member()
            GuildFactory(guild_lead=member)
        with django_capture_on_commit_callbacks() as callbacks:
            delete_own_account(member)
        assert len([cb for cb in callbacks if isinstance(cb, _SyncWhenCommitted)]) == 1

    def it_removes_guild_staff_memberships():
        member = _linked_member()
        GuildStaffMembershipFactory(member=member)

        delete_own_account(member)

        assert not GuildStaffMembership.objects.filter(member=member).exists()

    def it_revokes_every_admin_capability():
        member = _linked_member()
        member.admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
        member.admin_capabilities.create(capability=AdminCapability.Capability.SPACE_APPROVER)

        delete_own_account(member)

        assert member.admin_capabilities.count() == 0

    def it_keeps_the_member_and_user_rows():
        member = _linked_member()
        member_pk, user_pk = member.pk, member.user.pk

        delete_own_account(member)

        assert Member.objects.filter(pk=member_pk).exists()
        assert User.objects.filter(pk=user_pk).exists()

    def it_leaves_the_billing_tab_untouched():
        from tests.billing.factories import TabFactory

        member = _linked_member()
        tab = TabFactory(member=member)

        delete_own_account(member)

        from billing.models import Tab

        assert Tab.objects.filter(pk=tab.pk).exists()

    def it_leaves_the_class_offering_instructor_pointed_at_the_member():
        from classes.models import Category, ClassOffering

        member = _linked_member(instructor_slug="jane-doe")
        category = Category.objects.create(name="Pottery", slug="pottery")
        offering = ClassOffering.objects.create(
            title="Intro to Pottery", slug="intro-pottery", category=category, instructor=member, price_cents=5000
        )

        delete_own_account(member)

        offering.refresh_from_db()
        assert offering.instructor_id == member.pk
        member.refresh_from_db()
        assert member.instructor_slug == ""

    def it_logs_an_account_deleted_activity():
        member = _linked_member()

        delete_own_account(member)

        activity = SiteActivity.objects.get(kind=SiteActivity.Kind.ACCOUNT_DELETED)
        assert activity.actor_id == member.user.pk
        assert activity.target == member

    def describe_atomicity():
        def it_rolls_everything_back_when_a_later_step_fails():
            member = _linked_member()

            with patch("core.models.SiteActivity.log", side_effect=RuntimeError("boom")):
                with pytest.raises(RuntimeError, match="boom"):
                    delete_own_account(member)

            member.refresh_from_db()
            member.user.refresh_from_db()
            assert member.deleted_at is None
            assert member.full_legal_name == "Jane Doe"
            assert member.user.is_active is True
            assert EmailAddress.objects.filter(user=member.user).exists()

    def describe_cubby_rentals():
        # #978: a deleted account stops paying for its cubbies at once, with no refund.
        @patch("billing.stripe_utils.cancel_subscription")
        def it_cancels_every_live_rental_before_scrubbing(mock_cancel):
            from membership.models import CubbyRental
            from tests.membership.factories import CubbyRentalFactory

            member = _linked_member()
            rental = CubbyRentalFactory(member=member)

            delete_own_account(member)

            mock_cancel.assert_called_once_with(subscription_id=rental.stripe_subscription_id, account=None)
            rental.refresh_from_db()
            assert rental.status == CubbyRental.Status.ENDED

        @patch("billing.stripe_utils.cancel_subscription", side_effect=RuntimeError("stripe down"))
        def it_stops_the_deletion_when_stripe_cannot_cancel(mock_cancel):
            from tests.membership.factories import CubbyRentalFactory

            member = _linked_member()
            CubbyRentalFactory(member=member)

            with pytest.raises(RuntimeError, match="stripe down"):
                delete_own_account(member)

            member.refresh_from_db()
            assert member.deleted_at is None

    def describe_reinvite_after_deletion():
        def it_frees_the_email_for_a_fresh_invite_with_no_collision():
            member = _linked_member()
            freed_email = member.primary_email
            inviter = User.objects.create_user(username="inviter", email="inviter@example.com")

            delete_own_account(member)

            with patch("core.email.send_mail"):
                invite = Invite.create_and_send(email=freed_email, invited_by=inviter)

            assert invite.email == freed_email
            assert invite.member is not None
            assert invite.member.pk != member.pk
            assert invite.member.status == Member.Status.INVITED
