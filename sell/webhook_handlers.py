"""Stripe's ``checkout.session.completed`` for a piece Checkout (#1484, part 4), in billing's Checkout fan-in."""

from __future__ import annotations

import logging
from typing import Any

from sell import sales

logger = logging.getLogger(__name__)


def handle_checkout_session_completed(event: dict[str, Any]) -> None:
    """Charge or release a completed piece Checkout through :func:`sell.sales.settle`.

    Only acts on sessions tagged ``kind=piece_sale``. A card hold completes its session unpaid, so
    the PaymentIntent decides, not ``payment_status``. A re-delivery, or a return page that got there
    first, finds the sale or the release already made and changes nothing. When Stripe cannot be
    reached :class:`sell.sales.SettleUnavailable` propagates: the webhook answers 500 and Stripe sends
    the event again.
    """
    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != sales.CHECKOUT_KIND:
        return
    piece_id = str(metadata.get("piece_id") or "")
    payment_intent = session.get("payment_intent") or ""
    if not piece_id.isdigit() or not payment_intent:
        logger.warning(
            "checkout.session.completed: piece sale session %s has no piece_id (%r) or PaymentIntent.",
            session.get("id"),
            metadata.get("piece_id"),
        )
        return
    buyer_name, buyer_email = sales.buyer_of(session)
    certificate_id, code_cents = sales.code_part_of(metadata)
    outcome = sales.settle(
        int(piece_id),
        payment_intent=payment_intent,
        session_id=session.get("id") or "",
        buyer_name=buyer_name,
        buyer_email=buyer_email,
        certificate_id=certificate_id,
        code_cents=code_cents,
    )
    logger.info(
        "checkout.session.completed: piece sale session %s for piece %s: %s.", session.get("id"), piece_id, outcome
    )
