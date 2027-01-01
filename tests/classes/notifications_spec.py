"""Tests for inline notification dispatch at class lifecycle + registration events."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import ClassApproval, ClassOffering, ClassSettings, Registration
from classes.tasks import class_reminder_occurrences
from classes.webhook_handlers import handle_checkout_session_completed
from core.models import Notification

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _active_member_user() -> User:
    """Create an ACTIVE, *activated* member User.

    The ensure_user_has_member signal auto-creates an ACTIVE Member; ``last_login`` is
    set so the user is "activated" and qualifies for broadcast dispatches (the spine
    never broadcasts to a member who has never signed in).
    """
    return UserFactory(last_login=timezone.now())


def _publish_offering(offering: ClassOffering) -> None:
    """Drive an offering through DRAFT → PENDING → PUBLISHED via the approval pathway."""
    offering.status = ClassOffering.Status.PENDING
    offering.save(update_fields=["status", "updated_at"])
    approval = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
    admin_user = UserFactory()
    approval.decide(ClassApproval.Decision.APPROVED, user=admin_user)
    offering.refresh_from_db()


# ---------------------------------------------------------------------------
# publishing — notifies nobody site-wide
# ---------------------------------------------------------------------------


def describe_publishing_a_class():
    def it_rings_no_bell_for_uninvolved_members(db):
        # Members hear about a new class from the #classes announcer cron, not from a
        # site-wide bell row on the publish itself.
        recipient = _active_member_user()
        instructor = InstructorFactory(user=UserFactory())
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.DRAFT, instructor=instructor)
        Notification.objects.all().delete()

        _publish_offering(offering)

        assert not Notification.objects.filter(user=recipient).exists()


# ---------------------------------------------------------------------------
# instructor review explainer — email-only; must not fan out to class approvers
# ---------------------------------------------------------------------------


def describe_instructor_review_explainer():
    def it_emails_only_the_instructor_and_fans_out_to_nobody(db, mailoutbox):
        # Regression: the explainer's None-guild context composes the resolver to the
        # CLASS_APPROVER capability holders, who each received a bell row, push, and
        # Discord DM ("Hi [missing: member_name]") carrying the instructor's edit link.
        from classes.emails import _emit_instructor_review_explainer
        from membership.models import AdminCapability

        approver = _active_member_user()
        AdminCapability.objects.create(member=approver.member, capability=AdminCapability.Capability.CLASS_APPROVER)
        instructor = InstructorFactory(user=UserFactory())
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.PENDING, instructor=instructor)
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.GUILD_LEAD)
        Notification.objects.all().delete()

        _emit_instructor_review_explainer(offering, row)

        assert len(mailoutbox) == 1
        assert mailoutbox[0].to == [offering.instructor.primary_email]
        assert not Notification.objects.filter(trigger="class_review_requested").exists()


# ---------------------------------------------------------------------------
# instructor_class_approved — notify instructor only when it's a partial approve
# ---------------------------------------------------------------------------


def describe_instructor_class_approved_notification():
    def it_notifies_instructor_on_approval(db):
        from classes.emails import send_class_review_decision

        instructor_user = UserFactory()
        instructor = InstructorFactory(user=instructor_user)
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.PENDING, instructor=instructor)
        admin_user = UserFactory()
        approval = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        approval.decide(ClassApproval.Decision.APPROVED, user=admin_user)
        offering.refresh_from_db()
        approval.refresh_from_db()
        Notification.objects.all().delete()

        # The instructor's "approved" bell row now fans out from the single
        # ``instructor_class_approved`` event emitted by the decision email (the view
        # calls this right after decide()), not from a separate model dispatch.
        send_class_review_decision(offering, approval)

        assert Notification.objects.filter(
            trigger="instructor_class_approved",
            user=instructor_user,
        ).exists()


# ---------------------------------------------------------------------------
# instructor_changes_requested
# ---------------------------------------------------------------------------


def describe_instructor_changes_requested_notification():
    def it_notifies_instructor_when_changes_requested(db):
        from classes.emails import send_class_review_decision

        instructor_user = UserFactory()
        instructor = InstructorFactory(user=instructor_user)
        offering = ClassOfferingFactory(ready=True, status=ClassOffering.Status.PENDING, instructor=instructor)
        admin_user = UserFactory()
        approval = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        approval.decide(ClassApproval.Decision.CHANGES_REQUESTED, user=admin_user, notes="please fix the desc")
        offering.refresh_from_db()
        approval.refresh_from_db()
        Notification.objects.all().delete()

        # The "changes requested" bell row now fans out from the single
        # ``instructor_changes_requested`` event emitted by the decision email.
        send_class_review_decision(offering, approval)

        assert Notification.objects.filter(
            trigger="instructor_changes_requested",
            user=instructor_user,
        ).exists()


# ---------------------------------------------------------------------------
# registration_confirmed
# ---------------------------------------------------------------------------


def describe_registration_confirmed_notification():
    def it_notifies_member_when_registration_is_confirmed(db):
        from classes.emails import send_registration_confirmation

        member_user = UserFactory()
        # The ensure_user_has_member signal auto-creates an ACTIVE Member for member_user.
        member = member_user.member  # type: ignore[attr-defined]
        instructor = InstructorFactory(user=UserFactory())
        offering = ClassOfferingFactory(instructor=instructor)
        reg = RegistrationFactory(
            class_offering=offering,
            member=member,
            email=member_user.email,
            status=Registration.Status.CONFIRMED,
        )
        Notification.objects.all().delete()

        # The "Registration confirmed" bell row now fans out from the single
        # ``registration_confirmed`` event emitted by the confirmation email (called by
        # the view/webhook right after the CONFIRMED transition), not the model save.
        send_registration_confirmation(reg)

        note = Notification.objects.get(trigger="registration_confirmed", user=member_user)
        # The registration's own page on the members host. "/classes/account/" is a class slug
        # and 404s; "/account/" redirects to the classes host, which the app opens signed out.
        assert note.url == reverse("classes:my_registration", kwargs={"token": reg.self_serve_token})

    def it_sends_exactly_one_confirmation_email_to_an_opted_in_member(db, settings):
        """Double-send eliminated: the single ``registration_confirmed`` event sends the
        rich confirmation email once (via email_to) and posts exactly one in-app row, even
        for a member who opted into the confirmation email."""
        from django.core import mail

        from classes.emails import send_registration_confirmation
        from core.models import NotificationPreference

        member_user = UserFactory()
        member = member_user.member  # type: ignore[attr-defined]
        offering = ClassOfferingFactory(instructor=InstructorFactory(user=UserFactory()))
        reg = RegistrationFactory(
            class_offering=offering,
            member=member,
            email=member_user.email,
            status=Registration.Status.CONFIRMED,
        )
        # Opt the member into the confirmation email — the single event still produces
        # exactly one email (the rich shell via email_to), never a second generic one.
        NotificationPreference.objects.create(
            user=member_user, event_key="registration_confirmed", channel="email", enabled=True
        )
        Notification.objects.all().delete()
        mail.outbox.clear()

        send_registration_confirmation(reg)

        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [member_user.email]
        assert offering.title in mail.outbox[0].subject
        assert Notification.objects.filter(trigger="registration_confirmed", user=member_user).count() == 1


# ---------------------------------------------------------------------------
# waitlist_confirmed
# ---------------------------------------------------------------------------


def describe_waitlist_confirmed_notification():
    def it_notifies_member_when_added_to_waitlist(db):
        from classes.emails import send_waitlist_joined_confirmation

        member_user = UserFactory()
        # The ensure_user_has_member signal auto-creates an ACTIVE Member for member_user.
        member = member_user.member  # type: ignore[attr-defined]
        offering = ClassOfferingFactory()
        reg = RegistrationFactory(
            class_offering=offering,
            member=member,
            email=member_user.email,
            status=Registration.Status.WAITLISTED,
        )
        Notification.objects.all().delete()

        # The "Added to the waitlist" bell row now fans out from the single
        # ``waitlist_confirmed`` event emitted by the waitlist email (called by the
        # register view right after the WAITLISTED save), not the model save.
        send_waitlist_joined_confirmation(reg)

        assert Notification.objects.filter(
            trigger="waitlist_confirmed",
            user=member_user,
        ).exists()


# ---------------------------------------------------------------------------
# refund_issued
# ---------------------------------------------------------------------------


def describe_refund_issued_notification():
    def it_notifies_member_when_refund_is_issued(db, django_capture_on_commit_callbacks):
        # The bell row now rides the PaymentRefund succeeded transition
        # (billing.refunds), not the Registration.save() REFUNDED transition.
        from unittest.mock import patch

        member_user = UserFactory()
        # The ensure_user_has_member signal auto-creates an ACTIVE Member for member_user.
        member = member_user.member  # type: ignore[attr-defined]
        offering = ClassOfferingFactory()
        reg = RegistrationFactory(
            class_offering=offering,
            member=member,
            email=member_user.email,
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=4000,
            stripe_payment_id="pi_notif_refund",
        )
        Notification.objects.all().delete()

        with patch("billing.stripe_utils.create_refund") as mock_create:
            mock_create.return_value = {"id": "re_notif_1", "status": "succeeded", "amount": 4000}
            with django_capture_on_commit_callbacks(execute=True):
                reg.issue_refund()

        assert Notification.objects.filter(
            trigger="refund_issued",
            user=member_user,
        ).exists()


# ---------------------------------------------------------------------------
# waitlist_spot_available
# ---------------------------------------------------------------------------


def describe_waitlist_spot_available_notification():
    def it_notifies_waitlisted_member_when_spot_opens(db):
        member_user = UserFactory()
        # The ensure_user_has_member signal auto-creates an ACTIVE Member for member_user.
        member = member_user.member  # type: ignore[attr-defined]
        offering = ClassOfferingFactory(capacity=1, status=ClassOffering.Status.PUBLISHED)
        # Fill the one spot with a confirmed reg
        confirmed_reg = RegistrationFactory(
            class_offering=offering,
            status=Registration.Status.CONFIRMED,
        )
        # Add waitlisted member
        RegistrationFactory(
            class_offering=offering,
            member=member,
            email=member_user.email,
            status=Registration.Status.WAITLISTED,
        )
        Notification.objects.all().delete()

        # Cancel the confirmed reg — should promote the waitlisted member
        confirmed_reg.cancel()

        assert Notification.objects.filter(
            trigger="waitlist_spot_available",
            user=member_user,
        ).exists()


# ---------------------------------------------------------------------------
# class_cancelled — broadcast to all active members
# ---------------------------------------------------------------------------


def describe_class_cancelled_notification():
    def it_dispatches_to_active_members_when_class_is_cancelled(db):
        recipient = _active_member_user()
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        Notification.objects.all().delete()

        offering.cancel(None, "The kiln broke.")

        assert Notification.objects.filter(
            trigger="class_cancelled",
            user=recipient,
        ).exists()


# ---------------------------------------------------------------------------
# instructor_new_registration — via wired dispatch inline after email call
# ---------------------------------------------------------------------------


def describe_instructor_new_registration_notification():
    def it_notifies_instructor_when_registration_confirmed_via_webhook(db):
        """handle_checkout_session_completed dispatches instructor_new_registration."""
        instructor_user = UserFactory()
        instructor = InstructorFactory(user=instructor_user)
        offering = ClassOfferingFactory(instructor=instructor, status=ClassOffering.Status.PUBLISHED)
        reg = RegistrationFactory(
            class_offering=offering,
            status=Registration.Status.PENDING,
            stripe_session_id="cs_test_notif",
            amount_paid_cents=5000,
        )
        Notification.objects.all().delete()

        event = {
            "data": {
                "object": {
                    "id": "cs_test_notif",
                    "payment_status": "paid",
                    "payment_intent": "pi_test_notif",
                    "amount_total": 5000,
                    "metadata": {
                        "kind": "class_registration",
                        "registration_id": str(reg.pk),
                    },
                }
            }
        }
        handle_checkout_session_completed(event)

        assert Notification.objects.filter(
            trigger="instructor_new_registration",
            user=instructor_user,
        ).exists()


# ---------------------------------------------------------------------------
# class_reminder: sent by the daily reminders (class_reminder_occurrences)
# ---------------------------------------------------------------------------


def describe_class_reminder_notification():
    def it_creates_a_notification_for_the_registrant(db, settings):
        settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()

        member_user = UserFactory()
        # The ensure_user_has_member signal auto-creates an ACTIVE Member for member_user.
        member = member_user.member  # type: ignore[attr-defined]

        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        start = timezone.now() + timedelta(hours=24, minutes=1)
        ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        RegistrationFactory(
            class_offering=offering,
            member=member,
            email=member_user.email,
            status=Registration.Status.CONFIRMED,
        )
        Notification.objects.all().delete()

        now = timezone.now()
        for occurrence in class_reminder_occurrences(now, now + timedelta(hours=1)):
            occurrence.fire()

        assert Notification.objects.filter(trigger="class_reminder", user=member_user).exists()

    def it_states_the_class_time_in_pacific_time_in_the_subject(db):
        # 2:30 PM Pacific on Jan 2, 2027 is 22:30 UTC; the subject once printed the UTC clock.
        from zoneinfo import ZoneInfo

        from classes.emails import build_class_reminder_occurrence
        from core.events.registry import Channel

        start = timezone.datetime(2027, 1, 2, 14, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, title="Making Connections")
        session = ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
        registration = RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        session.refresh_from_db()

        occurrence = build_class_reminder_occurrence(registration, session, hours_before=24)

        assert occurrence.messages[Channel.EMAIL].title == "Reminder: Making Connections — Sat Jan 2 at 2:30 PM"
