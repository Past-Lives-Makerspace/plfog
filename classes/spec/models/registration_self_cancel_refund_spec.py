"""BDD specs for a registrant's own cancel refunding them 48 hours or more ahead (#1450).

The class FAQ promises "Canceling with 48+ hours' notice: No fee", so an on-time cancel queues
the full refund through the existing refund engine; a late one refunds nothing on its own.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from billing.exceptions import RefundError
from billing.models import PaymentRefund
from classes.exceptions import RegistrationStateError
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering, CmsActivity, Registration
from classes.tasks import SELF_CANCEL_REFUND_REASON, refund_self_cancelled_payment

pytestmark = pytest.mark.django_db

_serial = count(1)


def _stripe_ok(**kwargs: Any) -> dict[str, Any]:
    return {"id": f"re_self_{next(_serial)}", "status": "succeeded", "amount": kwargs["amount_cents"]}


@pytest.fixture
def mock_create() -> Any:
    """Stripe's refund call, answering each refund succeeded."""
    with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as mocked:
        yield mocked


def _class_starting_in(delta: timedelta) -> ClassOffering:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
    starts = timezone.now() + delta
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return offering


def _paid(offering: ClassOffering, **overrides: Any) -> Registration:
    defaults: dict[str, Any] = {
        "class_offering": offering,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 37500,
        "stripe_payment_id": f"pi_self_{next(_serial)}",
    }
    defaults.update(overrides)
    return RegistrationFactory(**defaults)


def describe_self_cancel_refund_cents():
    def it_is_everything_paid_three_days_ahead():
        assert _paid(_class_starting_in(timedelta(days=3))).self_cancel_refund_cents == 37500

    def it_is_everything_paid_at_exactly_48_hours():
        registration = _paid(_class_starting_in(timedelta(hours=48, minutes=1)))
        assert registration.self_cancel_is_late is False
        assert registration.self_cancel_refund_cents == 37500

    def it_is_nothing_inside_48_hours():
        registration = _paid(_class_starting_in(timedelta(hours=47)))
        assert registration.self_cancel_is_late is True
        assert registration.self_cancel_refund_cents == 0

    def it_is_nothing_without_a_stripe_payment_even_when_an_expired_checkout_left_an_amount():
        registration = _paid(_class_starting_in(timedelta(days=3)), stripe_payment_id="")
        assert registration.self_cancel_refund_cents == 0

    def it_is_only_what_is_left_after_a_partial_refund():
        registration = _paid(_class_starting_in(timedelta(days=3)))
        PaymentRefund.objects.create(
            registration=registration, amount_cents=7500, status=PaymentRefund.Status.SUCCEEDED
        )
        assert registration.self_cancel_refund_cents == 30000

    def it_treats_a_class_with_no_dated_session_as_never_late():
        offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
        registration = _paid(offering)
        assert registration.self_cancel_is_late is False
        assert registration.self_cancel_refund_cents == 37500


def describe_cancel_by_registrant():
    def it_cancels_and_refunds_in_full_with_a_receipt_48_hours_or_more_ahead(
        mock_create, django_capture_on_commit_callbacks
    ):
        registration = _paid(_class_starting_in(timedelta(days=3)), email="ontime@example.com")
        mail.outbox.clear()

        with django_capture_on_commit_callbacks(execute=True):
            assert registration.cancel_by_registrant(actor=None) == 37500

        registration.refresh_from_db()
        refund = registration.refunds.get()
        assert refund.status == PaymentRefund.Status.SUCCEEDED
        assert refund.amount_cents == 37500
        assert refund.reason == SELF_CANCEL_REFUND_REASON
        assert registration.status == Registration.Status.REFUNDED
        assert registration.cancellation_reason == SELF_CANCEL_REFUND_REASON
        assert mock_create.call_args.kwargs["payment_intent_id"] == registration.stripe_payment_id
        assert any("ontime@example.com" in m.to for m in mail.outbox)

    def it_queues_the_refund_inside_the_cancels_transaction(mock_create):
        registration = _paid(_class_starting_in(timedelta(days=3)))
        with patch("core.tasks.enqueue_in_transaction") as enqueue:
            registration.cancel_by_registrant(actor=None)
        enqueue.assert_called_once_with(refund_self_cancelled_payment, registration.pk)

    def it_records_on_the_cancel_that_a_refund_was_queued(mock_create):
        registration = _paid(_class_starting_in(timedelta(days=3)))
        with patch("core.tasks.enqueue_in_transaction"):
            registration.cancel_by_registrant(actor=None)
        cancel = CmsActivity.objects.get(kind=CmsActivity.Kind.REGISTRATION_CANCELLED, registration=registration)
        assert cancel.payload == {"reason": "self-serve", "refund_queued": True}

    def it_records_no_refund_on_a_late_cancel(mock_create):
        registration = _paid(_class_starting_in(timedelta(hours=20)))
        registration.cancel_by_registrant(actor=None)
        cancel = CmsActivity.objects.get(kind=CmsActivity.Kind.REGISTRATION_CANCELLED, registration=registration)
        assert cancel.payload == {"reason": "self-serve"}

    def it_cancels_inside_48_hours_and_refunds_nothing(mock_create):
        registration = _paid(_class_starting_in(timedelta(hours=20)))

        assert registration.cancel_by_registrant(actor=None) == 0

        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED
        assert registration.cancellation_reason == "self-serve"
        assert not registration.refunds.exists()
        mock_create.assert_not_called()

    def it_refunds_nothing_on_an_unpaid_signup(mock_create):
        registration = _paid(_class_starting_in(timedelta(days=3)), stripe_payment_id="", amount_paid_cents=0)
        assert registration.cancel_by_registrant(actor=None) == 0
        mock_create.assert_not_called()

    def it_refuses_a_registration_already_cancelled():
        registration = _paid(_class_starting_in(timedelta(days=3)), status=Registration.Status.CANCELLED)
        with pytest.raises(RegistrationStateError, match="already cancelled"):
            registration.cancel_by_registrant(actor=None)


def describe_refund_self_cancelled_payment():
    def it_skips_a_row_staff_restored_before_it_ran(mock_create):
        registration = _paid(_class_starting_in(timedelta(days=3)), status=Registration.Status.CONFIRMED)
        refund_self_cancelled_payment.call(registration.pk)
        mock_create.assert_not_called()
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED
        assert not registration.refunds.exists()

    def it_skips_a_signup_with_nothing_left_to_refund(mock_create):
        registration = _paid(_class_starting_in(timedelta(days=3)), status=Registration.Status.CANCELLED)
        PaymentRefund.objects.create(
            registration=registration, amount_cents=37500, status=PaymentRefund.Status.SUCCEEDED
        )
        refund_self_cancelled_payment.call(registration.pk)
        mock_create.assert_not_called()

    def it_skips_a_signup_with_a_refund_still_pending(mock_create):
        registration = _paid(_class_starting_in(timedelta(days=3)), status=Registration.Status.CANCELLED)
        PaymentRefund.objects.create(registration=registration, amount_cents=100, status=PaymentRefund.Status.PENDING)
        refund_self_cancelled_payment.call(registration.pk)
        mock_create.assert_not_called()

    def it_alerts_on_a_refund_stripe_refuses():
        registration = _paid(_class_starting_in(timedelta(days=3)), status=Registration.Status.CANCELLED)
        failed = PaymentRefund.objects.create(
            registration=registration, amount_cents=37500, status=PaymentRefund.Status.FAILED
        )
        with (
            patch.object(Registration, "issue_refund", side_effect=RefundError("declined")),
            patch("billing.refunds.alert_refund_failed") as alert,
        ):
            refund_self_cancelled_payment.call(registration.pk)
        alert.assert_called_once_with(failed)


def _dates_changed_after_signup(registration: Registration) -> None:
    """The instructor moved the class after this registration was made (#1740)."""
    offering = registration.class_offering
    assert offering.announce_new_dates(["Some earlier date"], actor=None) is True


def _signed_up_after_the_change(registration: Registration) -> None:
    """The class's dates changed an hour before this registration was made (#1740)."""
    ClassOffering.objects.filter(pk=registration.class_offering_id).update(
        dates_changed_at=registration.registered_at - timedelta(hours=1)
    )
    registration.class_offering.refresh_from_db()


def describe_after_the_instructor_changes_the_dates():
    def it_stamps_the_change_on_the_class():
        registration = _paid(_class_starting_in(timedelta(hours=10)))
        _dates_changed_after_signup(registration)
        offering = ClassOffering.objects.get(pk=registration.class_offering_id)
        assert offering.dates_changed_at is not None
        assert registration.dates_changed_since_signup is True

    def it_stamps_nothing_when_the_date_lines_are_the_same():
        offering = _class_starting_in(timedelta(hours=10))
        registration = _paid(offering)
        assert offering.announce_new_dates(offering.date_lines, actor=None) is False
        offering.refresh_from_db()
        assert offering.dates_changed_at is None
        assert registration.dates_changed_since_signup is False
        assert registration.self_cancel_refund_cents == 0

    def it_refunds_in_full_10_hours_before_for_a_signup_made_before_the_change(
        mock_create, django_capture_on_commit_callbacks
    ):
        registration = _paid(_class_starting_in(timedelta(hours=10)))
        _dates_changed_after_signup(registration)
        assert registration.self_cancel_is_late is False

        with django_capture_on_commit_callbacks(execute=True):
            assert registration.cancel_by_registrant(actor=None) == 37500

        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED
        assert registration.refunds.get().amount_cents == 37500

    def it_refunds_nothing_twice_when_the_refund_task_runs_again(mock_create, django_capture_on_commit_callbacks):
        registration = _paid(_class_starting_in(timedelta(hours=10)))
        _dates_changed_after_signup(registration)
        with django_capture_on_commit_callbacks(execute=True):
            registration.cancel_by_registrant(actor=None)
        Registration.objects.filter(pk=registration.pk).update(status=Registration.Status.CANCELLED)

        refund_self_cancelled_payment.call(registration.pk)

        assert mock_create.call_count == 1
        assert registration.refunds.count() == 1

    def it_refunds_nothing_10_hours_before_for_a_signup_made_after_the_change(mock_create):
        registration = _paid(_class_starting_in(timedelta(hours=10)))
        _signed_up_after_the_change(registration)
        assert registration.dates_changed_since_signup is False
        assert registration.self_cancel_is_late is True

        assert registration.cancel_by_registrant(actor=None) == 0

        mock_create.assert_not_called()

    def it_refunds_nothing_once_the_first_new_session_has_started():
        registration = _paid(_class_starting_in(timedelta(minutes=-30)))
        _dates_changed_after_signup(registration)
        assert registration.self_cancel_is_late is True
        assert registration.self_cancel_refund_cents == 0
