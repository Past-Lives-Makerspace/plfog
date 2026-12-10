"""BDD specs for buying a piece (#1484, part 4): Yes, buy it, the card hold Checkout, settling it, the return page."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.test import Client

from billing.models import BillingSettings
from billing.views import _dispatch_checkout_completed
from sell import sales
from sell.models import Piece, PieceArtist, Sale, SaleArtist
from tests.membership.factories import MemberFactory
from tests.sell.factories import PieceFactory, SaleFactory

pytestmark = pytest.mark.django_db

CLASSES = "classes.pastlives.space"
STRIPE = "billing.stripe_utils"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.BOOK_BASE_URL = f"https://{CLASSES}"


class FakeStripe:
    """Stripe's PaymentIntents and Checkout Sessions as the piece flow uses them, with every call counted.

    ``hold(...)`` makes a completed Checkout whose card is held: the PaymentIntent waits in
    ``requires_capture`` until a capture charges it or a cancel releases it, as Stripe's does.
    """

    def __init__(self) -> None:
        self.intents: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.captures: list[str] = []
        self.cancels: list[str] = []
        self.created: list[dict[str, Any]] = []

    def hold(
        self, piece: Piece, name: str, *, amount_cents: int | None = None, buyer: dict[str, str] | None = None
    ) -> str:
        """A completed Checkout ``cs_<name>`` for ``piece`` holding ``pi_<name>``; returns the session id.

        ``buyer`` is the ``customer_details`` (name, email) the Shopper gave Checkout; None leaves it null.
        """
        amount = piece.price_cents if amount_cents is None else amount_cents
        self.intents[f"pi_{name}"] = {
            "id": f"pi_{name}",
            "status": "requires_capture",
            "amount": amount,
            "amount_capturable": amount,
            "amount_received": 0,
            "capture_before": None,
        }
        self.sessions[f"cs_{name}"] = {
            "id": f"cs_{name}",
            "status": "complete",
            "payment_status": "unpaid",
            "payment_intent": f"pi_{name}",
            "amount_total": amount,
            "metadata": {"kind": "piece_sale", "piece_id": str(piece.pk)},
            "customer_details": buyer,
        }
        return f"cs_{name}"

    def retrieve_payment_intent(self, *, payment_intent_id: str) -> dict[str, Any]:
        return dict(self.intents[payment_intent_id])

    def capture_payment_intent(self, *, payment_intent_id: str) -> dict[str, Any]:
        self.captures.append(payment_intent_id)
        intent = self.intents[payment_intent_id]
        if intent["status"] != "requires_capture":
            raise RuntimeError("This PaymentIntent could not be captured.")
        intent.update(status="succeeded", amount_received=intent["amount_capturable"], amount_capturable=0)
        return dict(intent)

    def cancel_payment_intent(self, *, payment_intent_id: str) -> dict[str, Any]:
        self.cancels.append(payment_intent_id)
        intent = self.intents[payment_intent_id]
        if intent["status"] != "requires_capture":
            raise RuntimeError("This PaymentIntent could not be canceled.")
        intent.update(status="canceled", amount_capturable=0)
        return dict(intent)

    def retrieve_checkout_session(self, *, session_id: str) -> dict[str, Any]:
        return dict(self.sessions[session_id])

    def create_checkout_session(self, **kwargs: Any) -> dict[str, str]:
        self.created.append(kwargs)
        return {"id": "cs_new", "url": "https://checkout.stripe.com/c/pay/cs_new"}


@pytest.fixture
def stripe() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with (
        patch(f"{STRIPE}.retrieve_payment_intent", side_effect=fake.retrieve_payment_intent),
        patch(f"{STRIPE}.capture_payment_intent", side_effect=fake.capture_payment_intent),
        patch(f"{STRIPE}.cancel_payment_intent", side_effect=fake.cancel_payment_intent),
        patch(f"{STRIPE}.retrieve_checkout_session", side_effect=fake.retrieve_checkout_session),
        patch(f"{STRIPE}.create_checkout_session", side_effect=fake.create_checkout_session),
        patch(f"{STRIPE}.create_refund", side_effect=AssertionError("a piece sale is never refunded")),
    ):
        yield fake


def _piece(**fields: Any) -> Piece:
    """A piece by Wren (60%) and Ada (40%), so frozen shares are visible."""
    wren = MemberFactory(preferred_name="Wren")
    ada = MemberFactory(preferred_name="", full_legal_name="Ada Byron")
    piece = PieceFactory(created_by=wren, **fields)
    PieceArtist.objects.filter(piece=piece).update(share_percent=60)
    PieceArtist.objects.create(piece=piece, member=ada, share_percent=40)
    return piece


def _page(piece: Piece) -> str:
    return Client().get(f"/p/{piece.uuid}/", HTTP_HOST=CLASSES, secure=True).content.decode()


def _buy(piece: Piece | str):
    token = piece if isinstance(piece, str) else piece.uuid
    return Client().post(f"/p/{token}/buy/", HTTP_HOST=CLASSES, secure=True)


def _return(piece: Piece | str, session_id: str | None = None):
    token = piece if isinstance(piece, str) else piece.uuid
    query = {} if session_id is None else {"session_id": session_id}
    return Client().get(f"/p/{token}/bought/", query, HTTP_HOST=CLASSES, secure=True)


def _webhook(stripe: FakeStripe, session_id: str) -> None:
    _dispatch_checkout_completed(
        {"type": "checkout.session.completed", "data": {"object": stripe.sessions[session_id]}}
    )


def describe_yes_buy_it():
    def it_shows_while_the_switch_is_on_and_a_copy_is_left(piece_sales_on):
        html = _page(_piece())
        assert "Yes, buy it</button>" in html
        assert 'method="post"' in html
        assert "No, this isn't it</a>" in html

    def it_is_gone_while_the_switch_is_off():
        assert "Yes, buy it" not in _page(_piece())

    def it_is_gone_once_sold_out(piece_sales_on):
        html = _page(_piece(quantity=0))
        assert "Yes, buy it" not in html
        assert "This piece has sold." in html


def describe_the_checkout_endpoint():
    def it_opens_a_card_hold_at_the_price_tagged_piece_sale_with_no_email(piece_sales_on, stripe):
        piece = _piece(price=Decimal("28.50"))
        response = _buy(piece)
        assert response.status_code == 302
        assert response["Location"] == "https://checkout.stripe.com/c/pay/cs_new"
        [call] = stripe.created
        assert call["hold_only"] is True
        assert call["amount_cents"] == 2850
        assert call["metadata"] == {"kind": "piece_sale", "piece_id": str(piece.pk)}
        assert "customer_email" not in call
        assert call["product_name"] == "Speckled Moon Mug by Wren and Ada Byron"
        assert call["success_url"] == f"https://{CLASSES}/p/{piece.uuid}/bought/?session_id={{CHECKOUT_SESSION_ID}}"
        assert call["cancel_url"] == f"https://{CLASSES}/p/{piece.uuid}/"
        assert call["idempotency_key"].startswith(f"piece-sale-{piece.pk}-")

    def it_gives_each_press_its_own_session(piece_sales_on, stripe):
        piece = _piece()
        _buy(piece)
        _buy(piece)
        assert stripe.created[0]["idempotency_key"] != stripe.created[1]["idempotency_key"]

    def it_refuses_while_the_switch_is_off(stripe):
        piece = _piece()
        response = _buy(piece)
        assert response.status_code == 302
        assert response["Location"] == f"/p/{piece.uuid}/"
        assert stripe.created == []

    def it_refuses_a_sold_out_piece(piece_sales_on, stripe):
        piece = _piece(quantity=0)
        assert _buy(piece)["Location"] == f"/p/{piece.uuid}/"
        assert stripe.created == []

    def it_says_a_hidden_piece_is_no_longer_for_sale_and_an_unknown_address_is_the_wrong_piece(piece_sales_on, stripe):
        hidden = _buy(_piece(is_hidden=True))
        assert hidden.status_code == 404
        assert "This piece is no longer for sale." in hidden.content.decode()
        unknown = _buy("not-a-uuid")
        assert unknown.status_code == 404
        assert "Wrong Piece?" in unknown.content.decode()
        assert stripe.created == []

    def it_takes_a_post_only(piece_sales_on, stripe):
        piece = _piece()
        assert Client().get(f"/p/{piece.uuid}/buy/", HTTP_HOST=CLASSES, secure=True).status_code == 405
        assert stripe.created == []

    def it_goes_back_to_the_piece_with_a_message_when_stripe_fails(piece_sales_on, caplog):
        piece = _piece()
        with patch(f"{STRIPE}.create_checkout_session", side_effect=RuntimeError("stripe down")):
            response = Client().post(f"/p/{piece.uuid}/buy/", HTTP_HOST=CLASSES, secure=True, follow=True)
        assert response.redirect_chain[-1][0] == f"/p/{piece.uuid}/"
        assert "We couldn&#x27;t open the payment page just now." in response.content.decode()
        assert "Checkout failed to open" in caplog.text


def describe_settle():
    def it_charges_the_hold_and_records_one_sale_with_the_shares_frozen(stripe):
        piece = _piece(quantity=2)
        stripe.hold(piece, "a")
        assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.BOUGHT
        sale = Sale.objects.get()
        assert stripe.captures == ["pi_a"]
        assert (sale.piece, sale.price, sale.stripe_payment_intent_id, sale.stripe_session_id) == (
            piece,
            Decimal("28.00"),
            "pi_a",
            "cs_a",
        )
        assert [(row.member.public_name, row.share_percent) for row in sale.artist_shares.select_related("member")] == [
            ("Wren", 60),
            ("Ada Byron", 40),
        ]
        piece.refresh_from_db()
        assert piece.quantity == 1

    def it_freezes_the_shares_so_a_later_edit_moves_nothing(stripe):
        piece = _piece()
        stripe.hold(piece, "a")
        sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")
        PieceArtist.objects.filter(piece=piece).update(share_percent=50)
        assert sorted(SaleArtist.objects.values_list("share_percent", flat=True)) == [40, 60]

    def it_records_what_stripe_charged_as_the_price(stripe):
        piece = _piece()
        stripe.hold(piece, "a", amount_cents=2500)  # the price changed after the Shopper opened Checkout
        sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")
        assert Sale.objects.get().price == Decimal("25.00")

    def it_releases_the_hold_when_none_is_left(stripe):
        piece = _piece(quantity=0)
        stripe.hold(piece, "a")
        assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.JUST_SOLD
        assert (stripe.captures, stripe.cancels) == ([], ["pi_a"])
        assert not Sale.objects.exists()

    def it_releases_the_hold_when_the_piece_is_gone(stripe):
        piece = _piece()
        stripe.hold(piece, "a")
        pk = piece.pk
        piece.delete()
        assert sales.settle(pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.JUST_SOLD
        assert stripe.cancels == ["pi_a"]

    def it_still_sells_a_piece_hidden_while_the_shopper_paid(stripe):
        piece = _piece(is_hidden=True)
        stripe.hold(piece, "a")
        assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.BOUGHT

    def it_changes_nothing_the_second_time(stripe):
        piece = _piece(quantity=2)
        stripe.hold(piece, "a")
        sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")
        assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.BOUGHT
        assert stripe.captures == ["pi_a"]
        assert Sale.objects.count() == 1
        piece.refresh_from_db()
        assert piece.quantity == 1

    def it_reads_a_released_hold_as_just_sold_and_writes_nothing(stripe):
        piece = _piece(quantity=0)
        stripe.hold(piece, "a")
        sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")
        assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.JUST_SOLD
        assert stripe.cancels == ["pi_a"]

    def it_reads_an_unpaid_checkout_as_pending(stripe):
        piece = _piece()
        stripe.hold(piece, "a")
        stripe.intents["pi_a"]["status"] = "requires_payment_method"
        assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.PENDING
        assert not Sale.objects.exists()

    def it_records_a_charge_whose_sale_was_never_committed_and_never_refunds(stripe, caplog):
        piece = _piece(quantity=0)
        stripe.hold(piece, "a")
        stripe.intents["pi_a"].update(status="succeeded", amount_received=2800)
        with caplog.at_level(logging.ERROR, logger="sell.sales"):
            assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.BOUGHT
        assert Sale.objects.get().stripe_payment_intent_id == "pi_a"
        assert "with none left" in caplog.text
        piece.refresh_from_db()
        assert piece.quantity == 0

    def it_raises_for_a_charge_on_a_piece_that_is_gone(stripe, caplog):
        with patch(f"{STRIPE}.retrieve_payment_intent", return_value={"status": "succeeded", "amount_received": 2800}):
            with pytest.raises(sales.SettleUnavailable):
                sales.settle(999999, payment_intent="pi_x", session_id="cs_x")
        assert "which is gone" in caplog.text

    def it_raises_when_stripe_cannot_be_read(stripe):
        piece = _piece()
        with patch(f"{STRIPE}.retrieve_payment_intent", side_effect=RuntimeError("down")):
            with pytest.raises(sales.SettleUnavailable):
                sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")

    def describe_when_a_capture_or_release_call_fails():
        def it_counts_a_capture_whose_reply_was_lost(stripe):
            piece = _piece()
            stripe.hold(piece, "a")

            def lost_reply(*, payment_intent_id: str) -> dict[str, Any]:
                stripe.capture_payment_intent(payment_intent_id=payment_intent_id)
                raise RuntimeError("timeout")

            with patch(f"{STRIPE}.capture_payment_intent", side_effect=lost_reply):
                assert sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a") == sales.Outcome.BOUGHT
            assert Sale.objects.count() == 1

        def it_raises_and_records_nothing_when_the_hold_is_still_there(stripe):
            piece = _piece()
            stripe.hold(piece, "a")
            with patch(f"{STRIPE}.capture_payment_intent", side_effect=RuntimeError("timeout")):
                with pytest.raises(sales.SettleUnavailable):
                    sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")
            assert not Sale.objects.exists()
            piece.refresh_from_db()
            assert piece.quantity == 1

        def it_raises_when_stripe_cannot_be_read_back(stripe):
            piece = _piece(quantity=0)
            stripe.hold(piece, "a")
            read = [stripe.intents["pi_a"]]

            def read_once(*, payment_intent_id: str) -> dict[str, Any]:
                if not read:
                    raise RuntimeError("down")
                return dict(read.pop())

            with (
                patch(f"{STRIPE}.retrieve_payment_intent", side_effect=read_once),
                patch(f"{STRIPE}.cancel_payment_intent", side_effect=RuntimeError("timeout")),
            ):
                with pytest.raises(sales.SettleUnavailable):
                    sales.settle(piece.pk, payment_intent="pi_a", session_id="cs_a")


def describe_two_shoppers_for_the_last_copy():
    def it_charges_the_first_and_releases_the_second_never_charging_or_refunding_it(stripe):
        piece = _piece(quantity=1)
        first = stripe.hold(piece, "a")
        second = stripe.hold(piece, "b")
        _webhook(stripe, first)
        response = _return(piece, second)
        assert "This piece just sold." in response.content.decode()
        assert "Your card was not charged." in response.content.decode()
        assert stripe.captures == ["pi_a"]
        assert stripe.cancels == ["pi_b"]
        assert stripe.intents["pi_b"]["status"] == "canceled"
        assert list(Sale.objects.values_list("stripe_payment_intent_id", flat=True)) == ["pi_a"]
        piece.refresh_from_db()
        assert piece.quantity == 0
        _webhook(stripe, second)  # the second Shopper's webhook, arriving later, changes nothing
        assert (stripe.captures, stripe.cancels, Sale.objects.count()) == (["pi_a"], ["pi_b"], 1)


def describe_the_webhook():
    def it_records_one_sale_and_charges_once_when_delivered_twice(stripe):
        piece = _piece(quantity=3)
        session = stripe.hold(piece, "a")
        _webhook(stripe, session)
        _webhook(stripe, session)
        assert stripe.captures == ["pi_a"]
        assert Sale.objects.count() == 1
        piece.refresh_from_db()
        assert piece.quantity == 2

    def it_ignores_other_kinds(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        stripe.sessions[session]["metadata"] = {"kind": "gift_certificate", "certificate_id": "1"}
        with patch("billing.gift_certificates.mark_issued", return_value="gone"):
            _webhook(stripe, session)
        assert stripe.captures == []

    def it_skips_a_session_with_no_piece_id_or_payment_intent(stripe, caplog):
        piece = _piece()
        session = stripe.hold(piece, "a")
        stripe.sessions[session]["metadata"] = {"kind": "piece_sale"}
        _webhook(stripe, session)
        stripe.sessions[session].update(metadata={"kind": "piece_sale", "piece_id": str(piece.pk)}, payment_intent=None)
        _webhook(stripe, session)
        assert stripe.captures == []
        assert caplog.text.count("has no piece_id") == 2

    def it_raises_for_a_retry_when_stripe_cannot_be_reached(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        with patch(f"{STRIPE}.retrieve_payment_intent", side_effect=RuntimeError("down")):
            with pytest.raises(sales.SettleUnavailable):
                _webhook(stripe, session)


def describe_the_return_page():
    def it_thanks_the_shopper_before_the_webhook_lands_and_the_webhook_then_changes_nothing(stripe):
        piece = _piece(quantity=1, thank_you_line="Enjoy your coffee!")
        session = stripe.hold(piece, "a")
        response = _return(piece, session)
        html = response.content.decode()
        assert response.status_code == 200
        assert "Thank you." in html
        assert "You bought Speckled Moon Mug from Wren and Ada Byron. You can take it with you." in html
        assert "All sales are final." in html
        assert "Enjoy your coffee!" in html
        assert 'content="noindex"' in html
        _webhook(stripe, session)
        assert stripe.captures == ["pi_a"]
        assert Sale.objects.count() == 1

    def it_thanks_the_shopper_with_one_line_on_past_lives(stripe):
        """#1585: the line reuses the public site's own description of Past Lives."""
        piece = _piece()
        html = _return(piece, stripe.hold(piece, "a")).content.decode()
        mission = "Thank you for supporting Past Lives Makerspace, Portland's community workshop for creators, builders, and makers."
        assert html.count("data-piece-mission") == 1
        assert mission.replace("'", "&#x27;") in html or mission in html

    def it_leaves_the_mission_line_off_while_confirming(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        with patch(f"{STRIPE}.retrieve_checkout_session", side_effect=RuntimeError("down")):
            html = _return(piece, session).content.decode()
        assert "data-piece-mission" not in html

    def it_thanks_the_shopper_again_on_a_reload(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        _webhook(stripe, session)
        assert "Thank you." in _return(piece, session).content.decode()
        assert stripe.captures == ["pi_a"]

    def it_opens_for_a_piece_hidden_since(stripe):
        piece = _piece(is_hidden=True)
        session = stripe.hold(piece, "a")
        assert "Thank you." in _return(piece, session).content.decode()

    def it_says_it_is_still_confirming_when_stripe_has_not_answered(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        with patch(f"{STRIPE}.retrieve_checkout_session", side_effect=RuntimeError("down")):
            html = _return(piece, session).content.decode()
        assert "Confirming your payment" in html
        assert "data-piece-check-again" in html
        assert not Sale.objects.exists()

    def it_says_it_is_still_confirming_when_the_settle_cannot_finish(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        with patch(f"{STRIPE}.capture_payment_intent", side_effect=RuntimeError("timeout")):
            with patch(f"{STRIPE}.retrieve_payment_intent", side_effect=[stripe.intents["pi_a"], RuntimeError("down")]):
                html = _return(piece, session).content.decode()
        assert "Confirming your payment" in html
        assert not Sale.objects.exists()

    def it_settles_nothing_for_a_session_that_is_not_this_pieces(stripe):
        piece = _piece()
        other = _piece()
        session = stripe.hold(other, "a")
        assert "Confirming your payment" in _return(piece, session).content.decode()
        stripe.sessions[session]["metadata"] = {"kind": "gift_certificate", "piece_id": str(piece.pk)}
        assert "Confirming your payment" in _return(piece, session).content.decode()
        assert stripe.captures == []

    def it_waits_for_an_open_session_or_a_missing_one(stripe):
        piece = _piece()
        session = stripe.hold(piece, "a")
        stripe.sessions[session].update(status="open", payment_intent="")
        assert "Confirming your payment" in _return(piece, session).content.decode()
        assert "Confirming your payment" in _return(piece).content.decode()
        assert stripe.captures == []

    def it_shows_the_wrong_piece_help_for_an_unknown_address(stripe):
        response = _return("not-a-uuid", "cs_a")
        assert response.status_code == 404
        assert "Wrong Piece?" in response.content.decode()


def describe_the_sale_records():
    def it_reads_plainly():
        sale = SaleFactory(price=Decimal("28.00"))
        assert str(sale) == "Speckled Moon Mug sold for $28.00"
        share = SaleArtist.objects.create(sale=sale, member=sale.piece.created_by, share_percent=100)
        assert str(share).endswith(f"100% of sale {sale.pk}")

    def it_keeps_the_piece_from_being_deleted_at_the_database():
        from django.db.models import ProtectedError

        sale = SaleFactory()
        with pytest.raises(ProtectedError):
            sale.piece.delete()

    def it_never_takes_quantity_below_zero():
        piece = _piece(quantity=0)
        Sale.record(piece, payment_intent="pi_z", session_id="", amount_cents=2800)
        piece.refresh_from_db()
        assert piece.quantity == 0

    def it_opens_for_checkout_only_while_on_sale(piece_sales_on):
        assert _piece().open_for_checkout()
        assert not _piece(quantity=0).open_for_checkout()
        assert not _piece(is_hidden=True).open_for_checkout()
        BillingSettings.objects.filter(pk=1).update(piece_sales_enabled=False)
        assert not _piece().open_for_checkout()
