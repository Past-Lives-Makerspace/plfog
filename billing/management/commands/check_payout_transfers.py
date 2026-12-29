"""Compare every payout with the transfers Stripe really made, and print where they differ (#1920).

A send cut off right after Stripe accepted it once left no trace here, so this prints each transfer the portal has no
record of, each recorded one Stripe doesn't have, and each amount that differs, by payout id and never by name. Reads
only: it writes nothing here or in Stripe, and a person decides what to do about a line. It reads the Stripe mode
Testing Mode selects, and the previous account (#702) when one is on file.

    python manage.py check_payout_transfers
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import stripe
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Min
from django.utils import timezone

from billing import stripe_utils
from billing.models import BillingSettings, Payout


class Command(BaseCommand):
    help = "List every payout transfer that Stripe and the portal do not agree on. Changes nothing."

    def handle(self, *args: Any, **options: Any) -> None:
        started = timezone.now()
        first = Payout.objects.aggregate(first=Min("created_at"))["first"]
        if first is None:
            self.stdout.write("No payouts to check.")
            return
        try:
            made = {transfer.id: transfer for transfer in stripe_utils.every_sent_transfer(created_after=first)}
        except stripe.StripeError as exc:
            raise CommandError(f"Stripe could not be asked, so nothing was compared: {exc}") from exc

        test_mode = BillingSettings.load().test_mode
        payouts = list(Payout.objects.prefetch_related("credit_transfers").order_by("pk"))
        problems: list[str] = []
        recorded: set[str] = set()
        skipped = 0
        for payout in payouts:
            parts = _recorded_parts(payout)
            recorded |= parts.keys()
            if payout.livemode is test_mode:
                skipped += len(parts)  # sent in the other Stripe mode, which this key cannot see
            elif payout.sent_at is None or payout.sent_at < started:  # else sent since Stripe was asked
                problems += _differences(payout, parts, made)
        statuses = {str(payout.pk): payout.get_status_display() for payout in payouts}
        problems += [_unrecorded(transfer, statuses) for transfer in made.values() if transfer.id not in recorded]

        for problem in problems:
            self.stdout.write(problem)
        mode = "test" if test_mode else "live"
        self.stdout.write(
            f"{len(problems)} to look at. Compared {len(payouts)} payouts with {len(made)} {mode} mode transfers."
        )
        if skipped:
            self.stdout.write(f"{skipped} transfers recorded in the other Stripe mode were not checked.")


def _recorded_parts(payout: Payout) -> dict[str, int | None]:
    """The transfers ``payout`` records, with what each sent; None for a card part whose share is not all out yet,
    since that part's amount is the rest of the share and is final only then."""
    rows = list(payout.credit_transfers.all())
    parts: dict[str, int | None] = {row.stripe_transfer_id: row.amount_cents for row in rows}
    if payout.stripe_transfer_id:
        card = payout.amount_cents - sum(row.amount_cents for row in rows)
        parts[payout.stripe_transfer_id] = card if payout.status in Payout.SETTLED_STATUSES else None
    return parts


def _differences(
    payout: Payout, parts: dict[str, int | None], made: dict[str, stripe_utils.SentTransfer]
) -> Iterator[str]:
    """A line for each recorded transfer Stripe doesn't have, or has at another amount."""
    for transfer_id, cents in parts.items():
        if transfer_id not in made:
            yield f"Payout {payout.pk}: Stripe doesn't have its recorded transfer {transfer_id}."
        elif cents is not None and made[transfer_id].amount_cents != cents:
            sent = _dollars(made[transfer_id].amount_cents)
            yield f"Payout {payout.pk}: {transfer_id} sent {sent}, recorded as {_dollars(cents)}."


def _unrecorded(transfer: stripe_utils.SentTransfer, statuses: dict[str, str]) -> str:
    """The line for a transfer the portal has no record of."""
    whose = "No payout named"
    if transfer.payout_pk:
        whose = f"Payout {transfer.payout_pk} ({statuses.get(transfer.payout_pk, 'not in the portal')})"
    when = f"{transfer.sent_at:%Y-%m-%d %H:%M} UTC"
    return f"{whose}: the portal has no record of {transfer.id}, {_dollars(transfer.amount_cents)} sent {when}."


def _dollars(cents: int) -> str:
    return f"${cents / 100:,.2f}"
