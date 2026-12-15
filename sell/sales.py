"""Buying a piece (#1484, part 4): the Checkout as a card hold, and settling it.

**Yes, buy it** opens a Stripe Checkout tagged ``kind=piece_sale`` that only holds the Shopper's card.
Whichever lands first, the webhook (:mod:`sell.webhook_handlers`) or the Shopper's return page,
calls :func:`settle`, which decides under the piece's row lock: a copy left is charged and recorded
as one :class:`~sell.models.Sale`; none left releases the hold. Nothing is ever charged and then
refunded. The later of the two finds the decision made and changes nothing.

A gift code (#1490 part 8) pays first: the Checkout holds the card only for the rest, and
:func:`settle` takes the code's part under the certificate's lock once it has the piece's. A code
that no longer holds that part releases the hold and sells nothing (:attr:`Outcome.CODE_CHANGED`).
A code that pays it all skips Stripe: :func:`buy_with_code` records the sale at once.
"""

from __future__ import annotations

import logging
import uuid
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.urls import reverse

from core.tasks import enqueue_on_commit
from core.urls_util import book_absolute_url
from sell.notices import notify_code_short

if TYPE_CHECKING:
    from billing.credit_spend import CreditSpend
    from billing.models import GiftCertificate
    from sell.models import Piece, Sale

logger = logging.getLogger(__name__)

#: The ``metadata["kind"]`` every piece Checkout carries; the webhook handler self-filters on it.
CHECKOUT_KIND = "piece_sale"

#: Stripe's standard card rate in the US: 2.9% of the charge plus 30 cents. Every sale is split as if
#: Stripe took exactly this (#1586); when it takes more (a foreign card), Past Lives' cut covers the rest.
STRIPE_CARD_PERCENT = Decimal("2.9")
STRIPE_CARD_FIXED_CENTS = 30


def card_fee_cents(price_cents: int) -> int:
    """The card fee a sale at ``price_cents`` is split with: 2.9% rounded half up to the cent, plus 30 cents."""
    percent = (Decimal(price_cents) * STRIPE_CARD_PERCENT / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return int(percent) + STRIPE_CARD_FIXED_CENTS


def artist_price_cents(shelf_cents: int) -> int:
    """What a piece at ``shelf_cents`` sells for before the card fee: the shelf price less :func:`card_fee_cents`."""
    return shelf_cents - card_fee_cents(shelf_cents)


def shelf_price_cents(artist_cents: int) -> int:
    """The shelf price for an artist's price of ``artist_cents``: the lowest price that leaves exactly that once
    :func:`card_fee_cents` is taken (#1586).

    Each cent added to a price adds 0 or 1 cent to the fee, so the price less the fee climbs a cent at
    a time and lands on ``artist_cents`` exactly. The first guess divides out the rate and can sit a cent
    above the lowest such price, so it steps down while one cent less still leaves the same.
    """
    price = -(-(artist_cents + STRIPE_CARD_FIXED_CENTS) * 1000 // 971)
    while artist_price_cents(price - 1) >= artist_cents:
        price -= 1
    return price


def past_lives_percent() -> int:
    """The whole percent of a sale, after Stripe's fee, that Past Lives keeps; the artists share the rest.

    The Billing Settings value (#1484, part 6), the percent the next sale freezes. A sale already
    made keeps its own, ``Sale.past_lives_percent``, which its split reads.
    """
    from billing.models import BillingSettings

    return BillingSettings.load().piece_pl_percent


class Outcome(StrEnum):
    """What a settled Checkout came to, as the Shopper's return page tells it."""

    BOUGHT = "bought"
    JUST_SOLD = "just_sold"
    PENDING = "pending"
    #: The gift code was spent elsewhere before Stripe came back: the hold was released (#1490 part 8).
    CODE_CHANGED = "code_changed"


class SettleUnavailable(Exception):
    """Stripe could not be reached, or a charge or release did not take: nothing changed. Try again."""


class CodeChanged(Exception):
    """The gift code no longer pays what the page showed: nothing was taken or sold (#1490 part 8)."""


def plan_with_code(piece: Piece, certificate: GiftCertificate | None) -> CreditSpend:
    """How ``piece`` is paid with ``certificate``'s code: the code first, the card the rest (#1490 part 8).

    The class checkout's plan (:func:`billing.credit_spend.plan_spend`), so a card part is 0 or at
    least Stripe's $0.50. No member credit: a piece takes a gift code only.
    """
    from billing.credit_spend import plan_spend
    from billing.models import Credit

    code_balance = Credit.objects.code_balance(certificate) if certificate is not None else 0
    return plan_spend(piece.price_cents, 0, code_balance)


def start_checkout(piece: Piece, *, certificate: GiftCertificate | None = None, code_cents: int = 0) -> str:
    """Open the Stripe Checkout that holds the Shopper's card for ``piece`` and return its URL.

    Stripe's page asks for the card and the email, so nothing is asked first. Each press is its own
    session (a random idempotency key), and a session that is never paid holds nothing. With a gift
    code (#1490 part 8) the card is held only for the price less ``code_cents``, and the metadata
    carries the certificate and its part for :func:`settle` to take.
    """
    from billing import stripe_utils

    bought_path = reverse("sell_public:bought", args=[piece.uuid])
    metadata = {"kind": CHECKOUT_KIND, "piece_id": str(piece.pk)}
    if certificate is not None and code_cents:
        metadata.update(certificate_id=str(certificate.pk), code_cents=str(code_cents))
    session = stripe_utils.create_checkout_session(
        amount_cents=piece.price_cents - (code_cents if certificate is not None else 0),
        product_name=f"{piece.title} by {piece.public_artist_names}",
        # Stripe fills in {CHECKOUT_SESSION_ID}, so the return page knows which Checkout came back.
        success_url=book_absolute_url(bought_path) + "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=piece.public_url,
        metadata=metadata,
        idempotency_key=f"piece-sale-{piece.pk}-{uuid.uuid4().hex}",
        hold_only=True,
    )
    return session["url"]


def code_part_of(metadata: dict[str, Any]) -> tuple[int | None, int]:
    """The gift code a piece Checkout planned, as ``(certificate pk, cents)``; ``(None, 0)`` for a card only one."""
    certificate = str(metadata.get("certificate_id") or "")
    cents = str(metadata.get("code_cents") or "")
    if not (certificate.isdigit() and cents.isdigit() and int(cents) > 0):
        return None, 0
    return int(certificate), int(cents)


def _lock_code(certificate_id: int) -> int:
    """Lock ``certificate_id``'s row and return what its code holds, in cents. Always after the piece's lock."""
    from billing.models import Credit, GiftCertificate

    certificate = GiftCertificate.objects.select_for_update().get(pk=certificate_id)
    return Credit.objects.code_balance(certificate)


#: A covered sale's ``stripe_session_id``: ``code-`` and the press token its page carried (#1490 part 8).
CODE_PRESS_PREFIX = "code-"


def buy_with_code(
    piece_id: int, *, certificate_id: int, shown_cents: int, buyer_name: str, buyer_email: str, press: str
) -> Sale | None:
    """Sell one copy of a piece a gift code pays for in full, with no card and no Stripe (#1490 part 8).

    Under the piece's row lock, then the certificate's: the piece must still be open for Checkout and
    the code must still pay exactly ``shown_cents``, the whole price. Returns the sale, or None when no
    copy is left or the piece is no longer for sale.

    ``press`` is the one time token the page carried, kept on the sale as its session id: a second
    submit of the same page (a double tap) waits on the piece's lock and gets the first one's sale,
    so one press never sells twice or spends the code twice.

    Raises:
        CodeChanged: The code no longer pays the whole price the page showed.
    """
    from billing.credit_spend import plan_spend
    from sell.models import Piece, Sale

    session_id = f"{CODE_PRESS_PREFIX}{press}"
    with transaction.atomic():
        piece = Piece.objects.select_for_update().filter(pk=piece_id).first()
        pressed = Sale.objects.filter(stripe_session_id=session_id, piece_id=piece_id).first()
        if pressed is not None:
            return pressed
        if piece is None or not piece.open_for_checkout():
            return None
        spend = plan_spend(piece.price_cents, 0, _lock_code(certificate_id))
        if not spend.covers or spend.code_cents != shown_cents:
            raise CodeChanged
        return Sale.record(
            piece,
            payment_intent="",
            session_id=session_id,
            amount_cents=0,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            code_cents=spend.code_cents,
            certificate_id=certificate_id,
        )


def _intent_after(action: str, payment_intent: str) -> dict[str, Any]:
    """Capture or cancel (``action``) the hold; after a failed call, read the PaymentIntent back.

    Raises:
        SettleUnavailable: Stripe could not be reached either time.
    """
    from billing import stripe_utils

    call = stripe_utils.capture_payment_intent if action == "capture" else stripe_utils.cancel_payment_intent
    try:
        return call(payment_intent_id=payment_intent)
    except Exception:
        logger.exception("Piece sale: could not %s PaymentIntent %s.", action, payment_intent)
    try:
        return stripe_utils.retrieve_payment_intent(payment_intent_id=payment_intent)
    except Exception as exc:
        raise SettleUnavailable(payment_intent) from exc


def _charge_or_release(piece: Piece | None, payment_intent: str, *, code_short: bool = False) -> dict[str, Any]:
    """Charge the hold when a copy is left, else release it; the PaymentIntent as it then stands.

    ``code_short`` releases it too: the gift code no longer holds its part (#1490 part 8).

    Raises:
        SettleUnavailable: The charge or release did not take, or Stripe could not be reached.
    """
    if piece is None or piece.quantity == 0 or code_short:
        action, done = "cancel", "canceled"
    else:
        action, done = "capture", "succeeded"
    intent = _intent_after(action, payment_intent)
    if intent["status"] != done:
        raise SettleUnavailable(payment_intent)
    return intent


def buyer_of(session: dict[str, Any]) -> tuple[str, str]:
    """The name and email the Shopper gave a piece Checkout, each "" when Stripe has none (#1584).

    Reads ``customer_details`` as both the webhook's session and :func:`billing.stripe_utils.retrieve_checkout_session`
    carry it; Stripe leaves it null on a session the Shopper never finished.
    """
    details = session.get("customer_details") or {}
    return details.get("name") or "", details.get("email") or ""


def settle(
    piece_id: int,
    *,
    payment_intent: str,
    session_id: str,
    buyer_name: str = "",
    buyer_email: str = "",
    certificate_id: int | None = None,
    code_cents: int = 0,
) -> Outcome:
    """Charge or release one completed piece Checkout, once, under the piece's row lock.

    - A sale already on ``payment_intent``: :attr:`Outcome.BOUGHT`, nothing else happens.
    - A hold with a copy left: charged, one :class:`~sell.models.Sale` recorded, one fewer left.
    - A hold with none left, or no piece: released, never charged. :attr:`Outcome.JUST_SOLD`.
    - Already released: :attr:`Outcome.JUST_SOLD`.
    - Already charged with no sale (a charge whose commit was lost): recorded, never refunded.
    - Anything else (not paid yet): :attr:`Outcome.PENDING`.

    ``buyer_name`` and ``buyer_email`` are what the Shopper gave Checkout (:func:`buyer_of`), kept on the sale.

    ``code_cents`` of ``certificate_id``'s gift code pays the rest (#1490 part 8, :func:`code_part_of`).
    It is read under the certificate's lock, taken after the piece's: a code that no longer holds it
    releases the hold and sells nothing, :attr:`Outcome.CODE_CHANGED`. A hold already charged
    (a lost commit) takes what the code still holds and logs any shortfall.

    Stripe is called while the row is locked, as confirming an orientation hold does, so a second
    Shopper for the last copy waits for the first and then finds none left.

    Raises:
        SettleUnavailable: Stripe could not be reached, or the charge or release did not take.
    """
    from billing import stripe_utils
    from sell.models import Piece, Sale

    with transaction.atomic():
        piece = Piece.objects.select_for_update().filter(pk=piece_id).first()
        if Sale.objects.filter(stripe_payment_intent_id=payment_intent).exists():
            return Outcome.BOUGHT
        try:
            intent = stripe_utils.retrieve_payment_intent(payment_intent_id=payment_intent)
        except Exception as exc:
            raise SettleUnavailable(payment_intent) from exc
        code_left = _lock_code(certificate_id) if certificate_id is not None and code_cents else 0
        code_short = code_left < code_cents
        if intent["status"] == "requires_capture":
            intent = _charge_or_release(piece, payment_intent, code_short=code_short)
        if intent["status"] == "canceled":
            sold_out = piece is None or piece.quantity == 0
            return Outcome.CODE_CHANGED if code_short and not sold_out else Outcome.JUST_SOLD
        if intent["status"] != "succeeded":
            return Outcome.PENDING
        if piece is None:
            logger.error(
                "Piece sale: PaymentIntent %s was charged for piece %s, which is gone.", payment_intent, piece_id
            )
            raise SettleUnavailable(payment_intent)
        if piece.quantity == 0:
            logger.error(
                "Piece sale: PaymentIntent %s was charged for piece %s with none left.", payment_intent, piece_id
            )
        taken = min(code_cents, code_left)
        if taken < code_cents:
            logger.error(
                "Piece sale: PaymentIntent %s was charged for piece %s, but its gift code holds %s of %s cents.",
                payment_intent,
                piece_id,
                code_left,
                code_cents,
            )
        sale = Sale.record(
            piece,
            payment_intent=payment_intent,
            session_id=session_id,
            amount_cents=intent["amount_received"],
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            code_cents=taken,
            certificate_id=certificate_id if taken else None,
        )
        if taken < code_cents:
            # The card is charged, so the sale stands and Past Lives absorbs the shortfall; admins hear it (Felix).
            enqueue_on_commit(notify_code_short, sale.pk, certificate_id, code_cents)
    return Outcome.BOUGHT


def settle_landed(piece: Piece, session_id: str) -> Outcome:
    """The return page's settle: read the Checkout back from Stripe and :func:`settle` it.

    A session that is not this piece's, or not complete yet, or a Stripe that cannot be reached,
    reads :attr:`Outcome.PENDING`; the webhook settles it in its own time.
    """
    from billing import stripe_utils

    if not session_id:
        return Outcome.PENDING
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=session_id)
    except Exception:
        logger.exception("Piece sale return page: could not read session %s.", session_id)
        return Outcome.PENDING
    metadata = session["metadata"]
    if metadata.get("kind") != CHECKOUT_KIND or metadata.get("piece_id") != str(piece.pk):
        logger.warning("Piece sale return page: session %s is not piece %s's.", session_id, piece.pk)
        return Outcome.PENDING
    if session["status"] != "complete" or not session["payment_intent"]:
        return Outcome.PENDING
    buyer_name, buyer_email = buyer_of(session)
    certificate_id, code_cents = code_part_of(metadata)
    try:
        return settle(
            piece.pk,
            payment_intent=session["payment_intent"],
            session_id=session["id"],
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            certificate_id=certificate_id,
            code_cents=code_cents,
        )
    except SettleUnavailable:
        logger.exception("Piece sale return page: could not settle session %s.", session_id)
        return Outcome.PENDING
