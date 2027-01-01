"""Use my credit at class checkout (#1490 part 4a): credit pays first, the card the rest, a covered seat needs no card."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.utils import timezone

from billing.exceptions import CreditChangedError
from billing.models import Credit
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    DiscountCodeFactory,
    InstructorFactory,
    RegistrationFactory,
)
from classes.models import ClassOffering, Registration
from membership.models import Member

pytestmark = pytest.mark.django_db

_CHECKOUT = "billing.stripe_utils.create_class_checkout_session"


@pytest.fixture
def offering(db: Any) -> ClassOffering:
    offering: ClassOffering = ClassOfferingFactory(
        title="Wheel Throwing Basics",
        slug="wheel-throwing-basics",
        category=CategoryFactory(),
        instructor=InstructorFactory(),
        status=ClassOffering.Status.PUBLISHED,
        price_cents=10000,
        capacity=4,
    )
    ClassSessionFactory(
        class_offering=offering,
        starts_at=timezone.now() + timedelta(days=7),
        ends_at=timezone.now() + timedelta(days=7, hours=2),
    )
    return offering


@pytest.fixture
def member(member_user: Any, client: Any) -> Member:
    client.force_login(member_user)
    result: Member = member_user.member
    return result


def _give(member: Member, cents: int) -> None:
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, member=member, kind=Credit.Kind.REDEEMED)


def _post_data(**overrides: str) -> dict[str, str]:
    data = {
        "first_name": "Tamsin",
        "last_name": "Lee",
        "email": "member@example.com",
        "liability_signature": "Tamsin Lee",
        "accepts_liability": "on",
        "use_credit": "on",
        "credit_shown_cents": "4000",
    }
    data.update(overrides)
    return data


def _summary(body: str) -> str:
    return body[body.index('id="reg-price-summary"') : body.index('id="reg-form"')]


def _checkout() -> dict[str, str]:
    return {"id": "cs_credit", "url": "https://checkout.stripe.com/c/pay/cs_credit"}


def describe_the_credit_line():
    def it_takes_a_members_credit_off_and_shows_what_the_card_pays(offering, client, member):
        _give(member, 4000)
        body = client.get(offering.register_path).content.decode()
        summary = _summary(body)
        assert "<b>$40.00 credit</b> will come off" in summary
        assert '<span class="pl-credit-line__amt">&minus;$40.00</span>' in summary
        assert "Your card pays" in summary and '<span class="pl-reg-bill__total">$60.00</span>' in summary
        assert 'name="use_credit"' in summary and "checked" in summary
        assert '<input type="hidden" name="credit_shown_cents" form="reg-form" value="4000">' in summary
        assert 'Next: <span id="reg-submit-label">$60.00</span>' in body

    def it_says_nothing_to_pay_when_credit_covers_the_class(offering, client, member):
        _give(member, 15000)
        body = client.get(offering.register_path).content.decode()
        summary = _summary(body)
        assert "Nothing to pay" in summary and '<span class="pl-reg-bill__total">$0.00</span>' in summary
        assert "$50.00 credit stays on My Tab." in summary
        assert '<span id="reg-submit-text">Confirm Registration</span>' in body
        assert "No card needed: your credit pays for this class." in body

    def it_shows_the_credit_unused_once_the_box_is_unticked(offering, client, member):
        _give(member, 4000)
        body = client.get(offering.register_path, {"email": "member@example.com"}).content.decode()
        summary = _summary(body)
        assert "<b>$40.00 credit</b> not used" in summary
        assert "pl-credit-line__amt" not in summary
        assert '<span class="pl-reg-bill__total">$100.00</span>' in summary

    def it_keeps_the_box_ticked_on_a_refresh_that_carries_it(offering, client, member):
        _give(member, 4000)
        body = client.get(offering.register_path, {"email": "member@example.com", "use_credit": "on"}).content
        assert b"<b>$40.00 credit</b> will come off" in body

    def it_shows_no_line_to_a_member_with_no_credit(offering, client, member):
        body = client.get(offering.register_path).content.decode()
        assert "pl-credit-line" not in body
        assert 'Next: <span id="reg-submit-label">$100</span>' in body

    def it_shows_no_line_to_someone_signed_out(offering, client):
        assert b"pl-credit-line" not in client.get(offering.register_path).content


def describe_paying_with_credit_and_card():
    @patch(_CHECKOUT)
    def it_holds_the_credit_and_sends_only_the_rest_to_stripe(mock_checkout, offering, client, member):
        mock_checkout.return_value = _checkout()
        _give(member, 4000)

        response = client.post(offering.register_path, data=_post_data())

        assert response.status_code == 302 and response.url == _checkout()["url"]
        registration = Registration.objects.get(class_offering=offering)
        assert registration.status == Registration.Status.PENDING
        assert (registration.amount_paid_cents, registration.credit_cents) == (10000, 4000)
        kwargs = mock_checkout.call_args.kwargs
        assert kwargs["amount_cents"] == 6000
        assert kwargs["metadata"]["credit_cents"] == "4000"
        assert kwargs["metadata"]["credit_member_id"] == str(member.pk)
        assert (
            kwargs["idempotency_key"] == f"class-checkout-reg-{registration.pk}-6000-first-visit-{timezone.localdate()}"
        )
        assert Credit.objects.dollar_balance(member) == 0

    @patch(_CHECKOUT)
    def it_never_asks_the_card_for_less_than_fifty_cents(mock_checkout, offering, client, member):
        mock_checkout.return_value = _checkout()
        _give(member, 9980)

        client.post(offering.register_path, data=_post_data(credit_shown_cents="9950"))

        assert mock_checkout.call_args.kwargs["amount_cents"] == 50
        assert Credit.objects.dollar_balance(member) == 30

    @patch(_CHECKOUT)
    def it_charges_the_card_in_full_when_the_box_is_unticked(mock_checkout, offering, client, member):
        mock_checkout.return_value = _checkout()
        _give(member, 4000)
        data = _post_data(credit_shown_cents="0")
        del data["use_credit"]

        client.post(offering.register_path, data=data)

        assert mock_checkout.call_args.kwargs["amount_cents"] == 10000
        assert mock_checkout.call_args.kwargs["metadata"]["credit_cents"] == "0"
        assert Credit.objects.dollar_balance(member) == 4000

    @patch(_CHECKOUT)
    def it_gives_the_credit_back_when_stripe_refuses_a_new_signup(mock_checkout, offering, client, member):
        mock_checkout.side_effect = RuntimeError("stripe down")
        _give(member, 4000)

        with pytest.raises(RuntimeError):
            client.post(offering.register_path, data=_post_data())

        assert not Registration.objects.filter(class_offering=offering).exists()
        assert Credit.objects.dollar_balance(member) == 4000


def describe_credit_covering_the_class():
    @patch(_CHECKOUT)
    def it_confirms_with_no_stripe_step_and_records_the_credit_as_paid(mock_checkout, offering, client, member):
        _give(member, 15000)

        response = client.post(offering.register_path, data=_post_data(credit_shown_cents="10000"))

        mock_checkout.assert_not_called()
        assert "success" in response.url
        registration = Registration.objects.get(class_offering=offering)
        assert registration.status == Registration.Status.CONFIRMED
        assert (registration.amount_paid_cents, registration.credit_cents) == (10000, 10000)
        assert Credit.objects.dollar_balance(member) == 5000


def describe_a_balance_that_moved():
    @patch(_CHECKOUT)
    def it_refuses_and_saves_nothing_when_the_page_showed_other_credit(mock_checkout, offering, client, member):
        _give(member, 2500)

        response = client.post(offering.register_path, data=_post_data())

        assert response.status_code == 200
        assert b"Your credit just changed. Check the total and try again." in response.content
        mock_checkout.assert_not_called()
        assert not Registration.objects.exists()

    @patch(_CHECKOUT)
    def it_backs_out_a_new_signup_when_the_lock_finds_it_moved(mock_checkout, offering, client, member):
        _give(member, 4000)

        with patch("billing.credit_spend.hold_for_registration", side_effect=CreditChangedError):
            response = client.post(offering.register_path, data=_post_data())

        assert response.status_code == 302 and response.url == offering.register_path
        mock_checkout.assert_not_called()
        assert not Registration.objects.exists()


def describe_coming_back_to_an_unfinished_checkout():
    @pytest.fixture
    def pending(offering, client, member) -> Registration:
        _give(member, 4000)
        with patch(_CHECKOUT, return_value=_checkout()):
            client.post(offering.register_path, data=_post_data())
        registration: Registration = Registration.objects.get(class_offering=offering)
        return registration

    def _open(amount_total: int) -> dict[str, Any]:
        return {"payment_status": "unpaid", "status": "open", "amount_total": amount_total, "url": _checkout()["url"]}

    def it_still_shows_the_credit_its_own_hold_took(offering, client, pending):
        body = client.get(offering.register_path).content.decode()
        assert "<b>$40.00 credit</b> will come off" in _summary(body)

    @patch(_CHECKOUT)
    def it_reuses_the_open_page_when_the_card_part_and_the_credit_are_unchanged(
        mock_checkout, offering, client, pending
    ):
        with patch("billing.stripe_utils.retrieve_checkout_session", return_value=_open(6000)):
            response = client.post(offering.register_path, data=_post_data())

        assert response.url == _checkout()["url"]
        mock_checkout.assert_not_called()

    @patch(_CHECKOUT)
    def it_mints_a_new_page_and_gives_the_hold_back_when_the_credit_is_dropped(
        mock_checkout, offering, client, member, pending
    ):
        mock_checkout.return_value = {"id": "cs_again", "url": "https://checkout.stripe.com/c/pay/cs_again"}
        data = _post_data(credit_shown_cents="0")
        del data["use_credit"]
        with (
            patch("billing.stripe_utils.retrieve_checkout_session", return_value=_open(6000)),
            patch("billing.stripe_utils.expire_checkout_session") as expire,
        ):
            client.post(offering.register_path, data=data)

        expire.assert_called_once()
        assert mock_checkout.call_args.kwargs["amount_cents"] == 10000
        assert mock_checkout.call_args.kwargs["idempotency_key"].endswith(
            f"-10000-cs_credit-visit-{timezone.localdate()}"
        )
        pending.refresh_from_db()
        assert pending.credit_cents == 0
        assert Credit.objects.dollar_balance(member) == 4000


def describe_claiming_a_waitlist_seat_with_credit():
    @pytest.fixture
    def waiting(offering, member) -> Registration:
        _give(member, 4000)
        registration: Registration = RegistrationFactory(
            class_offering=offering, email="member@example.com", status=Registration.Status.WAITLISTED
        )
        return registration

    def _claim_url(offering: ClassOffering, waiting: Registration) -> str:
        return f"{offering.register_path}?waitlist_token={waiting.self_serve_token}"

    @patch(_CHECKOUT)
    def it_gives_the_credit_back_when_stripe_refuses_the_claim(mock_checkout, offering, client, member, waiting):
        mock_checkout.side_effect = RuntimeError("stripe down")

        with pytest.raises(RuntimeError):
            client.post(_claim_url(offering, waiting), data=_post_data())

        waiting.refresh_from_db()
        assert (waiting.status, waiting.credit_cents) == (Registration.Status.WAITLISTED, 0)
        assert Credit.objects.dollar_balance(member) == 4000

    @patch(_CHECKOUT)
    def it_puts_the_claimant_back_on_the_waitlist_when_the_credit_changed(
        mock_checkout, offering, client, member, waiting
    ):
        with patch("billing.credit_spend.hold_for_registration", side_effect=CreditChangedError):
            response = client.post(_claim_url(offering, waiting), data=_post_data())

        assert response.status_code == 302
        mock_checkout.assert_not_called()
        waiting.refresh_from_db()
        assert waiting.status == Registration.Status.WAITLISTED


def describe_a_code_typed_on_coming_back():
    @patch(_CHECKOUT)
    def it_records_and_counts_the_code_when_credit_then_covers_the_class(mock_checkout, offering, client, member):
        mock_checkout.return_value = _checkout()
        _give(member, 8000)
        client.post(offering.register_path, data=_post_data(credit_shown_cents="8000"))
        code = DiscountCodeFactory(code="HALF", discount_pct=50, use_count=0)
        open_session = {"payment_status": "unpaid", "status": "open", "amount_total": 2000, "url": _checkout()["url"]}

        with (
            patch("billing.stripe_utils.retrieve_checkout_session", return_value=open_session),
            patch("billing.stripe_utils.expire_checkout_session"),
        ):
            client.post(offering.register_path, data=_post_data(credit_shown_cents="5000", discount_code="HALF"))

        registration = Registration.objects.get(class_offering=offering)
        assert registration.status == Registration.Status.CONFIRMED
        assert registration.discount_code == code
        code.refresh_from_db()
        assert code.use_count == 1
        assert Credit.objects.dollar_balance(member) == 3000
