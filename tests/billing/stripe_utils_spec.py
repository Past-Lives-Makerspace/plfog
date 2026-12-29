"""BDD-style tests for billing.stripe_utils — all Stripe API calls mocked."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

import stripe

from billing import stripe_utils
from tests.billing.factories import StripeAccountFactory

pytestmark = pytest.mark.django_db


def _mock_client() -> MagicMock:
    """Create a mock StripeClient with common nested attributes."""
    client = MagicMock()
    return client


def describe_get_stripe_client():
    def it_returns_a_stripe_client(configured_billing_stripe):
        client = stripe_utils._get_stripe_client()
        assert isinstance(client, stripe.StripeClient)

    def it_raises_when_platform_secret_not_configured():
        from django.core.exceptions import ImproperlyConfigured

        with pytest.raises(ImproperlyConfigured, match="platform secret key is not set"):
            stripe_utils._get_stripe_client()


def describe_create_customer():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_customer_id(mock_get_client):
        client = _mock_client()
        client.v1.customers.create.return_value = MagicMock(id="cus_test_123")
        mock_get_client.return_value = client

        result = stripe_utils.create_customer(email="test@example.com", name="Jane", member_pk=42)

        assert result == "cus_test_123"
        client.v1.customers.create.assert_called_once()
        call_kwargs = client.v1.customers.create.call_args
        assert call_kwargs.kwargs["params"]["email"] == "test@example.com"
        assert call_kwargs.kwargs["options"]["idempotency_key"] == "create-customer-member-42"


def describe_create_setup_intent():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_client_secret_and_id(mock_get_client):
        client = _mock_client()
        client.v1.setup_intents.create.return_value = MagicMock(client_secret="seti_secret_123", id="seti_123")
        mock_get_client.return_value = client

        result = stripe_utils.create_setup_intent(customer_id="cus_test_123")

        assert result == {"client_secret": "seti_secret_123", "setup_intent_id": "seti_123"}
        call_kwargs = client.v1.setup_intents.create.call_args
        assert call_kwargs.kwargs["params"]["usage"] == "off_session"


def describe_retrieve_payment_method():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_card_details(mock_get_client):
        client = _mock_client()
        pm = MagicMock()
        pm.id = "pm_test_456"
        pm.card.brand = "visa"
        pm.card.last4 = "4242"
        client.v1.payment_methods.retrieve.return_value = pm
        mock_get_client.return_value = client

        result = stripe_utils.retrieve_payment_method(payment_method_id="pm_test_456")

        assert result == {"id": "pm_test_456", "brand": "visa", "last4": "4242"}

    @patch("billing.stripe_utils._get_stripe_client")
    def it_handles_no_card(mock_get_client):
        client = _mock_client()
        pm = MagicMock()
        pm.id = "pm_test_789"
        pm.card = None
        client.v1.payment_methods.retrieve.return_value = pm
        mock_get_client.return_value = client

        result = stripe_utils.retrieve_payment_method(payment_method_id="pm_test_789")

        assert result == {"id": "pm_test_789", "brand": "", "last4": ""}


def describe_attach_payment_method():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_attaches_and_leaves_the_customer_default_to_the_cubby_subscriptions(mock_get_client):
        # #978: My Tab charges its card by id; the customer default is what cubby rentals pay from.
        client = _mock_client()
        mock_get_client.return_value = client

        stripe_utils.attach_payment_method(customer_id="cus_123", payment_method_id="pm_456")

        client.v1.payment_methods.attach.assert_called_once_with("pm_456", params={"customer": "cus_123"})
        client.v1.customers.update.assert_not_called()


def describe_detach_payment_method():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_detaches(mock_get_client):
        client = _mock_client()
        mock_get_client.return_value = client

        stripe_utils.detach_payment_method(payment_method_id="pm_456")

        client.v1.payment_methods.detach.assert_called_once_with("pm_456")


def describe_create_payment_intent():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_creates_intent_and_returns_details(mock_get_client):
        client = _mock_client()
        intent = MagicMock()
        intent.id = "pi_test_789"
        intent.status = "succeeded"
        intent.latest_charge = "ch_test_001"
        client.v1.payment_intents.create.return_value = intent

        charge = MagicMock()
        charge.id = "ch_test_001"
        charge.receipt_url = "https://stripe.com/receipt/123"
        client.v1.charges.retrieve.return_value = charge
        mock_get_client.return_value = client

        result = stripe_utils.create_payment_intent(
            customer_id="cus_123",
            payment_method_id="pm_456",
            amount_cents=5000,
            description="Tab charge",
            metadata={"tab_id": "1"},
            idempotency_key="test-key-1",
        )

        assert result == {
            "id": "pi_test_789",
            "status": "succeeded",
            "charge_id": "ch_test_001",
            "receipt_url": "https://stripe.com/receipt/123",
        }
        call_kwargs = client.v1.payment_intents.create.call_args
        assert call_kwargs.kwargs["params"]["off_session"] is True
        assert call_kwargs.kwargs["options"]["idempotency_key"] == "test-key-1"

    @patch("billing.stripe_utils._get_stripe_client")
    def it_handles_no_latest_charge(mock_get_client):
        client = _mock_client()
        intent = MagicMock()
        intent.id = "pi_test_no_charge"
        intent.status = "requires_action"
        intent.latest_charge = None
        client.v1.payment_intents.create.return_value = intent
        mock_get_client.return_value = client

        result = stripe_utils.create_payment_intent(
            customer_id="cus_123",
            payment_method_id="pm_456",
            amount_cents=5000,
            description="Tab charge",
            metadata={},
            idempotency_key="test-key-2",
        )

        assert result["charge_id"] == ""
        assert result["receipt_url"] == ""


def describe_create_checkout_session():
    def _create(client: MagicMock, **extra):
        client.v1.checkout.sessions.create.return_value = MagicMock(id="cs_1", url="https://checkout.example/cs_1")
        with patch("billing.stripe_utils._get_stripe_client", return_value=client):
            stripe_utils.create_checkout_session(
                amount_cents=1500,
                product_name="Lathe orientation",
                customer_email="a@example.com",
                success_url="https://x/s",
                cancel_url="https://x/c",
                metadata={"kind": "orientation_booking"},
                idempotency_key="k",
                **extra,
            )
        return client.v1.checkout.sessions.create.call_args.kwargs["params"]

    def it_charges_at_once_by_default_so_classes_and_reservations_are_unchanged():
        params = _create(_mock_client())
        assert "capture_method" not in params["payment_intent_data"]
        assert "custom_text" not in params
        assert params["line_items"][0]["price_data"]["product_data"] == {"name": "Lathe orientation"}

    def it_offers_cards_only_when_asked():
        # A fine (#1676): nothing that settles days later.
        assert _create(_mock_client(), cards_only=True)["payment_method_types"] == ["card"]

    def it_sends_stripe_exactly_what_it_did_for_every_other_caller():
        assert _create(_mock_client()) == {
            "mode": "payment",
            "line_items": [
                {
                    "quantity": 1,
                    "price_data": {
                        "currency": "usd",
                        "unit_amount": 1500,
                        "product_data": {"name": "Lathe orientation"},
                    },
                }
            ],
            "metadata": {"kind": "orientation_booking"},
            "payment_intent_data": {"metadata": {"kind": "orientation_booking"}},
            "success_url": "https://x/s",
            "cancel_url": "https://x/c",
            "customer_email": "a@example.com",
        }

    def it_fills_in_the_email_a_caller_passes():
        assert _create(_mock_client())["customer_email"] == "a@example.com"

    def it_leaves_the_email_to_stripes_page_when_none_is_passed():
        # #1484: a piece's Shopper gives no email first; Stripe's page asks for it.
        client = _mock_client()
        client.v1.checkout.sessions.create.return_value = MagicMock(id="cs_1", url="https://checkout.example/cs_1")
        with patch("billing.stripe_utils._get_stripe_client", return_value=client):
            stripe_utils.create_checkout_session(
                amount_cents=2800,
                product_name="Speckled Moon Mug by Wren",
                success_url="https://x/s",
                cancel_url="https://x/c",
                metadata={"kind": "piece_sale"},
                idempotency_key="k",
                hold_only=True,
            )
        assert "customer_email" not in client.v1.checkout.sessions.create.call_args.kwargs["params"]

    def it_is_still_passed_an_email_by_every_caller_but_a_piece_sale():
        # #1484 made the email optional without changing any existing caller: each still names one.
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        callers = []
        for path in root.glob("*/*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if (
                    isinstance(node, ast.Call)
                    and getattr(node.func, "attr", getattr(node.func, "id", "")) == "create_checkout_session"
                ):
                    callers.append((path.relative_to(root).as_posix(), {kw.arg for kw in node.keywords}))
        assert len(callers) >= 7
        for where, keywords in callers:
            assert ("customer_email" in keywords) == (where != "sell/sales.py"), where
            assert ("cards_only" in keywords) == (where == "billing/fines.py"), where

    def it_holds_the_card_with_manual_capture_and_says_so_when_asked():
        # #1128: an orientation checkout authorizes the card and charges it only on confirm.
        params = _create(_mock_client(), hold_only=True, hold_note="Your card is held, not charged.")
        assert params["payment_intent_data"]["capture_method"] == "manual"
        assert params["payment_intent_data"]["metadata"] == {"kind": "orientation_booking"}
        assert params["custom_text"] == {"submit": {"message": "Your card is held, not charged."}}
        assert params["line_items"][0]["price_data"]["product_data"]["description"] == "Your card is held, not charged."


def describe_payment_intent_calls():
    def _intent(status: str) -> MagicMock:
        return MagicMock(id="pi_1", status=status, amount=1500, amount_capturable=0, amount_received=1500)

    @patch("billing.stripe_utils._get_stripe_client")
    def it_reads_a_payment_intent(mock_get_client):
        client = _mock_client()
        client.v1.payment_intents.retrieve.return_value = MagicMock(
            id="pi_1", status="requires_capture", amount=1500, amount_capturable=1500, amount_received=0
        )
        mock_get_client.return_value = client
        assert stripe_utils.retrieve_payment_intent(payment_intent_id="pi_1") == {
            "id": "pi_1",
            "status": "requires_capture",
            "amount": 1500,
            "amount_capturable": 1500,
            "amount_received": 0,
            "capture_before": None,
        }
        client.v1.payment_intents.retrieve.assert_called_once_with("pi_1", params={"expand": ["latest_charge"]})

    @patch("billing.stripe_utils._get_stripe_client")
    def it_reads_stripes_capture_deadline_from_the_expanded_charge(mock_get_client):
        client = _mock_client()
        charge = stripe.Charge.construct_from(
            {"id": "ch_1", "object": "charge", "payment_method_details": {"card": {"capture_before": 1_800_000_000}}},
            "sk_test",
        )
        client.v1.payment_intents.retrieve.return_value = MagicMock(
            id="pi_1",
            status="requires_capture",
            amount=1500,
            amount_capturable=1500,
            amount_received=0,
            latest_charge=charge,
        )
        mock_get_client.return_value = client
        assert stripe_utils.retrieve_payment_intent(payment_intent_id="pi_1")["capture_before"] == 1_800_000_000

    @pytest.mark.parametrize(
        "details",
        [None, {"type": "cashapp"}],
    )
    @patch("billing.stripe_utils._get_stripe_client")
    def it_reads_no_deadline_without_card_details(mock_get_client, details):
        client = _mock_client()
        charge = stripe.Charge.construct_from(
            {"id": "ch_1", "object": "charge", "payment_method_details": details}, "sk"
        )
        client.v1.payment_intents.retrieve.return_value = MagicMock(
            id="pi_1",
            status="requires_capture",
            amount=1500,
            amount_capturable=1500,
            amount_received=0,
            latest_charge=charge,
        )
        mock_get_client.return_value = client
        assert stripe_utils.retrieve_payment_intent(payment_intent_id="pi_1")["capture_before"] is None

    @pytest.mark.parametrize(
        "charge",
        [
            "ch_unexpanded",
            stripe.Charge.construct_from({"id": "ch_1", "object": "charge"}, "sk"),
        ],
    )
    @patch("billing.stripe_utils._get_stripe_client")
    def it_reads_no_deadline_from_a_charge_missing_its_fields(mock_get_client, charge):
        client = _mock_client()
        client.v1.payment_intents.retrieve.return_value = stripe.PaymentIntent.construct_from(
            {
                "id": "pi_1",
                "object": "payment_intent",
                "status": "requires_capture",
                "amount": 1500,
                "amount_capturable": 1500,
                "amount_received": 0,
                "latest_charge": charge,
            },
            "sk",
        )
        mock_get_client.return_value = client
        assert stripe_utils.retrieve_payment_intent(payment_intent_id="pi_1")["capture_before"] is None

    @patch("billing.stripe_utils._get_stripe_client")
    def it_reads_no_deadline_from_an_intent_sent_without_a_charge(mock_get_client):
        client = _mock_client()
        client.v1.payment_intents.retrieve.return_value = stripe.PaymentIntent.construct_from(
            {
                "id": "pi_1",
                "object": "payment_intent",
                "status": "requires_capture",
                "amount": 1500,
                "amount_capturable": 1500,
                "amount_received": 0,
            },
            "sk",
        )
        mock_get_client.return_value = client
        assert stripe_utils.retrieve_payment_intent(payment_intent_id="pi_1")["capture_before"] is None

    @patch("billing.stripe_utils._get_stripe_client")
    def it_captures_a_hold_with_no_idempotency_key(mock_get_client):
        client = _mock_client()
        client.v1.payment_intents.capture.return_value = _intent("succeeded")
        mock_get_client.return_value = client
        result = stripe_utils.capture_payment_intent(payment_intent_id="pi_1")
        assert result["status"] == "succeeded"
        assert result["amount_received"] == 1500
        client.v1.payment_intents.capture.assert_called_once_with("pi_1")

    @patch("billing.stripe_utils._get_stripe_client")
    def it_cancels_a_hold(mock_get_client):
        client = _mock_client()
        client.v1.payment_intents.cancel.return_value = _intent("canceled")
        mock_get_client.return_value = client
        assert stripe_utils.cancel_payment_intent(payment_intent_id="pi_1")["status"] == "canceled"
        client.v1.payment_intents.cancel.assert_called_once_with("pi_1")


def describe_construct_webhook_event():
    @patch("billing.stripe_utils.stripe.Webhook.construct_event")
    def it_delegates_to_stripe_sdk(mock_construct, configured_billing_stripe):
        mock_event = MagicMock()
        mock_construct.return_value = mock_event

        result = stripe_utils.construct_webhook_event(payload=b"raw_body", sig_header="sig_123")

        assert result == mock_event
        mock_construct.assert_called_once_with(
            payload=b"raw_body",
            sig_header="sig_123",
            secret="whsec_fake_for_testing",
        )

    def it_raises_when_platform_webhook_secret_not_configured():
        from django.core.exceptions import ImproperlyConfigured

        with pytest.raises(ImproperlyConfigured, match="platform webhook secret is not set"):
            stripe_utils.construct_webhook_event(payload=b"{}", sig_header="t=1,v1=foo")


def describe_active_key_selection():
    def _configure(*, test_mode: bool):
        from billing.models import BillingSettings

        bs = BillingSettings.load()
        bs.test_mode = test_mode
        bs.connect_platform_secret_key = "sk_live_secret"
        bs.connect_platform_webhook_secret = "whsec_live"
        bs.test_connect_platform_secret_key = "sk_test_secret"
        bs.test_connect_platform_webhook_secret = "whsec_test"
        bs.save()
        return bs

    def it_reads_the_test_secret_when_test_mode_on():
        _configure(test_mode=True)
        assert stripe_utils._platform_secret_key() == "sk_test_secret"

    def it_reads_the_live_secret_when_test_mode_off():
        _configure(test_mode=False)
        assert stripe_utils._platform_secret_key() == "sk_live_secret"

    def it_reads_the_test_webhook_secret_when_test_mode_on():
        _configure(test_mode=True)
        assert stripe_utils._platform_webhook_secret() == "whsec_test"

    def it_reads_the_live_webhook_secret_when_test_mode_off():
        _configure(test_mode=False)
        assert stripe_utils._platform_webhook_secret() == "whsec_live"


def describe_verify_platform_credentials():
    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_returns_account_metadata(mock_stripe_client_cls):
        mock_account = MagicMock(
            id="acct_verified_001",
            charges_enabled=True,
            country="US",
        )
        mock_account.business_profile.name = "Past Lives Makerspace"
        client = MagicMock()
        client.v1.accounts.retrieve.return_value = mock_account
        mock_stripe_client_cls.return_value = client

        result = stripe_utils.verify_platform_credentials("sk_test_real")
        assert result["stripe_account_id"] == "acct_verified_001"
        assert result["display_name"] == "Past Lives Makerspace"
        assert result["charges_enabled"] is True
        assert result["country"] == "US"
        client.v1.accounts.retrieve.assert_called_once_with("self")

    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_falls_back_to_account_id_when_no_business_profile_name(mock_stripe_client_cls):
        mock_account = MagicMock(id="acct_no_name", charges_enabled=False, country="")
        mock_account.business_profile = None
        client = MagicMock()
        client.v1.accounts.retrieve.return_value = mock_account
        mock_stripe_client_cls.return_value = client

        result = stripe_utils.verify_platform_credentials("sk_test_real")
        assert result["display_name"] == "acct_no_name"
        assert result["charges_enabled"] is False
        assert result["country"] == ""


def describe_create_refund():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_refunds_the_full_payment_when_amount_is_none(mock_get_client):
        client = _mock_client()
        client.v1.refunds.create.return_value = MagicMock(id="re_full_1", status="succeeded", amount=6500)
        mock_get_client.return_value = client

        result = stripe_utils.create_refund(payment_intent_id="pi_refund_1", idempotency_key="pay-refund-1-a1")

        assert result == {"id": "re_full_1", "status": "succeeded", "amount": 6500}
        call_kwargs = client.v1.refunds.create.call_args
        assert call_kwargs.kwargs["params"] == {"payment_intent": "pi_refund_1"}
        assert call_kwargs.kwargs["options"]["idempotency_key"] == "pay-refund-1-a1"

    @patch("billing.stripe_utils._get_stripe_client")
    def it_passes_the_amount_for_a_partial_refund(mock_get_client):
        client = _mock_client()
        client.v1.refunds.create.return_value = MagicMock(id="re_part_1", status="pending", amount=2000)
        mock_get_client.return_value = client

        result = stripe_utils.create_refund(
            payment_intent_id="pi_refund_2", amount_cents=2000, idempotency_key="pay-refund-2-a1"
        )

        assert result == {"id": "re_part_1", "status": "pending", "amount": 2000}
        call_kwargs = client.v1.refunds.create.call_args
        assert call_kwargs.kwargs["params"] == {"payment_intent": "pi_refund_2", "amount": 2000}

    @patch("billing.stripe_utils._get_stripe_client")
    def it_propagates_stripe_errors(mock_get_client):
        client = _mock_client()
        client.v1.refunds.create.side_effect = stripe.StripeError("Charge has already been refunded.")
        mock_get_client.return_value = client

        with pytest.raises(stripe.StripeError, match="already been refunded"):
            stripe_utils.create_refund(payment_intent_id="pi_refund_3", idempotency_key="pay-refund-3-a1")


def describe_list_refunds_for_payment_intent():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_the_reconciler_shape(mock_get_client):
        client = _mock_client()
        refund_a = MagicMock(id="re_list_1", status="succeeded", amount=5000)
        refund_b = MagicMock(id="re_list_2", status="pending", amount=1000)
        client.v1.refunds.list.return_value = MagicMock(data=[refund_a, refund_b])
        mock_get_client.return_value = client

        result = stripe_utils.list_refunds_for_payment_intent(payment_intent_id="pi_list_1")

        assert result == [
            {"id": "re_list_1", "status": "succeeded", "amount": 5000},
            {"id": "re_list_2", "status": "pending", "amount": 1000},
        ]
        call_kwargs = client.v1.refunds.list.call_args
        assert call_kwargs.kwargs["params"] == {"payment_intent": "pi_list_1"}

    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_empty_when_stripe_has_no_refunds(mock_get_client):
        client = _mock_client()
        client.v1.refunds.list.return_value = MagicMock(data=[])
        mock_get_client.return_value = client

        assert stripe_utils.list_refunds_for_payment_intent(payment_intent_id="pi_list_2") == []


def describe_retrieve_checkout_session():
    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_the_session_fields_a_caller_needs(mock_get):
        client = _mock_client()
        session = MagicMock()
        session.id = "cs_live_1"
        session.url = "https://checkout.stripe.test/c/pay/cs_live_1"
        session.status = "expired"
        session.payment_status = "unpaid"
        session.payment_intent = None
        session.amount_total = 9000
        session.customer_details = None
        client.v1.checkout.sessions.retrieve.return_value = session
        mock_get.return_value = client

        result = stripe_utils.retrieve_checkout_session(session_id="cs_live_1")

        assert result["id"] == "cs_live_1"
        assert result["status"] == "expired"
        assert result["payment_status"] == "unpaid"
        assert result["payment_intent"] == ""
        assert result["amount_total"] == 9000
        assert result["customer_details"] == {}

    @patch("billing.stripe_utils._get_stripe_client")
    def it_returns_the_name_and_email_the_payer_gave_checkout(mock_get):
        client = _mock_client()
        session = MagicMock()
        session.payment_intent = "pi_1"
        session.customer_details.name = "Sam Rivera"
        session.customer_details.email = None
        client.v1.checkout.sessions.retrieve.return_value = session
        mock_get.return_value = client

        result = stripe_utils.retrieve_checkout_session(session_id="cs_live_2")

        assert result["customer_details"] == {"name": "Sam Rivera", "email": ""}

    @patch("billing.stripe_utils._get_stripe_client")
    def it_raises_checkout_session_not_found_when_stripe_says_resource_missing(mock_get):
        """The distinction the abandoned-hold sweep acts on.

        Stripe saying "no such session" is an answer, not a failure to answer, so it is
        raised as its own exception rather than arriving as one more unreachable-Stripe
        error that a caller can only retry.
        """
        client = _mock_client()
        client.v1.checkout.sessions.retrieve.side_effect = stripe.InvalidRequestError(
            "No such checkout.session: cs_test_gone", param="id", code="resource_missing"
        )
        mock_get.return_value = client

        with pytest.raises(stripe_utils.CheckoutSessionNotFound):
            stripe_utils.retrieve_checkout_session(session_id="cs_test_gone")

    @patch("billing.stripe_utils._get_stripe_client")
    def it_lets_every_other_invalid_request_propagate(mock_get):
        # A malformed parameter is our bug, not an answer about the session, and must stay
        # loud rather than being read as "this hold can be released".
        client = _mock_client()
        client.v1.checkout.sessions.retrieve.side_effect = stripe.InvalidRequestError(
            "Received unknown parameter: nope", param="nope", code="parameter_unknown"
        )
        mock_get.return_value = client

        with pytest.raises(stripe.InvalidRequestError):
            stripe_utils.retrieve_checkout_session(session_id="cs_live_1")


# ── Accounts (#1533): which Stripe account a call goes to ────────────────────


def _guild_account(**overrides) -> stripe_utils.Account:
    fields = {"key": "guild:1", "secret_key": "sk_live_guild", "stripe_account_pk": 1, **overrides}
    return stripe_utils.Account(**fields)


def describe_accounts():
    def it_reads_the_platform_account_for_the_mode(configured_billing_stripe):
        account = stripe_utils.platform_account()
        assert (account.key, account.secret_key, account.webhook_secret, account.is_guild) == (
            "platform",
            "sk_test_fake_for_testing",
            "whsec_fake_for_testing",
            False,
        )

    def it_lists_only_linked_guild_accounts():
        linked = StripeAccountFactory(secret_key="sk_live_linked", webhook_secret="whsec_linked")
        StripeAccountFactory(removed_at=timezone.now(), secret_key="", webhook_secret="")
        [account] = stripe_utils.guild_accounts()
        assert (account.stripe_account_pk, account.secret_key, account.webhook_secret) == (
            linked.pk,
            "sk_live_linked",
            "whsec_linked",
        )

    @pytest.mark.parametrize(
        "call",
        [
            lambda a: stripe_utils.create_customer(email="e@example.com", name="Nim", member_pk=1, account=a),
            lambda a: stripe_utils.retrieve_subscription(subscription_id="sub_g", account=a),
            lambda a: stripe_utils.move_subscription_card_to_customer(
                customer_id="cus_g", subscription_id="sub_g", payment_method_id="pm_g", account=a
            ),
            lambda a: stripe_utils.update_subscription_amount(
                subscription_id="sub_g", item_id="si_g", product_id="prod_g", amount_cents=1500, account=a
            ),
            lambda a: stripe_utils.set_subscription_cancel_at_period_end(
                subscription_id="sub_g", cancel=True, account=a
            ),
            lambda a: stripe_utils.cancel_subscription(subscription_id="sub_g", account=a),
            lambda a: stripe_utils.cancel_subscription(subscription_id="sub_g", idempotency_key="k", account=a),
            lambda a: stripe_utils.invoice_payment_intent(invoice_id="in_g", account=a),
            lambda a: stripe_utils.expire_checkout_session(session_id="cs_g", account=a),
            lambda a: stripe_utils.retrieve_checkout_session(session_id="cs_g", account=a),
            lambda a: stripe_utils.create_refund(payment_intent_id="pi_g", idempotency_key="k", account=a),
            lambda a: stripe_utils.create_payment_method_portal_session(
                customer_id="cus_g", return_url="https://example.com/back", account=a
            ),
            lambda a: stripe_utils.create_subscription_checkout_session(
                customer_id="cus_g",
                amount_cents=1500,
                product_name="Cubby G1",
                description="Cubby G1",
                success_url="https://example.com/ok",
                cancel_url="https://example.com/back",
                metadata={},
                idempotency_key="k",
                expires_at=1,
                account=a,
            ),
        ],
    )
    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_talks_to_the_guilds_account_and_never_the_platforms(mock_client_cls, call):
        # No platform key is configured here, so a helper that reached for it would raise.
        call(_guild_account())
        mock_client_cls.assert_called_once_with("sk_live_guild")

    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_opens_the_billing_portal_on_the_guild_accounts_own_configuration(mock_client_cls):
        stripe_utils.create_payment_method_portal_session(
            customer_id="cus_g",
            return_url="https://example.com/back",
            account=_guild_account(portal_configuration_id="bpc_g"),
        )
        params = mock_client_cls.return_value.v1.billing_portal.sessions.create.call_args.kwargs["params"]
        assert params["configuration"] == "bpc_g"

    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_leaves_the_portal_configuration_out_without_one(mock_client_cls):
        stripe_utils.create_payment_method_portal_session(
            customer_id="cus_g", return_url="https://example.com/back", account=_guild_account()
        )
        params = mock_client_cls.return_value.v1.billing_portal.sessions.create.call_args.kwargs["params"]
        assert "configuration" not in params

    @patch("billing.stripe_utils._get_stripe_client")
    def it_leaves_the_platforms_portal_on_its_dashboard_default(mock_get_client):
        stripe_utils.create_payment_method_portal_session(customer_id="cus_p", return_url="https://example.com/back")
        params = mock_get_client.return_value.v1.billing_portal.sessions.create.call_args.kwargs["params"]
        assert "configuration" not in params

    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_never_retries_a_guild_accounts_miss_on_the_previous_account(mock_client_cls, configured_billing_stripe):
        configured_billing_stripe.previous_secret_key = "sk_live_previous"
        configured_billing_stripe.save()
        client = mock_client_cls.return_value
        client.v1.refunds.create.side_effect = stripe.InvalidRequestError("no", param=None, code="resource_missing")
        with pytest.raises(stripe.InvalidRequestError):
            stripe_utils.create_refund(payment_intent_id="pi_g", idempotency_key="k", account=_guild_account())
        mock_client_cls.assert_called_once_with("sk_live_guild")


def _signed(secret: str, payload: bytes) -> str:
    timestamp = int(time.time())
    signature = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature}"


_PAYLOAD = json.dumps(
    {"id": "evt_1533", "object": "event", "type": "customer.subscription.updated", "data": {"object": {"id": "sub_g"}}}
).encode()


def describe_verify_webhook_event():
    def it_says_the_platform_signed_a_platform_event(configured_billing_stripe):
        event, account = stripe_utils.verify_webhook_event(
            payload=_PAYLOAD, sig_header=_signed("whsec_fake_for_testing", _PAYLOAD)
        )
        assert event is not None and event.type == "customer.subscription.updated"
        assert (account.key, account.is_guild, account.secret_key) == ("platform", False, "sk_test_fake_for_testing")

    def it_says_the_platform_signed_a_connected_accounts_event(configured_billing_stripe):
        configured_billing_stripe.connect_accounts_webhook_secret = "whsec_accounts"
        configured_billing_stripe.save()
        event, account = stripe_utils.verify_webhook_event(
            payload=_PAYLOAD, sig_header=_signed("whsec_accounts", _PAYLOAD)
        )
        assert event is not None and account.key == "platform"

    def it_says_the_previous_account_signed_its_event(configured_billing_stripe):
        configured_billing_stripe.previous_secret_key = "sk_live_previous"
        configured_billing_stripe.previous_webhook_secret = "whsec_previous"
        configured_billing_stripe.save()
        event, account = stripe_utils.verify_webhook_event(
            payload=_PAYLOAD, sig_header=_signed("whsec_previous", _PAYLOAD)
        )
        assert event is not None
        assert (account.key, account.secret_key, account.webhook_secret, account.is_guild) == (
            "previous",
            "sk_live_previous",
            "whsec_previous",
            False,
        )

    def it_says_which_guild_account_signed_its_event(configured_billing_stripe):
        StripeAccountFactory(webhook_secret="whsec_other_guild")
        row = StripeAccountFactory(webhook_secret="whsec_this_guild")
        event, account = stripe_utils.verify_webhook_event(
            payload=_PAYLOAD, sig_header=_signed("whsec_this_guild", _PAYLOAD)
        )
        assert event is not None and event.type == "customer.subscription.updated"
        assert account == row.account()

    def it_raises_the_platforms_error_when_no_secret_matches(configured_billing_stripe):
        configured_billing_stripe.connect_accounts_webhook_secret = "whsec_accounts"
        configured_billing_stripe.save()
        StripeAccountFactory(webhook_secret="whsec_this_guild")
        with pytest.raises(stripe.SignatureVerificationError):
            stripe_utils.verify_webhook_event(payload=_PAYLOAD, sig_header=_signed("whsec_nobody", _PAYLOAD))


def describe_guild_account_cards():
    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_makes_a_portal_configuration_for_card_updates(mock_client_cls):
        mock_client_cls.return_value.v1.billing_portal.configurations.create.return_value = MagicMock(id="bpc_new")
        assert stripe_utils.create_portal_configuration(account=_guild_account()) == "bpc_new"
        params = mock_client_cls.return_value.v1.billing_portal.configurations.create.call_args.kwargs["params"]
        assert params["features"]["payment_method_update"] == {"enabled": True}

    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_sets_the_card_on_the_subscription_and_never_the_customer(mock_client_cls):
        stripe_utils.set_subscription_card(subscription_id="sub_g", payment_method_id="pm_g", account=_guild_account())
        client = mock_client_cls.return_value
        client.v1.subscriptions.update.assert_called_once_with("sub_g", params={"default_payment_method": "pm_g"})
        client.v1.customers.update.assert_not_called()

    @patch("billing.stripe_utils.stripe.StripeClient")
    def it_reads_the_customers_default_card(mock_client_cls):
        customers = mock_client_cls.return_value.v1.customers
        customers.retrieve.return_value = MagicMock(invoice_settings=MagicMock(default_payment_method="pm_def"))
        assert stripe_utils.customer_default_payment_method(customer_id="cus_g", account=_guild_account()) == "pm_def"
        customers.retrieve.return_value = MagicMock(invoice_settings=None)
        assert stripe_utils.customer_default_payment_method(customer_id="cus_g", account=_guild_account()) == ""
