"""Record each Stripe payment's fee, net and payout (#984).

Three passes, run daily by ``sync_stripe_fees`` and over all history by ``sync_stripe_fees --backfill``:

1. **Find**: every paid payment the Payments panel lists (tab charge, class, orientation,
   reservation, late fee, fine, cubby) and every piece sale (#1484) whose PaymentIntent has no :class:`StripeFeeRecord` gets a pending
   one. Webhooks add most rows the moment a payment lands; this pass catches a missed one.
2. **Fill**: each pending record that suits the current Stripe mode is read (the active
   account, then the previous one) and recorded with its refunds, or marked not found when
   both accounts say they have no such payment. A read that fails leaves it pending; one
   that needs a key that is not set leaves it pending without counting a failure; one that a
   refund webhook overtook is not written. ``--backfill`` asks again about not found ones.
3. **Payouts**: each recorded charge, refund and failed refund's reversal whose money is available is matched to the
   Stripe payout whose balance transactions include it, so rows summed by payout give the
   bank deposit.

Nothing here runs inside a webhook: a Stripe outage only delays the fee, never a payment.

Only payments made on or after :data:`FEE_READING_STARTS` are covered: an older one gets no
record from the find pass, and a record it already has (the backfill added some) is never read
and never counts as stuck.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import stripe
from django.db.models import F, Min
from django.db.models.functions import Coalesce
from django.utils import timezone

from billing import stripe_utils
from billing.exceptions import StripeAccountUnavailableError, StripeSettlementNotReadyError
from billing.models import BillingSettings, StripeFeeRecord, StripeFeeRecordQuerySet, StripeFeeRefund

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

PAYOUT_LOOKBACK = timedelta(days=35)
"""How far back a daily run looks for payouts; Stripe pays out within days, so older misses are backfill work."""

DAILY_READ_LIMIT = 500
"""Stripe reads a daily run makes at most, so the first run after deploy cannot hold the dispatcher; --backfill has no cap."""

PAYOUT_ARRIVAL_SLACK = timedelta(days=1)
"""Payouts are listed from a day before the earliest availability, since arrival and availability round to days."""

FEE_READING_STARTS = datetime(2026, 10, 1, tzinfo=ZoneInfo("America/Los_Angeles"))
"""The first day whose payments get their Stripe fee recorded: the day the new portal launched.

Older payments went through the old site and the old Stripe account; some are not readable
any more, and they kept the job failing every day (#1093). A payment before this moment is
never read from Stripe and never counts as stuck.
"""


class UnreadFee(Enum):
    """Why a card charge has no fee to show, as every page says it (#1897)."""

    WAITING = "Not read yet"
    NOT_FOUND = "Not known"
    TOO_OLD = "Not recorded"

    @property
    def never(self) -> bool:
        """True when it will never be read, so nobody is told to wait for it."""
        return self is not UnreadFee.WAITING


def unread_fee(paid_at: datetime, records: Iterable[StripeFeeRecord]) -> UnreadFee:
    """Why the fee of a payment made at ``paid_at`` is not known, from the ``records`` its card charges have."""
    if any(record.status == StripeFeeRecord.Status.NOT_FOUND for record in records):
        return UnreadFee.NOT_FOUND
    return UnreadFee.TOO_OLD if paid_at < FEE_READING_STARTS else UnreadFee.WAITING


def unread_words(waiting: int, never: int, noun: str = "") -> str:
    """How many fees a figure is without: "3 fees not read yet and 2 not known"; "" when it has them all."""
    said = [(count, words) for count, words in ((waiting, "not read yet"), (never, "not known")) if count]
    phrases = [f"{count:,} {words}" for count, words in said]
    if noun and said:
        count, words = said[0]
        phrases[0] = f"{count:,} {noun}{'' if count == 1 else 's'} {words}"
    return " and ".join(phrases)


@dataclass
class SyncReport:
    """What one run did, for the command's output and its pass or fail."""

    added: int = 0
    recorded: int = 0
    waiting: int = 0
    not_found: int = 0
    stripe_errors: int = 0
    unreadable: int = 0
    stale: int = 0
    payouts_stamped: int = 0
    skipped_accounts: list[str] = field(default_factory=list)
    not_found_sources: list[tuple[str, int]] = field(default_factory=list)


def paid_sources() -> dict[str, tuple[QuerySet[Any], str]]:
    """Each Payments panel source's rows paid on or after :data:`FEE_READING_STARTS`, and their PaymentIntent field."""
    return {
        kind: (queryset.filter(fee_paid_at__gte=FEE_READING_STARTS), pi_field)
        for kind, (queryset, pi_field) in _dated_paid_sources().items()
    }


def exclude_before_cutoff(records: StripeFeeRecordQuerySet) -> StripeFeeRecordQuerySet:
    """``records`` without those for a payment made before :data:`FEE_READING_STARTS`.

    A record has no date of its own, so the payment's own row decides. One subquery per
    source keeps the work in the database, however many old payments there are.
    """
    for queryset, pi_field in _dated_paid_sources().values():
        before = queryset.filter(fee_paid_at__lt=FEE_READING_STARTS).exclude(**{pi_field: ""})
        records = records.exclude(stripe_payment_intent_id__in=before.values(pi_field))
    return records


def _dated_paid_sources() -> dict[str, tuple[QuerySet[Any], str]]:
    """Each Payments panel source's paid rows, annotated ``fee_paid_at``, and the field holding their PaymentIntent.

    The same paid rules as ``billing.payments_panel``: succeeded tab charges, paid registrations,
    orientation bookings and reservations past their payment hold, paid or refunded late fees, paid fines,
    paid cubby invoices and piece sales (#1484). ``fee_paid_at`` is the date the panel shows for the row, with the row's
    creation standing in where the paid date is blank.
    """
    from billing.models import Fine, GiftCertificate, LateCancellationFee, TabCharge
    from classes.models import Registration
    from membership.models import CubbyPayment, EquipmentReservation, OrientationBooking
    from sell.models import Sale

    return {
        "tab": (
            TabCharge.objects.filter(status=TabCharge.Status.SUCCEEDED).annotate(
                fee_paid_at=Coalesce("charged_at", "created_at")
            ),
            "stripe_payment_intent_id",
        ),
        "class": (
            Registration.objects.filter(amount_paid_cents__gt=0).annotate(
                fee_paid_at=Coalesce("confirmed_at", "registered_at")
            ),
            "stripe_payment_id",
        ),
        # A class signup's second card charge, a Payment Link that paid the balance (#1583, #1702).
        "class_balance": (
            Registration.objects.filter(amount_paid_cents__gt=0)
            .exclude(balance_payment_id="")
            .annotate(fee_paid_at=Coalesce("confirmed_at", "registered_at")),
            "balance_payment_id",
        ),
        "orientation": (
            OrientationBooking.objects.filter(amount_paid_cents__gt=0)
            .exclude(status=OrientationBooking.Status.PENDING_PAYMENT)
            .annotate(fee_paid_at=OrientationBooking.money_at_expression()),
            "stripe_payment_id",
        ),
        "reservation": (
            EquipmentReservation.objects.filter(amount_paid_cents__gt=0)
            .exclude(status=EquipmentReservation.Status.PENDING_PAYMENT)
            .annotate(fee_paid_at=F("created_at")),
            "stripe_payment_id",
        ),
        "late_fee": (
            LateCancellationFee.objects.filter(
                status__in=[LateCancellationFee.Status.PAID, LateCancellationFee.Status.REFUNDED]
            ).annotate(fee_paid_at=Coalesce("paid_at", "created_at")),
            "stripe_payment_id",
        ),
        "fine": (Fine.objects.filter(paid_at__isnull=False).annotate(fee_paid_at=F("paid_at")), "stripe_payment_id"),
        # A paid cubby invoice (#979): Reconciliation's Cubby line reads its fee and net too. One on a
        # guild's own Stripe account (#1533) is the guild's money, with no fee of Past Lives' to read.
        "cubby": (
            CubbyPayment.objects.on_past_lives_account().annotate(fee_paid_at=F("paid_at")),
            "stripe_payment_intent_id",
        ),
        # A piece sale (#1484): a Sale exists only once Stripe charged the card. Its split, and so its
        # artists' payouts, wait for the fee this records.
        "piece": (Sale.objects.annotate(fee_paid_at=F("sold_at")), "stripe_payment_intent_id"),
        # A gift certificate (#1490 part 5): its fee is the certificate sale's, shown on Reconciliation's
        # Gift Credit card, never on the class its credit later pays for.
        "gift_certificate": (
            GiftCertificate.objects.filter(issued_at__isnull=False).annotate(fee_paid_at=F("issued_at")),
            "stripe_payment_id",
        ),
    }


def add_missing_records() -> int:
    """Add a pending record for every paid payment with a PaymentIntent and no record; returns how many."""
    known = StripeFeeRecord.objects.values("stripe_payment_intent_id")
    missing: set[str] = set()
    for queryset, pi_field in paid_sources().values():
        missing.update(
            queryset.exclude(**{pi_field: ""}).exclude(**{f"{pi_field}__in": known}).values_list(pi_field, flat=True)
        )
    StripeFeeRecord.objects.bulk_create(
        [StripeFeeRecord(stripe_payment_intent_id=pi) for pi in sorted(missing)], ignore_conflicts=True
    )
    return len(missing)


def fill(record: StripeFeeRecord, report: SyncReport, now: datetime) -> None:
    """Read one pending record from Stripe and record it, mark it not found, or leave it pending."""
    record.start_read()
    try:
        settlement = stripe_utils.retrieve_charge_settlement(payment_intent_id=record.stripe_payment_intent_id)
    except StripeAccountUnavailableError as exc:
        record.note_unreadable(str(exc), now)
        report.unreadable += 1
        return
    except StripeSettlementNotReadyError as exc:
        record.note_failed_read(str(exc), now)
        report.waiting += 1
        return
    except stripe.StripeError as exc:
        logger.warning("Stripe could not answer for fee record %s: %s", record.pk, exc)
        record.note_failed_read(f"Stripe could not answer: {exc}", now)
        report.stripe_errors += 1
        return
    if settlement is None:
        record.mark_not_found(now)
        report.not_found += 1
    elif record.record(settlement, now=now):
        report.recorded += 1
    else:
        report.stale += 1


def _earliest_by_account(
    queryset: QuerySet[Any], account_field: str, date_field: str = "available_on"
) -> dict[str, datetime]:
    """The earliest availability per account among rows awaiting a payout."""
    return {
        row[account_field]: row["earliest"]
        for row in queryset.values(account_field).annotate(earliest=Min(date_field)).order_by()
    }


def stamp_payouts(report: SyncReport, now: datetime, *, live: bool, backfill: bool) -> None:
    """Match available charges and refunds to the Stripe payouts that carried them, account by account.

    A daily run looks back :data:`PAYOUT_LOOKBACK`; the backfill looks back to the earliest
    unmatched row. An account with no key for this mode (the previous account once it closes)
    is skipped with a note, and the other account still runs.
    """
    charges = StripeFeeRecord.objects.readable(live=live).awaiting_payout(now)
    refunds = StripeFeeRefund.objects.readable(live=live).awaiting_payout(now)
    reversals = StripeFeeRefund.objects.readable(live=live).awaiting_failure_payout(now)
    earliest = _earliest_by_account(charges, "account")
    for account, when in [
        *_earliest_by_account(refunds, "record__account").items(),
        *_earliest_by_account(reversals, "record__account", "failure_available_on").items(),
    ]:
        earliest[account] = min(when, earliest.get(account, when))
    clients = stripe_utils.fee_accounts()
    for account, when in sorted(earliest.items()):
        if account not in clients:
            logger.info("Skipped matching %s Stripe account payouts: no secret key is set for this mode.", account)
            report.skipped_accounts.append(account)
            continue
        since = when - PAYOUT_ARRIVAL_SLACK
        if not backfill:
            since = max(since, now - PAYOUT_LOOKBACK)
        for payout_id, transaction_ids in stripe_utils.iter_paid_payouts(client=clients[account], arrived_since=since):
            if not transaction_ids:
                continue
            report.payouts_stamped += charges.filter(
                account=account, stripe_balance_transaction_id__in=transaction_ids
            ).update(stripe_payout_id=payout_id, updated_at=now)
            report.payouts_stamped += refunds.filter(
                record__account=account, stripe_balance_transaction_id__in=transaction_ids
            ).update(stripe_payout_id=payout_id, updated_at=now)
            report.payouts_stamped += reversals.filter(
                record__account=account, failure_balance_transaction_id__in=transaction_ids
            ).update(failure_payout_id=payout_id, updated_at=now)


def not_found_sources() -> list[tuple[str, int]]:
    """Each paid payment whose PaymentIntent neither Stripe account holds, as (source kind, pk)."""
    missing = set(
        StripeFeeRecord.objects.filter(status=StripeFeeRecord.Status.NOT_FOUND).values_list(
            "stripe_payment_intent_id", flat=True
        )
    )
    if not missing:
        return []
    found: list[tuple[str, int]] = []
    for kind, (queryset, pi_field) in paid_sources().items():
        found.extend((kind, pk) for pk in queryset.filter(**{f"{pi_field}__in": missing}).values_list("pk", flat=True))
    return sorted(found)


def sync(*, backfill: bool = False) -> SyncReport:
    """Run the three passes once; see the module docstring. ``backfill`` also re-asks Stripe about not found payments."""
    report = SyncReport()
    now = timezone.now()
    live = not BillingSettings.load().test_mode
    report.added = add_missing_records()
    if backfill:
        StripeFeeRecord.objects.filter(status=StripeFeeRecord.Status.NOT_FOUND).update(
            status=StripeFeeRecord.Status.PENDING, attempts=0, updated_at=now
        )
    # Never read first, then the longest waiting, so a record that keeps failing cannot starve the rest.
    pending = (
        exclude_before_cutoff(StripeFeeRecord.objects.pending())
        .readable(live=live)
        .order_by(F("last_attempt_at").asc(nulls_first=True), "created_at")
    )
    for record in pending if backfill else pending[:DAILY_READ_LIMIT]:
        fill(record, report, now)
    stamp_payouts(report, now, live=live, backfill=backfill)
    if backfill:
        report.not_found_sources = not_found_sources()
    return report


def note_event(event: dict[str, Any]) -> None:
    """Add or refresh the fee record a payment webhook touches. A database write only, never a Stripe call.

    Runs after the event's own handler, so confirming a payment never waits on it. Connected
    account events are skipped: their payments are the payee's, not Past Lives'.
    """
    if event.get("account"):  # present only on events from the Connected accounts endpoint
        return
    event_type = event["type"]
    obj = event["data"]["object"]
    livemode = event.get("livemode")  # every real Stripe event carries it; None reads as unknown
    if event_type == "payment_intent.succeeded":
        StripeFeeRecord.add_pending(obj["id"], livemode=livemode)
    elif event_type.startswith("checkout.session."):
        if obj["payment_status"] == "paid" and obj["payment_intent"]:
            StripeFeeRecord.add_pending(obj["payment_intent"], livemode=livemode)
    elif event_type in ("charge.refunded", "refund.updated") and obj["payment_intent"]:
        StripeFeeRecord.add_pending(obj["payment_intent"], livemode=livemode)
        StripeFeeRecord.refresh(obj["payment_intent"])
