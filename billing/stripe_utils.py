"""Thin wrapper for all Stripe API calls. All Stripe interactions go through here.

All Stripe credentials (platform secret key, webhook signing secret) live in the
`BillingSettings` singleton row in the database — no environment variables. The
only Stripe-related env var still in use is `STRIPE_FIELD_ENCRYPTION_KEY`, which
is the Fernet key that encrypts secrets at rest.

Since v1.5.0, all charges route through a single platform Stripe account — no
more destination charges to per-guild Connect accounts, no more direct-keys
Checkout sessions. Revenue split to guilds is reconciled via the admin Reports
page (Payments → Reports) and paid out manually.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, cast

import stripe
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from stripe.params import (
    PaymentIntentRetrieveParams,
    RefundCreateParams,
    SubscriptionCancelParams,
    SubscriptionListParams,
    SubscriptionUpdateParams,
)
from stripe.params.billing_portal import ConfigurationCreateParams
from stripe.params.billing_portal import SessionCreateParams as PortalSessionCreateParams
from stripe.params.checkout import (
    SessionCreateParams,
    SessionCreateParamsLineItemPriceDataProductData,
    SessionCreateParamsPaymentIntentData,
)

if TYPE_CHECKING:
    from billing.models import BillingSettings

_T = TypeVar("_T")

logger = logging.getLogger(__name__)

CLASS_CHECKOUT_SESSION_LIFETIME = timedelta(hours=1)
"""How long a class Checkout Session stays payable before Stripe expires it server-side.

Mirrors the orientation flow's ``_CHECKOUT_SESSION_LIFETIME``, for the same reason: a
registrant reads the waiver before checkout, not during it, so an hour is generous for
the card step and short enough that an abandoned signup stops holding a seat the same
morning. Stripe's default is 24 hours, which is what let 14 production rows sit on seats
for up to 115 days. The classes hold sweep's age threshold is deliberately longer than
this (``classes.models.ABANDONED_HOLD_SWEEP_AGE``), so the backstop never races a
checkout Stripe still considers live.
"""


def _billing_settings() -> BillingSettings:
    """Lazy import to avoid circular dependency between models and stripe_utils."""
    from billing.models import BillingSettings as _BS

    return _BS.load()


def _platform_secret_key() -> str:
    bs = _billing_settings()
    if not bs.active_secret_key:
        raise ImproperlyConfigured(
            "Stripe platform secret key is not set. Configure it in the admin Payments dashboard → Stripe tab."
        )
    return bs.active_secret_key


def _platform_webhook_secret() -> str:
    bs = _billing_settings()
    if not bs.active_webhook_secret:
        raise ImproperlyConfigured(
            "Stripe platform webhook secret is not set. Configure it in the admin Payments dashboard → Stripe tab."
        )
    return bs.active_webhook_secret


def _get_stripe_client() -> stripe.StripeClient:
    """Get a Stripe client configured with the platform secret key (from DB)."""
    return stripe.StripeClient(_platform_secret_key())


# ---------------------------------------------------------------------------
# Accounts (#1533): which Stripe account a call goes to
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    """One Stripe account the portal talks to, and the key it talks with.

    ``platform`` is Past Lives' own account in the current mode and ``previous`` the one before the
    switch (#702), both read from ``BillingSettings``; a guild's own account (``stripe_account_pk``
    set) comes from a ``billing.StripeAccount`` row (#1533). Every helper below that touches a cubby
    rental's objects takes an ``account``, and ``None`` means the platform, so a caller that has never
    heard of guild accounts is unchanged. Stripe ids belong to one account, so an object is only ever
    read, changed or refunded on the account it was made on.
    """

    PLATFORM: ClassVar[str] = "platform"
    PREVIOUS: ClassVar[str] = "previous"

    key: str
    secret_key: str
    webhook_secret: str = ""
    portal_configuration_id: str = ""
    stripe_account_pk: int | None = None

    @property
    def is_guild(self) -> bool:
        """Whether this is a guild's own account rather than Past Lives' platform or previous one."""
        return self.stripe_account_pk is not None

    def client(self) -> stripe.StripeClient:
        """A client that talks to this account."""
        return stripe.StripeClient(self.secret_key)


def platform_account() -> Account:
    """Past Lives' own account in the current mode, with its platform webhook secret.

    Raises:
        ImproperlyConfigured: No platform secret key is set for the mode.
    """
    bs = _billing_settings()
    return Account(key=Account.PLATFORM, secret_key=_platform_secret_key(), webhook_secret=bs.active_webhook_secret)


def guild_accounts() -> list[Account]:
    """Every linked guild account (#1533): the ones a webhook may come from and a rental may live on."""
    from billing.models import StripeAccount

    return [row.account() for row in StripeAccount.objects.all()]


def _client_for(account: Account | None) -> stripe.StripeClient:
    """The client for ``account``, or the platform's when ``None``."""
    return account.client() if account is not None else _get_stripe_client()


# ---------------------------------------------------------------------------
# Previous account (#702): remove this block once PLM FOG closes
# ---------------------------------------------------------------------------
# plfog moved to a new Stripe account; payments made before the switch live on the
# previous one. Stripe ids belong to one account, so ``resource_missing`` on the active
# account is a definitive "not here" and the call is retried once on the previous
# account. Only calls on an object that already exists go through here; creation calls
# never do, so nothing new is ever made on the previous account.


def _on_owning_account(call: Callable[[stripe.StripeClient], _T], *, account: Account | None = None) -> _T:
    """Run ``call`` on the active account, or on the previous one when the active one has no such object.

    With ``account`` (a guild's own, #1533) the call runs there and nowhere else: a guild's account has
    no previous account behind it.
    """
    if account is not None:
        return call(account.client())
    try:
        return call(_get_stripe_client())
    except stripe.InvalidRequestError as exc:
        previous_key = _billing_settings().active_previous_secret_key
        if exc.code != "resource_missing" or not previous_key:
            raise
        return call(stripe.StripeClient(previous_key))


_PREVIOUS_ACCOUNT_IGNORED_EVENTS = ("setup_intent.", "payment_method.")
"""Event type prefixes acknowledged and ignored when the previous account sends them.

Only the payment and refund lifecycle (charge, refund, checkout session, payment intent,
dispute) is handled from the previous account. Saved cards are the active account's:
copied cards keep their ids, so a ``payment_method.detached`` on the previous account
must not clear a card that still works on the active one, and a ``setup_intent`` there
would look its card up on the wrong account.
"""


def _previous_account_event(*, payload: bytes, sig_header: str, bs: BillingSettings) -> stripe.Event | None:
    """Verify ``payload`` with the previous account's webhook secret; ``None`` for an event plfog ignores there.

    Raises:
        stripe.SignatureVerificationError: No previous secret is set, or it does not match.
    """
    secret = bs.active_previous_webhook_secret
    if not secret:
        raise stripe.SignatureVerificationError("No previous account webhook secret is set.", sig_header)
    event = stripe.Webhook.construct_event(payload=payload, sig_header=sig_header, secret=secret)
    if event.type.startswith(_PREVIOUS_ACCOUNT_IGNORED_EVENTS):
        logger.info("Ignored %s %s from the previous Stripe account.", event.type, event.id)
        return None
    return event


# ---------------------------------------------------------------------------


def create_customer(*, email: str, name: str, member_pk: int, account: Account | None = None) -> str:
    """Create a Stripe customer and return the customer ID.

    Uses an idempotency key based on member_pk to prevent duplicate customers. A customer belongs to
    one account, so a member renting on a guild's own account (#1533) gets one there too; Stripe
    scopes idempotency keys per account, so the same key serves.
    """
    client = _client_for(account)
    customer = client.v1.customers.create(
        params={"email": email, "name": name, "metadata": {"member_pk": str(member_pk)}},
        options={"idempotency_key": f"create-customer-member-{member_pk}"},
    )
    return customer.id


#: The ``metadata.kind`` on a SetupIntent the My Tab card page makes. ``setup_intent.succeeded``
#: saves a card onto the Tab only for these, so a card the member adds elsewhere on the same Stripe
#: customer (the Billing Portal behind a cubby's Manage Payment, #978) never replaces the Tab's.
TAB_SETUP_INTENT_KIND = "tab_payment_method"


def create_setup_intent(*, customer_id: str) -> dict[str, str]:
    """Create a Stripe SetupIntent for collecting a payment method.

    Returns dict with 'client_secret' and 'setup_intent_id'.
    Includes usage='off_session' for future off-session charges (SCA/3DS compliance).
    Tagged ``kind=tab_payment_method`` (:data:`TAB_SETUP_INTENT_KIND`).
    """
    client = _get_stripe_client()
    intent = client.v1.setup_intents.create(
        params={
            "customer": customer_id,
            "usage": "off_session",
            "payment_method_types": ["card"],
            "metadata": {"kind": TAB_SETUP_INTENT_KIND},
        },
    )
    return {"client_secret": intent.client_secret or "", "setup_intent_id": intent.id}


def retrieve_payment_method(*, payment_method_id: str) -> dict[str, Any]:
    """Retrieve a payment method's details from Stripe.

    Returns dict with 'id', 'brand', 'last4'.
    """
    client = _get_stripe_client()
    pm = client.v1.payment_methods.retrieve(payment_method_id)
    return {
        "id": pm.id,
        "brand": pm.card.brand if pm.card else "",
        "last4": pm.card.last4 if pm.card else "",
    }


def attach_payment_method(*, customer_id: str, payment_method_id: str) -> None:
    """Attach a payment method to a customer, leaving the customer's default card alone.

    My Tab charges its card by id (:func:`create_payment_intent`), so it never needs the default.
    The default belongs to the cubby subscriptions (#978), which pay from it once
    :func:`move_subscription_card_to_customer` has put their card there; a Tab card made the
    default would take over their billing, and removing it would leave them no card at all.
    """
    client = _get_stripe_client()
    client.v1.payment_methods.attach(
        payment_method_id,
        params={"customer": customer_id},
    )


def detach_payment_method(*, payment_method_id: str) -> None:
    """Detach a payment method from its customer."""
    client = _get_stripe_client()
    client.v1.payment_methods.detach(payment_method_id)


def create_payment_intent(
    *,
    customer_id: str,
    payment_method_id: str,
    amount_cents: int,
    description: str,
    metadata: dict[str, str],
    idempotency_key: str,
) -> dict[str, Any]:
    """Create a Stripe PaymentIntent for an off-session charge.

    Returns dict with 'id', 'status', 'charge_id', 'receipt_url'.
    The idempotency_key is REQUIRED to prevent duplicate charges.
    """
    client = _get_stripe_client()
    intent = client.v1.payment_intents.create(
        params={
            "customer": customer_id,
            "payment_method": payment_method_id,
            "amount": amount_cents,
            "currency": "usd",
            "description": description,
            "metadata": metadata,
            "off_session": True,
            "confirm": True,
        },
        options={"idempotency_key": idempotency_key},
    )
    # Extract charge details if available
    charge_id = ""
    receipt_url = ""
    if intent.latest_charge:
        charge = client.v1.charges.retrieve(str(intent.latest_charge))
        charge_id = charge.id
        receipt_url = charge.receipt_url or ""

    return {
        "id": intent.id,
        "status": intent.status,
        "charge_id": charge_id,
        "receipt_url": receipt_url,
    }


def create_checkout_session(
    *,
    amount_cents: int,
    product_name: str,
    success_url: str,
    cancel_url: str,
    metadata: dict[str, str],
    idempotency_key: str,
    customer_email: str | None = None,
    expires_at: int | None = None,
    hold_only: bool = False,
    hold_note: str = "",
    cards_only: bool = False,
) -> dict[str, str]:
    """Create a hosted Stripe Checkout Session for a one-off payment.

    Purpose-neutral: callers convey what is being bought via ``metadata["kind"]``
    (``"class_registration"``, ``"orientation_booking"``, …) and the matching
    ``checkout.session.completed`` handler self-filters on it. Stripe collects
    card details on its hosted page, then redirects back to ``success_url``.

    ``expires_at`` is an optional unix timestamp (Stripe allows 30 min–24 h out)
    after which the session dies server-side and fires ``checkout.session.expired``.

    ``hold_only`` places a hold on the card instead of charging it (Stripe manual capture,
    #1128): the PaymentIntent waits in ``requires_capture`` until :func:`capture_payment_intent`
    charges it or :func:`cancel_payment_intent` releases it, and Stripe releases it on its own
    after 7 days. ``hold_note`` is the line shown under the item and above the pay button
    saying so. Orientations and piece sales (#1484) use it; every other checkout charges at once.

    ``customer_email`` fills in the payer's email; ``None`` leaves it out, and Stripe's page asks
    for it (a piece's Shopper, #1484). Every other caller passes one, so its session is unchanged.

    ``cards_only`` offers cards and nothing else (a fine, #1676); without it the methods are whatever the
    Stripe dashboard has turned on, a bank debit that settles days later included.

    Returns dict with 'id' and 'url' (the hosted Checkout page).
    The idempotency_key is REQUIRED to prevent duplicate sessions on retry.
    """
    client = _get_stripe_client()
    product: SessionCreateParamsLineItemPriceDataProductData = {"name": product_name}
    intent_data: SessionCreateParamsPaymentIntentData = {"metadata": metadata}
    if hold_only:
        intent_data["capture_method"] = "manual"
    if hold_note:
        product["description"] = hold_note
    params: SessionCreateParams = {
        "mode": "payment",
        "line_items": [
            {
                "quantity": 1,
                "price_data": {
                    "currency": "usd",
                    "unit_amount": amount_cents,
                    "product_data": product,
                },
            }
        ],
        "metadata": metadata,
        "payment_intent_data": intent_data,
        "success_url": success_url,
        "cancel_url": cancel_url,
    }
    if customer_email is not None:
        params["customer_email"] = customer_email
    if hold_note:
        params["custom_text"] = {"submit": {"message": hold_note}}
    if expires_at is not None:
        params["expires_at"] = expires_at
    if cards_only:
        params["payment_method_types"] = ["card"]
    session = client.v1.checkout.sessions.create(
        params=params,
        options={"idempotency_key": idempotency_key},
    )
    return {"id": session.id, "url": session.url or ""}


def create_class_checkout_session(
    *,
    amount_cents: int,
    product_name: str,
    customer_email: str,
    success_url: str,
    cancel_url: str,
    metadata: dict[str, str],
    idempotency_key: str,
) -> dict[str, str]:
    """Create a Checkout Session for a class registration — delegates to :func:`create_checkout_session`.

    Stamps ``expires_at`` one hour out (:data:`CLASS_CHECKOUT_SESSION_LIFETIME`) so an
    abandoned checkout dies on Stripe's side and fires ``checkout.session.expired``, which
    is what releases the seat it was holding. Applied here rather than at the call site so
    every class session gets it, including the replacement one a resumed signup mints.
    """
    return create_checkout_session(
        amount_cents=amount_cents,
        product_name=product_name,
        customer_email=customer_email,
        success_url=success_url,
        cancel_url=cancel_url,
        metadata=metadata,
        idempotency_key=idempotency_key,
        expires_at=int((timezone.now() + CLASS_CHECKOUT_SESSION_LIFETIME).timestamp()),
    )


def expire_checkout_session(*, session_id: str, account: Account | None = None) -> None:
    """Expire an open Checkout Session so its hosted page can no longer take payment.

    Called best-effort when a seat hold is released — an open Stripe tab must not
    be able to pay for a booking that no longer exists. Stripe errors propagate;
    callers swallow them (the session's own ``expires_at`` is the backstop).
    """
    _on_owning_account(lambda client: client.v1.checkout.sessions.expire(session_id), account=account)


class CheckoutSessionNotFound(Exception):
    """Stripe has no Checkout Session with this id, and never will.

    Separated from every other Stripe failure because the two mean opposite things to a
    caller deciding whether to act. A timeout, a 500 or a rate limit is Stripe declining to
    answer: ask again later. ``resource_missing`` is Stripe answering — this account has no
    such session — and no amount of retrying changes it.

    In practice it means the stored id belongs to somewhere else: a test-mode id left behind
    after the keys moved to live, or a row from a different Stripe account. Either way the
    id can never be verified and can never turn out to have been paid.
    """


def retrieve_checkout_session(*, session_id: str, account: Account | None = None) -> dict[str, Any]:
    """Retrieve a Checkout Session — the Stripe-verified hold-release check.

    Returns dict with 'id', 'url', 'status' (``open`` / ``complete`` / ``expired``),
    'payment_status' (``paid`` / ``unpaid`` / ``no_payment_required``),
    'payment_intent', 'amount_total', and 'customer_details' (the payer's 'name' and 'email',
    #1584). Stripe errors propagate — callers
    treat an unreachable Stripe as "unknown" and keep the hold.

    Raises:
        CheckoutSessionNotFound: Stripe knows no such session. A definitive answer, not a
            failure to answer, so a caller may act on it rather than retrying forever.
    """
    try:
        session = _on_owning_account(lambda client: client.v1.checkout.sessions.retrieve(session_id), account=account)
    except stripe.InvalidRequestError as exc:
        # resource_missing is the only InvalidRequestError that means "no such object".
        # The rest (a malformed parameter, a bad API version) are our bug and must keep
        # propagating loudly rather than being read as an answer about the session.
        if exc.code == "resource_missing":
            raise CheckoutSessionNotFound(session_id) from exc
        raise
    return {
        "id": session.id,
        "url": session.url or "",
        "status": session.status or "",
        "payment_status": session.payment_status or "",
        "payment_intent": str(session.payment_intent) if session.payment_intent else "",
        "amount_total": session.amount_total,
        "subscription": _expandable_id(session.subscription),
        "invoice": _expandable_id(session.invoice),
        "metadata": session.metadata.to_dict() if session.metadata else {},
        "customer_details": _customer_details(session.customer_details),
    }


def _customer_details(details: Any) -> dict[str, str]:
    """The name and email the payer gave Checkout, in the webhook's ``customer_details`` shape; {} with none."""
    if not details:
        return {}
    return {"name": details.name or "", "email": details.email or ""}


def _expandable_id(value: Any) -> str:
    """The id of an expandable field, whether Stripe sent the id or the object; "" when empty."""
    if not value:
        return ""
    return value if isinstance(value, str) else str(value.id)


def _capture_before(intent: stripe.PaymentIntent) -> int | None:
    """Stripe's deadline to charge a card hold (unix seconds), when the expanded latest charge carries one."""
    # A Stripe object raises on a field it was not sent, so every step reads with a default; a
    # charge on any other method has no card, and an unexpanded charge is only its id.
    charge = getattr(intent, "latest_charge", None)
    if not isinstance(charge, stripe.Charge):
        return None
    details = getattr(charge, "payment_method_details", None)
    card = getattr(details, "card", None) if details is not None else None
    return getattr(card, "capture_before", None) if card is not None else None


def _intent_dict(intent: stripe.PaymentIntent) -> dict[str, Any]:
    """The PaymentIntent fields a card hold (#1128) is decided on."""
    return {
        "id": intent.id,
        "status": intent.status,
        "amount": intent.amount,
        "amount_capturable": intent.amount_capturable,
        "amount_received": intent.amount_received,
        "capture_before": _capture_before(intent),
    }


def retrieve_payment_intent(*, payment_intent_id: str) -> dict[str, Any]:
    """A PaymentIntent's status and amounts, from whichever account holds it.

    Returns dict with 'id', 'status' (``requires_capture`` for a card hold, ``succeeded`` once
    charged, ``canceled`` once released, ...), 'amount', 'amount_capturable' (what a hold can
    still charge), 'amount_received' (what was charged) and 'capture_before' (Stripe's deadline
    to charge a card hold, unix seconds, or ``None``; read from the latest charge, expanded
    here). Stripe errors propagate.
    """
    params: PaymentIntentRetrieveParams = {"expand": ["latest_charge"]}
    return _intent_dict(
        _on_owning_account(lambda client: client.v1.payment_intents.retrieve(payment_intent_id, params=params))
    )


def capture_payment_intent(*, payment_intent_id: str) -> dict[str, Any]:
    """Charge a card hold in full (#1128). Returns :func:`retrieve_payment_intent`'s dict.

    No idempotency key: Stripe captures a PaymentIntent once and refuses a second capture, and
    a key would replay a transient failure for 24 hours. The caller reads the PaymentIntent
    back after any error to learn what really happened. Stripe errors propagate.
    """
    return _intent_dict(_on_owning_account(lambda client: client.v1.payment_intents.capture(payment_intent_id)))


def cancel_payment_intent(*, payment_intent_id: str) -> dict[str, Any]:
    """Release a card hold without charging it (#1128). Returns :func:`retrieve_payment_intent`'s dict.

    Cancelling a ``requires_capture`` PaymentIntent gives the held amount back to the card.
    No idempotency key, for the reason :func:`capture_payment_intent` gives; a second cancel
    is refused by Stripe and the caller reads the PaymentIntent back. Stripe errors propagate.
    """
    return _intent_dict(_on_owning_account(lambda client: client.v1.payment_intents.cancel(payment_intent_id)))


def create_refund(
    *,
    payment_intent_id: str,
    amount_cents: int | None = None,
    idempotency_key: str,
    account: Account | None = None,
) -> dict[str, Any]:
    """Refund a PaymentIntent — full refund when ``amount_cents`` is ``None``.

    Returns dict with 'id' (the Stripe ``re_…`` refund id), 'status', and 'amount'.
    The idempotency_key is REQUIRED so a retried request never double-refunds.
    Stripe errors propagate — the caller (``billing.refunds``) handles them loudly. A payment
    made on the previous Stripe account is refunded there (#702), and one on a guild's own
    account there (#1533, ``account``).
    """
    params: RefundCreateParams = {"payment_intent": payment_intent_id}
    if amount_cents is not None:
        params["amount"] = amount_cents
    refund = _on_owning_account(
        lambda client: client.v1.refunds.create(params=params, options={"idempotency_key": idempotency_key}),
        account=account,
    )
    return {"id": refund.id, "status": refund.status, "amount": refund.amount}


def list_refunds_for_payment_intent(*, payment_intent_id: str) -> list[dict[str, Any]]:
    """List the refunds on a PaymentIntent — the ``charge.refunded`` fetch fallback.

    Since Stripe API version 2022-11-15 the ``Charge`` payload no longer embeds
    its ``refunds`` list by default (and we do not pin ``api_version``), so the
    webhook handler fetches them explicitly. Returns a list of dicts with
    'id', 'status', and 'amount' — the shape the reconciler reads.
    """
    refunds = _on_owning_account(lambda client: client.v1.refunds.list(params={"payment_intent": payment_intent_id}))
    return [{"id": refund.id, "status": refund.status, "amount": refund.amount} for refund in refunds.data]


def construct_webhook_event(*, payload: bytes, sig_header: str) -> stripe.Event | None:
    """Verify and construct a Stripe webhook event from the raw payload.

    :func:`verify_webhook_event` without the account: for a caller that only needs the event.

    Returns:
        The event, or ``None`` for a previous account event plfog acknowledges
        without handling (see ``_PREVIOUS_ACCOUNT_IGNORED_EVENTS``).

    Raises:
        stripe.SignatureVerificationError: If no configured secret matches the signature.
        ImproperlyConfigured: If the platform webhook secret is not set.
    """
    event, _account = verify_webhook_event(payload=payload, sig_header=sig_header)
    return event


def verify_webhook_event(*, payload: bytes, sig_header: str) -> tuple[stripe.Event | None, Account]:
    """Verify a webhook delivery against every account's signing secret and say whose it is.

    Uses the raw request body to verify the Stripe signature. The signing secrets are tried in
    order: the platform endpoint's, the Connected accounts endpoint's (#662), the previous Stripe
    account endpoint's (#702), then each linked guild account's (#1533). An event the platform or
    Connected secret verifies is the platform's; one a guild's secret verifies is that guild's,
    and the webhook view hands it to the cubby handlers alone.

    Returns:
        The event and the account that signed it. The event is ``None`` for a previous account
        event plfog acknowledges without handling (see ``_PREVIOUS_ACCOUNT_IGNORED_EVENTS``).

    Raises:
        stripe.SignatureVerificationError: If no configured secret matches the signature.
        ImproperlyConfigured: If the platform webhook secret is not set.
    """
    secret = _platform_webhook_secret()
    bs = _billing_settings()
    platform = Account(key=Account.PLATFORM, secret_key=bs.active_secret_key, webhook_secret=secret)
    try:
        return stripe.Webhook.construct_event(payload=payload, sig_header=sig_header, secret=secret), platform
    except stripe.SignatureVerificationError as platform_error:
        # Connect events (account.updated for payouts, #662) come from a second Stripe
        # endpoint scoped to Connected accounts, pointed at the same URL with its own secret.
        accounts_secret = bs.active_accounts_webhook_secret
        if accounts_secret:
            try:
                event = stripe.Webhook.construct_event(payload=payload, sig_header=sig_header, secret=accounts_secret)
                return event, platform
            except stripe.SignatureVerificationError:
                pass
        # Events about payments made before the switch come from the previous account's endpoint.
        try:
            previous_event = _previous_account_event(payload=payload, sig_header=sig_header, bs=bs)
        except stripe.SignatureVerificationError:
            pass
        else:
            previous = Account(
                key=Account.PREVIOUS,
                secret_key=bs.active_previous_secret_key,
                webhook_secret=bs.active_previous_webhook_secret,
            )
            return previous_event, previous
        # A guild's own account (#1533) delivers its cubby subscription events to the same URL.
        for account in guild_accounts():
            try:
                event = stripe.Webhook.construct_event(
                    payload=payload, sig_header=sig_header, secret=account.webhook_secret
                )
            except stripe.SignatureVerificationError:
                continue
            return event, account
        raise platform_error from None


def verify_platform_credentials(secret_key: str) -> dict[str, Any]:
    """Make a test API call against the given secret key to verify it works.

    Used by the admin "Test connection" button on the Settings tab.

    Returns:
        dict with 'stripe_account_id', 'display_name', 'charges_enabled', 'country'.

    Raises:
        stripe.AuthenticationError: Invalid API key.
        stripe.StripeError: Other Stripe API failures.
    """
    client = stripe.StripeClient(secret_key)
    account = client.v1.accounts.retrieve("self")
    display_name = ""
    if account.business_profile and account.business_profile.name:
        display_name = account.business_profile.name
    return {
        "stripe_account_id": account.id,
        "display_name": display_name or account.id,
        "charges_enabled": bool(account.charges_enabled),
        "country": account.country or "",
    }


# ---------------------------------------------------------------------------
# Stripe Connect Express accounts for instructor and orientor payouts (#662)
# ---------------------------------------------------------------------------


def create_express_account(*, email: str, member_pk: int, idempotency_key: str) -> str:
    """Create a US Express account that can receive transfers, paid out to its bank daily.

    Returns the ``acct_...`` id. Past Lives pays the Connect fees, so nothing here takes a fee.
    Stripe errors propagate to the caller.
    """
    client = _get_stripe_client()
    account = client.v1.accounts.create(
        params={
            "type": "express",
            "country": "US",
            "email": email,
            "business_type": "individual",
            "capabilities": {"transfers": {"requested": True}},
            "settings": {"payouts": {"schedule": {"interval": "daily"}}},
            "metadata": {"member_pk": str(member_pk)},
        },
        options={"idempotency_key": idempotency_key},
    )
    return account.id


def create_account_link(*, account_id: str, return_url: str) -> str:
    """A Stripe-hosted signup link for ``account_id``; ``return_url`` is also its refresh URL."""
    client = _get_stripe_client()
    link = client.v1.account_links.create(
        params={
            "account": account_id,
            "type": "account_onboarding",
            "return_url": return_url,
            "refresh_url": return_url,
        }
    )
    return link.url


def create_login_link(*, account_id: str) -> str:
    """A single use link into the payee's Stripe Express dashboard (bank, deposits, tax forms)."""
    client = _get_stripe_client()
    return client.v1.accounts.login_links.create(account_id).url


def retrieve_account(*, account_id: str) -> dict[str, Any]:
    """The Account object as a plain dict, the same shape ``account.updated`` delivers."""
    client = _get_stripe_client()
    return client.v1.accounts.retrieve(account_id).to_dict()


def charge_for_payment_intent(*, payment_intent_id: str) -> str:
    """The charge (ch_...) behind a PaymentIntent: its ``latest_charge``, the transfer's ``source_transaction``."""
    client = _get_stripe_client()
    payment_intent = client.v1.payment_intents.retrieve(payment_intent_id)
    latest_charge = payment_intent.latest_charge
    if latest_charge is None:
        # No charge behind it (never captured): the transfer fails and is flagged like any Stripe rejection.
        raise stripe.InvalidRequestError(f"{payment_intent_id} has no charge to send a share from.", param=None)
    return latest_charge if isinstance(latest_charge, str) else latest_charge.id


def create_transfer(
    *,
    amount_cents: int,
    destination: str,
    source_transaction: str | None,
    idempotency_key: str,
    metadata: dict[str, str],
) -> str:
    """Transfer ``amount_cents`` to a connected account, tied to the charge that paid for it.

    ``source_transaction`` lets the transfer succeed while the charge is still settling; once
    the charge has settled it draws on the available balance (#662 plan, Risk). None sends from
    the platform's available balance with no charge named (#1490 part 5: a certificate's charge
    whose room earlier, since reversed, transfers used up). Returns the ``tr_...`` id. Stripe
    errors propagate to ``Payout.send``.
    """
    client = _get_stripe_client()
    params: dict[str, Any] = {"amount": amount_cents, "currency": "usd", "destination": destination}
    if source_transaction is not None:
        params["source_transaction"] = source_transaction
    params["metadata"] = metadata
    transfer = client.v1.transfers.create(params=cast("Any", params), options={"idempotency_key": idempotency_key})
    return transfer.id


@dataclass(frozen=True)
class SentTransfer:
    """One transfer as Stripe holds it: what it really sent, when, and which part of which payout its metadata names."""

    id: str
    amount_cents: int
    sent_at: datetime
    payout_pk: str
    certificate_pk: int | None = None
    payment_intent_id: str = ""

    @property
    def part(self) -> tuple[int | None, str]:
        """Which part of the share it is, as ``TransferPart.key``."""
        return (self.certificate_pk, self.payment_intent_id)


def sent_transfers(*, created_after: datetime, client: stripe.StripeClient | None = None) -> Iterator[SentTransfer]:
    """Every transfer Past Lives' account made since a day before ``created_after``, newest first.

    Stripe lists transfers by date, destination or group, never by metadata, and has no search for them. The day's
    margin covers a server clock ahead of Stripe's. ``payout_pk`` is blank on one plfog did not make. Reads only.
    Stripe errors propagate.
    """
    since = int((created_after - timedelta(days=1)).timestamp())
    page = (client or _get_stripe_client()).v1.transfers.list(params={"created": {"gte": since}, "limit": 100})
    for transfer in page.auto_paging_iter():
        metadata: Any = transfer.metadata or {}
        yield SentTransfer(
            id=transfer.id,
            amount_cents=transfer.amount,
            sent_at=datetime.fromtimestamp(transfer.created, tz=UTC),
            payout_pk=metadata["payout_pk"] if "payout_pk" in metadata else "",
            certificate_pk=int(metadata["certificate_pk"]) if "certificate_pk" in metadata else None,
            payment_intent_id=metadata["payment_intent"] if "payment_intent" in metadata else "",
        )


def every_sent_transfer(*, created_after: datetime) -> Iterator[SentTransfer]:
    """:func:`sent_transfers` of the previous account too (#702), when one is on file. Stripe errors propagate."""
    yield from sent_transfers(created_after=created_after)
    previous_key = _billing_settings().active_previous_secret_key
    if previous_key:
        yield from sent_transfers(created_after=created_after, client=stripe.StripeClient(previous_key))


def find_payout_transfers(*, payout_pk: int, created_after: datetime) -> list[SentTransfer]:
    """Every transfer plfog made for payout ``payout_pk``, oldest first: one per part of the share (#1490, #1702).

    Stripe errors propagate.
    """
    found = [
        transfer for transfer in sent_transfers(created_after=created_after) if transfer.payout_pk == str(payout_pk)
    ]
    return found[::-1]


def reverse_transfer(
    *,
    transfer_id: str,
    amount_cents: int,
    refund_pk: int,
    payout_pk: int,
    certificate_pk: int | None = None,
    second_charge: bool = False,
) -> str:
    """Take ``amount_cents`` of a sent share back from the payee: a transfer reversal (#662, part 3).

    Keyed ``payout-reversal-<refund pk>-<payout pk>``, since one refund may reverse each of a
    class's instructors' transfers (#780), and tagged with ``refund_pk`` metadata, so a replay
    returns the same reversal and ``find_transfer_reversal`` can find it after the key expires.
    A credit part's transfer (#1490 part 5, ``certificate_pk``) adds ``-g<certificate pk>`` to the key,
    and the card part sent from a signup's second charge (#1702, ``second_charge``) adds ``-b``.
    Returns the ``trr_...`` id. Stripe errors propagate.
    """
    client = _get_stripe_client()
    part = "-b" if second_charge else "" if certificate_pk is None else f"-g{certificate_pk}"
    reversal = client.v1.transfers.reversals.create(
        transfer_id,
        params={"amount": amount_cents, "metadata": {"refund_pk": str(refund_pk)}},
        options={"idempotency_key": f"payout-reversal-{refund_pk}-{payout_pk}{part}"},
    )
    return reversal.id


def find_transfer_reversal(*, transfer_id: str, refund_pk: int) -> str | None:
    """The reversal plfog already made on ``transfer_id`` for refund ``refund_pk``, if any. Stripe errors propagate."""
    client = _get_stripe_client()
    for reversal in client.v1.transfers.reversals.list(transfer_id, params={"limit": 100}).auto_paging_iter():
        metadata = reversal.metadata
        if metadata is not None and "refund_pk" in metadata and metadata["refund_pk"] == str(refund_pk):
            return reversal.id
    return None


# ---------------------------------------------------------------------------
# Cubby rentals (#978): the first recurring billing, a monthly subscription per rental.
# Each helper takes the account the rental lives on (#1533); None is Past Lives' own.
# ---------------------------------------------------------------------------


def create_subscription_checkout_session(
    *,
    customer_id: str,
    amount_cents: int,
    product_name: str,
    description: str,
    success_url: str,
    cancel_url: str,
    metadata: dict[str, str],
    idempotency_key: str,
    expires_at: int,
    account: Account | None = None,
) -> dict[str, str]:
    """A hosted Checkout that starts a monthly subscription at ``amount_cents`` for ``customer_id``.

    The price is inline (``price_data``, ``recurring.interval = month``) on a product made inline
    (``product_data``), so nothing account specific is stored before the money moves: the product
    id is read back from the subscription. ``metadata`` rides on the session and, as
    ``subscription_data.metadata``, on the subscription and every invoice it makes
    (``invoice.parent.subscription_details.metadata``). ``description`` names the cubby on the
    subscription, which is what the Billing Portal lists. ``customer_id`` must be a customer of
    ``account``.

    Returns dict with 'id' and 'url'. Stripe errors propagate.
    """
    client = _client_for(account)
    params: SessionCreateParams = {
        "mode": "subscription",
        "customer": customer_id,
        # Card only: a delayed payment method could complete the Checkout before its money lands.
        "payment_method_types": ["card"],
        "line_items": [
            {
                "quantity": 1,
                "price_data": {
                    "currency": "usd",
                    "unit_amount": amount_cents,
                    "recurring": {"interval": "month"},
                    "product_data": {"name": product_name},
                },
            }
        ],
        "metadata": metadata,
        "subscription_data": {"metadata": metadata, "description": description},
        "success_url": success_url,
        "cancel_url": cancel_url,
        "expires_at": expires_at,
    }
    session = client.v1.checkout.sessions.create(params=params, options={"idempotency_key": idempotency_key})
    return {"id": session.id, "url": session.url or ""}


def _subscription_dict(subscription: stripe.Subscription) -> dict[str, Any]:
    """The few subscription facts a cubby rental mirrors, as a plain dict.

    'id', 'status', 'customer', 'metadata', 'cancel_at_period_end', 'cancel_at' (unix or None),
    'default_payment_method' ("" when the customer's default pays), 'latest_invoice', and from its
    first item 'item_id', 'product_id', 'unit_amount' and 'current_period_end' (the period end lives
    on the item since API 2025-03-31). Link Existing Subscription (#1533) also reads 'item_count'
    (2 stands for "more than one"), 'quantity', 'currency', 'interval' and 'interval_count', each
    None when Stripe left it out, 'discounted' and 'collection_method', to refuse a subscription that
    is not one monthly cubby in dollars charged in full to a saved card.
    """
    data = subscription.to_dict()
    items = data["items"]
    item = items["data"][0]
    price = item["price"]
    product = price["product"]
    recurring = price.get("recurring") or {}
    return {
        "id": data["id"],
        "status": data["status"],
        "customer": _expandable_id(subscription.customer),
        "metadata": dict(data.get("metadata") or {}),
        "cancel_at_period_end": bool(data["cancel_at_period_end"]),
        "cancel_at": data.get("cancel_at"),
        "default_payment_method": _expandable_id(subscription.default_payment_method),
        "latest_invoice": _expandable_id(subscription.latest_invoice),
        "item_id": item["id"],
        "product_id": product if isinstance(product, str) else product["id"],
        "unit_amount": price["unit_amount"],
        "current_period_end": item["current_period_end"],
        "item_count": 2 if len(items["data"]) > 1 or items.get("has_more") else 1,
        "quantity": item.get("quantity"),
        "currency": price.get("currency"),
        "interval": recurring.get("interval"),
        "interval_count": recurring.get("interval_count"),
        "discounted": bool(data.get("discounts") or data.get("discount")),
        "collection_method": data.get("collection_method"),
    }


#: Subscription statuses that still bill or may again: what Link Existing Subscription lists (#1533).
LIVE_SUBSCRIPTION_STATUSES = frozenset({"active", "trialing", "past_due", "unpaid", "paused"})


def list_live_subscriptions(*, account: Account) -> list[dict[str, Any]]:
    """Every live subscription on a guild's own account (#1533), newest first. Reads only.

    Stripe's default list leaves cancelled subscriptions out, so an account with years of history is
    not paged through on every view; the incomplete ones it still sends are dropped here. Each is :func:`_subscription_dict` plus the customer's 'customer_name' and 'customer_email'
    ("" when Stripe has none, or the customer was deleted). Link Existing Subscription lists these;
    nothing here creates, changes or cancels anything on the account. Stripe errors propagate.
    """
    params: SubscriptionListParams = {"limit": 100, "expand": ["data.customer"]}
    live = []
    for subscription in account.client().v1.subscriptions.list(params=params).auto_paging_iter():
        if subscription.status not in LIVE_SUBSCRIPTION_STATUSES:
            continue
        customer = subscription.customer
        deleted = isinstance(customer, str) or bool(getattr(customer, "deleted", False))
        live.append(
            {
                **_subscription_dict(subscription),
                "customer_name": "" if deleted else (getattr(customer, "name", None) or ""),
                "customer_email": "" if deleted else (getattr(customer, "email", None) or ""),
            }
        )
    return live


def retrieve_subscription(*, subscription_id: str, account: Account | None = None) -> dict[str, Any]:
    """The subscription as it is now (see :func:`_subscription_dict`). Stripe errors propagate."""
    client = _client_for(account)
    return _subscription_dict(client.v1.subscriptions.retrieve(subscription_id))


def move_subscription_card_to_customer(
    *, customer_id: str, subscription_id: str, payment_method_id: str, account: Account | None = None
) -> None:
    """Make the card Checkout saved on the subscription the customer's default, and clear the subscription's own.

    A subscription's own ``default_payment_method`` wins over the customer's, and the Billing
    Portal's Update Payment Method sets the customer's. Moving the card here is what lets a card
    the member fixes in the portal pay the next charge. The My Tab card is untouched: My Tab
    charges its own saved card by id, never the customer default.
    """
    client = _client_for(account)
    client.v1.customers.update(customer_id, params={"invoice_settings": {"default_payment_method": payment_method_id}})
    client.v1.subscriptions.update(subscription_id, params={"default_payment_method": ""})


def update_subscription_amount(
    *, subscription_id: str, item_id: str, product_id: str, amount_cents: int, account: Account | None = None
) -> None:
    """Charge ``amount_cents`` a month from the next charge on: a new inline price on the same product.

    ``proration_behavior="none"``: nothing is charged or credited now. Stripe errors propagate.
    """
    client = _client_for(account)
    params: SubscriptionUpdateParams = {
        "items": [
            {
                "id": item_id,
                "price_data": {
                    "currency": "usd",
                    "product": product_id,
                    "unit_amount": amount_cents,
                    "recurring": {"interval": "month"},
                },
            }
        ],
        "proration_behavior": "none",
    }
    client.v1.subscriptions.update(subscription_id, params=params)


def set_subscription_cancel_at_period_end(
    *, subscription_id: str, cancel: bool, account: Account | None = None
) -> None:
    """Stop (``cancel=True``) or resume the subscription at the end of the paid month.

    Resuming also clears any ``cancel_at`` date, which a dashboard or portal cancel may have set
    instead of ``cancel_at_period_end``.
    """
    client = _client_for(account)
    params: SubscriptionUpdateParams = {"cancel_at_period_end": True} if cancel else {"cancel_at": ""}
    if not cancel:
        params["cancel_at_period_end"] = False
    client.v1.subscriptions.update(subscription_id, params=params)


def cancel_subscription(
    *, subscription_id: str, idempotency_key: str | None = None, account: Account | None = None
) -> None:
    """End the subscription now. No proration and no refund. Stripe errors propagate.

    With ``idempotency_key`` (staff End Rental, ``cubby-end-<rental pk>``, #979) the call says
    ``prorate=false`` and ``invoice_now=false`` out loud and a retry replays Stripe's first answer.
    """
    client = _client_for(account)
    if idempotency_key is None:
        client.v1.subscriptions.cancel(subscription_id)
        return
    params: SubscriptionCancelParams = {"prorate": False, "invoice_now": False}
    client.v1.subscriptions.cancel(subscription_id, params=params, options={"idempotency_key": idempotency_key})


def create_payment_method_portal_session(*, customer_id: str, return_url: str, account: Account | None = None) -> str:
    """A Billing Portal link that opens straight on Update Payment Method and comes back to ``return_url``.

    The platform uses the default portal configuration saved in its dashboard; a guild's account
    (#1533) names the configuration plfog made when the account was linked, so no dashboard step
    is needed there.
    """
    client = _client_for(account)
    params: PortalSessionCreateParams = {
        "customer": customer_id,
        "return_url": return_url,
        "flow_data": {
            "type": "payment_method_update",
            "after_completion": {"type": "redirect", "redirect": {"return_url": return_url}},
        },
    }
    if account is not None and account.portal_configuration_id:
        params["configuration"] = account.portal_configuration_id
    return client.v1.billing_portal.sessions.create(params=params).url


def create_portal_configuration(*, account: Account) -> str:
    """Make the Billing Portal configuration a guild's own account (#1533) opens Manage Payment with; returns its ``bpc_`` id.

    Past Lives' account uses the default configuration saved in its dashboard. A freshly linked guild
    account has none, so one is made at link time: Update Payment Method and invoice history on, nothing
    else. Stripe errors propagate.
    """
    params: ConfigurationCreateParams = {
        "features": {"payment_method_update": {"enabled": True}, "invoice_history": {"enabled": True}},
    }
    return account.client().v1.billing_portal.configurations.create(params=params).id


def set_subscription_card(*, subscription_id: str, payment_method_id: str, account: Account | None = None) -> None:
    """Make ``payment_method_id`` the card this one subscription charges (#1533).

    The subscription's own card wins over the customer's default, and the customer is left alone: on a
    guild's own account the same customer may pay the guild's dues from their default card, and a cubby
    card must never take that over. The reverse of :func:`move_subscription_card_to_customer`, which is
    Past Lives' own account's way.
    """
    client = _client_for(account)
    params: SubscriptionUpdateParams = {"default_payment_method": payment_method_id}
    client.v1.subscriptions.update(subscription_id, params=params)


def customer_default_payment_method(*, customer_id: str, account: Account | None = None) -> str:
    """The customer's default card (``invoice_settings.default_payment_method``), or "" with none. Stripe errors propagate."""
    customer = _client_for(account).v1.customers.retrieve(customer_id)
    invoice_settings = customer.invoice_settings
    if invoice_settings is None:
        return ""
    return _expandable_id(invoice_settings.default_payment_method)


def invoice_payment_intent(*, invoice_id: str, account: Account | None = None) -> str:
    """The PaymentIntent that paid ``invoice_id``, or "" when none did.

    Since API 2025-03-31 an invoice no longer carries ``payment_intent``; its payments are their
    own list, not in the webhook payload. Stripe errors propagate.
    """
    client = _client_for(account)
    payments = client.v1.invoice_payments.list(params={"invoice": invoice_id, "status": "paid"})
    for invoice_payment in payments.data:
        payment_intent = invoice_payment.payment.payment_intent
        if payment_intent:
            return _expandable_id(payment_intent)
    return ""


# ---------------------------------------------------------------------------
# Fees, nets and payouts (#984)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RefundSettlement:
    """One settled refund's balance transaction, signed as Stripe's balance shows it (amount and net negative).

    A refund that failed after settling also carries its reversal (``failure_*``, positive), which
    Stripe credits back on a balance transaction of its own.
    """

    refund_id: str
    balance_transaction_id: str
    amount_cents: int
    fee_cents: int
    net_cents: int
    available_on: datetime
    failed: bool = False
    failure_balance_transaction_id: str = ""
    failure_amount_cents: int | None = None
    failure_fee_cents: int | None = None
    failure_net_cents: int | None = None
    failure_available_on: datetime | None = None

    @property
    def amount_after_failure_cents(self) -> int:
        """The refund's balance effect with any reversal netted in: zero for a failed refund."""
        return self.amount_cents + (self.failure_amount_cents or 0)

    @property
    def fee_after_failure_cents(self) -> int:
        """Stripe's fee change on the refund with any reversal netted in."""
        return self.fee_cents + (self.failure_fee_cents or 0)


@dataclass(frozen=True)
class ChargeSettlement:
    """What Stripe's balance says about one paid PaymentIntent: the charge's fee, net and availability, and its refunds."""

    account: str  # "active" | "previous": StripeFeeRecord.Account values
    charge_id: str
    balance_transaction_id: str
    amount_cents: int
    fee_cents: int
    net_cents: int
    available_on: datetime
    refunds: tuple[RefundSettlement, ...] = ()

    @property
    def refunded_cents(self) -> int:
        """What the refunds took out and kept out, as a positive amount; a failed refund adds nothing."""
        return -sum(refund.amount_after_failure_cents for refund in self.refunds)

    @property
    def refund_fee_cents(self) -> int:
        """Stripe's fee change across the refunds and any reversals; negative when fee came back."""
        return sum(refund.fee_after_failure_cents for refund in self.refunds)


def fee_accounts() -> dict[str, stripe.StripeClient]:
    """The accounts with a secret key for the current mode, in lookup order: "active", then "previous"."""
    bs = _billing_settings()
    keys = {"active": bs.active_secret_key, "previous": bs.active_previous_secret_key}
    return {account: stripe.StripeClient(key) for account, key in keys.items() if key}


def _settled_at(timestamp: int) -> datetime:
    return datetime.fromtimestamp(timestamp, tz=UTC)


REFUND_REVERSED_STATUSES = ("failed", "canceled")
"""Refund statuses whose money Stripe puts back with a reversal balance transaction once it had settled."""


def _settled_refund(refund: Any) -> bool:
    """Whether a refund ever moved money: succeeded, or reversed after its debit settled."""
    if refund.status == "succeeded":
        return True
    return refund.status in REFUND_REVERSED_STATUSES and refund.balance_transaction is not None


def _expanded_balance(balance: Any) -> Any:
    """``balance`` when Stripe expanded it; a missing or bare id means Stripe has not settled it yet."""
    from billing.exceptions import StripeSettlementNotReadyError

    if balance is None or isinstance(balance, str):
        raise StripeSettlementNotReadyError("Stripe has not settled a refund on this payment yet.")
    return balance


def _refund_settlement(refund: Any) -> RefundSettlement:
    """A settled refund's settlement, with its reversal when it failed afterwards."""
    balance = _expanded_balance(refund.balance_transaction)
    settlement = RefundSettlement(
        refund_id=refund.id,
        balance_transaction_id=balance.id,
        amount_cents=balance.amount,
        fee_cents=balance.fee,
        net_cents=balance.net,
        available_on=_settled_at(balance.available_on),
    )
    if refund.status == "succeeded":
        return settlement
    reversal = _expanded_balance(refund.failure_balance_transaction)
    return replace(
        settlement,
        failed=True,
        failure_balance_transaction_id=reversal.id,
        failure_amount_cents=reversal.amount,
        failure_fee_cents=reversal.fee,
        failure_net_cents=reversal.net,
        failure_available_on=_settled_at(reversal.available_on),
    )


def retrieve_charge_settlement(*, payment_intent_id: str) -> ChargeSettlement | None:
    """Read a PaymentIntent's fee, net, availability and refunds from whichever account holds it.

    Returns:
        The settlement, or ``None`` when both the active and the previous account answered that they have no such PaymentIntent.

    Raises:
        StripeAccountUnavailableError: An account the answer depends on has no key for this mode, so "not found" cannot be concluded.
        StripeSettlementNotReadyError: Stripe has the payment but has not settled the charge or a refund yet.
        stripe.StripeError: Stripe could not answer; the caller retries later.
    """
    from billing.exceptions import StripeAccountUnavailableError, StripeSettlementNotReadyError

    clients = fee_accounts()
    if "active" not in clients:
        raise StripeAccountUnavailableError("No Stripe secret key is set for this mode.")
    for account, client in clients.items():
        try:
            payment_intent = client.v1.payment_intents.retrieve(
                payment_intent_id, params={"expand": ["latest_charge.balance_transaction"]}
            )
        except stripe.InvalidRequestError as exc:
            if exc.code == "resource_missing":
                continue
            raise
        charge = payment_intent.latest_charge
        if charge is None or isinstance(charge, str) or charge.balance_transaction is None:
            raise StripeSettlementNotReadyError("Stripe has not settled this payment yet.")
        balance = charge.balance_transaction
        if isinstance(balance, str):
            raise StripeSettlementNotReadyError("Stripe did not expand the balance transaction.")
        refunds = client.v1.refunds.list(
            params={
                "payment_intent": payment_intent_id,
                "expand": ["data.balance_transaction", "data.failure_balance_transaction"],
                "limit": 100,
            }
        )
        return ChargeSettlement(
            account=account,
            charge_id=charge.id,
            balance_transaction_id=balance.id,
            amount_cents=balance.amount,
            fee_cents=balance.fee,
            net_cents=balance.net,
            available_on=_settled_at(balance.available_on),
            refunds=tuple(
                _refund_settlement(refund) for refund in refunds.auto_paging_iter() if _settled_refund(refund)
            ),
        )
    if "previous" not in clients:
        raise StripeAccountUnavailableError("Not on the current account, and no previous account key is set.")
    return None


def iter_paid_payouts(*, client: stripe.StripeClient, arrived_since: datetime) -> Iterator[tuple[str, list[str]]]:
    """Each paid Stripe payout on ``client``'s account that arrived since ``arrived_since``, with its balance transaction ids.

    Stripe lists balance transactions only for automatic payouts and refuses the call for a manual
    one, so a manual payout yields an empty list without asking.
    """
    payouts = client.v1.payouts.list(
        params={"status": "paid", "arrival_date": {"gte": int(arrived_since.timestamp())}, "limit": 100}
    )
    for payout in payouts.auto_paging_iter():
        if not payout.automatic:
            yield payout.id, []
            continue
        transactions = client.v1.balance_transactions.list(params={"payout": payout.id, "limit": 100})
        yield payout.id, [transaction.id for transaction in transactions.auto_paging_iter()]
