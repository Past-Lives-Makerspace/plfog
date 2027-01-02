"""Stripe webhook handlers for the Classes app.

Registered into the billing app's webhook dispatcher. All handlers must be
idempotent — Stripe retries failed deliveries and may also fire the same
event more than once.
"""

from __future__ import annotations

import logging
from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from classes import checkout_visits
from classes.emails import (
    emit_instructor_new_registration,
    send_admin_registration_notification,
    send_class_welcome_email,
    send_orphaned_payment_alert,
    send_registration_confirmation,
    send_unmatched_class_payment_alert,
)
from classes.models import (
    EXPIRED_HOLD_CANCEL_REASON,
    FAILED_PAYMENT_CANCEL_REASON,
    SELF_CANCEL_REASON,
    WENT_BACK_CANCEL_REASON,
    ClassOffering,
    ClassPriceOption,
    DiscountCode,
    Registration,
)
from classes.pricing import PriceChoice

if TYPE_CHECKING:
    from billing.models import Fine, LateCancellationFee
    from membership.models import EquipmentReservation
    from sell.models import Sale

logger = logging.getLogger(__name__)

# What a paid session did to the registration it names. "class_cancelled" is a payment that
# landed after its class was cancelled: refunded in full, never a seat (#1182).
_Outcome = Literal["confirmed", "orphaned", "ignored", "class_cancelled"]

# Why a payment could not be given the seat it was made for. These land in the class's
# activity feed and in the admin alert, so each one has to be true of the row it is stamped
# on: an admin reading "another signup holds the seat" goes looking for a second row, and
# finding none is how a real alert gets dismissed as a glitch.
_ORPHAN_SEAT_ALREADY_CONFIRMED = "this signup was already confirmed, so the payment bought nothing"
_ORPHAN_SEAT_TAKEN_BY_ANOTHER_SIGNUP = "seat already held by another signup for this email"
_ORPHAN_SELF_CANCELLED = "the registrant cancelled this signup before paying, so the payment bought no seat"
_ORPHAN_OPTION_HAS_NO_ROOM = "it paid for a price option that has no room left in the class"
_ORPHAN_CLASS_FILLED_AFTER_BACK = "the buyer went back without paying, and the class filled before this payment landed"


def handle_checkout_session_completed(event: dict[str, Any]) -> None:
    """Confirm a class registration whose Stripe Checkout Session completed.

    We only act on sessions tagged ``kind=class_registration`` in their
    metadata so we don't collide with future Checkout uses (e.g. Tab top-ups).
    Idempotent — re-delivery on an already-confirmed registration is a no-op.
    """
    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") == "class_payment_link":
        _handle_class_payment_link(session)
        return
    if metadata.get("kind") != "class_registration":
        return

    registration_id = metadata.get("registration_id")
    if not registration_id:
        logger.warning("checkout.session.completed: missing registration_id in metadata")
        return

    if session.get("payment_status") != "paid":
        logger.info(
            "checkout.session.completed: ignoring session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return

    apply_paid_class_session(registration_id, session)


def apply_paid_class_session(registration_id: int | str, session: dict[str, Any]) -> _Outcome:
    """Apply a Stripe session that has actually been paid to the registration it names.

    The whole confirm-or-escalate decision, reachable from more than one direction. Stripe
    tells us a class seat was paid for through three doors: the ``checkout.session.completed``
    webhook (the normal one), ``checkout.session.async_payment_succeeded`` when a
    delayed-notification method finally settles, and the abandoned-hold sweep, which reads the
    session straight off Stripe and finds a payment whose webhook never arrived. They all mean
    the same thing and must all do the same thing, so they all land here rather than each
    growing its own copy of the idempotency and orphan-payment rules.

    ``session`` is a Stripe Checkout Session payload — the raw webhook object, or the dict
    :func:`billing.stripe_utils.retrieve_checkout_session` returns, which carries the same keys.

    Returns:
        ``"confirmed"`` when this payment bought the seat and the confirmation fan-out went
        out, ``"orphaned"`` when it could not be applied (or names a row that is gone) and an
        admin was alerted, and ``"ignored"`` when there was nothing to do (a re-delivery).
    """
    if ORDER_SEATS_KEY in (session.get("metadata") or {}):
        return apply_paid_order(session)
    with transaction.atomic():
        registration = Registration.objects.select_for_update().filter(pk=registration_id).first()
        outcome = _apply_to_locked_registration(registration, session) if registration is not None else "orphaned"
    if registration is None:
        # Back from Stripe (or an admin) deleted the unpaid signup and a tab left open paid it anyway:
        # money with no row to land on is never only a log line.
        logger.warning("checkout.session.completed: paid session names no registration %s", registration_id)
        send_unmatched_class_payment_alert(session, registration_id=str(registration_id))
        return outcome
    payment_intent = session.get("payment_intent", "") or ""
    offering = registration.class_offering

    if outcome == "ignored":
        return outcome
    if outcome == "class_cancelled":
        offering.send_cancellation_notice(registration)
        return outcome
    if outcome == "orphaned":
        amount_total = session.get("amount_total")
        send_orphaned_payment_alert(
            registration,
            amount_cents=amount_total if isinstance(amount_total, int) else 0,
            payment_intent=payment_intent,
            session_id=session["id"],
        )
        return outcome

    send_registration_confirmation(registration)
    send_class_welcome_email(registration)
    emit_instructor_new_registration(registration)
    send_admin_registration_notification(registration)
    from classes.services.mailchimp_subscribe import subscribe_registration

    # Subscribe before account creation; the profile opt-in stamp is mirrored
    # afterwards, inside ensure_account_for_registration.
    subscribe_registration(registration)
    from core.services.guest_account import ensure_account_for_registration

    ensure_account_for_registration(registration)
    return outcome


def _apply_to_locked_registration(registration: Registration, session: dict[str, Any]) -> _Outcome:
    """The confirm-or-escalate decision on a row the caller locked, inside the caller's transaction.

    Identity first, status second. A re-delivery of a payment this row already
    carries is the no-op; being CONFIRMED is not, because a confirmed seat can be
    charged a SECOND time by a different session. One row used to mean one session,
    so that was unreachable — but a repriced signup mints a replacement while
    expiring the old one only best-effort, and two concurrent POSTs at different
    prices mint two sessions outright. Both leave a second payable page carrying
    this same registration_id. Returning on status alone would drop that charge on
    the floor: money taken, nothing recorded, nobody told.
    """
    payment_intent = session.get("payment_intent", "") or ""
    if payment_intent and _payment_already_recorded(registration, payment_intent):
        return "ignored"

    # The class row is locked too, so this serializes with a cancel: either the cancel's
    # refund sweep sees this payment, or this sees the cancelled class (#1182).
    offering = ClassOffering.objects.select_for_update().get(pk=registration.class_offering_id)
    outcome = _apply_paid_session(registration, session, payment_intent)
    if outcome == "confirmed" and offering.status == ClassOffering.Status.CANCELLED:
        registration.leave_cancelled_class()
        outcome = "class_cancelled"
    if outcome == "confirmed":
        checkout_visits.count_paid(registration, session)
    return outcome


#: The Checkout metadata key naming every seat of a group order (#1671): ``pk:card:member:code`` per seat,
#: comma separated, where card is that seat's share of the charge and member and code its credit parts.
ORDER_SEATS_KEY = "seats"


def order_seats_metadata(shares: list[tuple[int, int, int, int]]) -> str:
    """The ``seats`` metadata value for ``(registration pk, card cents, member credit cents, code cents)`` per seat."""
    return ",".join(f"{pk}:{card}:{member}:{code}" for pk, card, member, code in shares)


def _seat_sessions(session: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """One paid group order's session as one session per seat, each the shape a one seat checkout has.

    Each seat's copy names its own registration, carries its own share of the charge as ``amount_total``
    and its own credit parts, and drops ``seats``, so it runs through the one seat confirm and release
    unchanged: idempotency, settling held credit, an orphaned payment's alert and a cancelled class's
    refund all happen per seat, with that seat's money.
    """
    metadata = session["metadata"]
    seats = []
    for part in metadata[ORDER_SEATS_KEY].split(","):
        pk, card, member, code = part.split(":")
        seat_metadata = {key: value for key, value in metadata.items() if key != ORDER_SEATS_KEY}
        seat_metadata.update({"registration_id": pk, "credit_cents": member, "gift_cents": code})
        seats.append((pk, {**session, "amount_total": int(card), "metadata": seat_metadata}))
    return seats


def apply_paid_order(session: dict[str, Any]) -> _Outcome:
    """Apply a paid group order (#1671): every seat through :func:`apply_paid_class_session`, then the buyer's receipt.

    Each seat settles exactly once on its own (a re-delivery finds its payment already recorded), so a
    seat that cannot be given its place is alerted alone and the others stand. The one receipt goes to
    the buyer once any seat confirmed; its delivery is keyed on the session, so a re-delivery sends none.

    Returns:
        ``"confirmed"`` when any seat confirmed, else the first other outcome by weight.
    """
    from classes.emails import send_order_receipt

    outcomes = [apply_paid_class_session(pk, seat_session) for pk, seat_session in _seat_sessions(session)]
    if "confirmed" in outcomes:
        confirmed = (
            Registration.objects.filter(stripe_session_id=session["id"], status=Registration.Status.CONFIRMED)
            .select_related("gift", "class_offering")
            .order_by("pk")
        )
        send_order_receipt(list(confirmed), key=session["id"])
    for outcome in ("confirmed", "orphaned", "class_cancelled"):
        if outcome in outcomes:
            return outcome  # type: ignore[return-value]  # one of the _Outcome literals
    return "ignored"


def _released_registration_id(event: dict[str, Any], event_name: str) -> tuple[str, dict[str, Any]] | None:
    """Pull the class registration a seat-releasing Checkout event is about, or ``None``.

    Shared by the two events that mean "this checkout will never be paid": the session
    expired, and a delayed-notification payment failed. Returns ``(registration_id, session)``
    only for a class registration session that names one — every other ``kind`` belongs to
    another app's handler on the same fan-in list.
    """
    session = event["data"]["object"]
    metadata = session.get("metadata") or {}
    if metadata.get("kind") != "class_registration":
        return None
    registration_id = metadata.get("registration_id")
    if not registration_id:
        logger.warning("%s: missing registration_id in class metadata", event_name)
        return None
    return registration_id, session


def _release_seat_for_session(registration_id: str, session: dict[str, Any], *, reason: str, event_name: str) -> None:
    """Cancel the PENDING signup this dead session was holding a seat for.

    Guarded on the session id matching the one the row currently points at, which is the
    difference between this and the orientation handler it otherwise mirrors. #419 gave a
    returning registrant a resume path that mints a **replacement** session on the same row
    and expires the old one best-effort — and expiring the old one is itself what makes Stripe
    fire ``checkout.session.expired`` for it. Releasing on the stale event would cancel the
    signup of somebody who is on Stripe's payment page at that moment. The row names the
    session that still matters; anything else is a ghost of a superseded one.

    The match is **required**, not merely checked when both sides are non-empty. A webhook
    always names a concrete session, so a row storing no session id is definitionally not the
    row that session was holding — and treating empty as "matches anything" hands every
    class-registration expiry event the power to cancel it. That is not hypothetical: a
    claimed waitlist seat is PENDING with no session id for the length of the Stripe create
    call, and a seat the member was just told had opened would be cancelled out from under
    them, promoting the next person in the queue into it.

    One race is known and deliberately left alone: between the resume path's
    ``expire_checkout_session`` call and its save of the replacement id, the row still points
    at the session that is expiring, so this guard matches and the seat is released. It
    self-heals — the registrant is on the new session's page, and paying it runs the normal
    confirm path, which takes a cancelled row back to CONFIRMED (or, if somebody else took
    the seat meanwhile, through ``_record_orphaned_payment`` and an admin alert rather than a
    raise). Closing it properly would mean holding a DB transaction open across a Stripe
    network call, which is a worse trade than a window measured in milliseconds.

    A group order's session (#1671) holds every seat it names, and each is released the same way.
    """
    if ORDER_SEATS_KEY in (session.get("metadata") or {}):
        for pk, _seat_session in _seat_sessions(session):
            _release_one_seat(pk, session, reason=reason, event_name=event_name)
        return
    _release_one_seat(registration_id, session, reason=reason, event_name=event_name)


def _release_one_seat(registration_id: str, session: dict[str, Any], *, reason: str, event_name: str) -> None:
    """Cancel one PENDING row this dead session was holding, when the row still names that session."""
    registration = Registration.objects.select_related("class_offering").filter(pk=registration_id).first()
    if registration is None:
        return  # already gone — nothing holds a seat
    session_id = session.get("id", "") or ""
    if registration.stripe_session_id != session_id:
        logger.info(
            "%s: session %s is not the one registration %s is holding (%s) — leaving the seat alone.",
            event_name,
            session_id or "<missing>",
            registration.pk,
            registration.stripe_session_id or "<none>",
        )
        return
    if registration.release_hold(reason=reason):
        logger.info("%s: released the seat held by registration %s.", event_name, registration.pk)


def handle_checkout_session_expired(event: dict[str, Any]) -> None:
    """Release the seat a class Checkout Session was holding when Stripe expires it.

    The primary reaper. Sessions are minted with an hour's ``expires_at``, so an abandoned
    signup stops holding a seat about an hour after it was started instead of never; the
    sweep is the backstop for the delivery that does not arrive.

    Idempotent, and safe against every other way the row can move: a session that was already
    paid never fires this event, and a row that has left PENDING in the meantime is a no-op.
    """
    found = _released_registration_id(event, "checkout.session.expired")
    if found is None:
        return
    registration_id, session = found
    _release_seat_for_session(
        registration_id,
        session,
        reason=EXPIRED_HOLD_CANCEL_REASON,
        event_name="checkout.session.expired",
    )


def handle_checkout_session_async_payment_failed(event: dict[str, Any]) -> None:
    """Release the seat when a delayed-notification payment for a class finally fails.

    A bank-debit style method completes the Checkout Session immediately with a
    ``payment_status`` of ``unpaid`` and settles days later. That session never expires, so
    ``checkout.session.expired`` never fires for it and the sweep deliberately leaves it
    alone while it is still in flight. This event is the only thing that tells us the money
    is not coming, and without it the seat is held until somebody notices by hand.
    """
    found = _released_registration_id(event, "checkout.session.async_payment_failed")
    if found is None:
        return
    registration_id, session = found
    _release_seat_for_session(
        registration_id,
        session,
        reason=FAILED_PAYMENT_CANCEL_REASON,
        event_name="checkout.session.async_payment_failed",
    )


def _payment_already_recorded(registration: Registration, payment_intent: str) -> bool:
    """Whether this exact payment is already on this row, in either place a payment can live.

    The payment that bought the seat lives in ``stripe_payment_id``, and a Payment Link that paid
    the balance after it in ``balance_payment_id`` (#1583). A payment that could
    not be given a seat lives in its DUPLICATE_PAYMENT activity row instead, because
    overwriting ``stripe_payment_id`` on a seat that is already paid for would leave the
    row describing two different charges — its amount from one, its payment id from
    another — and would aim the refund machinery at the wrong one.
    """
    from classes.models import CmsActivity

    if payment_intent in (registration.stripe_payment_id, registration.balance_payment_id):
        return True
    return CmsActivity.objects.filter(
        kind=CmsActivity.Kind.DUPLICATE_PAYMENT,
        registration=registration,
        payload__payment_intent=payment_intent,
    ).exists()


def _apply_paid_session(registration: Registration, session: dict[str, Any], payment_intent: str) -> _Outcome:
    """Give this payment the seat it was made for, or hand it to a human.

    Returns:
        ``"confirmed"`` when this payment bought the seat and the confirmation fan-out is
        owed. ``"orphaned"`` when it could not be applied and somebody has to decide what
        happens to it: the seat is already bought by a different charge, the registrant
        cancelled the signup themselves, or it now belongs to another live signup for the
        same person. ``"ignored"`` when there is nothing to do and nothing to say.
    """
    if registration.status == Registration.Status.CONFIRMED:
        if not payment_intent:
            # No identity to compare, so a second charge is indistinguishable from a
            # re-delivery of the first. Stay silent, which is what this handler did for
            # every confirmed row before second charges became reachable: alerting on
            # every retry of an id-less session would train admins to ignore the alert,
            # and re-running the fan-out would re-send the confirmation email.
            logger.info(
                "checkout.session.completed: session %s on confirmed registration %s carries no "
                "payment_intent; treating it as a re-delivery.",
                session.get("id"),
                registration.pk,
            )
            return "ignored"
        _record_orphaned_payment(registration, session, reason=_ORPHAN_SEAT_ALREADY_CONFIRMED)
        return "orphaned"
    if registration.status == Registration.Status.CANCELLED and registration.cancellation_reason == SELF_CANCEL_REASON:
        # They said they are not coming, and the credit or code their checkout held went back and may
        # be spent already. Confirming would sell the seat for the card part alone (#1490 part 4).
        _record_orphaned_payment(registration, session, reason=_ORPHAN_SELF_CANCELLED)
        return "orphaned"
    if _filled_after_going_back(registration):
        _record_orphaned_payment(registration, session, reason=_ORPHAN_CLASS_FILLED_AFTER_BACK)
        return "orphaned"
    if not _match_paid_option(registration, session):
        _record_orphaned_payment(registration, session, reason=_ORPHAN_OPTION_HAS_NO_ROOM)
        return "orphaned"
    if _confirm_paid_registration(registration, session, payment_intent):
        return "confirmed"
    _record_orphaned_payment(registration, session, reason=_ORPHAN_SEAT_TAKEN_BY_ANOTHER_SIGNUP)
    return "orphaned"


def _filled_after_going_back(registration: Registration) -> bool:
    """Whether the seat of a signup its buyer went back from has been sold since (#1951).

    Back frees the seat at once, so a payment that still lands on the closed Checkout may find the class
    full, and is then the admins' to settle, never one seat too many. A class with price options counts its
    places in :func:`_match_paid_option`. The caller holds the class locked.
    """
    if registration.cancellation_reason != WENT_BACK_CANCEL_REASON or registration.consumes_seat:
        return False
    offering = registration.class_offering
    return not offering.has_price_options and offering.spots_remaining == 0


def _match_paid_option(registration: Registration, session: dict[str, Any]) -> bool:
    """Make the row's price option the one this payment was for (#1842); False when that one has no room left.

    An unpaid signup may change its option, which opens a new Checkout and closes the old one best effort. Money
    paid on the old page bought the option that page named, at its price, so the row goes back to it. The caller
    holds the row and its class locked, so the places counted here cannot be sold to anyone else. In a class with
    options, a signup let go before this payment landed needs its places open again too.
    """
    offering = registration.class_offering
    keeps_places = registration.consumes_seat or not offering.has_price_options
    metadata = session.get("metadata") or {}
    paid = PriceChoice.paid(metadata)
    if keeps_places and paid is None and not registration.option_name:
        return True
    held_now = PriceChoice.paid(registration.option_metadata())
    same = paid is not None and held_now is not None and replace(paid, included="") == replace(held_now, included="")
    if keeps_places and same:
        return True
    plain = offering.people_per_signup if offering.has_price_options else 1
    needed = plain if paid is None else paid.people
    spots = offering.spots_remaining
    held = registration.places if registration.consumes_seat else 0
    if spots is not None and needed > max(held, spots + held):
        return False
    if same:
        return True
    if paid is not None and paid.pk is not None and not ClassPriceOption.objects.filter(pk=paid.pk).exists():
        paid = replace(paid, pk=None)  # the option's class is gone; its name and price stay on the signup
    before = copy(registration)
    registration.take_choice(paid)
    if paid is None:
        registration.places = plain
    registration.save(update_fields=[*Registration.CHOICE_FIELDS])
    registration.offer_freed_places(before)
    return True


def _confirm_paid_registration(registration: Registration, session: dict[str, Any], payment_intent: str) -> bool:
    """Write the CONFIRMED transition for a paid Checkout Session.

    Savepointed, because this write can be refused. A cancelled row whose seat has since
    gone to a fresh signup for the same person cannot be confirmed back in:
    ``uq_registration_seat_email`` rejects it. Raised out of a webhook that would be a
    500, which Stripe retries forever, on a card that has already been charged, with
    nothing in the app pointing at the payment. Returning instead lets the caller take
    the money seriously and answer 2xx.

    ``_acting_user`` is intentionally left unset: an automated Stripe event has no human
    actor, so the audit feed correctly records "System".

    Returns:
        ``True`` when the seat was confirmed, ``False`` when the constraint refused it
        and the in-memory row has been reloaded to the state still on disk.
    """
    registration.status = Registration.Status.CONFIRMED
    registration.confirmed_at = timezone.now()
    registration.stripe_session_id = session["id"]  # a Checkout Session always has one
    registration.stripe_payment_id = payment_intent
    amount_total = session.get("amount_total")
    try:
        with transaction.atomic():
            if isinstance(amount_total, int):
                # The card paid its part; the credit this session planned paid the rest (#1490 part 4).
                _settle_planned_credit(registration, session, amount_total)
                registration.amount_paid_cents = amount_total + registration.credit_cents
            registration.save(
                update_fields=[
                    "status",
                    "confirmed_at",
                    "stripe_session_id",
                    "stripe_payment_id",
                    "amount_paid_cents",
                    "credit_cents",
                    "payment_due_cents",
                ]
            )
    except IntegrityError:
        registration.refresh_from_db()  # drop the CONFIRMED we could not write
        return False

    if registration.discount_code_id:
        DiscountCode.objects.filter(pk=registration.discount_code_id).update(use_count=F("use_count") + 1)
        from classes import activity
        from classes.models import CmsActivity

        activity.log(
            CmsActivity.Kind.DISCOUNT_CODE_REDEEMED,
            class_offering=registration.class_offering,
            registration=registration,
            payload={"code": registration.discount_code.code},  # type: ignore[union-attr]  # discount_code_id guard ensures non-None
        )
    return True


def _settle_planned_credit(registration: Registration, session: dict[str, Any], amount_total: int) -> None:
    """Make the row's credit the credit this paid session was planned with (#1490 part 4).

    The row's hold can belong to a different session: a resume re-held credit for a newer one whose
    older sibling, best effort expired, was the one paid; or the checkout was abandoned, its hold
    released, and #419's self healing confirm still takes the payment. A hold the session did not
    plan goes back; credit it planned is taken again, and what the balance no longer holds stays
    owed (``payment_due_cents``), where the roster's Send Payment Link collects it. A shortfall alerts
    the Billing Administrators once the confirm commits, so the money owed is never only a number on a row.
    """
    from billing.credit_spend import settle_paid_hold

    metadata = session.get("metadata") or {}
    if "credit_cents" not in metadata:
        return  # minted before #1490 part 4, when no checkout spent credit: the row's hold is all there is
    planned = int(metadata["credit_cents"])
    member_id = int(metadata["credit_member_id"]) if planned else 0
    # A gift code's part, planned first, from the code itself (#1490 part 4c).
    code_cents = int(metadata["gift_cents"]) if "gift_cents" in metadata else 0
    certificate_id = int(metadata["gift_certificate_id"]) if code_cents else None
    owed = settle_paid_hold(
        registration, planned_cents=planned, member_id=member_id, code_cents=code_cents, certificate_id=certificate_id
    )
    if owed:
        registration.payment_due_cents = amount_total + planned + code_cents
        from classes.emails import send_credit_short_alert

        payment_intent = session.get("payment_intent", "") or ""
        transaction.on_commit(
            lambda: send_credit_short_alert(
                registration,
                owed_cents=owed,
                planned_cents=planned + code_cents,
                payment_intent=payment_intent,
                session_id=session["id"],
            )
        )


def _record_orphaned_payment(registration: Registration, session: dict[str, Any], *, reason: str) -> None:
    """Pin a payment to the row it was made against when that row can no longer take the seat.

    Stamps ``stripe_payment_id`` (never on a signup still to be paid) so a re-delivery recognises this
    payment as already recorded, and logs DUPLICATE_PAYMENT so the money shows up in the class's activity
    feed instead of living only in the Stripe dashboard. Nothing about the seat changes:
    whoever owns it keeps it. The caller sends the admin alert once the transaction
    commits, because a payment nobody can apply is not a thing to leave in a log.
    """
    from classes import activity
    from classes.models import CmsActivity

    payment_intent = session.get("payment_intent", "") or ""
    amount_total = session.get("amount_total")
    if not registration.stripe_payment_id and registration.status != Registration.Status.PENDING:
        # A PENDING row is still on its way to its own payment, for another price option (#1842), so this
        # one lives only in the activity row below. Only when the row has nothing to lose. A cancelled row never paid, so pinning
        # the payment here is the only record of it. A CONFIRMED row already names the
        # charge that bought the seat, and overwriting that would point a refund at the
        # wrong charge — the activity row below is where this second one lives.
        registration.stripe_payment_id = payment_intent
        update_fields = ["stripe_payment_id"]
        if registration.status != Registration.Status.CONFIRMED and isinstance(amount_total, int):
            # The row never paid: its amount is the checkout's provisional price, credit included. What the
            # card paid is what a refund can send back; its credit hold went back when it was let go.
            registration.amount_paid_cents = amount_total + registration.credit_cents
            update_fields.append("amount_paid_cents")
        registration.save(update_fields=update_fields)
    activity.log(
        CmsActivity.Kind.DUPLICATE_PAYMENT,
        class_offering=registration.class_offering,
        registration=registration,
        payload={
            "payment_intent": payment_intent,
            "amount_cents": amount_total if isinstance(amount_total, int) else 0,
            "session_id": session["id"],
            "reason": reason,
        },
    )
    logger.warning(
        "checkout.session.completed: registration %s is %s and its seat is taken; payment %s needs a human.",
        registration.pk,
        registration.status,
        payment_intent,
    )


def _handle_class_payment_link(session: dict[str, Any]) -> None:
    """Record a balance payment made through the promoted-registration pay page.

    The main handler early-returns on CONFIRMED rows, so balance payments get
    their own path. Ordered checks (idempotent — Stripe re-delivers):

    1. This session's ``payment_intent`` is already recorded (``stripe_payment_id``,
       ``balance_payment_id`` or a DUPLICATE_PAYMENT activity row) →
       re-delivery of an already-recorded payment (including a duplicate one) — return.
    2. Row already settled (``balance_due_cents == 0``) — staff hit Mark as Paid
       (or an earlier link payment landed) while this Checkout was in flight. The
       studio has now collected twice: do NOT overwrite ``amount_paid_cents``
       (the ledger keeps the first settlement on purpose), send no receipt.
       Log a DUPLICATE_PAYMENT activity row (which check 1 reads, so re-deliveries
       are idempotent) and alert the admins that a refund is owed. The stored
       charge ids are never touched (#1583).
    3. Normal path: record the payment (Checkout charged the full balance — no
       partials possible) in ``stripe_payment_id``, or in ``balance_payment_id`` when a
       card already paid part of it, so a refund reaches both charges (#1583); bump the stored discount code's use count once, and
       send the standard confirmation as the paid-in-full receipt (its
       ``reg:{pk}:confirmation`` period has never fired for a promoted row, so it
       delivers exactly once across retries).
    """
    from classes import activity
    from classes.emails import send_duplicate_payment_alert
    from classes.models import CmsActivity

    registration_id = (session.get("metadata") or {}).get("registration_id")
    if not registration_id:
        logger.warning("checkout.session.completed (class_payment_link): missing registration_id in metadata")
        return
    if session.get("payment_status") != "paid":
        logger.info(
            "checkout.session.completed (class_payment_link): ignoring session %s with payment_status=%s",
            session.get("id"),
            session.get("payment_status"),
        )
        return

    is_duplicate = False
    duplicate_amount_cents = 0
    with transaction.atomic():
        try:
            registration = Registration.objects.select_for_update().get(pk=registration_id)
        except Registration.DoesNotExist:
            logger.warning("checkout.session.completed (class_payment_link): no registration %s", registration_id)
            return

        payment_intent = session.get("payment_intent", "") or ""
        if payment_intent and _payment_already_recorded(registration, payment_intent):
            return  # Stripe re-delivery of an already-recorded payment

        amount_total = session.get("amount_total")
        if registration.balance_due_cents == 0:
            # Already settled: a duplicate payment. Its activity row is its record; the stored
            # charges stay as they are, so a refund still reaches the ones that paid (#1583).
            is_duplicate = True
            duplicate_amount_cents = amount_total if isinstance(amount_total, int) else 0
            activity.log(
                CmsActivity.Kind.DUPLICATE_PAYMENT,
                class_offering=registration.class_offering,
                registration=registration,
                payload={
                    "payment_intent": payment_intent,
                    "amount_cents": duplicate_amount_cents,
                    "session_id": session.get("id", ""),
                },
            )
        else:
            # What was already paid (kept credit, or a first card payment) stays; the link adds to it (#1490 part 4).
            code_not_yet_counted = registration.amount_paid_cents <= registration.credit_cents
            paid = amount_total if isinstance(amount_total, int) else 0
            registration.amount_paid_cents += paid
            registration.stripe_session_id = session.get("id", registration.stripe_session_id)
            if registration.stripe_payment_id:
                # A card already paid part of it: keep that charge and record this one beside it (#1583).
                registration.balance_payment_id = payment_intent
                registration.balance_paid_cents = paid
            else:
                registration.stripe_payment_id = payment_intent
            registration.save(
                update_fields=[
                    "amount_paid_cents",
                    "stripe_session_id",
                    "stripe_payment_id",
                    "balance_payment_id",
                    "balance_paid_cents",
                ]
            )
            if registration.discount_code_id and code_not_yet_counted:
                DiscountCode.objects.filter(pk=registration.discount_code_id).update(use_count=F("use_count") + 1)
                activity.log(
                    CmsActivity.Kind.DISCOUNT_CODE_REDEEMED,
                    class_offering=registration.class_offering,
                    registration=registration,
                    payload={"code": registration.discount_code.code},  # type: ignore[union-attr]  # discount_code_id guard ensures non-None
                )

    if is_duplicate:
        send_duplicate_payment_alert(
            registration,
            amount_cents=duplicate_amount_cents,
            payment_intent=session.get("payment_intent", "") or "",
            session_id=session.get("id", ""),
        )
    else:
        send_registration_confirmation(registration)


def _refundable_source_for_payment_intent(
    payment_intent_id: str,
) -> Registration | LateCancellationFee | EquipmentReservation | Sale | Fine | None:
    """Resolve a Stripe PaymentIntent id to a refundable source row.

    Registrations, late cancellation fees (#456), paid equipment reservations (#749) and paid
    fines (#1676) are matched on their ``stripe_payment_id`` (a signup also on ``balance_payment_id``, its
    second charge, #1583), so a refund issued in the Stripe dashboard
    for any of them reconciles into the ledger; so are piece sales (#1744), on their
    ``stripe_payment_intent_id``. Orientation bookings are still absent from
    this lookup (a separate gap). ``None`` means the payment is not a refundable source we
    know — e.g. a Tab charge (reconciliation deferred) or an unknown payment.
    """
    from billing.models import Fine, LateCancellationFee
    from membership.models import EquipmentReservation

    registration = Registration.objects.filter(
        Q(stripe_payment_id=payment_intent_id) | Q(balance_payment_id=payment_intent_id)
    ).first()
    if registration is not None:
        return registration
    fee = LateCancellationFee.objects.filter(stripe_payment_id=payment_intent_id).first()
    if fee is not None:
        return fee
    reservation = EquipmentReservation.objects.filter(stripe_payment_id=payment_intent_id).first()
    if reservation is not None:
        return reservation
    fine = Fine.objects.filter(stripe_payment_id=payment_intent_id).first()
    if fine is not None:
        return fine
    from sell.models import Sale

    return Sale.objects.filter(stripe_payment_intent_id=payment_intent_id).first()


def _lock_source(
    source: Registration | LateCancellationFee | EquipmentReservation | Sale | Fine,
) -> Registration | LateCancellationFee | EquipmentReservation | Sale | Fine:
    """Re-fetch ``source`` under ``select_for_update``; call inside the handler's transaction.

    ``no_key``, as :func:`billing.refunds._locked`, so a payout being sent for it can commit meanwhile.
    """
    from billing.models import Fine, LateCancellationFee
    from membership.models import EquipmentReservation
    from sell.models import Sale

    if isinstance(source, Registration):
        return Registration.objects.select_for_update(no_key=True).get(pk=source.pk)
    if isinstance(source, Sale):
        return Sale.objects.select_for_update(no_key=True).get(pk=source.pk)
    if isinstance(source, EquipmentReservation):
        return EquipmentReservation.objects.select_for_update(no_key=True).get(pk=source.pk)
    if isinstance(source, Fine):
        return Fine.objects.select_for_update(no_key=True).get(pk=source.pk)
    return LateCancellationFee.objects.select_for_update(no_key=True).get(pk=source.pk)


def handle_charge_refunded(event: dict[str, Any]) -> None:
    """Reconcile a ``charge.refunded`` event into the PaymentRefund ledger.

    Fires for refunds we issued in app AND for refunds made by hand in the
    Stripe dashboard. Idempotent: refunds upsert by ``stripe_refund_id``, and the
    source-row lock serializes this handler behind an in-flight ``issue_refund``
    (whose row is stamped before its transaction commits), so our own refund is
    never duplicated. A dashboard refund transitioning into SUCCEEDED flips the
    local record, frees the seat, and emails the payer exactly like an in-app one.
    """
    from billing import refunds as refunds_service

    charge = event["data"]["object"]
    payment_intent_id = charge.get("payment_intent") or ""
    source = _refundable_source_for_payment_intent(payment_intent_id) if payment_intent_id else None
    if source is None:
        logger.warning(
            "charge.refunded: payment intent %s is not a refundable source we know "
            "(a Tab charge or unknown payment) — skipping reconciliation.",
            payment_intent_id or "<missing>",
        )
        return

    refund_items = (charge.get("refunds") or {}).get("data") or []
    if not refund_items:
        # Since Stripe API 2022-11-15 the Charge payload no longer embeds its
        # refunds list by default (and we don't pin api_version), so fetch the
        # refunds explicitly. The embedded list still wins when present (older
        # pinned API versions).
        from billing import stripe_utils

        refund_items = stripe_utils.list_refunds_for_payment_intent(payment_intent_id=payment_intent_id)
    if not refund_items:
        if charge.get("amount_refunded"):
            logger.warning(
                "charge.refunded: charge on payment intent %s reports amount_refunded=%s "
                "but no refunds could be reconciled (embedded list absent and the fetch "
                "returned none) — the ledger did NOT record this refund.",
                payment_intent_id,
                charge.get("amount_refunded"),
            )
        return
    seats = (
        list(Registration.objects.filter(stripe_payment_id=payment_intent_id).order_by("pk"))
        if isinstance(source, Registration)
        else []
    )
    if len(seats) > 1:
        _reconcile_order_refunds(seats, refund_items, payment_intent_id)
        return
    with transaction.atomic():
        locked = _lock_source(source)
        for item in refund_items:
            refunds_service.reconcile_dashboard_refund(
                locked,
                stripe_refund_id=item["id"],
                amount_cents=item["amount"],
                stripe_status=item["status"],
                payment_intent_id=payment_intent_id,
            )


#: A dashboard refund split across an order's seats records one row per seat, each under the refund's id
#: and the seat's pk (``re_...:<pk>``), since a refund id is unique on the ledger.
_SPLIT_REFUND_SEPARATOR = ":"


def _split_refund_rows(stripe_refund_id: str) -> Any:
    """The ledger rows one Stripe refund was recorded as: itself, or one row per seat it was split across."""
    from billing.models import PaymentRefund

    return PaymentRefund.objects.filter(
        Q(stripe_refund_id=stripe_refund_id)
        | Q(stripe_refund_id__startswith=f"{stripe_refund_id}{_SPLIT_REFUND_SEPARATOR}")
    )


def _seat_card_left(seat: Registration, payment_intent_id: str) -> int:
    """What ``seat``'s share of the order's charge can still refund, counting refunds still on their way."""
    from billing.models import PaymentRefund

    charged = dict(seat.card_charges_left()).get(payment_intent_id, 0)
    pending = sum(
        r.card_cents
        for r in seat.refunds.all()
        if r.status == PaymentRefund.Status.PENDING
        and (r.payment_intent_id or seat.stripe_payment_id) == payment_intent_id
    )
    return max(0, min(charged - pending, seat.card_left_cents))


def _reconcile_order_refunds(
    seats: list[Registration], refund_items: list[dict[str, Any]], payment_intent_id: str
) -> None:
    """Reconcile the refunds on one charge that paid for several seats (#1671): each lands on the seats it was for.

    A refund already on the ledger (issued from one seat in the app, or split before) is brought up to date
    where it is. A refund made in the Stripe dashboard names only the charge, so it is split across the
    seats by what each can still refund, oldest seat first and never more than a seat's own remainder; a
    seat is marked refunded only once nothing is left on it. When the seats hold less than the refund,
    nothing is recorded and the Billing Administrators are alerted to settle it by hand.
    """
    from billing import refunds as refunds_service
    from classes.emails import send_refund_split_alert

    unsplit: list[dict[str, Any]] = []
    with transaction.atomic():
        locked = list(
            # no_key: as _lock_source.
            Registration.objects.select_for_update(no_key=True)
            .filter(pk__in=[seat.pk for seat in seats])
            .order_by("pk")
        )
        for item in refund_items:
            recorded = list(_split_refund_rows(item["id"]))
            if recorded:
                for row in recorded:
                    refunds_service.reconcile_dashboard_refund(
                        _lock_source(row.source_object),
                        stripe_refund_id=row.stripe_refund_id,
                        amount_cents=row.amount_cents,
                        stripe_status=item["status"],
                    )
                continue
            shares: list[tuple[Registration, int]] = []
            rest = item["amount"]
            for seat in locked:
                take = min(rest, _seat_card_left(seat, payment_intent_id))
                if take:
                    shares.append((seat, take))
                    rest -= take
            if rest:
                unsplit.append(item)
                continue
            for seat, cents in shares:
                refunds_service.reconcile_dashboard_refund(
                    seat,
                    stripe_refund_id=f"{item['id']}{_SPLIT_REFUND_SEPARATOR}{seat.pk}",
                    amount_cents=cents,
                    stripe_status=item["status"],
                    payment_intent_id=payment_intent_id,
                )
    for item in unsplit:
        logger.warning(
            "charge.refunded: refund %s of %s on payment %s is more than its %s seats hold; alerting billing.",
            item["id"],
            item["amount"],
            payment_intent_id,
            len(seats),
        )
        send_refund_split_alert(
            seats, payment_intent=payment_intent_id, stripe_refund_id=item["id"], amount_cents=item["amount"]
        )


def handle_refund_updated(event: dict[str, Any]) -> None:
    """Apply a ``refund.updated`` event to the ledger — late failures and late successes.

    Lookup is by ``stripe_refund_id`` across the whole ledger (source-neutral —
    the row knows its side). A ``failed`` status flips the row and alerts the
    Billing Administrators; ``succeeded`` on a PENDING row runs the
    succeeded-transition side effects. Unknown ids log loudly and return.
    """
    from billing import refunds as refunds_service

    refund_object = event["data"]["object"]
    stripe_refund_id = refund_object.get("id") or ""
    # One Stripe refund split across an order's seats is one row per seat, and each follows it.
    rows = list(_split_refund_rows(stripe_refund_id)) if stripe_refund_id else []
    if not rows:
        logger.warning("refund.updated: unknown stripe refund id %s — skipping.", stripe_refund_id or "<missing>")
        return
    for refund in rows:
        refunds_service.apply_refund_update(
            refund,
            stripe_status=refund_object.get("status") or "",
            failure_reason=refund_object.get("failure_reason") or "",
        )
