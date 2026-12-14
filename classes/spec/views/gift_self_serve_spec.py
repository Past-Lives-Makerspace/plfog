"""A gifted seat's pages (#1490 part 6): the recipient's page shows no money, the buyer is never sent to it."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from billing.models import BillingSettings
from classes.factories import ClassOfferingFactory, ClassSessionFactory, InstructorFactory, RegistrationFactory
from classes.models import ClassOffering, Registration, RegistrationGift

pytestmark = pytest.mark.django_db

_CHECKOUT = "billing.stripe_utils.create_class_checkout_session"


@pytest.fixture
def offering(db: Any) -> ClassOffering:
    offering: ClassOffering = ClassOfferingFactory(
        title="Wheel Throwing Basics",
        instructor=InstructorFactory(),
        status=ClassOffering.Status.PUBLISHED,
        price_cents=8500,
        capacity=4,
    )
    starts = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=3))
    return offering


def _gift(offering: ClassOffering, **row: Any) -> Registration:
    fields: dict[str, Any] = {
        "class_offering": offering,
        "first_name": "Sam",
        "last_name": "Okafor",
        "email": "sam.okafor@example.com",
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 8500,
        "stripe_payment_id": "pi_gift_page",
    }
    fields.update(row)
    registration: Registration = RegistrationFactory(**fields)
    RegistrationGift.objects.create(
        registration=registration, buyer_first_name="Tamsin", buyer_last_name="Lee", buyer_email="tamsin@example.com"
    )
    return Registration.objects.get(pk=registration.pk)


def _detail(body: str) -> str:
    """The page's card, from its body to the end of the cancel form."""
    return body[body.index('class="detail-body"') : body.index("</form>", body.index("data-self-cancel-form")) + 7]


def describe_the_recipients_page():
    def it_says_who_gave_it_and_who_gets_a_refund_with_no_amount(offering, client):
        registration = _gift(offering)
        detail = _detail(client.get(registration.manage_path).content.decode())
        assert "a gift from Tamsin Lee" in detail
        assert "With 48 hours' notice or more, the class is refunded to Tamsin.</div>" in detail
        assert "With 48 hours\\' notice or more, the class is refunded to Tamsin." in detail
        assert "$" not in detail and "paid" not in detail

    def it_still_shows_an_ordinary_registrant_what_they_paid(offering, client):
        registration = RegistrationFactory(
            class_offering=offering,
            status=Registration.Status.CONFIRMED,
            amount_paid_cents=8500,
            stripe_payment_id="pi_plain",
        )
        detail = _detail(client.get(registration.manage_path).content.decode())
        assert "paid $85" in detail and "you'll be refunded $85.00" in detail

    def it_says_the_gift_is_cancelled_and_who_gets_the_refund(offering, client, django_capture_on_commit_callbacks):
        registration = _gift(offering)
        refund = {"id": "re_gift_page", "status": "succeeded", "amount": 8500}
        with patch("billing.stripe_utils.create_refund", return_value=refund):
            with django_capture_on_commit_callbacks(execute=True):
                response = client.post(f"{registration.manage_path}cancel/", follow=True)
        body = response.content.decode()
        assert "This gift is cancelled. Tamsin gets the refund." in body
        assert "refunded $" not in body

    def it_says_only_cancelled_when_a_late_cancel_refunds_nothing(client):
        offering: ClassOffering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, price_cents=8500)
        starts = timezone.now() + timedelta(hours=10)
        ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
        registration = _gift(offering)
        body = client.post(f"{registration.manage_path}cancel/", follow=True).content.decode()
        assert "This gift is cancelled." in body and "gets the refund" not in body


def describe_the_buyers_links():
    def it_sends_a_settled_gifts_pay_link_to_the_class_page(offering, client):
        registration = _gift(offering)
        response = client.get(f"{registration.manage_path}pay/")
        assert response.status_code == 302 and response["Location"] == offering.public_path

    def it_shows_the_pay_page_without_the_recipients_page(offering, client):
        registration = _gift(offering, payment_due_cents=8500, amount_paid_cents=4000)
        body = client.get(f"{registration.manage_path}pay/").content.decode()
        assert "View your registration" not in body

    @patch(_CHECKOUT)
    def it_lands_a_paid_gift_on_the_plain_thank_you(mock_checkout, offering, client):
        mock_checkout.return_value = {
            "id": "cs_gift_balance",
            "url": "https://checkout.stripe.com/c/pay/cs_gift_balance",
        }
        registration = _gift(offering, payment_due_cents=8500, amount_paid_cents=4000)
        client.post(f"{registration.manage_path}pay/")
        success_url = mock_checkout.call_args.kwargs["success_url"]
        assert success_url.endswith(reverse("classes:register_success", kwargs=offering.register_kwargs))
        assert registration.self_serve_token not in success_url
        assert mock_checkout.call_args.kwargs["customer_email"] == "tamsin@example.com"

    @patch(_CHECKOUT)
    def it_keeps_an_ordinary_balance_landing_on_the_registrants_page(mock_checkout, offering, client):
        mock_checkout.return_value = {"id": "cs_balance", "url": "https://checkout.stripe.com/c/pay/cs_balance"}
        registration = RegistrationFactory(
            class_offering=offering, status=Registration.Status.CONFIRMED, payment_due_cents=8500
        )
        client.post(f"{registration.manage_path}pay/")
        assert mock_checkout.call_args.kwargs["success_url"].endswith(registration.manage_path + "?paid=1")

    def it_thanks_the_buyer_for_an_order(offering, client):
        body = client.get(reverse("classes:register_success", kwargs=offering.register_kwargs) + "?order=1")
        assert body.status_code == 200
        text = body.content.decode()
        assert "Your seats are booked" in text and "Everyone you added gets their own email" in text


def describe_an_unfinished_gift():
    @patch(_CHECKOUT)
    def it_never_resumes_for_its_signed_in_recipient(mock_checkout, offering, client):
        settings_obj = BillingSettings.load()
        settings_obj.gift_certificates_enabled = True
        settings_obj.save(update_fields=["gift_certificates_enabled"])
        user = User.objects.create_user(username="sam", email="sam.okafor@example.com")
        EmailAddress.objects.update_or_create(
            user=user, email="sam.okafor@example.com", defaults={"verified": True, "primary": True}
        )
        _gift(offering, status=Registration.Status.PENDING, amount_paid_cents=0, member=user.member)  # type: ignore[attr-defined]
        client.force_login(user)

        body = client.post(
            offering.register_path,
            data={
                "first_name": "Sam",
                "last_name": "Okafor",
                "email": "sam.okafor@example.com",
                "liability_signature": "Sam Okafor",
                "accepts_liability": "on",
            },
        ).content.decode()

        assert "Sam is already signed up for Wheel Throwing Basics." in body
        mock_checkout.assert_not_called()
        assert Registration.objects.count() == 1
