"""BDD specs for a group order's edges (#1671, #1703): a dashboard refund of the order, a blank Who's Coming? row, a gift and the waitlist.

A refund made in the Stripe dashboard names the charge, not a seat, so it is split across the order's
seats by what each can still refund. A blank seat row is a form error, never a server error. Gift a
Class leaves alone a seat just offered to someone on the waitlist.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.utils import timezone

from billing.models import PaymentRefund
from classes.exceptions import GiftRefusedError
from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.forms import GiftClassForm
from classes.models import ClassOffering, Registration
from classes.webhook_handlers import handle_charge_refunded, handle_checkout_session_completed, handle_refund_updated
from membership.models import AdminCapability, Member
from tests.classes.seat_orders import CHECKOUT, JORDAN, SAM, checkout_session, order, paid_class, paid_event, seats_on

pytestmark = pytest.mark.django_db

Status = Registration.Status


def _paid_order(*rows: Any) -> tuple[ClassOffering, list[Registration]]:
    seats_on()
    offering = paid_class()
    with patch(CHECKOUT, return_value=checkout_session()) as mock_checkout:
        Client().post(offering.register_path, order(*rows))
    handle_checkout_session_completed(paid_event(mock_checkout))
    return offering, list(offering.registrations.order_by("pk"))


def _refunded(refunds: list[tuple[str, int, str]], *, total: int | None = None) -> dict[str, Any]:
    return {
        "data": {
            "object": {
                "payment_intent": "pi_order",
                "amount_refunded": total if total is not None else sum(amount for _, amount, _ in refunds),
                "refunds": {
                    "data": [{"id": rid, "amount": amount, "status": status} for rid, amount, status in refunds]
                },
            }
        }
    }


def _seat_refunds(seat: Registration) -> list[tuple[str, int, str]]:
    return [(r.stripe_refund_id, r.amount_cents, r.status) for r in seat.refunds.order_by("pk")]


def _billing_approver() -> Member:
    member: Member = UserFactory(username="billing@example.com", email="billing@example.com").member  # type: ignore[attr-defined]
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def describe_a_dashboard_refund_of_a_group_order():
    def it_splits_a_whole_order_refund_across_every_seat(django_capture_on_commit_callbacks: Any):
        _offering, (me, jordan, sam) = _paid_order("me", JORDAN, SAM)

        with django_capture_on_commit_callbacks(execute=True):
            handle_charge_refunded(_refunded([("re_all", 13500, "succeeded")]))

        for seat in (me, jordan, sam):
            seat.refresh_from_db()
            assert seat.status == Status.REFUNDED
            assert _seat_refunds(seat) == [(f"re_all:{seat.pk}", 4500, PaymentRefund.Status.SUCCEEDED)]

    def it_splits_a_part_refund_oldest_seat_first_and_refunds_only_a_seat_with_nothing_left(
        django_capture_on_commit_callbacks: Any,
    ):
        _offering, (me, jordan) = _paid_order("me", JORDAN)

        with django_capture_on_commit_callbacks(execute=True):
            handle_charge_refunded(_refunded([("re_part", 6000, "succeeded")]))

        me.refresh_from_db()
        jordan.refresh_from_db()
        assert (me.status, _seat_refunds(me)) == (Status.REFUNDED, [(f"re_part:{me.pk}", 4500, "succeeded")])
        assert (jordan.status, _seat_refunds(jordan)) == (
            Status.CONFIRMED,
            [(f"re_part:{jordan.pk}", 1500, "succeeded")],
        )

    def it_records_a_redelivered_refund_once(django_capture_on_commit_callbacks: Any):
        _offering, seats = _paid_order("me", JORDAN)
        event = _refunded([("re_twice", 9000, "pending")])

        handle_charge_refunded(event)
        with django_capture_on_commit_callbacks(execute=True):
            handle_charge_refunded(_refunded([("re_twice", 9000, "succeeded")]))

        assert PaymentRefund.objects.filter(stripe_refund_id__startswith="re_twice").count() == 2
        for seat in seats:
            seat.refresh_from_db()
            assert seat.status == Status.REFUNDED

    def it_leaves_a_refund_issued_from_one_seat_on_that_seat(django_capture_on_commit_callbacks: Any):
        _offering, (me, jordan) = _paid_order("me", JORDAN)
        PaymentRefund.objects.create(
            registration=jordan,
            stripe_refund_id="re_app",
            amount_cents=4500,
            status=PaymentRefund.Status.PENDING,
            source=PaymentRefund.Source.IN_APP,
        )

        with django_capture_on_commit_callbacks(execute=True):
            handle_charge_refunded(_refunded([("re_dash", 4500, "succeeded"), ("re_app", 4500, "succeeded")]))

        me.refresh_from_db()
        jordan.refresh_from_db()
        assert _seat_refunds(me) == [(f"re_dash:{me.pk}", 4500, "succeeded")]
        assert _seat_refunds(jordan) == [("re_app", 4500, "succeeded")]
        assert (me.status, jordan.status) == (Status.REFUNDED, Status.REFUNDED)

    def it_alerts_billing_and_records_nothing_when_the_seats_hold_less_than_the_refund():
        _billing_approver()
        _offering, (me, jordan) = _paid_order("me", JORDAN)
        mail.outbox.clear()

        handle_charge_refunded(_refunded([("re_big", 9500, "succeeded")]))

        assert not PaymentRefund.objects.exists()
        for seat in (me, jordan):
            seat.refresh_from_db()
            assert seat.status == Status.CONFIRMED
        [alert] = [m for m in mail.outbox if m.subject.startswith("Refund needs a decision:")]
        assert alert.to == ["billing@example.com"]
        assert "$95.00" in alert.body
        assert "Stripe refund: re_big" in alert.body
        assert "Kristen Alvarez" in alert.body and "Jordan Reyes" in alert.body

    def it_fails_every_seats_share_when_stripe_fails_the_refund(django_capture_on_commit_callbacks: Any):
        _offering, seats = _paid_order("me", JORDAN)
        handle_charge_refunded(_refunded([("re_fail", 9000, "pending")]))

        with django_capture_on_commit_callbacks(execute=True):
            handle_refund_updated({"data": {"object": {"id": "re_fail", "status": "failed", "failure_reason": "lost"}}})

        assert set(PaymentRefund.objects.values_list("status", flat=True)) == {PaymentRefund.Status.FAILED}
        assert PaymentRefund.objects.count() == 2

    def it_still_skips_a_refund_update_with_no_id():
        handle_refund_updated({"data": {"object": {"status": "failed"}}})
        assert not PaymentRefund.objects.exists()


def describe_a_blank_who_is_coming_row():
    def it_redraws_the_form_with_the_row_asking_for_a_name(client: Any):
        seats_on()
        offering = paid_class()
        data = order("me", JORDAN)
        data["seat-TOTAL_FORMS"] = "3"  # the third row was posted with nothing in it

        with patch(CHECKOUT, return_value=checkout_session()) as mock_checkout:
            response = client.post(offering.register_path, data)

        assert response.status_code == 200
        assert not mock_checkout.called
        assert not offering.registrations.exists()
        state = response.context["form"].seats_state()
        assert state["rows"][2]["kind"] == "other"
        assert state["rows"][2]["errors"]["first_name"]


def _teacher() -> Member:
    user = UserFactory(username="ana@example.com", email="ana@example.com")
    return InstructorFactory(user=user, full_legal_name="Ana Ruiz", instructor_slug="ana")


def _live(instructor: Member, *, capacity: int) -> ClassOffering:
    offering: ClassOffering = ClassOfferingFactory(
        title="Wheel Throwing Basics", instructor=instructor, capacity=capacity, status=ClassOffering.Status.PUBLISHED
    )
    start = timezone.now() + timedelta(days=5)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def _offered_a_seat(offering: ClassOffering, *, hours_ago: int = 1) -> Registration:
    registration: Registration = RegistrationFactory(
        class_offering=offering,
        status=Status.WAITLISTED,
        waitlist_notified_at=timezone.now() - timedelta(hours=hours_ago),
    )
    return registration


def describe_gift_a_class_and_the_waitlist():
    def it_leaves_out_a_class_whose_open_seat_was_offered_to_the_waitlist():
        offering = _live(_teacher(), capacity=2)
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        _offered_a_seat(offering)

        assert not ClassOffering.objects.giftable().exists()

    def it_refuses_a_gift_of_that_seat_as_filled():
        offering = _live(_teacher(), capacity=2)
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        _offered_a_seat(offering)

        with pytest.raises(GiftRefusedError, match="just filled up"):
            offering.gift_seat("rosa@example.com", giver=offering.instructor)

    def it_gives_the_seat_once_the_time_to_claim_it_has_passed():
        offering = _live(_teacher(), capacity=2)
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        _offered_a_seat(offering, hours_ago=24 * 30)

        assert list(ClassOffering.objects.giftable()) == [offering]
        assert offering.gift_seat("rosa@example.com", giver=offering.instructor).status == Status.CONFIRMED

    def it_counts_the_offered_seat_out_of_the_pickers_seats_left():
        teacher = _teacher()
        offering = _live(teacher, capacity=3)
        _offered_a_seat(offering)

        form = GiftClassForm(giver=teacher, sees_every_class=False)
        label = form.fields["offering"].label_from_instance(form.fields["offering"].queryset.get(pk=offering.pk))

        assert label.endswith("2 seats left")
