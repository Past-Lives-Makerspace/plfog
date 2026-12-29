"""The shared refund service — one lifecycle owner for every refundable source.

Per the cross-spec refund-engine contract, this module owns Stripe refund
issuing, ledger-row (:class:`billing.models.PaymentRefund`) lifecycle, receipt
emission, failure alerts, and retry — for class registrations now and
orientation bookings when the paid-orientations spec lands. Source models stay
thin: each implements the small :class:`RefundableSource` protocol and a
one-line ``issue_refund`` delegate. Late cancellation fees (#456) are the
third source, equipment reservations (#749) the fourth and piece sales (#1744), refunded only in
the Stripe dashboard, the fifth, and fines (#1676) the sixth: a paid one is refunded by reducing or
voiding it (:func:`billing.fines.decide`), which issues the difference here.

Race guard (deliberate, documented tradeoff): ``issue_refund`` holds a
``select_for_update`` lock on the SOURCE row across one short Stripe call, and
stamps ``stripe_refund_id`` + final status before commit. The webhook handlers
lock the same source row first, so a ``charge.refunded`` for our own refund
serializes behind the issuing transaction and finds the already-stamped row —
no duplicate row, no duplicate receipt.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, cast

import stripe
from django.db import transaction
from django.utils import timezone

from billing import stripe_utils
from billing.exceptions import (
    AlreadyRefundedError,
    InvalidRefundAmountError,
    RefundError,
    RefundNotPossibleError,
)
from billing.models import Fine, LateCancellationFee, PaymentRefund

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from classes.models import Registration
    from membership.models import EquipmentReservation


class RefundableSource(Protocol):
    """Structural contract a source model implements to be refundable — no base class.

    ``refund_receipt_context()`` returns the documented keys the service reads:
    ``item_title`` (what was paid for), ``recipient_email`` / ``recipient_name``
    (receipt addressing), ``payer_name`` (admin-facing display name),
    ``member`` (linked Member or ``None``), ``manage_url`` (absolute payer-facing
    manage link), and ``in_app_url`` (bell-row link path).
    """

    pk: int

    @property
    def refund_payment_intent_id(self) -> str: ...

    @property
    def refundable_cents(self) -> int: ...

    def refund_receipt_context(self) -> dict[str, Any]: ...

    def on_fully_refunded(self, reason: str, actor: User | None) -> None: ...


def source_field_name(source: Any) -> str:
    """The :class:`PaymentRefund` FK field name that points at ``source``.

    Raises:
        TypeError: If ``source`` is not a refundable source model instance.
    """
    from classes.models import Registration
    from membership.models import EquipmentReservation, OrientationBooking
    from sell.models import Sale

    if isinstance(source, Registration):
        return "registration"
    if isinstance(source, Sale):
        return "sale"
    if isinstance(source, OrientationBooking):
        return "orientation_booking"
    if isinstance(source, LateCancellationFee):
        return "late_fee"
    if isinstance(source, Fine):
        return "fine"
    if isinstance(source, EquipmentReservation):
        return "reservation"
    raise TypeError(f"Not a refundable source: {type(source).__name__}")


def _locked(source: RefundableSource) -> RefundableSource:
    """Re-fetch ``source`` under ``select_for_update`` — call inside a transaction.

    ``no_key`` still shuts out every other lock and write of the row, and only lets a row that points at it commit.
    A transaction that holds the source's ``Payout`` and saves it twice (a send, a take back) must read the source's
    key as it commits; a plain ``FOR UPDATE`` refuses that while the refund waits for the same ``Payout``, a deadlock
    that can undo the record of a transfer Stripe already made (#1676).
    """
    return type(source)._default_manager.select_for_update(no_key=True).get(pk=source.pk)  # type: ignore[attr-defined]


def _check_refundable(source: RefundableSource, amount_cents: int | None) -> None:
    """Guard a refund request. Refundability IS the guard — deliberately no status-list check.

    A registration whose covering refund later failed may sit at status REFUNDED
    with money to send back; a status guard would make it permanently
    unretryable. PENDING/WAITLISTED rows never took money, so they fail the
    refundable check naturally.
    """
    if not _took_payment(source):
        raise RefundNotPossibleError("No Stripe payment on file.")
    refundable = _refundable(source)
    if refundable <= 0:
        # Negative happens when a Stripe-dashboard over-refund was reconciled in;
        # either way there is no refundable remainder.
        raise AlreadyRefundedError("Nothing left to refund. The payment is already fully or over refunded.")
    if amount_cents is not None and not 0 < amount_cents <= refundable:
        raise InvalidRefundAmountError(f"Refund amount must be between 1 and {refundable} cents.")


def _paid_with_credit(source: RefundableSource) -> bool:
    """Whether ``source`` is a payment credit can pay part of: a class signup or an equipment reservation (#1490 part 7)."""
    from classes.models import Registration
    from membership.models import EquipmentReservation

    return isinstance(source, Registration | EquipmentReservation)


def _took_payment(source: RefundableSource) -> bool:
    """Whether ``source`` holds money to send back: a signup or a booking may have paid with credit and no card."""
    if _paid_with_credit(source):
        return cast("Registration | EquipmentReservation", source).took_payment
    return bool(source.refund_payment_intent_id)


def _refundable(source: RefundableSource) -> int:
    """What a refund here can send back: a class signup leaves out money staff marked paid by hand (#1490 part 4b)."""
    if _paid_with_credit(source):
        return cast("Registration | EquipmentReservation", source).refundable_here_cents
    return source.refundable_cents


def _credit_part(source: RefundableSource, amount_cents: int, *, all_as_credit: bool) -> int:
    """How much of a refund of ``amount_cents`` goes back as credit: only a signup or a booking holds any (#1490 parts 4, 7)."""
    if not _paid_with_credit(source):
        return 0
    paid = cast("Registration | EquipmentReservation", source)
    return paid.refund_split(amount_cents, all_as_credit=all_as_credit).credit_cents


def issue_refund(
    source: RefundableSource,
    *,
    amount_cents: int | None = None,
    reason: str = "",
    actor: User | None = None,
    share_decision: str = "",
    all_as_credit: bool = False,
) -> PaymentRefund:
    """Issue a Stripe refund for ``source`` — full when ``amount_cents`` is ``None``.

    A class signup or a reservation (#1490 part 7) paid partly or wholly with credit gets its credit part back as credit, written
    under the same row lock, and only the card part goes to Stripe; ``all_as_credit`` sends the whole
    amount to credit (#1490 part 4b). A refund with no card part succeeds without calling Stripe.
    A signup paid with two card charges gets one row and one Stripe refund per charge the card part
    reaches, the newest charge first, so Stripe is never asked for more than one charge holds (#1583);
    each row sends its own receipt. A refused charge stops the rest and raises.

    A fine's refund (#1676) always says Past Lives covers it: whoever was paid for its labor or parts keeps it.
    ``share_decision`` is the admin's answer when the payment's producer share was already
    sent through Stripe (``PaymentRefund.ShareDecision``, #662): the refund form requires it
    then. Left empty, a refund that turns out to touch a sent share records Not asked.

    The one entry point the thin per-source ``issue_refund`` delegates call.
    Creates the ledger row, calls Stripe under the source-row lock, and stamps
    the outcome before commit. On success the succeeded-transition side effects
    fire (receipt email; full-refund bookkeeping via ``on_fully_refunded``).

    Raises:
        RefundNotPossibleError: No Stripe payment on file.
        AlreadyRefundedError: Nothing left to refund.
        InvalidRefundAmountError: Amount is zero, negative, or over the remainder.
        RefundError: Stripe rejected the refund — the FAILED row remains as the
            audit record and the Retry anchor.
    """
    error: RefundError | None = None
    with transaction.atomic():
        locked = _locked(source)
        _check_refundable(locked, amount_cents)
        amount = amount_cents if amount_cents is not None else _refundable(locked)
        credit = _credit_part(locked, amount, all_as_credit=all_as_credit)
        parts = _card_parts(locked, amount - credit)
        rows: list[PaymentRefund] = []
        for index, (payment_intent_id, card) in enumerate(parts):
            # The credit part rides on the first row; each further row is one more card charge (#1583).
            part_credit = credit if index == 0 else 0
            refund = PaymentRefund.objects.create(
                **{source_field_name(locked): locked},
                payment_intent_id=payment_intent_id,
                amount_cents=part_credit + card,
                credit_cents=part_credit,
                status=PaymentRefund.Status.PENDING,
                source=PaymentRefund.Source.IN_APP,
                reason=reason,
                initiated_by=actor,
                share_decision=_share_decision(locked, share_decision),
            )
            rows.append(refund)
            if part_credit:
                from billing.credit_spend import give_back

                give_back(cast("Registration | EquipmentReservation", locked), credit)  # only these have a credit part
            if refund.card_cents:
                error = _call_stripe(refund, locked)
                if error is not None:
                    if rows[:-1]:
                        # An earlier charge already went back, so say so beside the refusal.
                        sent = sum(row.amount_cents for row in rows[:-1])
                        error = RefundError(f"${sent / 100:.2f} went back; the older card charge was refused: {error}")
                    break  # a refused charge stops the rest; its FAILED row is the Retry anchor
            else:
                _mark_succeeded(refund)
    if error is not None:
        raise error
    # The row still settling, if any, so the caller says Stripe is still processing.
    return next((row for row in rows if row.status != PaymentRefund.Status.SUCCEEDED), rows[-1])


def _share_decision(source: RefundableSource, chosen: str) -> str:
    """What a refund of ``source`` says about a share already paid: ``chosen``, but never a choice on a fine (#1676)."""
    return PaymentRefund.ShareDecision.PL_COVERS if isinstance(source, Fine) else chosen


def _card_parts(source: RefundableSource, card_cents: int) -> list[tuple[str, int]]:
    """The rows a refund writes: one ``(payment_intent_id, card cents)`` per card charge it reaches.

    A class signup paid with two card charges splits the card part across them, the newest
    first (#1583). Every other source has one charge, named by the blank id. A refund with no
    card part is still one row, carrying the credit.
    """
    from classes.models import Registration

    if card_cents and isinstance(source, Registration):
        return source.card_refund_parts(card_cents)
    return [("", card_cents)]


def retry_refund(refund: PaymentRefund, *, actor: User | None = None) -> PaymentRefund:
    """Retry a FAILED refund — same ledger row, bumped attempt, fresh idempotency key.

    The fresh ``-a{attempt}`` key suffix is by design: Stripe must not replay the
    failed attempt's cached error. Same row, not a new one — the ledger shows one
    refund with N attempts, which is the truth.

    A fine's (#1676) sends only what is still owed of it now (:func:`_fit_to_fine`), which may be nothing.

    Raises:
        RefundError: The row is not FAILED, Stripe rejected the retry, or nothing is owed on a fine's any more.
    """
    error: RefundError | None = None
    with transaction.atomic():
        source = _locked(refund.source_object)
        refund.refresh_from_db()
        if refund.status != PaymentRefund.Status.FAILED:
            raise RefundError("Only a failed refund can be retried.")
        if refund.fine_id is None or _fit_to_fine(refund, cast(Fine, source)):
            refund.attempt += 1
            refund.status = PaymentRefund.Status.PENDING
            refund.failure_reason = ""
            refund.settled_at = None
            if actor is not None:
                refund.initiated_by = actor
            refund.save(update_fields=["attempt", "status", "failure_reason", "settled_at", "initiated_by"])
            error = _call_stripe(refund, refund.source_object)
        else:
            # Raised after the commit, which keeps any refund _fit_to_fine found at Stripe.
            error = RefundError("That money already went back another way, so nothing was sent.")
    if error is not None:
        raise error
    return refund


def _fit_to_fine(refund: PaymentRefund, fine: Fine) -> bool:
    """Bring a locked fine's refused refund down to what is still owed of it; False when that is nothing.

    Stripe is asked first which refunds it has, because one that timed out here may have gone through, and
    its webhook may not have landed yet.

    Raises:
        RefundError: Stripe could not answer, so nothing was sent.
    """
    try:
        known = stripe_utils.list_refunds_for_payment_intent(payment_intent_id=fine.stripe_payment_id)
    except stripe.StripeError as exc:
        raise RefundError("Stripe could not be reached, so nothing was sent. Try again in a minute.") from exc
    for item in known:
        if item["status"] not in ("failed", "canceled"):
            reconcile_dashboard_refund(
                fine, stripe_refund_id=item["id"], amount_cents=item["amount"], stripe_status=item["status"]
            )
    owed = next((owed.cents for owed in fine.failed_refunds if owed.refund.pk == refund.pk), 0)
    if owed and owed != refund.amount_cents:
        refund.amount_cents = owed
        refund.save(update_fields=["amount_cents"])
    return bool(owed)


def reconcile_dashboard_refund(
    source: RefundableSource,
    *,
    stripe_refund_id: str,
    amount_cents: int,
    stripe_status: str,
    payment_intent_id: str = "",
) -> PaymentRefund:
    """Upsert one Stripe refund seen on a ``charge.refunded`` event — idempotent.

    Caller must hold the source-row lock (the webhook handler's transaction).
    A refund we issued in app is found by ``stripe_refund_id`` (stamped before
    the issuing transaction committed) — no duplicate row. An unknown id is a
    refund made by hand in the Stripe dashboard: a new row, ``initiated_by``
    ``None``, recording ``payment_intent_id``, the charge it was made on, so a signup
    paid with two charges knows which one it took from (#1583). Any row transitioning into
    SUCCEEDED goes through the one succeeded-transition path; rows already SUCCEEDED are left
    untouched.
    """
    refund = PaymentRefund.objects.filter(stripe_refund_id=stripe_refund_id).first()
    if refund is None:
        refund = PaymentRefund.objects.create(
            **{source_field_name(source): source},
            stripe_refund_id=stripe_refund_id,
            payment_intent_id=payment_intent_id,
            amount_cents=amount_cents,
            status=PaymentRefund.Status.PENDING,
            source=PaymentRefund.Source.STRIPE_DASHBOARD,
            initiated_by=None,
            share_decision=_share_decision(source, ""),
        )
    if stripe_status == "succeeded":
        _mark_succeeded(refund)
    return refund


def apply_refund_update(refund: PaymentRefund, *, stripe_status: str, failure_reason: str = "") -> None:
    """Apply a ``refund.updated`` event to a known ledger row — source-neutral.

    ``failed`` flips the row to FAILED and alerts the Billing Administrators.
    If the source had been auto-marked fully refunded by this refund, the seat
    and waitlist are NOT silently unwound — the alert plus the panel's Retry
    action is the recovery path. ``succeeded`` on a PENDING row runs the
    succeeded-transition side effects; anything else is a no-op.
    """
    alert = False
    with transaction.atomic():
        _locked(refund.source_object)
        refund.refresh_from_db()
        if stripe_status == "failed" and refund.status != PaymentRefund.Status.FAILED:
            _mark_failed(refund, failure_reason)
            alert = True
        elif stripe_status == "succeeded" and refund.status == PaymentRefund.Status.PENDING:
            _mark_succeeded(refund)
    if alert:
        _emit_refund_failed_alert(refund)


def fail_pending_refund(refund: PaymentRefund, *, failure_reason: str) -> bool:
    """Flip a stuck PENDING row to FAILED with the full failure bookkeeping.

    The stale-refund sweep's entry point: routes through the same ``_mark_failed``
    path as every other failure (activity row included) and alerts the Billing
    Administrators, so a process-death refund is as loud as a Stripe one. Returns
    ``False`` (untouched) when the row is no longer PENDING under the lock.
    """
    with transaction.atomic():
        _locked(refund.source_object)
        refund.refresh_from_db()
        if refund.status != PaymentRefund.Status.PENDING:
            return False
        _mark_failed(refund, failure_reason)
    _emit_refund_failed_alert(refund)
    return True


def _call_stripe(refund: PaymentRefund, source: RefundableSource) -> RefundError | None:
    """Call Stripe for ``refund`` and stamp the outcome on the row.

    Returns the :class:`RefundError` to raise AFTER the enclosing transaction
    commits (raising inside it would roll back the FAILED audit row), or ``None``
    on success. The idempotency key is per-refund-row and per-attempt:
    ``pay-refund-{pk}-a{attempt}``.
    """
    try:
        result = stripe_utils.create_refund(
            payment_intent_id=refund.payment_intent_id or source.refund_payment_intent_id,
            amount_cents=refund.card_cents,
            idempotency_key=f"pay-refund-{refund.pk}-a{refund.attempt}",
        )
    except stripe.StripeError as exc:
        message = getattr(exc, "user_message", None) or str(exc)
        _mark_failed(refund, message)
        return RefundError(message)
    refund.stripe_refund_id = result["id"]
    refund.save(update_fields=["stripe_refund_id"])
    if result["status"] == "succeeded":
        _mark_succeeded(refund)
    elif result["status"] == "failed":
        message = "Stripe reported the refund as failed."
        _mark_failed(refund, message)
        return RefundError(message)
    # Any other status ("pending", "requires_action") leaves the row PENDING;
    # the refund.updated webhook owns its fate.
    return None


def _mark_succeeded(refund: PaymentRefund) -> None:
    """The succeeded transition — side effects fire on entering SUCCEEDED, exactly once.

    Wherever the transition comes from (service success path, webhook upsert, a
    webhook flipping an old PENDING row), the same effects run: stamp the row,
    email the payer the receipt for the ACTUAL refunded amount, and — when the
    source is now fully refunded — run its bookkeeping (``on_fully_refunded``).
    A row already SUCCEEDED fires nothing.

    The receipt EMAIL is deferred to ``transaction.on_commit`` so SMTP fan-out
    never runs while the caller holds the source-row lock, and a rollback can't
    have already sent mail. The DB bookkeeping (row stamp, ``on_fully_refunded``,
    activity) stays inside the transaction — it must commit atomically with the
    stamp, and a crash between commit and callback would otherwise lose the
    seat-free with no retry anchor.
    """
    if refund.status == PaymentRefund.Status.SUCCEEDED:
        return
    refund.status = PaymentRefund.Status.SUCCEEDED
    refund.settled_at = timezone.now()
    refund.save(update_fields=["status", "settled_at"])
    source = refund.source_object
    from billing.payouts import settle_refund_share

    settle_refund_share(refund)  # #662: take a sent share back, or record Past Lives covering it
    if refund.sale_id is None:  # a piece sale's Shopper gets no refund email (#1744)
        transaction.on_commit(lambda: _emit_refund_receipt(refund, source))
    if source.refundable_cents <= 0:
        # For a Retry that re-succeeds on an already-REFUNDED registration this
        # runs again but is harmless: no status transition, and waitlist
        # promotion is guarded by previously_held_a_spot.
        source.on_fully_refunded(refund.reason, refund.initiated_by)
    else:
        registration = refund.registration
        if registration is not None:
            from classes import activity
            from classes.models import CmsActivity

            activity.log(
                CmsActivity.Kind.REGISTRATION_PARTIAL_REFUND,
                class_offering=registration.class_offering,
                registration=registration,
                actor=refund.initiated_by,
                payload={"amount_cents": refund.amount_cents},
            )


def _mark_failed(refund: PaymentRefund, failure_reason: str) -> None:
    """Stamp the row FAILED — the audit record and the Retry anchor."""
    refund.status = PaymentRefund.Status.FAILED
    refund.failure_reason = failure_reason[:500]
    refund.settled_at = timezone.now()
    refund.save(update_fields=["status", "failure_reason", "settled_at"])
    registration = refund.registration
    if registration is not None:
        from classes import activity
        from classes.models import CmsActivity

        activity.log(
            CmsActivity.Kind.REGISTRATION_REFUND_FAILED,
            class_offering=registration.class_offering,
            registration=registration,
            actor=refund.initiated_by,
            payload={"failure_reason": refund.failure_reason},
        )


def _emit_refund_receipt(refund: PaymentRefund, source: RefundableSource) -> None:
    """Email the payer the refund receipt — unique period per refund row.

    ``period`` is ``pay-refund:{pk}`` so a second partial actually delivers
    (a per-source period would dedupe it away). The receipt always emails the
    address on the source row, so guest payers with no linked member are
    reached too. A fine's (#1676) is its own event, since there is no booking to view.
    """
    from core.events.emit import emit

    if refund.fine_id is not None:
        from billing.fines import send_refund_receipt

        send_refund_receipt(refund)
        return
    ctx = source.refund_receipt_context()
    emit(
        "refund_issued",
        actor=refund.initiated_by,
        target=source,  # type: ignore[arg-type]
        context={
            "member": ctx["member"],
            "member_name": ctx["recipient_name"],
            "item_title": ctx["item_title"],
            "amount": f"${refund.amount_cents / 100:.2f}",
            "registration_url": ctx["manage_url"],
        },
        url=ctx["in_app_url"],
        email_to=ctx["recipient_email"],
        period=f"pay-refund:{refund.pk}",
    )


def _refund_admin_url(refund: PaymentRefund) -> str:
    """Where the failure alert sends the admin to retry: the page that carries the Retry action.

    A registration has its own admin page; an orientation booking its respond page; a late
    cancellation fee (#456) has neither, so its Retry lives on the Payments ledger filtered
    to failed late fee rows.
    """
    from django.urls import reverse

    if refund.registration_id is not None:
        from core.urls_util import book_absolute_url

        return book_absolute_url(reverse("classes:admin_registration_detail", args=[refund.registration_id]))
    from membership.orientations import _absolute_url

    if refund.orientation_booking_id is not None:
        return _absolute_url(reverse("hub_orientation_respond", args=[refund.orientation_booking_id]))
    if refund.reservation_id is not None:
        # A reservation (#749) has no admin page of its own; its Retry lives on the Payments ledger.
        return _absolute_url(f"{reverse('billing_admin_dashboard')}?tab=payments&source=reservation&status=failed")
    if refund.sale_id is not None:
        # A piece sale (#1744) is refunded in the Stripe dashboard; its row is on the Payments tab.
        return _absolute_url(cast("Any", refund.sale).activity_url)
    if refund.fine_id is not None:
        # The ledger, not the fine's page: a Billing Administrator who is not an admin can't open that page. Payments
        # opens on this month, so the link names the day the fine was paid, which is where its row is.
        paid = timezone.localtime(cast("Any", refund.fine).paid_at).date().isoformat()
        dashboard = reverse("billing_admin_dashboard")
        return _absolute_url(f"{dashboard}?tab=payments&source=fine&status=failed&start={paid}&end={paid}")
    return _absolute_url(f"{reverse('billing_admin_dashboard')}?tab=payments&source=late_fee&status=failed")


def alert_refund_failed(refund: PaymentRefund) -> None:
    """Tell the Billing Administrators a refund nobody watched being issued failed, so they retry it.

    For refunds an automatic path issues (a class its minimum cancelled, #1182): the refund
    panel shows an admin's own failure inline, but an automatic one has no one on the page.
    The same alert, copy and Retry link as an async failure.
    """
    _emit_refund_failed_alert(refund)


def _emit_refund_failed_alert(refund: PaymentRefund) -> None:
    """Alert the Billing Administrators that an async refund failure needs a retry.

    The payer already holds a receipt for money that never arrived (the receipt
    fires on the succeeded transition, and a late failure can follow it), so the
    copy tells the admin to contact them after retrying.
    """
    from core.events.emit import emit

    source = refund.source_object
    ctx = source.refund_receipt_context()
    admin_url = _refund_admin_url(refund)
    emit(
        "refund_failed",
        actor=None,
        target=source,  # type: ignore[arg-type]
        context={
            "payer_name": ctx["payer_name"],
            "item_title": ctx["item_title"],
            "amount": f"${refund.amount_cents / 100:.2f}",
            "failure_reason": refund.failure_reason or "Stripe did not give a reason.",
            "admin_url": admin_url,
        },
        url="/billing/admin/dashboard/",
        period=f"pay-refund:{refund.pk}:failed-a{refund.attempt}",
    )
