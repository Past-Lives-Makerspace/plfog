"""BDD specs for #1490 part 8: a piece Checkout takes a gift code, the card pays only the rest, and the
artists are paid in full."""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db.models.signals import post_save
from django.template.loader import render_to_string
from django.test import Client
from factory.django import mute_signals

from billing import payouts
from billing.credit_spend import paid_parts
from billing.models import BillingSettings, Credit, GiftCertificate, Payout, StripeFeeRecord
from billing.payments_panel import PanelWindow
from billing.reconciliation import _piece_line, gift_credit_summary, piece_sales
from sell import public_views, sales
from sell.models import Piece, PieceArtist, Sale
from membership.models import AdminCapability, Member
from sell.notices import receipt_context
from tests.membership.factories import MemberFactory
from tests.sell.checkout_spec import FakeStripe
from tests.sell.conftest import signed_in
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

CLASSES = "classes.pastlives.space"
PRESS = "a" * 32
STRIPE = "billing.stripe_utils"
_codes = itertools.count(1)


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.BOOK_BASE_URL = f"https://{CLASSES}"


@pytest.fixture
def codes_on(piece_sales_on) -> None:
    """Both switches on: Piece sales and Gift certificates."""
    BillingSettings.objects.filter(pk=1).update(gift_certificates_enabled=True)


@pytest.fixture
def stripe() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with (
        patch(f"{STRIPE}.retrieve_payment_intent", side_effect=fake.retrieve_payment_intent),
        patch(f"{STRIPE}.capture_payment_intent", side_effect=fake.capture_payment_intent),
        patch(f"{STRIPE}.cancel_payment_intent", side_effect=fake.cancel_payment_intent),
        patch(f"{STRIPE}.retrieve_checkout_session", side_effect=fake.retrieve_checkout_session),
        patch(f"{STRIPE}.create_checkout_session", side_effect=fake.create_checkout_session),
    ):
        yield fake


def _certificate(cents: int = 2000) -> GiftCertificate:
    """An issued certificate whose unredeemed code holds ``cents``."""
    number = next(_codes)
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=f"PL-PC{number:02d}-M2XD",
        stripe_payment_id=f"pi_cert{number}",
        issued_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _billing_approver() -> Member:
    """A Billing Administrator with an account, who gets the forced billing alerts."""
    member = MemberFactory(_pre_signup_email="sell-billing-approver@example.com")
    with mute_signals(post_save):
        user = User.objects.create_user(username=f"sba{member.pk}", email="sell-billing-approver@example.com")
    member.user = user
    member.save(update_fields=["user"])
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _spend_elsewhere(certificate: GiftCertificate, cents: int) -> None:
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=-cents, certificate=certificate, kind=Credit.Kind.SPENT)


def _piece(price: str = "28.00", **fields: Any) -> Piece:
    """A piece by Wren (60%) and Ada (40%)."""
    wren = MemberFactory(preferred_name="Wren")
    ada = MemberFactory(preferred_name="Ada")
    piece = PieceFactory(created_by=wren, price=Decimal(price), **fields)
    PieceArtist.objects.filter(piece=piece).update(share_percent=60)
    PieceArtist.objects.create(piece=piece, member=ada, share_percent=40)
    return piece


def _page(piece: Piece, client: Client | None = None, **query: str) -> str:
    response = (client or Client()).get(f"/p/{piece.uuid}/", query, HTTP_HOST=CLASSES, secure=True)
    assert response.status_code == 200
    return response.content.decode()


def _buy(piece: Piece, **data: str):
    return Client().post(f"/p/{piece.uuid}/buy/", data, HTTP_HOST=CLASSES, secure=True)


def _webhook(stripe: FakeStripe, session_id: str) -> None:
    from billing.views import _dispatch_checkout_completed

    _dispatch_checkout_completed(
        {"type": "checkout.session.completed", "data": {"object": stripe.sessions[session_id]}}
    )


def _hold_with_code(stripe: FakeStripe, piece: Piece, certificate: GiftCertificate, code_cents: int, name: str) -> str:
    """A completed Checkout holding the card for the price less the code's part, as the buy endpoint opens it."""
    session_id = stripe.hold(piece, name, amount_cents=piece.price_cents - code_cents)
    stripe.sessions[session_id]["metadata"].update(certificate_id=str(certificate.pk), code_cents=str(code_cents))
    return session_id


def describe_the_piece_page():
    def it_shows_no_bill_and_no_code_box_while_gift_certificates_is_off(piece_sales_on):
        html = _page(_piece())
        assert "Yes, buy it</button>" in html
        assert "Have a gift code?" not in html
        assert "data-piece-bill" not in html

    def it_offers_a_gift_code_under_the_price_while_both_switches_are_on(codes_on):
        html = _page(_piece())
        assert "Have a gift code?" in html
        assert "data-piece-card-pays>$28.00<" in html
        assert "css/credit.css" in html

    def it_shows_no_code_box_on_a_sold_out_piece(codes_on):
        assert "Have a gift code?" not in _page(_piece(quantity=0))

    def it_opens_the_field(codes_on):
        html = _page(_piece(), gift_open="1")
        assert "Gift certificate code" in html
        assert "It is in the gift email." in html

    def it_takes_part_of_the_price_off_and_says_the_code_is_used_up(codes_on):
        certificate = _certificate(2000)
        html = _page(_piece(), gift_code=certificate.code.lower())
        assert "<b>$20.00 gift code</b> will come off" in html
        assert "data-piece-card-pays>$8.00<" in html
        assert "The code is used up by this piece." in html
        assert f'name="gift_code" value="{certificate.code}"' in html
        assert 'name="gift_shown_cents" value="2000"' in html
        assert "data-piece-receipt" not in html

    def it_pays_it_all_and_asks_who_is_buying(codes_on):
        certificate = _certificate(5000)
        html = _page(_piece(), gift_code=certificate.code)
        assert "Nothing to pay" in html
        assert "$22.00 stays on the code for next time." in html
        assert "Your name" in html
        assert "Email for your receipt" in html
        assert "No card needed: your gift code pays for this piece." in html

    def it_leaves_the_card_at_least_fifty_cents(codes_on):
        certificate = _certificate(2790)
        html = _page(_piece(), gift_code=certificate.code)
        assert "<b>$27.50 gift code</b>" in html
        assert "data-piece-card-pays>$0.50<" in html

    def it_says_one_thing_for_a_wrong_code_and_a_used_up_one(codes_on):
        assert "That code did not work." in _page(_piece(), gift_code="PL-NOPE-NOPE")
        certificate = _certificate(2000)
        _spend_elsewhere(certificate, 2000)
        html = _page(_piece(), gift_code=certificate.code)
        assert "That code did not work." in html
        assert "data-piece-code-applied" not in html

    def it_refuses_once_too_many_wrong_codes_were_typed(codes_on):
        piece = _piece()
        with patch("core.abuse_limits.keyed_within_limits", return_value=False):
            html = _page(piece, gift_code="PL-NOPE-NOPE")
        assert "Too many codes that did not match." in html

    def it_counts_a_signed_in_members_misses_against_them(codes_on):
        member = MemberFactory()
        with patch("sell.public_views.lookup_code", side_effect=sales_lookup_miss) as lookup:
            _page(_piece(), signed_in(member), gift_code="PL-NOPE-NOPE")
        assert lookup.call_args.args[0] == str(member.pk)

    def it_counts_a_guests_misses_against_their_address(codes_on):
        with patch("sell.public_views.lookup_code", side_effect=sales_lookup_miss) as lookup:
            _page(_piece(), gift_code="PL-NOPE-NOPE")
        assert lookup.call_args.args[0].startswith("ip:")


def sales_lookup_miss(*_args: Any) -> None:
    from billing.exceptions import GiftCodeNotFoundError

    raise GiftCodeNotFoundError


def describe_buying_with_a_code_that_pays_part():
    def it_holds_the_card_only_for_the_rest_and_carries_the_code(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(2000)
        response = _buy(piece, gift_code=certificate.code, gift_shown_cents="2000")
        assert response["Location"] == "https://checkout.stripe.com/c/pay/cs_new"
        [call] = stripe.created
        assert call["amount_cents"] == 800
        assert call["metadata"] == {
            "kind": "piece_sale",
            "piece_id": str(piece.pk),
            "certificate_id": str(certificate.pk),
            "code_cents": "2000",
        }
        assert Credit.objects.code_balance(certificate) == 2000

    def it_refuses_a_code_while_gift_certificates_is_off(piece_sales_on, stripe):
        piece = _piece()
        certificate = _certificate(2000)
        response = _buy(piece, gift_code=certificate.code, gift_shown_cents="2000")
        assert response["Location"] == f"/p/{piece.uuid}/"
        assert stripe.created == []

    def it_refuses_a_wrong_code(codes_on, stripe):
        piece = _piece()
        response = Client().post(
            f"/p/{piece.uuid}/buy/", {"gift_code": "PL-NOPE-NOPE"}, HTTP_HOST=CLASSES, secure=True, follow=True
        )
        assert "That code did not work." in response.content.decode()
        assert stripe.created == []

    def it_refuses_when_the_code_pays_other_than_the_page_showed(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(2000)
        _spend_elsewhere(certificate, 500)
        response = Client().post(
            f"/p/{piece.uuid}/buy/",
            {"gift_code": certificate.code, "gift_shown_cents": "2000"},
            HTTP_HOST=CLASSES,
            secure=True,
            follow=True,
        )
        assert "Your gift code changed since you applied it." in response.content.decode()
        assert stripe.created == []

    def it_charges_the_rest_and_spends_the_code_once_stripe_comes_back(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(2000)
        session_id = _hold_with_code(stripe, piece, certificate, 2000, "split")
        _webhook(stripe, session_id)
        _webhook(stripe, session_id)
        sale = Sale.objects.get()
        assert (sale.price_cents, sale.credit_cents, sale.card_cents) == (2800, 2000, 800)
        assert stripe.captures == ["pi_split"]
        assert Credit.objects.code_balance(certificate) == 0
        [line] = Credit.objects.filter(sale=sale)
        assert (line.amount, line.kind, line.certificate_id, line.member_id) == (-2000, "spent", certificate.pk, None)

    def it_shows_both_parts_on_the_return_page(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(3000)
        session_id = _hold_with_code(stripe, piece, certificate, 2800 - 800, "back")
        response = Client().get(f"/p/{piece.uuid}/bought/", {"session_id": session_id}, HTTP_HOST=CLASSES, secure=True)
        html = response.content.decode()
        assert "Thank you." in html
        assert f"Gift code ending {certificate.code[-4:]}" in html
        assert certificate.code not in html
        assert "Your card</span><span>$8.00" in html
        assert "$10.00 stays on the code for next time." in html

    def it_releases_the_hold_and_sells_nothing_when_the_code_was_spent_first(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(2000)
        session_id = _hold_with_code(stripe, piece, certificate, 2000, "gone")
        _spend_elsewhere(certificate, 1500)
        response = Client().get(f"/p/{piece.uuid}/bought/", {"session_id": session_id}, HTTP_HOST=CLASSES, secure=True)
        html = response.content.decode()
        assert "Your gift code changed." in html
        assert "Your card was not charged." in html
        assert stripe.cancels == ["pi_gone"]
        assert stripe.captures == []
        assert not Sale.objects.exists()
        piece.refresh_from_db()
        assert piece.quantity == 1

    def it_says_just_sold_when_the_last_copy_went_and_the_code_was_spent(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(2000)
        session_id = _hold_with_code(stripe, piece, certificate, 2000, "both")
        _spend_elsewhere(certificate, 1500)
        Piece.objects.filter(pk=piece.pk).update(quantity=0)
        outcome = sales.settle(
            piece.pk, payment_intent="pi_both", session_id=session_id, certificate_id=certificate.pk, code_cents=2000
        )
        assert outcome == sales.Outcome.JUST_SOLD

    def it_records_a_charged_hold_with_what_the_code_still_holds(
        codes_on, stripe, caplog, django_capture_on_commit_callbacks
    ):
        approver = _billing_approver()
        piece = _piece()
        certificate = _certificate(2000)
        session_id = _hold_with_code(stripe, piece, certificate, 2000, "lost")
        stripe.intents["pi_lost"].update(status="succeeded", amount_received=800, amount_capturable=0)
        _spend_elsewhere(certificate, 500)
        mail.outbox.clear()
        with caplog.at_level(logging.ERROR), django_capture_on_commit_callbacks(execute=True):
            outcome = sales.settle(
                piece.pk,
                payment_intent="pi_lost",
                session_id=session_id,
                certificate_id=certificate.pk,
                code_cents=2000,
            )
        assert outcome == sales.Outcome.BOUGHT
        sale = Sale.objects.get()
        assert (sale.price_cents, sale.credit_cents) == (2300, 1500)
        assert "its gift code holds 1500 of 2000 cents" in caplog.text
        alerts = [m for m in mail.outbox if m.to == [approver.primary_email]]
        assert len(alerts) == 1
        assert alerts[0].subject == f"Gift code short $5.00 on {piece.title}"
        assert f"Gift code {certificate.code}" in alerts[0].body
        assert "was to pay $20.00 and paid $15.00." in alerts[0].body
        assert "Short: $5.00." in alerts[0].body

    def it_alerts_once_however_often_the_shortfall_alert_runs(codes_on, stripe, django_capture_on_commit_callbacks):
        from sell.notices import notify_code_short

        approver = _billing_approver()
        piece = _piece()
        certificate = _certificate(2000)
        session_id = _hold_with_code(stripe, piece, certificate, 2000, "twice")
        stripe.intents["pi_twice"].update(status="succeeded", amount_received=800, amount_capturable=0)
        _spend_elsewhere(certificate, 2000)
        with django_capture_on_commit_callbacks(execute=True):
            sales.settle(
                piece.pk,
                payment_intent="pi_twice",
                session_id=session_id,
                certificate_id=certificate.pk,
                code_cents=2000,
            )
        sale = Sale.objects.get()
        notify_code_short.call(sale.pk, certificate.pk, 2000)
        alerts = [m for m in mail.outbox if m.to == [approver.primary_email] and "Gift code short" in m.subject]
        assert len(alerts) == 1
        assert "was to pay $20.00 and paid $0.00." in alerts[0].body

    def it_sends_no_shortfall_alert_when_the_code_pays_its_part(codes_on, stripe, django_capture_on_commit_callbacks):
        approver = _billing_approver()
        piece = _piece()
        certificate = _certificate(2000)
        session_id = _hold_with_code(stripe, piece, certificate, 2000, "whole")
        stripe.intents["pi_whole"].update(status="succeeded", amount_received=800, amount_capturable=0)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            sales.settle(
                piece.pk,
                payment_intent="pi_whole",
                session_id=session_id,
                certificate_id=certificate.pk,
                code_cents=2000,
            )
        assert not [m for m in mail.outbox if m.to == [approver.primary_email] and "Gift code short" in m.subject]

    def it_reads_no_code_from_metadata_without_one():
        assert sales.code_part_of({}) == (None, 0)
        assert sales.code_part_of({"certificate_id": "x", "code_cents": "5"}) == (None, 0)
        assert sales.code_part_of({"certificate_id": "4", "code_cents": "0"}) == (None, 0)
        assert sales.code_part_of({"certificate_id": "4", "code_cents": "250"}) == (4, 250)


def describe_buying_with_a_code_that_pays_it_all():
    def it_sells_at_once_with_no_stripe_and_shows_the_thank_you(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(5000)
        client = Client()
        response = client.post(
            f"/p/{piece.uuid}/buy/",
            {
                "gift_code": certificate.code,
                "gift_shown_cents": "2800",
                "buyer_name": "Sam Okafor",
                "buyer_email": "sam@example.com",
                "press": PRESS,
            },
            HTTP_HOST=CLASSES,
            secure=True,
        )
        assert response["Location"] == f"/p/{piece.uuid}/bought/?code=1"
        assert stripe.created == []
        sale = Sale.objects.get()
        assert (sale.price_cents, sale.credit_cents, sale.card_cents) == (2800, 2800, 0)
        assert (sale.stripe_payment_intent_id, sale.buyer_name, sale.buyer_email) == (
            "",
            "Sam Okafor",
            "sam@example.com",
        )
        assert Credit.objects.code_balance(certificate) == 2200
        piece.refresh_from_db()
        assert piece.quantity == 0
        html = client.get(response["Location"], HTTP_HOST=CLASSES, secure=True).content.decode()
        assert "Thank you." in html
        assert f"Gift code ending {certificate.code[-4:]}</span><span>$28.00" in html
        assert "Your card" not in html
        assert "$22.00 stays on the code for next time." in html
        assert "A receipt is on its way to your email." in html

    def it_lets_two_covered_sales_share_the_blank_payment_intent(codes_on):
        piece = _piece(quantity=2)
        certificate = _certificate(10000)
        for n in range(2):
            sales.buy_with_code(
                piece.pk,
                certificate_id=certificate.pk,
                shown_cents=2800,
                buyer_name="Sam",
                buyer_email="s@example.com",
                press=f"{n:032x}",
            )
        assert Sale.objects.filter(stripe_payment_intent_id="").count() == 2

    def it_sells_once_when_the_same_page_is_submitted_twice(codes_on, stripe):
        piece = _piece(quantity=3)
        certificate = _certificate(10000)
        data = {
            "gift_code": certificate.code,
            "gift_shown_cents": "2800",
            "buyer_name": "Sam",
            "buyer_email": "s@x.com",
            "press": PRESS,
        }
        first = _buy(piece, **data)
        second = _buy(piece, **data)
        assert first["Location"] == second["Location"] == f"/p/{piece.uuid}/bought/?code=1"
        assert Sale.objects.count() == 1
        assert Sale.objects.get().stripe_session_id == f"code-{PRESS}"
        assert Credit.objects.code_balance(certificate) == 7200
        piece.refresh_from_db()
        assert piece.quantity == 2

    def it_sends_a_late_second_submit_to_the_sale_not_to_a_used_up_code(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(2800)
        data = {
            "gift_code": certificate.code,
            "gift_shown_cents": "2800",
            "buyer_name": "Sam",
            "buyer_email": "s@x.com",
            "press": PRESS,
        }
        client = Client()
        client.post(f"/p/{piece.uuid}/buy/", data, HTTP_HOST=CLASSES, secure=True)
        second = client.post(f"/p/{piece.uuid}/buy/", data, HTTP_HOST=CLASSES, secure=True)
        assert second["Location"] == f"/p/{piece.uuid}/bought/?code=1"
        assert Sale.objects.count() == 1

    def it_carries_a_fresh_press_token_on_a_covered_page(codes_on):
        certificate = _certificate(5000)
        html = _page(_piece(), gift_code=certificate.code)
        assert 'name="press" value="' in html

    def it_refuses_a_covered_post_with_no_press_token(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(5000)
        response = _buy(
            piece, gift_code=certificate.code, gift_shown_cents="2800", buyer_name="Sam", buyer_email="s@x.com"
        )
        assert response["Location"] == f"/p/{piece.uuid}/"
        assert not Sale.objects.exists()

    def it_asks_again_when_the_name_or_email_is_missing(codes_on, stripe):
        piece = _piece()
        certificate = _certificate(5000)
        response = _buy(
            piece, gift_code=certificate.code, gift_shown_cents="2800", buyer_email="not an email", press=PRESS
        )
        html = response.content.decode()
        assert response.status_code == 200
        assert "Enter your name." in html
        assert "Enter a valid email address." in html
        assert "data-piece-code-applied" in html
        assert not Sale.objects.exists()

    def it_refuses_when_the_code_changed_under_the_lock(codes_on):
        piece = _piece()
        certificate = _certificate(5000)
        with patch("sell.sales.buy_with_code", side_effect=sales.CodeChanged):
            response = Client().post(
                f"/p/{piece.uuid}/buy/",
                {
                    "gift_code": certificate.code,
                    "gift_shown_cents": "2800",
                    "buyer_name": "Sam",
                    "buyer_email": "s@x.com",
                    "press": PRESS,
                },
                HTTP_HOST=CLASSES,
                secure=True,
                follow=True,
            )
        assert "Your gift code changed since you applied it." in response.content.decode()

    def it_goes_back_to_the_piece_when_the_last_copy_went_first(codes_on):
        piece = _piece()
        certificate = _certificate(5000)
        with patch("sell.sales.buy_with_code", return_value=None):
            response = _buy(
                piece,
                gift_code=certificate.code,
                gift_shown_cents="2800",
                buyer_name="Sam",
                buyer_email="s@x.com",
                press=PRESS,
            )
        assert response["Location"] == f"/p/{piece.uuid}/"

    def it_sells_nothing_for_a_piece_no_longer_open_or_a_code_that_no_longer_covers(codes_on):
        certificate = _certificate(5000)
        hidden = _piece(is_hidden=True)
        assert (
            sales.buy_with_code(
                hidden.pk,
                certificate_id=certificate.pk,
                shown_cents=2800,
                buyer_name="S",
                buyer_email="s@x.com",
                press=PRESS,
            )
            is None
        )
        _spend_elsewhere(certificate, 4000)
        with pytest.raises(sales.CodeChanged):
            sales.buy_with_code(
                _piece().pk,
                certificate_id=certificate.pk,
                shown_cents=2800,
                buyer_name="S",
                buyer_email="s@x.com",
                press=PRESS,
            )
        assert not Sale.objects.exists()

    def it_shows_nothing_of_anyone_elses_sale_on_a_bare_return_address(codes_on):
        piece = _piece()
        html = Client().get(f"/p/{piece.uuid}/bought/", {"code": "1"}, HTTP_HOST=CLASSES, secure=True).content.decode()
        assert "Confirming your payment" in html
        assert "Gift code" not in html


def describe_the_receipt():
    def _sale(code_cents: int, card_cents: int) -> Sale:
        piece = _piece()
        certificate = _certificate(5000)
        return Sale.record(
            piece,
            payment_intent="pi_r" if card_cents else "",
            session_id="",
            amount_cents=card_cents,
            buyer_email="sam@example.com",
            code_cents=code_cents,
            certificate_id=certificate.pk,
        )

    def it_names_the_code_part_and_the_card_part():
        context = receipt_context(_sale(2000, 800))
        assert (context["code_paid"], context["card_paid"]) == ("$20.00", "$8.00")
        text = render_to_string("sell/emails/piece_receipt.txt", context)
        assert "Paid by gift code: $20.00" in text
        assert "Paid by card: $8.00" in text
        html = render_to_string("sell/emails/piece_receipt.html", context)
        assert "Paid by gift code" in html

    def it_names_only_the_code_when_it_paid_it_all():
        text = render_to_string("sell/emails/piece_receipt.txt", receipt_context(_sale(2800, 0)))
        assert "Paid by gift code: $28.00" in text
        assert "Paid by card" not in text

    def it_reads_as_before_for_a_card_only_sale():
        context = receipt_context(_sale(0, 2800))
        assert (context["code_paid"], context["card_paid"]) == ("", "$28.00")
        assert "Paid by card: $28.00" in render_to_string("sell/emails/piece_receipt.txt", context)


NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))


def _sold(code_cents: int, *, price: str = "28.00") -> tuple[Sale, GiftCertificate]:
    piece = _piece(price)
    certificate = _certificate(5000)
    card = piece.price_cents - code_cents
    sale = Sale.record(
        piece,
        payment_intent=f"pi_sale{next(_codes)}" if card else "",
        session_id="",
        amount_cents=card,
        code_cents=code_cents,
        certificate_id=certificate.pk if code_cents else None,
    )
    Sale.objects.filter(pk=sale.pk).update(sold_at=NOW - timedelta(days=3))
    return Sale.objects.get(pk=sale.pk), certificate


def describe_the_artists_share():
    def it_is_the_same_split_as_a_card_sale(codes_on):
        card_only, _ = _sold(0)
        covered, _ = _sold(2800)
        assert [cents for _row, cents in covered.split().artists] == [
            cents for _row, cents in card_only.split().artists
        ]

    def it_is_sent_from_the_card_and_the_certificate_by_how_the_sale_was_paid(codes_on):
        sale, certificate = _sold(2000)
        payee = sale.artist_shares.first().member
        payout = Payout.objects.create(payee=payee, sale=sale, amount_cents=1000, due_at=NOW)
        parts = payout.transfer_parts()
        assert [(part.certificate_id, part.cents) for part in parts] == [(None, 285), (certificate.pk, 715)]

    def it_is_sent_wholly_from_the_certificate_when_the_code_paid_it_all(codes_on):
        sale, certificate = _sold(2800)
        payout = Payout.objects.create(
            payee=sale.artist_shares.first().member, sale=sale, amount_cents=1000, due_at=NOW
        )
        assert [(part.certificate_id, part.cents) for part in payout.transfer_parts()] == [(certificate.pk, 1000)]
        assert paid_parts(sale).card_cents == 0

    def it_goes_through_stripe_with_no_payment_intent_when_a_code_paid_it_all(codes_on):
        sale, _ = _sold(2800)
        earnings = payouts._earnings([], [], (), (), payouts._sales().filter(pk=sale.pk))
        assert earnings
        assert all(earning.paid_through_stripe for earning in earnings)

    def it_sends_a_card_only_share_as_one_part(codes_on):
        sale, _ = _sold(0)
        payout = Payout.objects.create(
            payee=sale.artist_shares.first().member, sale=sale, amount_cents=1000, due_at=NOW
        )
        assert [(part.certificate_id, part.cents) for part in payout.transfer_parts()] == [(None, 1000)]


def describe_reconciliation():
    def _line(sale: Sale):
        return _piece_line(piece_sales().get(pk=sale.pk))

    def it_takes_no_card_fee_on_a_sale_the_code_paid_in_full(codes_on):
        sale, _ = _sold(2800)
        line = _line(sale)
        assert (line.gross_cents, line.credit_cents, line.card_cents) == (2800, 2800, 0)
        assert line.net_cents == 2800
        assert "a gift code paid $28.00 with no card fee, so Past Lives keeps $1.11" in line.note
        assert sum(line.shares.values()) == line.net_cents

    def it_takes_the_fixed_fee_on_the_card_part_until_stripes_is_read(codes_on):
        sale, _ = _sold(2000)
        line = _line(sale)
        assert line.credit_cents == 2000
        assert line.net_cents == 2800 - sales.card_fee_cents(800)

    def it_takes_stripes_fee_once_read(codes_on):
        sale, _ = _sold(2000)
        StripeFeeRecord.objects.create(stripe_payment_intent_id=sale.stripe_payment_intent_id, fee_cents=55)
        assert _line(sale).net_cents == 2800 - 55

    def it_counts_the_codes_spend_in_gift_credit(codes_on):
        with patch("django.utils.timezone.now", return_value=NOW):
            _sold(2000)
            summary = gift_credit_summary(DECEMBER)
        assert summary is not None
        assert summary.spent_cents == 2000
        assert summary.spent_count == 1


def describe_the_code_quote():
    def it_plans_the_code_first_then_the_card(codes_on):
        piece = _piece()
        assert sales.plan_with_code(piece, None).card_cents == 2800
        spend = sales.plan_with_code(piece, _certificate(1000))
        assert (spend.code_cents, spend.card_cents) == (1000, 1800)

    def it_names_the_session_key_the_return_page_reads():
        assert public_views.CODE_SALE_SESSION_KEY == "piece_code_sale"
