"""This is a gift on Register (#1490 part 6): the recipient takes the seat, the buyer pays and signs for them."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from django.utils.html import escape

from billing.models import BillingSettings, Credit
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
)
from classes.forms import GIFT_TO_SELF_REFUSAL
from classes.models import ClassOffering, Registration, RegistrationGift, Waiver
from classes.views import GIFT_CHECKOUT_UNREACHABLE, GIFT_CLASS_FULL
from core.models import UserProfile
from membership.models import Member

pytestmark = pytest.mark.django_db

_CHECKOUT = "billing.stripe_utils.create_class_checkout_session"
_RETRIEVE = "billing.stripe_utils.retrieve_checkout_session"


@pytest.fixture
def selling(db: Any) -> None:
    settings_obj = BillingSettings.load()
    settings_obj.gift_certificates_enabled = True
    settings_obj.save(update_fields=["gift_certificates_enabled"])


@pytest.fixture
def offering(db: Any) -> ClassOffering:
    offering: ClassOffering = ClassOfferingFactory(
        title="Wheel Throwing Basics",
        slug="wheel-throwing-basics",
        category=CategoryFactory(),
        instructor=InstructorFactory(),
        status=ClassOffering.Status.PUBLISHED,
        price_cents=8500,
        capacity=4,
    )
    ClassSessionFactory(
        class_offering=offering,
        starts_at=timezone.now() + timedelta(days=7),
        ends_at=timezone.now() + timedelta(days=7, hours=3),
    )
    return offering


def _checkout() -> dict[str, str]:
    return {"id": "cs_gift_class", "url": "https://checkout.stripe.com/c/pay/cs_gift_class"}


def _gift_data(**overrides: str) -> dict[str, str]:
    data = {
        "is_gift": "on",
        "gift_first_name": "Sam",
        "gift_last_name": "Okafor",
        "gift_email": "sam.okafor@example.com",
        "gift_message": "Saw this and thought of you. Make me a mug?",
        "first_name": "Tamsin",
        "last_name": "Lee",
        "email": "tamsin.lee@example.com",
        "phone": "503-555-0100",
        "pronouns": "she/her",
        "prior_experience": "Some hand building",
        "liability_signature": "Tamsin Lee",
        "accepts_liability": "on",
    }
    data.update(overrides)
    return data


def _verified_member(email: str, username: str) -> Member:
    user = User.objects.create_user(username=username, email=email)
    EmailAddress.objects.update_or_create(user=user, email=email, defaults={"verified": True, "primary": True})
    member: Member = user.member  # type: ignore[attr-defined]
    return member


def describe_the_gift_box():
    def it_is_not_offered_while_the_gift_certificates_switch_is_off(offering, client):
        assert b"data-gift-box" not in client.get(offering.register_path).content

    @patch(_CHECKOUT)
    def it_ignores_a_gift_posted_while_the_switch_is_off(mock_checkout, offering, client):
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data())
        registration = Registration.objects.get()
        assert registration.email == "tamsin.lee@example.com"
        assert not registration.is_gift

    def it_offers_this_is_a_gift_with_the_recipients_fields(selling, offering, client):
        body = client.get(offering.register_path).content.decode()
        assert "data-gift-box" in body and "<strong>This is a gift</strong>" in body
        assert "Sign someone else up. They get the class emails; you get the receipt." in body
        for label in ("Their first name", "Their last name", "Their email", "A note for them (optional)"):
            assert label in body
        assert "Your details, for the receipt" in body
        assert 'x-text="behalf()"' in body and 'x-model="gift"' in body

    def it_is_not_offered_on_a_waitlist_signup(selling, offering, client):
        body = client.get(offering.register_path + "?waitlist=1").content.decode()
        assert "data-gift-box" not in body

    def it_redraws_ticked_with_the_recipient_when_the_form_comes_back(selling, offering, client):
        body = client.post(offering.register_path, data=_gift_data(gift_last_name="")).content.decode()
        assert "gift: true" in body and "giftFirst: 'Sam'" in body
        assert "Enter their last name." in body


def describe_a_gift():
    @patch(_CHECKOUT)
    def it_records_the_recipient_as_the_attendee_and_the_buyer_as_the_payer(mock_checkout, selling, offering, client):
        mock_checkout.return_value = _checkout()

        response = client.post(offering.register_path, data=_gift_data())

        assert response.status_code == 302
        registration = Registration.objects.get()
        assert (registration.first_name, registration.last_name, registration.email) == (
            "Sam",
            "Okafor",
            "sam.okafor@example.com",
        )
        # What only the person taking the class can answer was not asked; nothing subscribes them or makes an account.
        assert (registration.phone, registration.pronouns, registration.prior_experience) == ("", "", "")
        assert registration.wants_newsletter is False and registration.create_account is False
        gift = registration.gift
        assert (gift.buyer_name, gift.buyer_email, gift.buyer_phone) == (
            "Tamsin Lee",
            "tamsin.lee@example.com",
            "503-555-0100",
        )
        assert gift.message == "Saw this and thought of you. Make me a mug?" and gift.buyer_member is None
        assert registration.payer_email == "tamsin.lee@example.com"
        assert mock_checkout.call_args.kwargs["customer_email"] == "tamsin.lee@example.com"

    @patch(_CHECKOUT)
    def it_records_the_buyer_signing_the_waiver_for_the_recipient(mock_checkout, selling, offering, client):
        mock_checkout.return_value = _checkout()
        offering.requires_model_release = True
        offering.save(update_fields=["requires_model_release"])

        client.post(
            offering.register_path,
            data=_gift_data(model_release_signature="Tamsin Lee", accepts_model_release="on"),
        )

        waivers = Waiver.objects.filter(registration=Registration.objects.get())
        assert {(w.kind, w.signature_text, w.signed_for) for w in waivers} == {
            (Waiver.Kind.LIABILITY, "Tamsin Lee", "Sam Okafor"),
            (Waiver.Kind.MODEL_RELEASE, "Tamsin Lee", "Sam Okafor"),
        }

    @patch(_CHECKOUT)
    def it_signs_nobody_else_on_an_ordinary_signup(mock_checkout, selling, offering, client):
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data(is_gift=""))
        registration = Registration.objects.get()
        assert registration.email == "tamsin.lee@example.com" and not registration.is_gift
        assert Waiver.objects.get(registration=registration).signed_for == ""

    def it_links_a_member_recipient_and_spends_the_signed_in_buyers_credit(selling, offering, client):
        buyer = _verified_member("tamsin.lee@example.com", "tamsin")
        recipient = _verified_member("sam.okafor@example.com", "sam")
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=8500, member=buyer, kind=Credit.Kind.REDEEMED)
        client.force_login(buyer.user)

        with patch.object(UserProfile, "cache_from_registration") as mock_cache:
            response = client.post(offering.register_path, data=_gift_data(use_credit="on", credit_shown_cents="8500"))

        assert response.status_code == 302
        registration = Registration.objects.get()
        assert registration.status == Registration.Status.CONFIRMED
        assert registration.member == recipient and registration.gift.buyer_member == buyer
        assert registration.payer_member == buyer and registration.payer_member_id == buyer.pk
        assert Credit.objects.dollar_balance(buyer) == 0
        assert Credit.objects.held_by(registration).get().member == buyer
        # The buyer's profile learns nothing about the recipient.
        mock_cache.assert_not_called()


def describe_refusals():
    @patch(_CHECKOUT)
    def it_refuses_a_gift_to_someone_already_registered(mock_checkout, selling, offering, client):
        RegistrationFactory(
            class_offering=offering, email="sam.okafor@example.com", status=Registration.Status.CONFIRMED
        )

        body = client.post(offering.register_path, data=_gift_data()).content.decode()

        assert "Sam is already signed up for Wheel Throwing Basics, so it can&#x27;t be given to them." in body
        assert Registration.objects.count() == 1 and not RegistrationGift.objects.exists()
        mock_checkout.assert_not_called()

    @patch(_RETRIEVE)
    @patch(_CHECKOUT)
    def it_takes_the_buyer_back_into_their_own_unfinished_gift(mock_checkout, mock_retrieve, selling, offering, client):
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data())
        mock_retrieve.return_value = {
            "payment_status": "unpaid",
            "status": "open",
            "amount_total": 8500,
            "url": "https://checkout.stripe.com/c/pay/cs_gift_class",
        }

        response = client.post(offering.register_path, data=_gift_data())

        assert response.status_code == 302 and response["Location"] == "https://checkout.stripe.com/c/pay/cs_gift_class"
        assert Registration.objects.count() == 1

    @patch(_RETRIEVE)
    @patch(_CHECKOUT)
    def it_resumes_a_signed_in_buyers_unpaid_gift_on_another_device(
        mock_checkout, mock_retrieve, selling, offering, client, mailoutbox
    ):
        buyer = _verified_member("tamsin.lee@example.com", "tamsin")
        client.force_login(buyer.user)
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data())
        mailoutbox.clear()
        mock_retrieve.return_value = {
            "payment_status": "unpaid",
            "status": "open",
            "amount_total": 8500,
            "url": "https://checkout.stripe.com/c/pay/cs_gift_class",
        }
        other_device = Client()
        other_device.force_login(buyer.user)

        response = other_device.post(offering.register_path, data=_gift_data())

        assert response.status_code == 302 and response["Location"] == "https://checkout.stripe.com/c/pay/cs_gift_class"
        assert mailoutbox == []
        assert Registration.objects.count() == 1

    @patch(_RETRIEVE)
    @patch(_CHECKOUT)
    def it_lands_a_resumed_gift_stripe_already_took_on_the_gifted_thank_you(
        mock_checkout, mock_retrieve, selling, offering, client
    ):
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data())
        mock_retrieve.return_value = {"payment_status": "paid", "status": "complete", "amount_total": 8500, "url": ""}

        response = client.post(offering.register_path, data=_gift_data())

        assert response.status_code == 302 and response["Location"].endswith("/success/?gift=1")
        assert Registration.objects.get().self_serve_token not in response["Location"]
        assert mock_checkout.call_args.kwargs["success_url"].endswith("/success/?gift=1")

    @patch(_CHECKOUT)
    def it_never_takes_the_buyer_to_the_recipients_page_without_the_gift_box(mock_checkout, selling, offering, client):
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data())
        Registration.objects.update(status=Registration.Status.CONFIRMED)

        data = _gift_data(is_gift="", first_name="Sam", last_name="Okafor", email="sam.okafor@example.com")
        response = client.post(offering.register_path, data=data)

        assert response.status_code == 200
        assert "Sam is already signed up for Wheel Throwing Basics." in response.content.decode()
        assert Registration.objects.count() == 1

    @patch(_RETRIEVE)
    @patch(_CHECKOUT)
    def it_keeps_the_buyer_off_the_recipients_page_when_stripe_cannot_be_reached(
        mock_checkout, mock_retrieve, selling, offering, client
    ):
        mock_checkout.return_value = _checkout()
        client.post(offering.register_path, data=_gift_data())
        mock_retrieve.side_effect = RuntimeError("Stripe is down")

        response = client.post(offering.register_path, data=_gift_data(), follow=True)

        assert response.redirect_chain[-1][0] == offering.register_path
        assert escape(GIFT_CHECKOUT_UNREACHABLE) in response.content.decode()

    @patch(_CHECKOUT)
    def it_refuses_a_gift_another_browser_started(mock_checkout, selling, offering, client):
        RegistrationFactory(class_offering=offering, email="sam.okafor@example.com", status=Registration.Status.PENDING)
        body = client.post(offering.register_path, data=_gift_data()).content.decode()
        assert "so it can&#x27;t be given to them." in body
        mock_checkout.assert_not_called()

    @patch(_CHECKOUT)
    def it_refuses_the_loser_of_a_race_to_the_same_recipient(mock_checkout, selling, offering, client):
        winner = RegistrationFactory(class_offering=offering, email="sam.okafor@example.com")
        with (
            patch.object(ClassOffering, "live_registration_for_email", side_effect=[None, winner]),
            patch("classes.views._save_registration", return_value=(winner, False)),
        ):
            body = client.post(offering.register_path, data=_gift_data()).content.decode()
        assert "so it can&#x27;t be given to them." in body
        mock_checkout.assert_not_called()

    def it_refuses_a_gift_to_the_buyers_own_email(selling, offering, client):
        body = client.post(
            offering.register_path, data=_gift_data(gift_email="Tamsin.Lee@example.com")
        ).content.decode()
        assert GIFT_TO_SELF_REFUSAL in body
        assert not Registration.objects.exists()

    def it_asks_for_the_recipients_name_and_email(selling, offering, client):
        data = _gift_data(gift_first_name="", gift_last_name="", gift_email="")
        body = client.post(offering.register_path, data=data).content.decode()
        assert "Enter their first name." in body and "Enter their last name." in body
        assert "Enter their email, so we can send them the class." in body
        assert not Registration.objects.exists()

    def it_refuses_a_malformed_recipient_email_once(selling, offering, client):
        body = client.post(offering.register_path, data=_gift_data(gift_email="not-an-email")).content.decode()
        assert "Enter a valid email address." in body
        assert "Enter their email, so we can send them the class." not in body

    def it_turns_a_gift_away_when_the_class_filled_after_the_page_was_drawn(selling, offering, client):
        offering.capacity = 1
        offering.save(update_fields=["capacity"])
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)

        response = client.post(offering.register_path, data=_gift_data(), follow=True)

        assert escape(GIFT_CLASS_FULL) in response.content.decode()
        assert Registration.objects.count() == 1
