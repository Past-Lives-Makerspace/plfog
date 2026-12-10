"""A class checkout paid partly with a gift code (#1490 part 4c): the webhook settles the code's part from the code."""

from __future__ import annotations

from typing import Any

import pytest
from django.utils import timezone

from billing.credit_spend import hold_for_registration
from billing.models import Credit, GiftCertificate
from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import EXPIRED_HOLD_CANCEL_REASON, ClassOffering, Registration
from classes.webhook_handlers import apply_paid_class_session

pytestmark = pytest.mark.django_db


@pytest.fixture
def certificate() -> GiftCertificate:
    certificate = GiftCertificate.objects.create(
        amount_cents=5000,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code="PL-7KQ4-M2XD",
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


@pytest.fixture
def held(certificate: GiftCertificate) -> Registration:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, price_cents=10000)
    registration: Registration = RegistrationFactory(
        class_offering=offering,
        status=Registration.Status.PENDING,
        amount_paid_cents=10000,
        stripe_session_id="cs_gift",
        email="sam@example.com",
    )
    hold_for_registration(
        registration, None, price_cents=10000, shown_cents=0, certificate=certificate, code_shown_cents=5000
    )
    return registration


def _session(certificate: GiftCertificate) -> dict[str, Any]:
    return {
        "id": "cs_gift",
        "payment_status": "paid",
        "payment_intent": "pi_gift",
        "amount_total": 5000,
        "metadata": {
            "kind": "class_registration",
            "credit_cents": "0",
            "gift_cents": "5000",
            "gift_certificate_id": str(certificate.pk),
        },
    }


def describe_the_payment_webhook():
    def it_records_the_whole_price_with_the_codes_part_beside_the_card(held, certificate):
        assert apply_paid_class_session(held.pk, _session(certificate)) == "confirmed"

        held.refresh_from_db()
        assert (held.status, held.amount_paid_cents, held.credit_cents) == (Registration.Status.CONFIRMED, 10000, 5000)
        assert Credit.objects.code_balance(certificate) == 0

    def it_takes_the_code_again_when_the_hold_was_released_before_the_payment_landed(held, certificate):
        held.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        assert Credit.objects.code_balance(certificate) == 5000

        apply_paid_class_session(held.pk, _session(certificate))

        held.refresh_from_db()
        assert (held.amount_paid_cents, held.credit_cents, held.payment_due_cents) == (10000, 5000, 0)
        assert Credit.objects.code_balance(certificate) == 0

    def it_leaves_what_the_code_no_longer_holds_owed(held, certificate):
        held.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-3000, certificate=certificate, kind=Credit.Kind.SPENT)

        apply_paid_class_session(held.pk, _session(certificate))

        held.refresh_from_db()
        assert (held.amount_paid_cents, held.credit_cents, held.balance_due_cents) == (7000, 2000, 3000)
