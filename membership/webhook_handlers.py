"""Stripe webhook handlers for orientation-booking and equipment reservation Checkouts.

Registered into the billing app's webhook dispatcher fan-in. All handlers must
be idempotent — Stripe retries failed deliveries and may also fire the same
event more than once. Every handler self-filters on ``metadata.kind`` so they
coexist with the classes handlers on the same events.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.db import transaction

from membership.models import EquipmentReservation, OrientationBooking

if TYPE_CHECKING:
    from billing.stripe_utils import Account
    from membership.orientations import LandedPayment

logger = logging.getLogger(__name__)


def _flat_html(text: str) -> str:
    """Wrap a plain-text alert body in the branded email shell (the classes alert idiom)."""
    from django.utils.html import escape

    from core.events.templates import wrap_email_html

    blocks = [block for block in text.split("\n\n") if block.strip()]
    fragment = "".join("<p>" + escape(block).replace("\n", "<br>") + "</p>" for block in blocks)
    return wrap_email_html(fragment)


def _send_orphan_payment_alert(session: dict[str, Any], *, reason: str, item: str = "orientation") -> None:
    """Email the Billing Administrators about a paid session with no live booking to credit.

    Mirrors the classes duplicate-payment alert: money moved with no in-app home
    is never allowed to be silent, so the ``membership.orientation_orphan_payment``
    event forces its email to every Billing Administrator (``billing_approvers``),
    whatever their switches say. The refund has to happen from the Stripe dashboard,
    so the alert links the payment directly. The period is the Checkout session, so an
    alert for a second session is its own slot and a Stripe re-delivery of the same
    one is not re-sent. ``item`` names what was paid for ("orientation", or "reservation" for
    an equipment reservation, #749, or "fine", #1676) in the subject and the first line.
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
        f"A paid {item} Checkout landed with no {item if item in ('reservation', 'fine') else 'booking'} to credit.\n\n"
        f"{reason}\n\n"
        f"The member paid {amount} and has nothing in the app to show for it. "
        f"Refund the payment from the Stripe dashboard.\n\n"
        f"Stripe payment: {stripe_url}\n"
        f"Checkout session: {session.get('id', '')}\n"
        f"Customer email: {session.get('customer_email') or session.get('customer_details', {}).get('email', '')}"
    )
    emit_flat_email(
        "membership.orientation_orphan_payment",
        subject=f"Orphaned {item} payment needs a manual refund",
        text_body=body,
        html_body=_flat_html(body),
        period=f"checkout:{session['id']}",
    )


def _release_orphan_hold(session: dict[str, Any], *, reason: str) -> None:
    """Release a card hold (#1128) whose checkout landed with no booking to hold it for.

    Nothing was charged, so there is nothing to refund: the hold is cancelled here. Only a
    release Stripe refuses reaches the Billing Administrators, as the orphan alert, since
    the hold would otherwise sit on the member's card until Stripe's 7 day limit.
    """
    from billing import stripe_utils

    payment_intent = session.get("payment_intent") or ""
    try:
        stripe_utils.cancel_payment_intent(payment_intent_id=payment_intent)
    except Exception:
        logger.exception("Could not release orphaned orientation card hold %s.", payment_intent)
        _send_orphan_payment_alert(
            session, reason=f"{reason} Its card hold could not be released. Cancel the payment in Stripe."
        )
        return
    logger.warning("Released orphaned orientation card hold %s: %s", payment_intent, reason)


def _no_home(session: dict[str, Any], landed: LandedPayment, *, reason: str) -> None:
    """A landed checkout with no booking to credit: release a card hold, or alert about a charge."""
    if landed.held:
        _release_orphan_hold(session, reason=reason)
        return
    _send_orphan_payment_alert(session, reason=reason)


def handle_checkout_session_completed(event: dict[str, Any]) -> None:
    """Finalize a landed orientation hold via the one shared finalize path.

    Only acts on sessions tagged ``kind=orientation_booking``. What landed is read from the
    PaymentIntent (:func:`membership.orientations.landed_payment`): a card hold (#1128),
    which completes the session without paying it, or a charge from a checkout opened
    before #1128. Stripe unreachable raises, so the webhook answers 500 and Stripe sends it
    again. Idempotent and race-safe: :func:`membership.orientations.finalize_paid_booking`
    re-checks the row under ``select_for_update``, so a re-delivery, a concurrent sweep
    tick, or a Resume click each finalize at most once. Emails only ever go out once the
    checkout landed — the fan-out fires HERE (inside finalize), never at checkout start.

    A landed session whose booking is missing, or whose booking advanced without ever
    recording a payment (no ``stripe_payment_id``), is NOT a re-delivery: a card hold is
    released on the spot, and a charge is money with no in-app home, logged at ERROR and
    alerted to the Billing Administrators for a Stripe-dashboard refund.
    """
    from membership import orientations

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != "orientation_booking":
        return

    booking_id = metadata.get("booking_id")
    if not booking_id:
        logger.warning("checkout.session.completed: missing booking_id in orientation metadata")
        return

    landed = orientations.landed_payment(session)
    if landed is None:
        logger.info(
            "checkout.session.completed: ignoring orientation session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return

    booking = OrientationBooking.objects.select_related("slot", "guild", "member").filter(pk=booking_id).first()
    if booking is None:
        logger.error(
            "checkout.session.completed: landed orientation session %s (payment intent %s) has no "
            "booking %s — money taken or held with no in-app trace.",
            session.get("id"),
            session.get("payment_intent"),
            booking_id,
        )
        _no_home(session, landed, reason=f"Booking {booking_id} no longer exists.")
        return

    outcome = orientations.finalize_landed(booking, landed, session_id=session.get("id", "") or "")
    if outcome == "gone":
        logger.error(
            "checkout.session.completed: landed orientation session %s (payment intent %s) — booking %s "
            "vanished mid-finalize.",
            session.get("id"),
            session.get("payment_intent"),
            booking_id,
        )
        _no_home(session, landed, reason=f"Booking {booking_id} was deleted while the payment landed.")
        return
    if outcome == "already":
        fresh = OrientationBooking.objects.filter(pk=booking.pk).first()
        if fresh is None or not fresh.stripe_payment_id:
            # The booking advanced without a payment ever being recorded — a landed
            # session here is NOT a webhook re-delivery, and nothing anchors it.
            logger.error(
                "checkout.session.completed: landed orientation session %s (payment intent %s) on "
                "booking %s which resolved without a recorded payment — no refund anchor exists.",
                session.get("id"),
                session.get("payment_intent"),
                booking_id,
            )
            _no_home(session, landed, reason=f"Booking {booking_id} resolved without ever recording a payment.")


def handle_checkout_session_expired(event: dict[str, Any]) -> None:
    """Delete the seat-holding booking of an expired orientation Checkout.

    Stripe only fires ``checkout.session.expired`` for sessions that were never
    completed, so this path is deletion-safe by definition. The primary release
    path for abandoned checkouts (~1 h after start, per the session's
    ``expires_at``); the sweep is the belt-and-braces backstop.
    """
    from membership import orientations

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != "orientation_booking":
        return

    booking_id = metadata.get("booking_id")
    if not booking_id:
        logger.warning("checkout.session.expired: missing booking_id in orientation metadata")
        return

    with transaction.atomic():
        booking = (
            OrientationBooking.objects.select_for_update()
            .select_related("slot")
            .filter(pk=booking_id, status=OrientationBooking.Status.PENDING_PAYMENT)
            .first()
        )
        if booking is None:
            return  # already released, recovered, or never existed — idempotent no-op
        # The session just expired on Stripe's side — no point asking Stripe to expire it again.
        orientations._delete_hold(booking, expire_session=False)


def handle_reservation_checkout_completed(event: dict[str, Any]) -> None:
    """Finalize a paid equipment reservation hold through the one finalize path (#749).

    Only acts on sessions tagged ``kind=equipment_reservation``. Idempotent and race safe:
    :func:`membership.equipment.finalize_paid_reservation` re-checks the row under
    ``select_for_update``, so a re-delivery, the return page, Pay now and the sweep finalize it
    once between them. A paid session whose reservation is gone, or whose reservation moved on
    without ever recording a payment, is money with no in-app home: logged at ERROR and
    alerted to the Billing Administrators for a Stripe dashboard refund.
    """
    from membership import equipment as equipment_service

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != equipment_service.CHECKOUT_KIND:
        return
    reservation_id = metadata.get("reservation_id")
    if not reservation_id:
        logger.warning("checkout.session.completed: missing reservation_id in equipment reservation metadata")
        return
    if session.get("payment_status") != "paid":
        logger.info(
            "checkout.session.completed: ignoring reservation session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return
    reservation = EquipmentReservation.objects.filter(pk=reservation_id).first()
    if reservation is None:
        logger.error(
            "checkout.session.completed: PAID reservation session %s (payment intent %s) has no reservation %s. "
            "Refund from the Stripe dashboard.",
            session.get("id"),
            session.get("payment_intent"),
            reservation_id,
        )
        _send_orphan_payment_alert(
            session, reason=f"Reservation {reservation_id} no longer exists.", item="reservation"
        )
        return
    amount_total = session.get("amount_total")
    outcome = equipment_service.finalize_paid_reservation(
        reservation,
        payment_intent=session.get("payment_intent", "") or "",
        amount_total=amount_total if isinstance(amount_total, int) else None,
        session_id=session.get("id", "") or "",
    )
    if outcome == "gone":
        logger.error(
            "checkout.session.completed: PAID reservation session %s: reservation %s vanished mid-finalize.",
            session.get("id"),
            reservation_id,
        )
        _send_orphan_payment_alert(
            session,
            reason=f"Reservation {reservation_id} was released while the payment landed.",
            item="reservation",
        )
        return
    if outcome == "already":
        fresh = EquipmentReservation.objects.filter(pk=reservation.pk).first()
        if fresh is None or not fresh.stripe_payment_id:
            logger.error(
                "checkout.session.completed: PAID reservation session %s landed on reservation %s, which moved on "
                "without a recorded payment. Refund from the Stripe dashboard.",
                session.get("id"),
                reservation_id,
            )
            _send_orphan_payment_alert(
                session,
                reason=f"Reservation {reservation_id} moved on without ever recording a payment.",
                item="reservation",
            )


def handle_reservation_checkout_expired(event: dict[str, Any]) -> None:
    """Release the hold of an expired equipment reservation Checkout (#749).

    Stripe fires ``checkout.session.expired`` only for sessions never completed, so the
    release is safe by definition. The primary release path; the sweep is the backstop.
    """
    from membership import equipment as equipment_service

    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != equipment_service.CHECKOUT_KIND:
        return
    reservation_id = metadata.get("reservation_id")
    if not reservation_id:
        logger.warning("checkout.session.expired: missing reservation_id in equipment reservation metadata")
        return
    reservation = EquipmentReservation.objects.filter(
        pk=reservation_id, status=EquipmentReservation.Status.PENDING_PAYMENT
    ).first()
    if reservation is None:
        return  # already released, finalized, or never existed: an idempotent no-op
    # The session just expired on Stripe's side, so there is nothing to expire again.
    equipment_service._delete_hold(reservation, expire_session=False)


# ── Cubby rentals (#978): a monthly subscription per rental ──────────────────
# Each handler decides whether the object is a cubby's (its subscription id is a rental's, or its
# metadata says kind == "cubby_rental") and hands the work to membership.cubby_rentals, which
# re-reads the subscription from Stripe, so delivery order never matters and a re-delivery changes
# nothing. ``account`` is the Stripe account the event was verified with: a guild's own (#1533),
# or None for Past Lives', which is what the platform's handler map passes.


def handle_cubby_checkout_completed(event: dict[str, Any], account: Account | None = None) -> None:
    """A rent Checkout finished: the subscription it started settles its rental (Active once)."""
    from membership import cubby_rentals

    cubby_rentals.complete_checkout(event["data"]["object"], account=account)


def handle_cubby_checkout_expired(event: dict[str, Any], account: Account | None = None) -> None:
    """A rent Checkout died unpaid: release the cubby it held. No Stripe call, so the account is unused."""
    from membership import cubby_rentals

    cubby_rentals.release_expired_hold(event["data"]["object"])


def handle_cubby_invoice_paid(event: dict[str, Any], account: Account | None = None) -> None:
    """``invoice.paid``: one payment row per invoice, and the rental Active."""
    from membership import cubby_rentals

    cubby_rentals.record_invoice_paid(event["data"]["object"], account=account)


def handle_cubby_invoice_payment_failed(event: dict[str, Any], account: Account | None = None) -> None:
    """``invoice.payment_failed``: Past Due as Stripe has it, the member told once per invoice."""
    from membership import cubby_rentals

    cubby_rentals.record_payment_failed(event["data"]["object"], account=account)


def handle_cubby_subscription_changed(event: dict[str, Any], account: Account | None = None) -> None:
    """``customer.subscription.updated`` and ``.deleted``: mirror the subscription as Stripe has it now."""
    from membership import cubby_rentals

    subscription = event["data"]["object"]
    if cubby_rentals.rental_pk_for(subscription["id"], subscription.get("metadata")) is None:
        return
    cubby_rentals.settle_subscription(subscription["id"], account=account)
