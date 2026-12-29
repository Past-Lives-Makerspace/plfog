"""What Stripe's list of transfers holds, for specs of the payout sends (#1920)."""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone

from billing.stripe_utils import SentTransfer


def sent_transfer(
    transfer_id: str,
    cents: int = 7000,
    *,
    certificate_pk: int | None = None,
    payment_intent_id: str = "",
    sent_at: datetime | None = None,
) -> SentTransfer:
    """A transfer the lookup found for whichever payout was asked about: its card part unless a part is named."""
    return SentTransfer(transfer_id, cents, sent_at or timezone.now(), "", certificate_pk, payment_intent_id)
