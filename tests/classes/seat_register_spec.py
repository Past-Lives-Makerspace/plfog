"""Who's Coming? on Register (#1671 part 1): several seats, and seats for others, in one Stripe Checkout.

The page, the order's one Checkout, and every refusal a form makes before Stripe: too few seats left (also
when they run out between the page and the payment), the same email twice, an email already seated, a code
with too few uses. Paying the Checkout is ``seat_webhook_spec``; one seat's refund is ``seat_refund_spec``.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from billing.exceptions import CreditChangedError
from billing.models import Credit, GiftCertificate
from classes.factories import DiscountCodeFactory, RegistrationFactory
from classes.forms import SEAT_CAP, RegistrationForm
from classes.models import ClassOffering, Registration, RegistrationGift, RegistrationQuestion, Waiver
from classes.views import ORDER_CLASS_FULL, RESTARTED_ORDER_CANCEL_REASON
from membership.models import Member
from tests.classes.seat_orders import (
    BUYER,
    CHECKOUT,
    EXPIRE,
    JORDAN,
    SAM,
    checkout_session,
    order,
    paid_class,
    seats_on,
)

pytestmark = pytest.mark.django_db


def _state(body: str) -> dict[str, Any]:
    """The Who's Coming? rows the page starts from."""
    start = body.index('<script id="pl-seats-state" type="application/json">') + len(
        '<script id="pl-seats-state" type="application/json">'
    )
    return json.loads(body[start : body.index("</script>", start)])


def _member(client: Any, email: str = BUYER["email"], *, credit_cents: int = 0) -> Member:
    user = User.objects.create_user(username=email, email=email, first_name="Kristen", last_name="Alvarez")
    member: Member = user.member  # type: ignore[attr-defined]
    member.preferred_name = "Kristen Alvarez"
    member.save()
    if credit_cents:
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=credit_cents, member=member, kind=Credit.Kind.REDEEMED)
    client.force_login(user)
    return member


def _rows(offering: ClassOffering) -> list[Registration]:
    return list(offering.registrations.order_by("pk"))


def describe_the_register_page():
    def it_takes_one_person_and_offers_no_gift_box_while_the_switch_is_off(client: Any):
        offering = paid_class()
        body = client.get(offering.register_path).content.decode()
        assert "Who's Coming?" not in body and "seat-TOTAL_FORMS" not in body
        assert "This is a gift" not in body

    def it_has_no_gift_path_even_with_gift_certificates_on_while_the_switch_is_off(client: Any):
        seats_on(gifts=True)
        from core.models import SiteConfiguration

        SiteConfiguration.objects.update(multi_seat_registration_enabled=False)
        body = client.get(paid_class().register_path).content.decode()
        assert "This is a gift" not in body and "Who's Coming?" not in body

    def it_starts_whos_coming_with_one_me_row(client: Any):
        seats_on()
        body = client.get(paid_class().register_path).content.decode()
        assert "Who's Coming?" in body and 'data-guidance-target="classes.seats"' in body
        state = _state(body)
        assert [row["kind"] for row in state["rows"]] == ["me"]
        assert state["cap"] == 6 and state["spots"] == 6 and state["gifts"] is False
        assert "Your Details, for the Receipt" in body

    def it_caps_the_seats_at_ten_however_many_are_left(client: Any):
        seats_on()
        body = client.get(paid_class(capacity=40).register_path).content.decode()
        assert _state(body)["cap"] == SEAT_CAP

    def it_offers_no_seats_on_the_waitlist(client: Any):
        seats_on()
        offering = paid_class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        body = client.get(offering.register_path).content.decode()
        assert "Who's Coming?" not in body

    def it_says_who_pays_for_a_signed_in_member(client: Any):
        seats_on()
        _member(client)
        body = client.get(paid_class().register_path).content.decode()
        assert "Paying as <b>Kristen Alvarez</b> &middot; kristen@example.com. The receipt goes here." in body
        assert "Your Details, for the Receipt" not in body

    def it_offers_a_gift_box_on_each_row_only_with_gift_certificates_on(client: Any):
        seats_on(gifts=True)
        body = client.get(paid_class().register_path).content.decode()
        assert _state(body)["gifts"] is True and "This is a gift" in body

    def it_quotes_the_order_for_the_seats_on_the_page(client: Any):
        seats_on()
        body = client.get(paid_class().register_path + "?seats=3&email=kristen@example.com").content.decode()
        summary = body[body.index('id="reg-price-summary"') : body.index('id="reg-form"')]
        assert "Class &times; 3" in summary and "$45" in summary and "$135" in summary
        assert "$135" in body[body.index('id="reg-submit-text"') :]

    def it_quotes_one_seat_for_a_count_that_is_no_number(client: Any):
        seats_on()
        body = client.get(paid_class().register_path + "?seats=many").content.decode()
        assert "Class &times;" not in body


def describe_a_group_order():
    @patch(CHECKOUT, return_value=checkout_session())
    def it_takes_three_seats_in_one_checkout(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order("me", JORDAN, SAM))

        assert response.status_code == 302 and response["Location"] == "https://checkout.stripe.com/c/pay/cs_order"
        mock_checkout.assert_called_once()
        kwargs = mock_checkout.call_args.kwargs
        assert kwargs["amount_cents"] == 13500 and kwargs["customer_email"] == BUYER["email"]
        assert kwargs["product_name"] == "Intro to Blacksmithing × 3"
        buyer, jordan, sam = _rows(offering)
        assert kwargs["metadata"]["seats"] == f"{buyer.pk}:4500:0:0,{jordan.pk}:4500:0:0,{sam.pk}:4500:0:0"
        assert kwargs["metadata"]["registration_id"] == str(buyer.pk)
        assert kwargs["success_url"].endswith("?order=1")
        assert kwargs["cancel_url"].endswith(f"?order={buyer.pk}")
        for row in (buyer, jordan, sam):
            assert row.status == Registration.Status.PENDING and row.stripe_session_id == "cs_order"
            assert row.amount_paid_cents == 4500
            assert row.self_serve_token not in kwargs["success_url"] + kwargs["cancel_url"]
        assert (buyer.email, buyer.paid_by_someone_else) == (BUYER["email"], False)
        assert buyer.waivers.get().signed_for == ""
        for row, person in ((jordan, JORDAN), (sam, SAM)):
            assert (row.first_name, row.email) == (person["first_name"], person["email"])
            assert row.booked_by is not None and row.booked_by.buyer_email == BUYER["email"]
            assert row.booked_by.kind == RegistrationGift.Kind.GROUP_SEAT and not row.is_gift
            assert not row.waivers.exists()

    @patch(CHECKOUT, return_value=checkout_session())
    def it_books_seats_for_others_without_seating_the_buyer(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order(JORDAN, SAM))
        assert response.status_code == 302
        assert [row.email for row in _rows(offering)] == [JORDAN["email"], SAM["email"]]
        assert mock_checkout.call_args.kwargs["amount_cents"] == 9000
        assert not Waiver.objects.exists()

    @patch(CHECKOUT, return_value=checkout_session())
    def it_books_one_seat_for_someone_else(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        client.post(offering.register_path, order(JORDAN))
        (jordan,) = _rows(offering)
        assert jordan.booked_by is not None and "seats" in mock_checkout.call_args.kwargs["metadata"]

    @patch(CHECKOUT, return_value=checkout_session())
    def it_keeps_one_seat_that_is_me_on_the_one_signup_path(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        client.post(offering.register_path, order("me"))
        (buyer,) = _rows(offering)
        metadata = mock_checkout.call_args.kwargs["metadata"]
        assert "seats" not in metadata and metadata["registration_id"] == str(buyer.pk)
        assert mock_checkout.call_args.kwargs["amount_cents"] == 4500

    @patch(CHECKOUT, return_value=checkout_session())
    def it_records_a_ticked_row_as_a_gift_with_its_note(mock_checkout: Any, client: Any):
        seats_on(gifts=True)
        offering = paid_class()
        client.post(offering.register_path, order("me", {**SAM, "gift": True, "message": "Wear boots."}))
        sam = _rows(offering)[1]
        assert sam.is_gift and sam.gift.message == "Wear boots." and sam.gift.buyer_first_name == "Kristen"

    @patch(CHECKOUT, return_value=checkout_session())
    def it_ignores_a_gift_box_while_gift_certificates_are_off(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        client.post(offering.register_path, order({**SAM, "gift": True, "message": "Wear boots."}))
        (sam,) = _rows(offering)
        assert sam.booked_by is not None and sam.gift.message == ""

    @patch(CHECKOUT, return_value=checkout_session())
    def it_asks_the_buyer_no_waiver_and_no_questions_without_a_me_row(mock_checkout: Any, client: Any):
        seats_on()
        RegistrationQuestion.objects.create(
            prompt="Any allergies?", question_type=RegistrationQuestion.QuestionType.SHORT_TEXT, is_required=True
        )
        offering = paid_class()
        body = client.get(offering.register_path).content.decode()
        assert 'x-bind:required="hasMe"' in body
        response = client.post(offering.register_path, order(JORDAN))
        assert response.status_code == 302

    @patch(CHECKOUT, return_value=checkout_session())
    def it_asks_how_they_heard_on_a_gift_only_order_and_keeps_the_answer_on_every_seat(mock_checkout: Any, client: Any):
        # Registrations #684 and #688 were gifts with no Me row: the question was hidden and nobody was asked.
        seats_on(gifts=True)
        heard = RegistrationQuestion.objects.create(
            prompt="How did you hear about us?",
            question_type=RegistrationQuestion.QuestionType.SINGLE_CHOICE,
            choices_json=["Instagram", "A friend"],
            is_required=True,
        )
        offering = paid_class()
        page = client.get(offering.register_path).content.decode()
        (field,) = re.findall(rf'<[^>]*name="custom_q_{heard.pk}"[^>]*>', page)
        assert "required" in field and "hasMe" not in field

        assert "#order-questions-block" in page  # a returning guest's saved answer redraws it with the email

        unanswered = client.post(offering.register_path, order({**SAM, "gift": True}))
        assert unanswered.status_code == 200 and not _rows(offering)

        answered = order({**SAM, "gift": True}, JORDAN, **{f"custom_q_{heard.pk}": "A friend"})
        assert client.post(offering.register_path, answered).status_code == 302
        sam, jordan = _rows(offering)
        assert sam.is_gift
        for seat in (sam, jordan):
            assert [(a.question_id, a.answer_text) for a in seat.custom_answers.all()] == [(heard.pk, "A friend")]

    @patch(CHECKOUT, return_value=checkout_session())
    def it_keeps_the_answer_on_the_others_seats_beside_a_me_row(mock_checkout: Any, client: Any):
        seats_on()
        heard = RegistrationQuestion.objects.create(
            prompt="How did you find us?", question_type=RegistrationQuestion.QuestionType.SHORT_TEXT, is_required=True
        )
        allergies = RegistrationQuestion.objects.create(
            prompt="Any allergies?", question_type=RegistrationQuestion.QuestionType.SHORT_TEXT
        )
        offering = paid_class()
        data = order("me", SAM, **{f"custom_q_{heard.pk}": "Google", f"custom_q_{allergies.pk}": "Nuts"})
        assert client.post(offering.register_path, data).status_code == 302
        me, sam = _rows(offering)
        assert {a.question_id: a.answer_text for a in me.custom_answers.all()} == {
            heard.pk: "Google",
            allergies.pk: "Nuts",
        }
        # The buyer's allergies are theirs alone; how they found us is the order's.
        assert {a.question_id: a.answer_text for a in sam.custom_answers.all()} == {heard.pk: "Google"}

    @patch(CHECKOUT, return_value=checkout_session())
    def it_still_asks_for_the_buyers_own_waiver_with_a_me_row(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        data = order("me", JORDAN)
        del data["liability_signature"]
        response = client.post(offering.register_path, data)
        assert response.status_code == 200 and not _rows(offering)

    @patch(CHECKOUT, return_value=checkout_session())
    def it_asks_for_the_buyers_photo_release_only_with_a_me_row(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class(requires_model_release=True)
        assert client.post(offering.register_path, order(JORDAN)).status_code == 302
        other = paid_class(requires_model_release=True, title="Forge Welding")
        refused = client.post(other.register_path, order("me", SAM))
        assert b"Photo release acceptance is required" in refused.content

    def it_pushes_the_eventbrite_quantity_once_per_seat(client: Any, django_capture_on_commit_callbacks: Any):
        seats_on()
        offering = paid_class()
        with (
            patch(CHECKOUT, return_value=checkout_session()),
            patch.object(ClassOffering, "push_eventbrite_quantity_for") as push,
            django_capture_on_commit_callbacks(execute=True),
        ):
            client.post(offering.register_path, order("me", JORDAN, SAM))
        assert push.call_count == 3


def describe_refusals():
    def it_refuses_more_seats_than_are_left_before_stripe(client: Any):
        seats_on()
        offering = paid_class(capacity=2)
        with patch(CHECKOUT) as mock_checkout:
            response = client.post(offering.register_path, order("me", JORDAN, SAM))
        assert b"Only 2 seats are left. Lower the number of seats." in response.content
        mock_checkout.assert_not_called()
        assert not _rows(offering)

    def it_refuses_more_than_ten_rows(client: Any):
        seats_on()
        offering = paid_class(capacity=40)
        people = [{"first_name": "P", "last_name": str(n), "email": f"p{n}@example.com"} for n in range(11)]
        response = client.post(offering.register_path, order(*people))
        assert b"Check the people under Who" in response.content and not _rows(offering)

    def it_refuses_a_seat_count_that_is_no_number(client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order(JORDAN, **{"seat-TOTAL_FORMS": "lots"}))
        assert response.status_code == 200 and not _rows(offering)

    def it_refuses_the_same_email_twice_under_that_row(client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order("me", JORDAN, {**SAM, "email": JORDAN["email"]}))
        rows = _state(response.content.decode())["rows"]
        assert rows[1]["errors"]["email"] == [] and rows[2]["errors"]["email"] == ["Each seat needs a different email"]
        assert rows[2]["first_name"] == "Sam"  # the redraw keeps every row as typed
        assert not _rows(offering)

    def it_refuses_an_email_already_seated_in_the_class(client: Any):
        seats_on()
        offering = paid_class()
        RegistrationFactory(class_offering=offering, email=JORDAN["email"], status=Registration.Status.CONFIRMED)
        response = client.post(offering.register_path, order("me", JORDAN))
        rows = _state(response.content.decode())["rows"]
        assert rows[1]["errors"]["email"] == ["This email already has a seat in this class"]

    def it_refuses_an_email_on_the_classs_waitlist(client: Any):
        seats_on()
        offering = paid_class()
        RegistrationFactory(class_offering=offering, email=SAM["email"], status=Registration.Status.WAITLISTED)
        response = client.post(offering.register_path, order(SAM))
        assert _state(response.content.decode())["rows"][0]["errors"]["email"] == [
            "This email is on this class's waitlist"
        ]

    def it_refuses_the_buyers_own_seat_when_they_already_hold_one(client: Any):
        seats_on()
        offering = paid_class()
        RegistrationFactory(class_offering=offering, email=BUYER["email"], status=Registration.Status.CONFIRMED)
        response = client.post(offering.register_path, order("me", JORDAN))
        assert b"This email already has a seat in this class" in response.content
        assert offering.registrations.count() == 1

    def it_refuses_the_buyers_email_on_a_someone_else_row(client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order({**JORDAN, "email": BUYER["email"]}))
        assert _state(response.content.decode())["rows"][0]["errors"]["email"] == [
            "That is your email. Choose Me for your own seat."
        ]

    def it_asks_for_the_buyers_email_before_it_checks_their_seat(client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order("me", JORDAN, buyer={**BUYER, "email": ""}))
        assert response.status_code == 200 and not _rows(offering)

    def it_refuses_two_me_rows(client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order("me", "me"))
        assert b"Only one person can be you." in response.content and not _rows(offering)

    def it_asks_for_each_someone_else_rows_name_and_email(client: Any):
        seats_on()
        offering = paid_class()
        response = client.post(offering.register_path, order("me", {"first_name": "", "last_name": "", "email": ""}))
        errors = _state(response.content.decode())["rows"][1]["errors"]
        assert errors["first_name"] == ["Enter their first name."]
        assert errors["email"] == ["Enter their email, so we can send them the class."]

    def it_tells_the_buyer_when_seats_ran_out_between_the_page_and_the_payment(client: Any):
        seats_on()
        offering = paid_class(capacity=3)
        real = RegistrationForm._clean_code_uses

        def someone_else_books_two(form: RegistrationForm, count: int) -> None:
            real(form, count)  # the form saw three seats; two go before the order is written
            RegistrationFactory.create_batch(2, class_offering=offering, status=Registration.Status.CONFIRMED)

        with (
            patch.object(RegistrationForm, "_clean_code_uses", someone_else_books_two),
            patch(CHECKOUT) as mock_checkout,
        ):
            response = client.post(offering.register_path, order("me", JORDAN, SAM))
        assert b"Only 1 seat is left. Lower the number of seats." in response.content
        mock_checkout.assert_not_called()
        assert not offering.registrations.filter(email__in=[BUYER["email"], JORDAN["email"], SAM["email"]]).exists()

    def it_refuses_an_email_someone_took_while_the_order_was_written(client: Any):
        seats_on()
        offering = paid_class()
        with (
            patch.object(RegistrationForm, "save_group_order", side_effect=IntegrityError),
            patch(CHECKOUT) as mock_checkout,
        ):
            response = client.post(offering.register_path, order("me", JORDAN))
        assert b"This email already has a seat in this class. Check the people under Who" in response.content
        mock_checkout.assert_not_called()

    def it_turns_an_order_away_when_the_class_filled_after_the_page_was_drawn(client: Any):
        seats_on()
        offering = paid_class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        response = client.post(offering.register_path, order(JORDAN, SAM), follow=True)
        assert escape(ORDER_CLASS_FULL) in response.content.decode()
        assert offering.registrations.count() == 1


def describe_codes_and_credit():
    @patch(CHECKOUT, return_value=checkout_session())
    def it_takes_a_discount_code_off_every_seat(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        code = DiscountCodeFactory(code="FORGE10", discount_pct=10, class_offering=None)
        client.post(offering.register_path, order("me", JORDAN, SAM, discount_code="FORGE10"))
        assert mock_checkout.call_args.kwargs["amount_cents"] == 3 * 4050
        assert all(row.discount_code == code for row in _rows(offering))

    def it_refuses_a_code_with_fewer_uses_left_than_seats_naming_the_uses_left(client: Any):
        seats_on()
        offering = paid_class()
        DiscountCodeFactory(code="FORGE10", discount_pct=10, class_offering=None, max_uses=3, use_count=1)
        response = client.post(offering.register_path, order("me", JORDAN, SAM, discount_code="FORGE10"))
        assert b"FORGE10 has 2 uses left and this order has 3 seats. Choose 2 seats or remove the code." in (
            response.content
        )
        assert not _rows(offering)

    @patch(CHECKOUT, return_value=checkout_session())
    def it_takes_a_code_with_uses_enough_for_every_seat(mock_checkout: Any, client: Any):
        seats_on()
        offering = paid_class()
        DiscountCodeFactory(code="FORGE10", discount_pct=10, class_offering=None, max_uses=5, use_count=2)
        client.post(offering.register_path, order("me", JORDAN, SAM, discount_code="FORGE10"))
        assert mock_checkout.call_args.kwargs["amount_cents"] == 3 * 4050

    @patch(CHECKOUT, return_value=checkout_session())
    def it_spends_a_gift_certificate_code_across_the_order(mock_checkout: Any, client: Any):
        seats_on(gifts=True)
        certificate = GiftCertificate.objects.create(
            amount_cents=6000,
            recipient_name="Kristen Alvarez",
            recipient_email=BUYER["email"],
            from_name="Ana",
            buyer_name="Ana Ruiz",
            buyer_email="ana@example.com",
            code="PL-7KQ4-M2XD",
            issued_at=timezone.now(),
        )
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=6000, certificate=certificate, kind=Credit.Kind.BOUGHT)
        offering = paid_class()
        client.post(offering.register_path, order(JORDAN, SAM, gift_code="PL-7KQ4-M2XD", gift_shown_cents="6000"))

        kwargs = mock_checkout.call_args.kwargs
        assert kwargs["amount_cents"] == 3000
        assert kwargs["metadata"]["gift_certificate_id"] == str(certificate.pk)
        jordan, sam = _rows(offering)
        assert kwargs["metadata"]["seats"] == f"{jordan.pk}:1500:0:3000,{sam.pk}:1500:0:3000"
        assert Credit.objects.code_balance(certificate) == 0

    @patch(CHECKOUT, return_value=checkout_session())
    def it_spends_a_members_credit_across_the_order_and_the_card_pays_the_rest(mock_checkout: Any, client: Any):
        seats_on()
        member = _member(client, credit_cents=10000)
        offering = paid_class()
        client.post(offering.register_path, order("me", JORDAN, SAM, use_credit="on", credit_shown_cents="10000"))

        kwargs = mock_checkout.call_args.kwargs
        assert kwargs["amount_cents"] == 3500 and kwargs["metadata"]["credit_member_id"] == str(member.pk)
        buyer, jordan, sam = _rows(offering)
        assert [row.credit_cents for row in (buyer, jordan, sam)] == [3334, 3333, 3333]
        assert kwargs["metadata"]["seats"] == (f"{buyer.pk}:1166:3334:0,{jordan.pk}:1167:3333:0,{sam.pk}:1167:3333:0")
        assert Credit.objects.dollar_balance(member) == 0

    def it_confirms_an_order_credit_covers_whole_with_no_checkout(client: Any, mailoutbox: list[Any]):
        seats_on()
        _member(client, credit_cents=20000)
        offering = paid_class()
        with patch(CHECKOUT) as mock_checkout:
            response = client.post(
                offering.register_path, order("me", JORDAN, use_credit="on", credit_shown_cents="9000")
            )
        mock_checkout.assert_not_called()
        assert response["Location"].endswith("?order=1")
        assert {row.status for row in _rows(offering)} == {Registration.Status.CONFIRMED}
        assert [row.amount_paid_cents for row in _rows(offering)] == [4500, 4500]
        receipts = [m for m in mailoutbox if m.subject.startswith("Your receipt")]
        assert len(receipts) == 1 and receipts[0].to == [BUYER["email"]]

    def it_lets_the_order_go_when_the_credit_changed_under_it(client: Any):
        seats_on()
        offering = paid_class()
        with (
            patch("billing.credit_spend.hold_for_order", side_effect=CreditChangedError),
            patch(CHECKOUT) as mock_checkout,
        ):
            response = client.post(offering.register_path, order("me", JORDAN))
        assert response.status_code == 302 and not _rows(offering)
        mock_checkout.assert_not_called()


def describe_stripe_and_starting_again():
    def it_deletes_the_order_when_stripe_refuses(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, side_effect=RuntimeError("Stripe is down")), pytest.raises(RuntimeError):
            client.post(offering.register_path, order("me", JORDAN))
        assert not _rows(offering)

    def it_lets_go_of_this_browsers_unpaid_order_when_it_starts_again(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session("cs_first")):
            client.post(offering.register_path, order("me", JORDAN))
        with patch(CHECKOUT, return_value=checkout_session("cs_second")), patch(EXPIRE) as expire:
            response = client.post(offering.register_path, order("me", JORDAN, SAM))
        assert response["Location"].endswith("cs_second")
        expire.assert_called_once_with(session_id="cs_first")
        first = offering.registrations.filter(stripe_session_id="cs_first")
        assert {row.status for row in first} == {Registration.Status.CANCELLED}
        assert {row.cancellation_reason for row in first} == {RESTARTED_ORDER_CANCEL_REASON}
        assert offering.registrations.filter(stripe_session_id="cs_second").count() == 3

    def it_starts_again_even_when_stripe_cannot_expire_the_old_checkout(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session("cs_first")):
            client.post(offering.register_path, order(JORDAN))
        with patch(CHECKOUT, return_value=checkout_session("cs_second")), patch(EXPIRE, side_effect=RuntimeError):
            response = client.post(offering.register_path, order(JORDAN))
        assert response.status_code == 302
        assert offering.registrations.get(stripe_session_id="cs_second").status == Registration.Status.PENDING


def describe_backing_out_of_stripe():
    def it_lets_every_unpaid_seat_of_the_order_go(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session()):
            client.post(offering.register_path, order("me", JORDAN, SAM))
        lead = _rows(offering)[0]
        cancelled = reverse("classes:register_cancelled", kwargs=offering.register_kwargs)
        assert client.get(f"{cancelled}?order={lead.pk}").status_code == 200
        assert [row.status for row in _rows(offering)] == [Registration.Status.CANCELLED] * 3

    def it_lets_nobody_else_cancel_the_order(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session()):
            client.post(offering.register_path, order("me", JORDAN))
        lead = _rows(offering)[0]
        cancelled = reverse("classes:register_cancelled", kwargs=offering.register_kwargs)
        from django.test import Client

        Client().get(f"{cancelled}?order={lead.pk}")
        Client().get(f"{cancelled}?order=nope")
        assert [row.status for row in _rows(offering)] == [Registration.Status.PENDING] * 2

    def it_leaves_a_seat_that_never_reached_stripe(client: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session()):
            client.post(offering.register_path, order("me", JORDAN))
        lead = _rows(offering)[0]
        Registration.objects.filter(pk=lead.pk).update(stripe_session_id="")
        cancelled = reverse("classes:register_cancelled", kwargs=offering.register_kwargs)
        client.get(f"{cancelled}?order={lead.pk}")
        assert [row.status for row in _rows(offering)] == [Registration.Status.PENDING] * 2


def describe_manage_features():
    def it_offers_the_switch_off_by_default():
        from core.models import SiteConfiguration
        from hub.forms import ManageFeaturesForm

        assert "multi_seat_registration_enabled" in ManageFeaturesForm().fields
        assert SiteConfiguration.load().multi_seat_registration_enabled is False
