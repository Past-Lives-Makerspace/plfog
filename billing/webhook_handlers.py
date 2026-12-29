"""Stripe webhook event handlers. Each handler is idempotent."""

from __future__ import annotations

import logging
from typing import Any

from django.utils import timezone

from billing.models import BillingSettings, LateCancellationFee, PayoutAccount, Tab, TabCharge
from billing.notifications import notify_admin_charge_failed, send_receipt

logger = logging.getLogger(__name__)


def handle_setup_intent_succeeded(event: dict[str, Any]) -> None:
    """Attach the payment method from a completed SetupIntent to the Tab.

    Only a SetupIntent the My Tab card page made (``metadata.kind`` is
    :data:`billing.stripe_utils.TAB_SETUP_INTENT_KIND`). The Billing Portal behind a cubby's
    Manage Payment (#978) collects its card with a SetupIntent on the same customer, and that card
    is the rental's, never a replacement for the Tab's. The card page also saves the card itself
    (``confirm_setup``), so this is the backup path.
    """
    from billing.stripe_utils import TAB_SETUP_INTENT_KIND

    setup_intent = event["data"]["object"]
    if (setup_intent.get("metadata") or {}).get("kind") != TAB_SETUP_INTENT_KIND:
        return
    customer_id = setup_intent["customer"]
    payment_method_id = setup_intent["payment_method"]

    try:
        tab = Tab.objects.get(stripe_customer_id=customer_id)
    except Tab.DoesNotExist:
        logger.warning("setup_intent.succeeded: no tab for customer %s", customer_id)
        return

    # Idempotent: skip if already set to this payment method
    if tab.stripe_payment_method_id == payment_method_id:
        return

    from billing.stripe_utils import retrieve_payment_method

    pm = retrieve_payment_method(payment_method_id=payment_method_id)
    tab.stripe_payment_method_id = pm["id"]
    tab.payment_method_last4 = pm["last4"]
    tab.payment_method_brand = pm["brand"]
    tab.save(
        update_fields=[
            "stripe_payment_method_id",
            "payment_method_last4",
            "payment_method_brand",
            "updated_at",
        ]
    )


def handle_payment_intent_succeeded(event: dict[str, Any]) -> None:
    """Mark TabCharge as SUCCEEDED — this is the canonical success path."""
    payment_intent = event["data"]["object"]
    pi_id = payment_intent["id"]

    try:
        charge = TabCharge.objects.get(stripe_payment_intent_id=pi_id)
    except TabCharge.DoesNotExist:
        logger.warning("payment_intent.succeeded: no charge for PI %s", pi_id)
        return

    # Idempotent: skip if already succeeded
    if charge.status == TabCharge.Status.SUCCEEDED:
        return

    charge.status = TabCharge.Status.SUCCEEDED
    charge.charged_at = timezone.now()

    # Extract receipt URL from charges
    charges_data = payment_intent["charges"]["data"]
    if charges_data:
        charge.stripe_charge_id = charges_data[0]["id"]
        charge.stripe_receipt_url = charges_data[0]["receipt_url"] or ""

    charge.save()
    send_receipt(charge)


def handle_payment_intent_failed(event: dict[str, Any]) -> None:
    """Update TabCharge on payment failure."""
    payment_intent = event["data"]["object"]
    pi_id = payment_intent["id"]

    try:
        charge = TabCharge.objects.get(stripe_payment_intent_id=pi_id)
    except TabCharge.DoesNotExist:
        logger.warning("payment_intent.payment_failed: no charge for PI %s", pi_id)
        return

    # Idempotent: skip if already failed
    if charge.status == TabCharge.Status.FAILED:
        return

    last_error = payment_intent.get("last_payment_error") or {}
    charge.status = TabCharge.Status.FAILED
    charge.failure_reason = last_error.get("message", "Payment failed")
    charge.save(update_fields=["status", "failure_reason"])
    notify_admin_charge_failed(charge)


def handle_payment_method_detached(event: dict[str, Any]) -> None:
    """Clear payment method on Tab when card is detached in Stripe."""
    pm = event["data"]["object"]
    pm_id = pm["id"]

    try:
        tab = Tab.objects.get(stripe_payment_method_id=pm_id)
    except Tab.DoesNotExist:
        return  # Not our payment method

    tab.stripe_payment_method_id = ""
    tab.payment_method_last4 = ""
    tab.payment_method_brand = ""
    tab.save(
        update_fields=[
            "stripe_payment_method_id",
            "payment_method_last4",
            "payment_method_brand",
            "updated_at",
        ]
    )


def handle_payment_method_updated(event: dict[str, Any]) -> None:
    """Update card details on Tab when Stripe auto-updates a card."""
    pm = event["data"]["object"]
    pm_id = pm["id"]

    try:
        tab = Tab.objects.get(stripe_payment_method_id=pm_id)
    except Tab.DoesNotExist:
        return

    card = pm.get("card")
    if card:
        tab.payment_method_last4 = card["last4"]
        tab.payment_method_brand = card["brand"]
        tab.save(update_fields=["payment_method_last4", "payment_method_brand", "updated_at"])


def handle_charge_dispute_created(event: dict[str, Any]) -> None:
    """Log a chargeback, and freeze a gift certificate it disputes (:func:`billing.gift_certificates.reverse_payment`).

    A disputed certificate's code and its redeemers' credit from it stop being spendable at once,
    and the Billing Administrators are emailed what was frozen and what was already spent.
    """
    from billing import gift_certificates

    dispute = event["data"]["object"]
    charge_id = dispute["charge"]
    logger.warning("Charge dispute created for charge %s. Amount: %s", charge_id, dispute["amount"])
    payment_intent = dispute.get("payment_intent") or ""
    if payment_intent:
        gift_certificates.reverse_payment(
            payment_intent, reason="dispute", cents=None, period=f"dispute:{dispute['id']}"
        )


def handle_gift_certificate_charge_refunded(event: dict[str, Any]) -> None:
    """``charge.refunded`` on a gift certificate's payment: freeze what the refund took back.

    Refunds of a certificate happen only in the Stripe dashboard. A full refund freezes all of it;
    a partial one freezes the refunded total not frozen before. Any other charge is ignored here
    (the classes handler reconciles those), and so is a re-delivery: the freeze counts what it
    froze already, and the alert's period is the refunded total.
    """
    from billing import gift_certificates

    charge = event["data"]["object"]
    payment_intent = charge.get("payment_intent") or ""
    if not payment_intent:
        return
    refunded = int(charge.get("amount_refunded") or 0)
    if not refunded:
        return
    # Stripe sets ``refunded`` once the whole charge is back.
    cents = None if charge.get("refunded") else refunded
    gift_certificates.reverse_payment(payment_intent, reason="refund", cents=cents, period=f"refund:{refunded}")


# ── Late cancellation fee Checkouts (#456) ─────────────────────────────────────


def _flat_html(text: str) -> str:
    """Wrap a plain-text alert body in the branded email shell (the classes alert idiom)."""
    from django.utils.html import escape

    from core.events.templates import wrap_email_html

    blocks = [block for block in text.split("\n\n") if block.strip()]
    fragment = "".join("<p>" + escape(block).replace("\n", "<br>") + "</p>" for block in blocks)
    return wrap_email_html(fragment)


def _send_orphan_fee_alert(session: dict[str, Any], *, reason: str) -> None:
    """Email the Billing Administrators about a paid fee session with no fee to mark paid.

    Mirrors the orientation orphan alert: money moved with no in-app home is never
    allowed to be silent, so the ``billing.late_fee_orphan_payment`` event forces its
    email to every Billing Administrator (``billing_approvers``), whatever their
    switches say. The refund has to happen from the Stripe dashboard, so the alert links
    the payment directly. The period is the Checkout session, so an alert for a second
    session is its own slot and a Stripe re-delivery of the same one is not re-sent.
    """
    from core.events.senders import emit_flat_email

    payment_intent = session.get("payment_intent") or ""
    amount_total = session.get("amount_total")
    amount = f"${amount_total / 100:.2f}" if isinstance(amount_total, int) else "an unknown amount"
    stripe_url = (
        f"https://dashboard.stripe.com/payments/{payment_intent}"
        if payment_intent
        else "https://dashboard.stripe.com/payments"
    )
    body = (
        f"A paid late cancellation fee Checkout landed with no fee to mark paid.\n\n"
        f"{reason}\n\n"
        f"The member paid {amount} and the app has nothing to show for it. "
        f"Refund the payment from the Stripe dashboard.\n\n"
        f"Stripe payment: {stripe_url}\n"
        f"Checkout session: {session.get('id', '')}\n"
        f"Customer email: {session.get('customer_email') or session.get('customer_details', {}).get('email', '')}"
    )
    emit_flat_email(
        "billing.late_fee_orphan_payment",
        subject="Orphaned late cancellation fee payment needs a manual refund",
        text_body=body,
        html_body=_flat_html(body),
        period=f"checkout:{session['id']}",
    )


def handle_late_fee_checkout_completed(event: dict[str, Any]) -> None:
    """Mark a late cancellation fee paid via the one shared :func:`billing.late_fees.mark_paid`.

    Only acts on sessions tagged ``kind=late_cancel_fee``. Idempotent and race-safe:
    ``mark_paid`` re-checks the row under ``select_for_update``, so a re-delivery or a
    landing page racing the webhook pays at most once, and the receipt goes out only for
    money in hand. A paid session whose fee is missing, or whose fee left UNPAID some
    other way before the money landed, is money with no in-app home: logged at ERROR and
    alerted to the Billing Administrators for a Stripe dashboard refund.
    """
    from billing import late_fees

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != late_fees.CHECKOUT_KIND:
        return
    fee_id = str(metadata.get("fee_id") or "")
    if not fee_id.isdigit():
        # A blank or crafted id must never reach the ORM (a non-numeric pk lookup raises).
        logger.warning(
            "checkout.session.completed: missing or non-numeric fee_id %r in late fee metadata",
            metadata.get("fee_id"),
        )
        return
    if session.get("payment_status") != "paid":
        logger.info(
            "checkout.session.completed: ignoring late fee session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return
    fee = LateCancellationFee.objects.select_related("member").filter(pk=fee_id).first()
    if fee is None:
        logger.error(
            "checkout.session.completed: PAID late fee session %s (payment intent %s) has no fee %s. "
            "Money taken with no in-app trace. Refund from the Stripe dashboard.",
            session.get("id"),
            session.get("payment_intent"),
            fee_id,
        )
        _send_orphan_fee_alert(session, reason=f"Late cancellation fee {fee_id} no longer exists.")
        return
    amount_total = session.get("amount_total")
    outcome = late_fees.mark_paid(
        fee,
        payment_intent=session.get("payment_intent", "") or "",
        session_id=session.get("id", "") or "",
        amount_total=amount_total if isinstance(amount_total, int) else None,
    )
    if outcome == "already":
        _reconcile_already_settled(session, fee)


def _reconcile_already_settled(session: dict[str, Any], fee: LateCancellationFee) -> None:
    """A paid session landing on a fee ``mark_paid`` would not flip.

    Three shapes: a re-delivery of the payment already recorded (same payment intent:
    nothing to do); a second payment on a fee already paid by another intent (two live
    sessions, one fee: the second charge is money with no home); or money landing on a fee
    that was waived or refunded first. The last two are logged at ERROR and alerted to the
    Billing Administrators for a Stripe dashboard refund.
    """
    fresh = LateCancellationFee.objects.filter(pk=fee.pk).first()
    incoming = session.get("payment_intent", "") or ""
    if fresh is not None and fresh.status == LateCancellationFee.Status.PAID:
        if fresh.stripe_payment_id == incoming:
            return
        logger.error(
            "checkout.session.completed: late fee %s was already paid by payment intent %s, and session %s "
            "paid it again with %s. Refund the second payment from the Stripe dashboard.",
            fee.pk,
            fresh.stripe_payment_id,
            session.get("id"),
            incoming,
        )
        _send_orphan_fee_alert(
            session,
            reason=(
                f"Late cancellation fee {fee.pk} was already paid by {fresh.stripe_payment_id}; "
                f"this session paid it again with {incoming}."
            ),
        )
        return
    logger.error(
        "checkout.session.completed: PAID late fee session %s (payment intent %s) landed on fee %s "
        "which is %s, not paid. Refund from the Stripe dashboard.",
        session.get("id"),
        incoming,
        fee.pk,
        fresh.status if fresh is not None else "gone",
    )
    _send_orphan_fee_alert(session, reason=f"Late cancellation fee {fee.pk} was resolved before the payment landed.")


def handle_late_fee_checkout_expired(event: dict[str, Any]) -> None:
    """An expired fee Checkout changes nothing: the fee stays UNPAID and Pay mints a fresh session."""
    from billing import late_fees

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != late_fees.CHECKOUT_KIND:
        return
    logger.info(
        "checkout.session.expired: late fee session %s for fee %s expired; the fee stays unpaid.",
        session.get("id"),
        metadata.get("fee_id"),
    )


def handle_orientation_bill_checkout_completed(event: dict[str, Any]) -> None:
    """Mark an orientation bill paid via the one shared :func:`billing.orientation_bills.mark_paid` (#1111).

    Only acts on sessions tagged ``kind=orientation_bill``, so the booking webhook's
    ``kind=orientation_booking`` handler never sees a bill and never calls it an orphan.
    Idempotent and race safe: ``mark_paid`` re-reads the row under a lock, so a re-delivery
    or the landing page racing the webhook stamps the payment once. A paid session whose
    bill is gone, or which landed on a bill already paid by another payment or cancelled,
    is money with no in-app home: logged at ERROR and alerted to the Billing Administrators.
    """
    from billing import orientation_bills
    from membership.models import OrientationBooking
    from membership.webhook_handlers import _send_orphan_payment_alert

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != orientation_bills.CHECKOUT_KIND:
        return
    booking_id = str(metadata.get("booking_id") or "")
    if not booking_id.isdigit():
        logger.warning(
            "checkout.session.completed: missing or non-numeric booking_id %r in orientation bill metadata",
            metadata.get("booking_id"),
        )
        return
    if session.get("payment_status") != "paid":
        logger.info(
            "checkout.session.completed: ignoring orientation bill session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return
    incoming = session.get("payment_intent", "") or ""
    booking = OrientationBooking.objects.filter(pk=booking_id, billed_at__isnull=False).first()
    amount_total = session.get("amount_total")
    outcome = (
        "gone"
        if booking is None
        else orientation_bills.mark_paid(
            booking,
            payment_intent=incoming,
            session_id=session.get("id", "") or "",
            amount_total=amount_total if isinstance(amount_total, int) else None,
        )
    )
    if outcome == "paid":
        return
    if booking is None or outcome == "gone":
        logger.error(
            "checkout.session.completed: PAID orientation bill session %s (payment intent %s) has no bill %s. "
            "Refund from the Stripe dashboard.",
            session.get("id"),
            incoming,
            booking_id,
        )
        _send_orphan_payment_alert(
            session, reason=f"Orientation bill {booking_id} no longer exists.", item="orientation bill"
        )
        return
    fresh = OrientationBooking.objects.get(pk=booking.pk)
    if fresh.stripe_payment_id == incoming:
        return  # a re-delivery of the payment already recorded
    reason = (
        f"Orientation bill {booking_id} was already paid by {fresh.stripe_payment_id}; this session paid it again."
        if fresh.paid_at is not None
        else f"Orientation bill {booking_id} was cancelled before the payment landed."
    )
    logger.error(
        "checkout.session.completed: PAID orientation bill session %s (payment intent %s): %s "
        "Refund from the Stripe dashboard.",
        session.get("id"),
        incoming,
        reason,
    )
    _send_orphan_payment_alert(session, reason=reason, item="orientation bill")


def handle_fine_checkout_completed(event: dict[str, Any]) -> None:
    """Mark a fine paid via the one shared :func:`billing.fines.mark_paid` (#1676).

    Only acts on sessions tagged ``kind=fine``. Idempotent and race safe: ``mark_paid`` re-reads the row under
    a lock, so a re-delivery or the return page racing the webhook records the payment once. A payment for a
    fine that is gone, or that another payment already paid, is money with no in-app home: logged at ERROR
    and alerted to the Billing Administrators. One that lands after the fine was reduced or voided has a home,
    and ``mark_paid`` refunds the difference.
    """
    from billing import fines
    from billing.models import Fine
    from membership.webhook_handlers import _send_orphan_payment_alert

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != fines.CHECKOUT_KIND:
        return
    if session["payment_status"] != "paid":
        logger.info("checkout.session.completed: ignoring unpaid fine session %s", session["id"])
        return
    fine = Fine.objects.filter(pk=int(metadata["fine_id"])).first()
    outcome = (
        "gone"
        if fine is None
        else fines.mark_paid(
            fine,
            payment_intent=session["payment_intent"],
            session_id=session["id"],
            amount_total=session["amount_total"],
        )
    )
    if outcome in ("paid", "already"):
        return
    reason = (
        f"Fine {metadata['fine_id']} no longer exists."
        if outcome == "gone"
        else f"Fine {metadata['fine_id']} was already paid by another payment."
    )
    logger.error(
        "checkout.session.completed: PAID fine session %s (payment intent %s): %s Refund from the Stripe dashboard.",
        session["id"],
        session["payment_intent"],
        reason,
    )
    _send_orphan_payment_alert(session, reason=reason, item="fine")


def handle_fine_checkout_payment_failed(event: dict[str, Any]) -> None:
    """Let the member pay a fine again once a payment that was still processing has failed (#1676).

    A fine's Checkout takes cards only, so this never fires unless Stripe completed one unpaid anyway. Pay opens
    nothing new while that payment is on its way (:func:`billing.fines.start_checkout`), so it is forgotten here.
    """
    from billing import fines
    from billing.models import Fine

    session = event["data"]["object"]
    if (session.get("metadata") or {}).get("kind") == fines.CHECKOUT_KIND:
        Fine.objects.filter(stripe_session_id=session["id"], paid_at__isnull=True).update(stripe_session_id="")


def handle_gift_certificate_checkout_completed(event: dict[str, Any]) -> None:
    """Issue a paid gift certificate via the one shared :func:`billing.gift_certificates.mark_issued` (#1490).

    Only acts on sessions tagged ``kind=gift_certificate``. Idempotent: ``mark_issued`` re-reads
    the row under a lock, so a re-delivery or the return page racing the webhook issues one
    code and sends each email once. A paid session with no certificate behind it is money
    with no in-app home, logged at ERROR for a Stripe dashboard refund.
    """
    from billing import gift_certificates

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != gift_certificates.CHECKOUT_KIND:
        return
    certificate_id = str(metadata.get("certificate_id") or "")
    if not certificate_id.isdigit():
        logger.warning(
            "checkout.session.completed: missing or non-numeric certificate_id %r in gift certificate metadata",
            metadata.get("certificate_id"),
        )
        return
    if session.get("payment_status") != "paid":
        logger.info(
            "checkout.session.completed: ignoring gift certificate session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return
    amount_total = session.get("amount_total")
    outcome = gift_certificates.mark_issued(
        int(certificate_id),
        payment_intent=session.get("payment_intent", "") or "",
        session_id=session.get("id", "") or "",
        amount_total=amount_total if isinstance(amount_total, int) else None,
    )
    if outcome == "gone":
        logger.error(
            "checkout.session.completed: PAID gift certificate session %s (payment intent %s) has no certificate %s. "
            "Refund from the Stripe dashboard.",
            session.get("id"),
            session.get("payment_intent"),
            certificate_id,
        )


def handle_account_updated(event: dict[str, Any]) -> None:
    """``account.updated`` (#662): re-read the matching payout account from Stripe and apply it.

    The payload is only the trigger. Stripe delivers events out of order and retries a failed
    delivery hours later, so a stale event applied as is could flip a connected payee back to
    Needs info; the account read back now is always current. A Stripe error propagates, the
    webhook answers 500 and Stripe retries. Arrives from the Connected accounts endpoint. An
    account plfog never made is ignored, and so is an event from the Stripe mode Testing Mode
    does not select, because a production Connect endpoint receives both modes' events.
    """
    if event["livemode"] == BillingSettings.load().test_mode:
        return
    account = event["data"]["object"]
    payout_account = PayoutAccount.objects.filter(stripe_account_id=account["id"]).first()
    if payout_account is None:
        logger.info("account.updated: %s is not a payout account plfog made; ignoring.", account["id"])
        return
    payout_account.refresh_from_stripe()
