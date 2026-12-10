"""A gift code typed at class checkout (#1490 part 4c): it pays first, from the code, for anyone, while the switch is on."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone

from billing.exceptions import GiftCodeTriesExceededError
from billing.gift_certificates import MISS_HOURLY_LIMIT, find_code
from billing.models import BillingSettings, Credit, GiftCertificate
from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, InstructorFactory
from classes.models import ClassOffering, Registration, RegistrationQuestion
from membership.models import Member

pytestmark = pytest.mark.django_db

_CHECKOUT = "billing.stripe_utils.create_class_checkout_session"
_MISS = "That code did not work. Check it against the gift email and try again."


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    cache.clear()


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
        price_cents=10000,
        capacity=4,
    )
    ClassSessionFactory(
        class_offering=offering,
        starts_at=timezone.now() + timedelta(days=7),
        ends_at=timezone.now() + timedelta(days=7, hours=2),
    )
    return offering


def _code(cents: int = 5000, code: str = "PL-7KQ4-M2XD") -> GiftCertificate:
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=code,
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _apply(client: Any, offering: ClassOffering, typed: str, **extra: Any) -> str:
    """The Apply press: the summary refresh carrying the typed code."""
    query = {"email": "sam.okafor@example.com", "gift_code": typed}
    return str(client.get(offering.register_path, query, **extra).content.decode())


def _summary(body: str) -> str:
    return body[body.index('id="reg-price-summary"') : body.index('id="reg-form"')]


def _post_data(**overrides: str) -> dict[str, str]:
    data = {
        "first_name": "Sam",
        "last_name": "Okafor",
        "email": "sam.okafor@example.com",
        "liability_signature": "Sam Okafor",
        "accepts_liability": "on",
        "gift_code": "PL-7KQ4-M2XD",
        "gift_shown_cents": "5000",
    }
    data.update(overrides)
    return data


def describe_the_gift_certificates_switch():
    def it_shows_no_gift_code_link_while_it_is_off(offering, client):
        _code()
        assert b"Have a gift code?" not in client.get(offering.register_path).content
        assert b"gift code</b> will come off" not in _apply(client, offering, "PL-7KQ4-M2XD").encode()

    @patch(_CHECKOUT)
    def it_spends_nothing_from_a_code_posted_while_it_is_off(mock_checkout, offering, client):
        mock_checkout.return_value = {"id": "cs_gift", "url": "https://checkout.stripe.com/c/pay/cs_gift"}
        certificate = _code()

        client.post(offering.register_path, data=_post_data(gift_shown_cents="0"))

        assert mock_checkout.call_args.kwargs["amount_cents"] == 10000
        assert Credit.objects.code_balance(certificate) == 5000

    def it_offers_have_a_gift_code_to_a_guest_while_it_is_on(selling, offering, client):
        summary = _summary(client.get(offering.register_path).content.decode())
        assert "Have a gift code?" in summary
        assert "Your card pays" in summary and '<span class="pl-reg-bill__total">$100.00</span>' in summary
        assert """hx-vals='{"gift_open": "1"}'""" in summary and 'name="gift_code" type="text"' not in summary

    def it_opens_the_code_field_when_have_a_gift_code_is_pressed(selling, offering, client):
        query = {"email": "sam.okafor@example.com", "gift_open": "1"}
        summary = _summary(client.get(offering.register_path, query).content.decode())
        assert "Have a gift code?" not in summary and "Gift certificate code" in summary
        assert 'name="gift_code" type="text"' in summary and "autofocus" in summary
        assert "It is in the gift email. Capitals and dashes do not matter." in summary


def describe_applying_a_code():
    def it_takes_the_code_off_and_says_it_is_used_up(selling, offering, client):
        _code(5000)
        body = _apply(client, offering, "pl 7kq4 m2xd")
        summary = _summary(body)
        assert "<b>$50.00 gift code</b> will come off" in summary
        assert '<span class="pl-credit-line__code">PL-7KQ4-M2XD</span>' in summary and "Remove code" in summary
        assert '<span class="pl-reg-bill__total">$50.00</span>' in summary
        assert "The code is used up by this class." in summary
        assert '<input type="hidden" name="gift_code" form="reg-form" value="PL-7KQ4-M2XD">' in summary
        assert '<input type="hidden" name="gift_shown_cents" form="reg-form" value="5000">' in summary
        assert 'Next: <span id="reg-submit-label">$50.00</span>' in body

    def it_says_nothing_to_pay_and_what_stays_on_a_code_that_covers_the_class(selling, offering, client):
        _code(15000)
        body = _apply(client, offering, "PL-7KQ4-M2XD")
        summary = _summary(body)
        assert "Nothing to pay" in summary and '<span class="pl-reg-bill__total">$0.00</span>' in summary
        assert "$50.00 stays on the code for next time." in summary
        assert '<span id="reg-submit-text">Confirm Registration</span>' in body
        assert "No card needed: your gift code pays for this class." in body

    def it_refreshes_only_the_price_summary_so_the_form_is_not_redrawn(selling, offering, client):
        _code()
        entry = _summary(client.get(offering.register_path).content.decode())
        applied = _summary(_apply(client, offering, "PL-7KQ4-M2XD"))
        for part in (entry, applied):
            assert 'hx-target="#reg-price-summary"' in part and 'hx-select="#reg-price-summary"' in part

    def it_keeps_the_page_markup_whole_in_every_state(selling, offering, client):
        _code()
        bodies = [
            client.get(offering.register_path).content.decode(),
            client.get(offering.register_path, {"email": "sam.okafor@example.com", "gift_open": "1"}).content.decode(),
            _apply(client, offering, "PL-7KQ4-M2XD"),
            _apply(client, offering, "PL-AAAA-BBBB"),
        ]
        for body in bodies:
            assert body.count("<div") == body.count("</div>")

    def it_never_redraws_the_questions_from_a_gift_code_control(selling, offering, client):
        # The controls send no answers, so redrawing the questions would blank what a guest typed.
        RegistrationQuestion.objects.create(prompt="Any experience with clay?")
        _code()
        pages = [
            client.get(offering.register_path).content.decode(),
            client.get(offering.register_path, {"email": "sam.okafor@example.com", "gift_open": "1"}).content.decode(),
            _apply(client, offering, "PL-7KQ4-M2XD"),
        ]
        for page in pages:
            summary = _summary(page)
            assert 'hx-select-oob="#reg-submit-text,#reg-pay-help"' in summary
            assert "custom-questions-block" not in summary
        assert 'hx-select-oob="#reg-submit-text,#reg-pay-help,#custom-questions-block"' in pages[0]

    def it_drops_the_code_when_remove_code_refreshes_without_it(selling, offering, client):
        _code()
        summary = _summary(client.get(offering.register_path, {"email": "sam.okafor@example.com"}).content.decode())
        assert "Have a gift code?" in summary and "gift code</b>" not in summary


def describe_a_code_that_does_not_pay():
    def it_says_one_message_for_a_wrong_code_and_keeps_what_was_typed(selling, offering, client):
        summary = _summary(_apply(client, offering, "PL-AAAA-BBBB"))
        assert _MISS in summary and 'value="PL-AAAA-BBBB"' in summary
        assert '<span class="pl-reg-bill__total">$100.00</span>' in summary

    def it_says_the_same_message_for_a_used_up_code(selling, offering, client):
        certificate = _code(5000)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-5000, certificate=certificate, kind=Credit.Kind.SPENT)
        assert _MISS in _summary(_apply(client, offering, "PL-7KQ4-M2XD"))

    def it_caps_a_guests_misses_by_their_address(selling, offering, client):
        _code()
        for _ in range(MISS_HOURLY_LIMIT):
            _apply(client, offering, "PL-AAAA-BBBB", HTTP_CF_CONNECTING_IP="203.0.113.7")

        refused = _apply(client, offering, "PL-7KQ4-M2XD", HTTP_CF_CONNECTING_IP="203.0.113.7")
        other = _apply(client, offering, "PL-7KQ4-M2XD", HTTP_CF_CONNECTING_IP="198.51.100.2")

        assert "Too many codes that did not match." in refused and "gift code</b>" not in refused
        assert "<b>$50.00 gift code</b>" in other

    def it_caps_a_members_misses_by_their_member_key(selling, offering, client, member_user):
        client.force_login(member_user)
        for _ in range(MISS_HOURLY_LIMIT):
            _apply(client, offering, "PL-AAAA-BBBB")

        with pytest.raises(GiftCodeTriesExceededError):
            find_code(member_user.member, "PL-7KQ4-M2XD")


def describe_paying_with_a_code():
    @patch(_CHECKOUT)
    def it_confirms_a_covered_seat_with_no_stripe_step(mock_checkout, selling, offering, client):
        certificate = _code(15000)

        response = client.post(offering.register_path, data=_post_data(gift_shown_cents="10000"))

        mock_checkout.assert_not_called()
        assert "success" in response.url
        registration = Registration.objects.get(class_offering=offering)
        assert registration.status == Registration.Status.CONFIRMED
        assert (registration.amount_paid_cents, registration.credit_cents) == (10000, 10000)
        assert Credit.objects.code_balance(certificate) == 5000

    @patch(_CHECKOUT)
    def it_holds_the_code_and_sends_only_the_rest_to_stripe(mock_checkout, selling, offering, client):
        mock_checkout.return_value = {"id": "cs_gift", "url": "https://checkout.stripe.com/c/pay/cs_gift"}
        certificate = _code(5000)

        client.post(offering.register_path, data=_post_data())

        kwargs = mock_checkout.call_args.kwargs
        assert kwargs["amount_cents"] == 5000
        assert kwargs["metadata"]["credit_cents"] == "0"
        assert (kwargs["metadata"]["gift_cents"], kwargs["metadata"]["gift_certificate_id"]) == (
            "5000",
            str(certificate.pk),
        )
        registration = Registration.objects.get(class_offering=offering)
        assert (registration.status, registration.credit_cents) == (Registration.Status.PENDING, 5000)
        assert Credit.objects.code_balance(certificate) == 0

    @patch("billing.stripe_utils.retrieve_checkout_session")
    @patch(_CHECKOUT)
    def it_counts_the_code_a_resumed_checkout_already_holds(mock_checkout, mock_retrieve, selling, offering, client):
        session = {"id": "cs_gift", "url": "https://checkout.stripe.com/c/pay/cs_gift"}
        mock_checkout.return_value = session
        mock_retrieve.return_value = {**session, "status": "open", "payment_status": "unpaid", "amount_total": 5000}
        certificate = _code(5000)
        client.post(offering.register_path, data=_post_data())

        response = client.post(offering.register_path, data=_post_data())

        assert response.status_code == 302 and response.url == session["url"]
        assert mock_checkout.call_count == 1
        assert Credit.objects.code_balance(certificate) == 0

    @patch(_CHECKOUT)
    def it_refuses_when_another_tab_spent_the_code_since_the_page_was_drawn(mock_checkout, selling, offering, client):
        certificate = _code(5000)
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-5000, certificate=certificate, kind=Credit.Kind.SPENT)

        response = client.post(offering.register_path, data=_post_data())

        mock_checkout.assert_not_called()
        assert b"Your credit just changed. Check the total and try again." in response.content
        assert not Registration.objects.filter(class_offering=offering).exists()


def describe_a_member_with_credit_and_a_code():
    @pytest.fixture
    def member(member_user: Any, client: Any) -> Member:
        client.force_login(member_user)
        result: Member = member_user.member
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=4000, member=result, kind=Credit.Kind.REDEEMED)
        return result

    def it_shows_the_link_under_use_my_credit(selling, offering, client, member):
        summary = _summary(client.get(offering.register_path).content.decode())
        assert summary.index("Use my credit") < summary.index("Have a gift code?")

    def it_spends_the_code_first_and_the_members_credit_from_what_is_left(selling, offering, client, member):
        _code(5000)
        summary = _summary(
            client.get(
                offering.register_path, {"email": "member@example.com", "use_credit": "on", "gift_code": "PL-7KQ4-M2XD"}
            ).content.decode()
        )
        assert "<b>$40.00 credit</b> will come off" in summary and "<b>$50.00 gift code</b> will come off" in summary
        assert '<span class="pl-reg-bill__total">$10.00</span>' in summary
        assert 'name="credit_shown_cents" form="reg-form" value="4000"' in summary

    @patch(_CHECKOUT)
    def it_holds_both_parts_and_names_both_on_the_checkout(mock_checkout, selling, offering, client, member):
        mock_checkout.return_value = {"id": "cs_gift", "url": "https://checkout.stripe.com/c/pay/cs_gift"}
        certificate = _code(5000)

        client.post(
            offering.register_path,
            data=_post_data(email="member@example.com", use_credit="on", credit_shown_cents="4000"),
        )

        metadata = mock_checkout.call_args.kwargs["metadata"]
        assert mock_checkout.call_args.kwargs["amount_cents"] == 1000
        assert (metadata["credit_cents"], metadata["gift_cents"]) == ("4000", "5000")
        assert Credit.objects.code_balance(certificate) == 0 and Credit.objects.dollar_balance(member) == 0
