"""A class signup paid with two card charges keeps both and refunds both (#1583)."""

from __future__ import annotations

from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from billing.exceptions import InvalidRefundAmountError, RefundError
from billing.models import Credit, PaymentRefund
from billing.refunds import issue_refund, retry_refund
from classes.factories import RegistrationFactory
from classes.models import CmsActivity, Registration
from classes.webhook_handlers import handle_charge_refunded, handle_checkout_session_completed

pytestmark = pytest.mark.django_db

_serial = count(1)


def _stripe_ok(**kwargs: Any) -> dict[str, Any]:
    return {"id": f"re_two_{next(_serial)}", "status": "succeeded", "amount": kwargs["amount_cents"]}


@pytest.fixture
def mock_create() -> Any:
    """Stripe's refund call, answering each refund succeeded."""
    with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as mocked:
        yield mocked


def _calls(mocked: Any) -> list[tuple[str, int]]:
    return [(c.kwargs["payment_intent_id"], c.kwargs["amount_cents"]) for c in mocked.call_args_list]


def _link_event(registration: Registration, *, payment_intent: str = "pi_link", amount: int = 6000) -> dict:
    return {
        "data": {
            "object": {
                "id": f"cs_link_{next(_serial)}",
                "payment_status": "paid",
                "payment_intent": payment_intent,
                "amount_total": amount,
                "metadata": {"kind": "class_payment_link", "registration_id": str(registration.pk)},
            }
        }
    }


def _part_paid(*, card: int = 4000, credit: int = 0, due: int = 10000) -> Registration:
    """A confirmed signup whose checkout card paid ``card`` (and credit ``credit``) of ``due``: a balance is owed."""
    registration: Registration = RegistrationFactory(
        status=Registration.Status.CONFIRMED,
        amount_paid_cents=card + credit,
        credit_cents=credit,
        payment_due_cents=due,
        stripe_payment_id="pi_first",
        confirmed_at=timezone.now(),
        email="payer@example.com",
    )
    return registration


def _paid_twice() -> Registration:
    """$40 by card at checkout, then $60 through a Payment Link."""
    registration = _part_paid()
    handle_checkout_session_completed(_link_event(registration))
    registration.refresh_from_db()
    return registration


def describe_a_payment_link_after_a_card_charge():
    def it_keeps_the_first_charge_and_records_the_link_beside_it():
        registration = _paid_twice()

        assert registration.amount_paid_cents == 10000
        assert registration.stripe_payment_id == "pi_first"
        assert (registration.balance_payment_id, registration.balance_paid_cents) == ("pi_link", 6000)
        assert registration.card_charges_left() == [("pi_link", 6000), ("pi_first", 4000)]

    def it_takes_a_redelivery_of_the_link_once():
        registration = _paid_twice()

        handle_checkout_session_completed(_link_event(registration))

        registration.refresh_from_db()
        assert (registration.amount_paid_cents, registration.balance_paid_cents) == (10000, 6000)

    def it_records_a_link_on_a_signup_no_card_paid_as_its_one_charge():
        registration = _part_paid()
        Registration.objects.filter(pk=registration.pk).update(stripe_payment_id="", amount_paid_cents=0)

        handle_checkout_session_completed(_link_event(registration, amount=10000))

        registration.refresh_from_db()
        assert (registration.stripe_payment_id, registration.balance_payment_id) == ("pi_link", "")
        assert registration.card_charges_left() == [("pi_link", 10000)]

    def it_keeps_both_charge_ids_when_a_settled_signup_gets_a_session_with_no_payment_intent():
        registration = _paid_twice()
        event = _link_event(registration)
        event["data"]["object"]["payment_intent"] = None

        handle_checkout_session_completed(event)

        registration.refresh_from_db()
        assert (registration.stripe_payment_id, registration.balance_payment_id) == ("pi_first", "pi_link")
        assert CmsActivity.objects.filter(kind=CmsActivity.Kind.DUPLICATE_PAYMENT, registration=registration).exists()


def describe_refunding_both_charges():
    def it_refunds_both_in_full_newest_first_and_frees_the_seat(mock_create, django_capture_on_commit_callbacks):
        registration = _paid_twice()

        with django_capture_on_commit_callbacks(execute=True):
            issue_refund(registration)

        assert _calls(mock_create) == [("pi_link", 6000), ("pi_first", 4000)]
        rows = list(registration.refunds.order_by("pk").values_list("payment_intent_id", "amount_cents", "status"))
        assert rows == [("pi_link", 6000, "succeeded"), ("pi_first", 4000, "succeeded")]
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED
        assert registration.refundable_here_cents == 0

    def it_sends_one_receipt_per_charge(mock_create, mailoutbox, django_capture_on_commit_callbacks):
        registration = _paid_twice()
        mailoutbox.clear()

        with django_capture_on_commit_callbacks(execute=True):
            issue_refund(registration)

        receipts = [m for m in mailoutbox if "payer@example.com" in m.to]
        assert len(receipts) == 2

    def it_takes_a_partial_refund_from_the_newest_charge_alone_while_it_holds_enough(mock_create):
        registration = _paid_twice()

        issue_refund(registration, amount_cents=2500)

        assert _calls(mock_create) == [("pi_link", 2500)]
        assert registration.refunds.get().payment_intent_id == "pi_link"

    def it_never_asks_one_charge_for_more_than_it_holds(mock_create):
        registration = _paid_twice()
        issue_refund(registration, amount_cents=2500)

        issue_refund(Registration.objects.get(pk=registration.pk), amount_cents=5000)

        assert _calls(mock_create) == [("pi_link", 2500), ("pi_link", 3500), ("pi_first", 1500)]
        fresh = Registration.objects.get(pk=registration.pk)
        assert fresh.card_charges_left() == [("pi_link", 0), ("pi_first", 2500)]
        assert fresh.card_left_cents == 2500

    def it_puts_the_credit_on_the_first_row_and_splits_only_the_card_part(mock_create):
        member = User.objects.create_user(username="two_charge_payer").member
        registration = _part_paid(card=3000, credit=2000)
        Registration.objects.filter(pk=registration.pk).update(member=member)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=2000, member=member, kind=Credit.Kind.REDEEMED)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-2000, member=member, kind=Credit.Kind.SPENT, registration=registration
        )
        handle_checkout_session_completed(_link_event(registration, amount=5000))
        registration.refresh_from_db()

        issue_refund(registration)

        assert _calls(mock_create) == [("pi_link", 5000), ("pi_first", 3000)]
        rows = list(
            registration.refunds.order_by("pk").values_list("payment_intent_id", "amount_cents", "credit_cents")
        )
        assert rows == [("pi_link", 7000, 2000), ("pi_first", 3000, 0)]

    def it_names_its_one_charge_on_a_signup_paid_once(mock_create):
        registration = _part_paid(due=4000)

        issue_refund(registration)

        assert _calls(mock_create) == [("pi_first", 4000)]
        assert registration.refunds.get().payment_intent_id == "pi_first"

    def it_returns_the_row_stripe_is_still_settling():
        registration = _paid_twice()
        answers = iter(["pending", "succeeded"])

        def answer(**kwargs: Any) -> dict[str, Any]:
            return {"id": f"re_two_{next(_serial)}", "status": next(answers), "amount": kwargs["amount_cents"]}

        with patch("billing.stripe_utils.create_refund", side_effect=answer):
            refund = issue_refund(registration)

        assert (refund.payment_intent_id, refund.status) == ("pi_link", PaymentRefund.Status.PENDING)


def describe_a_refused_charge():
    def it_stops_at_the_refusal_and_retries_against_the_same_charge():
        registration = _paid_twice()

        with patch("billing.stripe_utils.create_refund", side_effect=stripe.CardError("declined", None, "card")):
            with pytest.raises(RefundError):
                issue_refund(registration)

        failed = registration.refunds.get()
        assert (failed.payment_intent_id, failed.amount_cents, failed.status) == ("pi_link", 6000, "failed")
        assert Registration.objects.get(pk=registration.pk).card_charges_left() == [
            ("pi_link", 6000),
            ("pi_first", 4000),
        ]

        with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as mocked:
            retry_refund(failed)

        assert _calls(mocked) == [("pi_link", 6000)]

    def it_says_what_already_went_back_when_the_older_charge_is_refused():
        registration = _paid_twice()
        answers = iter([None, stripe.CardError("declined", None, "card")])

        def answer(**kwargs: Any) -> dict[str, Any]:
            refusal = next(answers)
            if refusal is not None:
                raise refusal
            return _stripe_ok(**kwargs)

        with patch("billing.stripe_utils.create_refund", side_effect=answer):
            with pytest.raises(RefundError, match=r"^\$60\.00 went back; the older card charge was refused: declined"):
                issue_refund(registration)

        rows = list(registration.refunds.order_by("pk").values_list("payment_intent_id", "status"))
        assert rows == [("pi_link", "succeeded"), ("pi_first", "failed")]


def describe_a_stripe_dashboard_refund_on_the_second_charge():
    def it_finds_the_signup_and_records_which_charge_it_took_from(django_capture_on_commit_callbacks):
        registration = _paid_twice()
        event = {
            "data": {
                "object": {
                    "payment_intent": "pi_link",
                    "refunds": {"data": [{"id": "re_dash_link", "amount": 6000, "status": "succeeded"}]},
                }
            }
        }

        with django_capture_on_commit_callbacks(execute=True):
            handle_charge_refunded(event)

        refund = registration.refunds.get()
        assert (refund.payment_intent_id, refund.source) == ("pi_link", PaymentRefund.Source.STRIPE_DASHBOARD)
        assert Registration.objects.get(pk=registration.pk).card_charges_left() == [("pi_link", 0), ("pi_first", 4000)]


def describe_card_refund_parts():
    def it_refuses_more_than_the_charges_hold():
        registration = _paid_twice()

        with pytest.raises(InvalidRefundAmountError):
            registration.card_refund_parts(10001)

    def it_leaves_money_paid_by_hand_off_the_first_charge():
        registration = _paid_twice()
        registration.hand_paid_cents = 1000

        assert registration.card_charges_left() == [("pi_link", 6000), ("pi_first", 3000)]


def describe_the_refund_modal():
    def it_refunds_both_charges_in_full(admin_user, client, mock_create):
        registration = _paid_twice()
        client.force_login(admin_user)

        response = client.post(
            reverse("classes:admin_registration_refund", args=[registration.pk]),
            {"amount": "100.00", "reason": "", "send_back": "how_paid"},
        )

        assert response.status_code == 204
        assert _calls(mock_create) == [("pi_link", 6000), ("pi_first", 4000)]
