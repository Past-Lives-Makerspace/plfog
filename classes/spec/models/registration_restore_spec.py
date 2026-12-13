"""BDD specs for staff putting a cancelled or refunded registration back in its class (#1450).

A paid signup with nothing refunded comes back with its payment as it was. Money refunded, or
never paid, makes staff choose: a payment link (seat held with the price due) or no charge.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from billing.models import PaymentRefund
from classes.exceptions import RegistrationStateError
from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import (
    ClassOffering,
    ClassSettings,
    CmsActivity,
    Registration,
    RegistrationAnswer,
    RegistrationQuestion,
    Waiver,
)

pytestmark = pytest.mark.django_db

_serial = count(1)
RestoreCharge = Registration.RestoreCharge
SUBSCRIBE = "classes.services.mailchimp_subscribe.subscribe_registration"


def _class(capacity: int = 6, starts_in: timedelta = timedelta(days=5), **overrides: Any) -> ClassOffering:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, capacity=capacity, **overrides)
    starts = timezone.now() + starts_in
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return offering


def _cancelled(offering: ClassOffering, **overrides: Any) -> Registration:
    defaults: dict[str, Any] = {
        "class_offering": offering,
        "status": Registration.Status.CANCELLED,
        "first_name": "Rae",
        "email": f"rae-{next(_serial)}@example.com",
        "cancelled_at": timezone.now(),
        # A staff cancel: an on-time self-serve one owes a refund, which refuses a Restore.
        "cancellation_reason": "Removed by staff",
    }
    defaults.update(overrides)
    return RegistrationFactory(**defaults)


def _paid_cancelled(offering: ClassOffering, **overrides: Any) -> Registration:
    overrides.setdefault("amount_paid_cents", 37500)
    overrides.setdefault("stripe_payment_id", f"pi_restore_{next(_serial)}")
    return _cancelled(offering, **overrides)


def _refunded(offering: ClassOffering, amount_cents: int = 37500, **overrides: Any) -> Registration:
    overrides.setdefault("status", Registration.Status.REFUNDED)
    registration = _paid_cancelled(offering, **overrides)
    PaymentRefund.objects.create(
        registration=registration, amount_cents=amount_cents, status=PaymentRefund.Status.SUCCEEDED
    )
    return registration


def _restored_activity(registration: Registration) -> CmsActivity:
    return CmsActivity.objects.get(kind=CmsActivity.Kind.REGISTRATION_RESTORED, registration=registration)


@pytest.fixture
def staff():
    return UserFactory(username=f"staff-{next(_serial)}")


@pytest.fixture(autouse=True)
def subscribe():
    with patch(SUBSCRIBE) as mocked:
        yield mocked


def describe_restore_price_cents():
    def it_is_zero_for_a_stripe_payment_nothing_refunded():
        registration = _paid_cancelled(_class())
        assert registration.restore_price_cents == 0
        assert registration.restore_needs_charge_choice is False

    def it_is_the_refunded_amount_after_a_refund():
        registration = _refunded(_class(), amount_cents=12500)
        assert registration.restore_price_cents == 12500
        assert registration.restore_needs_charge_choice is True

    def it_is_the_checkout_quote_on_an_expired_checkout():
        registration = _cancelled(_class(), amount_paid_cents=6500, stripe_payment_id="")
        assert registration.restore_price_cents == 6500

    def it_is_the_promoted_price_on_a_promoted_seat_that_never_paid():
        registration = _cancelled(_class(), payment_due_cents=8000, amount_paid_cents=0)
        assert registration.restore_price_cents == 8000

    def it_is_zero_for_a_balance_marked_paid_by_hand():
        registration = _cancelled(_class(), payment_due_cents=8000, amount_paid_cents=8000)
        assert registration.restore_price_cents == 0

    def it_is_zero_on_a_free_signup():
        assert _cancelled(_class(), amount_paid_cents=0).restore_price_cents == 0


def describe_restore_refusal():
    def it_allows_a_cancelled_signup_on_a_bookable_class():
        assert _cancelled(_class()).restore_refusal == ""

    def it_refuses_a_live_signup():
        registration = _cancelled(_class(), status=Registration.Status.CONFIRMED)
        assert "Only a cancelled or refunded" in registration.restore_refusal

    def it_refuses_an_eventbrite_ticket():
        registration = _cancelled(_class(), source=Registration.Source.EVENTBRITE)
        assert registration.can_offer_restore is False
        assert "Only a cancelled or refunded" in registration.restore_refusal

    def it_refuses_when_the_class_is_cancelled():
        offering = _class()
        registration = _cancelled(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.CANCELLED)
        registration.refresh_from_db()
        assert registration.restore_refusal == "This class is cancelled."

    def it_refuses_when_the_class_has_started():
        registration = _cancelled(_class(starts_in=-timedelta(hours=1)))
        assert registration.restore_refusal == "This class has already started."

    def it_refuses_a_flexible_class_whose_window_has_ended():
        offering = _class()
        registration = _cancelled(offering)
        with (
            patch.object(ClassOffering, "is_flexible", True),
            patch.object(ClassOffering, "flexible_window_ended", True),
        ):
            assert registration.restore_refusal == "This class has already started."

    def it_refuses_when_no_seat_is_left():
        offering = _class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        registration = _cancelled(offering)
        assert registration.restore_refusal == "This class has no seat left."

    def it_refuses_when_the_email_already_holds_a_live_signup():
        offering = _class()
        registration = _cancelled(offering, email="twice@example.com")
        RegistrationFactory(class_offering=offering, email="twice@example.com", status=Registration.Status.CONFIRMED)
        assert registration.restore_refusal == "Rae already has a signup for this class."

    def describe_when_a_refund_is_in_flight():
        on_its_way = "A refund for this signup is still on its way. Restore once it has gone through."

        def it_refuses_while_a_refund_is_pending_at_stripe():
            registration = _paid_cancelled(_class())
            PaymentRefund.objects.create(
                registration=registration, amount_cents=37500, status=PaymentRefund.Status.PENDING
            )
            assert registration.restore_refusal == on_its_way

        def it_refuses_while_a_refund_has_failed():
            registration = _paid_cancelled(_class())
            PaymentRefund.objects.create(
                registration=registration, amount_cents=37500, status=PaymentRefund.Status.FAILED
            )
            assert (
                registration.restore_refusal == "A refund for this signup failed. Retry or settle it before restoring."
            )

        def _self_cancelled(offering: ClassOffering) -> Registration:
            """A paid signup its registrant cancelled from their page; any refund task it queued has not run."""
            registration = _paid_cancelled(
                offering, status=Registration.Status.CONFIRMED, cancelled_at=None, cancellation_reason=""
            )
            with patch("core.tasks.enqueue_in_transaction"):
                registration.cancel_by_registrant(actor=None)
            return registration

        def it_refuses_while_a_queued_self_cancel_refund_has_not_run():
            registration = _self_cancelled(_class(starts_in=timedelta(days=5)))
            assert registration.self_cancel_refund_owed is True
            assert registration.restore_refusal == on_its_way

        def it_restores_a_self_serve_cancel_made_before_the_record_existed(staff):
            registration = _paid_cancelled(_class(), cancellation_reason="self-serve", cancelled_at=timezone.now())
            assert registration.self_cancel_refund_owed is False
            assert registration.restore_refusal == ""

            registration.restore(actor=staff)

            assert registration.status == Registration.Status.CONFIRMED
            assert registration.amount_paid_cents == 37500
            assert _restored_activity(registration).payload == {"charge": "kept"}

        def it_owes_nothing_after_a_late_self_cancel_is_rescheduled():
            offering = _class(starts_in=timedelta(hours=30))
            registration = _self_cancelled(offering)
            later = timezone.now() + timedelta(days=10)
            offering.sessions.update(starts_at=later, ends_at=later + timedelta(hours=2))

            assert registration.self_cancel_refund_owed is False
            assert registration.restore_refusal == ""

        def it_stops_owing_once_the_task_has_made_its_refund_row():
            registration = _self_cancelled(_class())
            PaymentRefund.objects.create(
                registration=registration, amount_cents=37500, status=PaymentRefund.Status.PENDING
            )
            assert registration.self_cancel_refund_owed is False
            assert registration.restore_refusal == on_its_way

        def it_stops_owing_once_the_row_is_no_longer_cancelled():
            registration = _self_cancelled(_class())
            Registration.objects.filter(pk=registration.pk).update(status=Registration.Status.REFUNDED)
            registration.refresh_from_db()
            assert registration.self_cancel_refund_owed is False

        def it_reads_only_the_latest_cancel():
            registration = _self_cancelled(_class())
            PaymentRefund.objects.create(
                registration=registration, amount_cents=10000, status=PaymentRefund.Status.SUCCEEDED
            )
            Registration.objects.filter(pk=registration.pk).update(status=Registration.Status.CONFIRMED)
            registration.refresh_from_db()
            registration.cancel(reason="Removed by staff")
            assert registration.self_cancel_refund_owed is False

    def describe_when_the_waitlist_was_offered_the_seat():
        offered = "Someone on the waitlist was offered this spot. Restore once their time to claim it has passed."

        def _notified(offering: ClassOffering, hours_ago: float) -> Registration:
            return RegistrationFactory(
                class_offering=offering,
                status=Registration.Status.WAITLISTED,
                waitlist_notified_at=timezone.now() - timedelta(hours=hours_ago),
            )

        def it_refuses_while_open_claims_cover_the_free_seats():
            offering = _class(capacity=2)
            RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
            _notified(offering, hours_ago=1)
            registration = _paid_cancelled(offering, cancellation_reason="staff")
            assert registration.restore_refusal == offered

        def it_allows_when_there_are_more_free_seats_than_open_claims():
            offering = _class(capacity=3)
            _notified(offering, hours_ago=1)
            registration = _paid_cancelled(offering, cancellation_reason="staff")
            assert registration.restore_refusal == ""

        def it_allows_once_the_claim_window_has_passed():
            settings = ClassSettings.load()
            settings.waitlist_claim_window_hours = 24
            settings.save()
            offering = _class(capacity=1)
            _notified(offering, hours_ago=30)
            registration = _paid_cancelled(offering, cancellation_reason="staff")
            assert offering.outstanding_waitlist_claims() == 0
            assert registration.restore_refusal == ""

        def it_ignores_a_waitlister_never_notified():
            offering = _class(capacity=1)
            RegistrationFactory(class_offering=offering, status=Registration.Status.WAITLISTED)
            registration = _paid_cancelled(offering, cancellation_reason="staff")
            assert registration.restore_refusal == ""


def describe_restore():
    def describe_when_the_stripe_payment_stands():
        def it_confirms_with_the_payment_unchanged(staff):
            registration = _paid_cancelled(_class())
            payment_id = registration.stripe_payment_id

            seat = registration.restore(actor=staff)

            assert seat.pk == registration.pk
            assert registration.status == Registration.Status.CONFIRMED
            assert registration.amount_paid_cents == 37500
            assert registration.stripe_payment_id == payment_id
            assert registration.balance_due_cents == 0
            assert registration.cancelled_at is None
            assert registration.cancellation_reason == ""

        def it_ignores_a_charge_choice_it_does_not_need(staff):
            registration = _paid_cancelled(_class())
            registration.restore(actor=staff, charge=RestoreCharge.NO_CHARGE)
            assert registration.amount_paid_cents == 37500
            assert _restored_activity(registration).payload == {"charge": "kept"}

        def it_logs_one_restore_activity_naming_the_staff_member(staff):
            registration = _paid_cancelled(_class())
            registration.restore(actor=staff)
            activity = _restored_activity(registration)
            assert activity.actor == staff
            assert activity.payload == {"charge": "kept"}
            assert not CmsActivity.objects.filter(
                kind=CmsActivity.Kind.REGISTRATION_CONFIRMED, registration=registration
            ).exists()

        def it_emails_the_confirmation_again_even_after_the_first_one(staff):
            from classes.emails import send_registration_confirmation

            registration = _paid_cancelled(_class(), email="again@example.com")
            send_registration_confirmation(registration)
            mail.outbox.clear()

            registration.restore(actor=staff)

            assert [m.subject for m in mail.outbox if "again@example.com" in m.to] == [
                f"You're confirmed for {registration.class_offering.title}"
            ]

        def it_resubscribes_like_a_new_confirm(staff, subscribe):
            registration = _paid_cancelled(_class())
            registration.restore(actor=staff)
            subscribe.assert_called_once()
            assert subscribe.call_args.args[0].pk == registration.pk

        def it_keeps_the_restore_when_mailchimp_fails(staff, subscribe):
            subscribe.side_effect = RuntimeError("mailchimp down")
            registration = _paid_cancelled(_class())
            registration.restore(actor=staff)
            assert registration.status == Registration.Status.CONFIRMED

    def describe_when_a_choice_is_needed():
        def it_refuses_without_a_choice(staff):
            registration = _refunded(_class())
            with pytest.raises(RegistrationStateError, match="Choose Send payment link"):
                registration.restore(actor=staff)
            registration.refresh_from_db()
            assert registration.status == Registration.Status.REFUNDED

        def it_refuses_what_restore_refusal_refuses(staff):
            registration = _paid_cancelled(_class(starts_in=-timedelta(hours=1)))
            with pytest.raises(RegistrationStateError, match="already started"):
                registration.restore(actor=staff)

    def describe_never_paid_with_a_payment_link():
        def it_holds_the_seat_with_the_quote_due_and_sends_the_link_only(staff):
            registration = _cancelled(
                _class(),
                amount_paid_cents=6500,
                stripe_payment_id="",
                stripe_session_id="cs_old",
                email="np@example.com",
            )
            mail.outbox.clear()

            seat = registration.restore(actor=staff, charge=RestoreCharge.PAYMENT_LINK)

            assert seat.pk == registration.pk
            assert registration.status == Registration.Status.CONFIRMED
            assert registration.amount_paid_cents == 0
            assert registration.payment_due_cents == 6500
            assert registration.balance_due_cents == 6500
            assert registration.stripe_session_id == ""
            assert registration.payment_link_sent_at is not None
            subjects = [m.subject for m in mail.outbox if "np@example.com" in m.to]
            assert subjects == [f"You're in! Complete your payment for {registration.class_offering.title}"]
            assert _restored_activity(registration).payload == {"charge": "payment_link"}

    def describe_never_paid_with_no_charge():
        def it_confirms_free_and_emails_the_confirmation(staff):
            registration = _cancelled(_class(), amount_paid_cents=6500, stripe_payment_id="", email="free@example.com")
            mail.outbox.clear()

            registration.restore(actor=staff, charge=RestoreCharge.NO_CHARGE)

            assert registration.status == Registration.Status.CONFIRMED
            assert registration.amount_paid_cents == 0
            assert registration.payment_due_cents == 0
            assert registration.balance_due_cents == 0
            subjects = [m.subject for m in mail.outbox if "free@example.com" in m.to]
            assert subjects == [f"You're confirmed for {registration.class_offering.title}"]
            assert _restored_activity(registration).payload == {"charge": "no_charge"}

    def describe_refunded_with_no_charge():
        def it_confirms_this_row_with_its_ledger_untouched(staff):
            registration = _refunded(_class())

            seat = registration.restore(actor=staff, charge=RestoreCharge.NO_CHARGE)

            assert seat.pk == registration.pk
            assert registration.status == Registration.Status.CONFIRMED
            assert registration.amount_paid_cents == 37500
            assert registration.amount_refunded_cents == 37500
            assert registration.refundable_cents == 0
            assert _restored_activity(registration).payload == {"charge": "no_charge"}

    def describe_refunded_with_a_payment_link():
        def it_makes_a_fresh_confirmed_row_owing_the_refunded_amount(staff):
            offering = _class()
            registration = _refunded(offering, amount_cents=37500, email="back@example.com", phone="503-555-0100")
            mail.outbox.clear()

            seat = registration.restore(actor=staff, charge=RestoreCharge.PAYMENT_LINK)

            assert seat.pk != registration.pk
            assert seat.status == Registration.Status.CONFIRMED
            assert seat.email == "back@example.com"
            assert seat.phone == "503-555-0100"
            assert seat.payment_due_cents == 37500
            assert seat.amount_paid_cents == 0
            assert seat.balance_due_cents == 37500
            assert seat.stripe_payment_id == ""
            assert not seat.refunds.exists()
            assert seat.self_serve_token != registration.self_serve_token
            registration.refresh_from_db()
            assert registration.status == Registration.Status.REFUNDED
            subjects = [m.subject for m in mail.outbox if "back@example.com" in m.to]
            assert subjects == [f"You're in! Complete your payment for {offering.title}"]
            assert _restored_activity(seat).payload == {"charge": "payment_link", "restored_from": registration.pk}
            assert not CmsActivity.objects.filter(
                kind=CmsActivity.Kind.REGISTRATION_CREATED, registration=seat
            ).exists()

        def it_copies_the_answers_and_waivers_keeping_when_they_signed(staff):
            registration = _refunded(_class())
            question = RegistrationQuestion.objects.create(prompt="Any allergies?")
            RegistrationAnswer.objects.create(
                registration=registration, question=question, answer_text="Pollen", carried_over=True
            )
            waiver = Waiver.objects.create(
                registration=registration,
                kind=Waiver.Kind.values[0],
                waiver_text="I accept the risks.",
                signature_text="Rae Test",
            )
            signed = timezone.now() - timedelta(days=9)
            Waiver.objects.filter(pk=waiver.pk).update(signed_at=signed)

            seat = registration.restore(actor=staff, charge=RestoreCharge.PAYMENT_LINK)

            assert list(seat.custom_answers.values_list("question_id", "answer_text", "carried_over")) == [
                (question.pk, "Pollen", True)
            ]
            copy = seat.waivers.get()
            assert (copy.kind, copy.signature_text, copy.signed_at) == (waiver.kind, "Rae Test", signed)

    def describe_when_two_restores_race():
        def it_turns_the_seat_collision_into_a_sentence(staff):
            offering = _class()
            registration = _paid_cancelled(offering, email="race@example.com")
            with patch.object(Registration, "restore_refusal", ""):
                RegistrationFactory(
                    class_offering=offering, email="race@example.com", status=Registration.Status.CONFIRMED
                )
                with pytest.raises(RegistrationStateError, match="Rae already has a signup"):
                    registration.restore(actor=staff)

        def it_turns_a_fresh_row_collision_into_a_sentence(staff):
            offering = _class()
            registration = _refunded(offering, email="race2@example.com")
            with patch.object(Registration, "restore_refusal", ""):
                RegistrationFactory(
                    class_offering=offering, email="race2@example.com", status=Registration.Status.CONFIRMED
                )
                with pytest.raises(RegistrationStateError, match="Rae already has a signup"):
                    registration.restore(actor=staff, charge=RestoreCharge.PAYMENT_LINK)
