"""Piece sold notices (#1484, part 5): telling a sold piece's artists and the Billing Administrators.

:meth:`sell.models.Sale.record` enqueues :func:`notify_sold` once the sale commits, so only money
taken is ever announced: a released hold (the last copy went to someone else) records no sale and
tells nobody. Each artist gets ``sell.piece_sold`` by bell, email and push: the piece, the price,
their share and the day it is paid, both exact: the share is the sale's own split with the fixed card
fee (:meth:`sell.models.Sale.split`, #1586), the same number the payout sends. The Billing Administrators
get ``sell.piece_sold_admin`` on the bell. The Shopper gets ``sell.piece_receipt`` by email at the
address they gave Stripe Checkout (#1584): the piece, the price, its artists and a thank you.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db.models import Prefetch
from django.tasks import task
from django.urls import reverse
from django.utils import timezone

if TYPE_CHECKING:
    from billing.models import GiftCertificate
    from sell.models import Sale, SaleArtist


def _dollars(cents: int) -> str:
    return f"${Decimal(cents) / 100:,.2f}"


@dataclass(frozen=True)
class Share:
    """What one artist gets from a sale, and when: what the notice tells them."""

    share_cents: int
    share_percent: int
    artist_price_cents: int
    past_lives_percent: int
    due_at: datetime
    through_stripe: bool

    @property
    def share(self) -> str:
        return _dollars(self.share_cents)

    @property
    def artist_price(self) -> str:
        """The sale's price before the card fee, the price the artist set."""
        return _dollars(self.artist_price_cents)

    @property
    def paid_when(self) -> str:
        """When the share is paid, in words: the day it falls due, or month end when paid by hand."""
        due = timezone.localtime(self.due_at)
        if self.through_stripe:
            return f"{due:%A, %B} {due.day}"
        return f"by hand at the end of {due:%B}"


def share_of(row: SaleArtist) -> Share:
    """What ``row``'s artist gets from their sale, and when: their part of :meth:`Sale.split`.

    The share falls due 48 hours after payment (``billing.payouts.PAYOUT_DELAY``). It goes through
    Stripe when payouts are on and the artist's payouts account is active; otherwise Past Lives
    pays it by hand at month end. Reads the sale's ``artist_shares``, so prefetch them.
    """
    from billing.models import PayoutAccount
    from billing.payouts import PAYOUT_DELAY, payouts_on

    split = row.sale.split()
    account = PayoutAccount.for_member(row.member)
    return Share(
        share_cents=next(cents for artist, cents in split.artists if artist.member_id == row.member_id),
        share_percent=row.share_percent,
        artist_price_cents=split.net_cents,
        past_lives_percent=row.sale.past_lives_percent,
        due_at=row.sale.sold_at + PAYOUT_DELAY,
        through_stripe=payouts_on() and account is not None and account.status == PayoutAccount.Status.ACTIVE,
    )


def subject(sale: Sale) -> str:
    return f"Your piece sold: {sale.piece.title}"


def sell_your_work_path() -> str:
    """The artist's Sell Your Work page, where the bell, the push and the email land."""
    return reverse("sell:pieces")


def email_context(row: SaleArtist, share: Share) -> dict[str, Any]:
    """What ``sell/emails/piece_sold.{txt,html}`` reads."""
    return {
        "headline": "Your piece sold",
        "piece": row.sale.piece,
        "price": f"${row.sale.price:,.2f}",
        "sold_on": timezone.localtime(row.sale.sold_at),
        "share": share,
        "co_artists": len(row.sale.artist_shares.all()) > 1,
        "sell_url": f"{settings.MEMBER_BASE_URL.rstrip('/')}{sell_your_work_path()}",
    }


def receipt_subject(sale: Sale) -> str:
    return f"Your receipt from Past Lives: {sale.piece.title}"


def receipt_context(sale: Sale) -> dict[str, Any]:
    """What ``sell/emails/piece_receipt.{txt,html}`` reads."""
    return {
        "headline": "Thank you for your purchase",
        "piece": sale.piece,
        "artists": sale.artist_names,
        "price": sale.price_display,
        "sold_on": timezone.localtime(sale.sold_at),
        # #1490 part 8: a gift code's part and the card's, each named; "" for a part that paid nothing.
        "code_paid": _dollars(sale.credit_cents) if sale.credit_cents else "",
        "card_paid": _dollars(sale.card_cents) if sale.card_cents else "",
    }


@task
def notify_sold(sale_id: int) -> None:
    """``sell.piece_sold`` to each artist of the sale, ``sell.piece_sold_admin`` to the Billing Administrators,
    and ``sell.piece_receipt`` to the Shopper when Stripe gave an email.

    Safe to run twice: every emit's period is the sale's own, so the delivery ledger drops a second send.
    An artist with no account gets nothing (``Recipients.SINGLE_USER`` needs a user with an email).
    """
    from core.events import emit
    from core.events.registry import SELL_PIECE_RECEIPT, SELL_PIECE_SOLD, SELL_PIECE_SOLD_ADMIN
    from core.events.senders import emit_with_email_shell
    from sell.models import Sale, SaleArtist

    sale = (
        Sale.objects.select_related("piece")
        .prefetch_related(
            Prefetch("artist_shares", queryset=SaleArtist.objects.select_related("member__user")),
            "piece__artist_shares__member",
        )
        .get(pk=sale_id)
    )
    price = f"${sale.price:,.2f}"
    period = f"sale:{sale.pk}:sold"
    for row in sale.artist_shares.all():
        share = share_of(row)
        emit_with_email_shell(
            SELL_PIECE_SOLD,
            target=sale,
            context={"user": row.member.user},
            subject=subject(sale),
            text_template="sell/emails/piece_sold.txt",
            html_template="sell/emails/piece_sold.html",
            template_context=email_context(row, share),
            in_app_title=subject(sale),
            in_app_body=f"It sold for {price}. Your share: {share.share}, paid {share.paid_when}.",
            url=sell_your_work_path(),
            period=period,
            log_activity=False,
        )
    emit(
        SELL_PIECE_SOLD_ADMIN,
        target=sale,
        title=f"A piece sold: {sale.piece.title}",
        # No price: only a holder of Financials sees what a sale took (#1892).
        body=f"A Shopper bought {sale.piece.title} by {sale.piece.public_artist_names}.",
        url=sale.piece.public_url,
        period=period,
        log_activity=False,
    )
    if sale.buyer_email:
        emit_with_email_shell(
            SELL_PIECE_RECEIPT,
            target=sale,
            context={"member": None},
            subject=receipt_subject(sale),
            text_template="sell/emails/piece_receipt.txt",
            html_template="sell/emails/piece_receipt.html",
            template_context=receipt_context(sale),
            email_to=sale.buyer_email,
            period=f"sale:{sale.pk}:receipt",
            recipient_user_ids=set(),
            log_activity=False,
        )


def code_short_text(sale: Sale, *, certificate: GiftCertificate, planned_cents: int) -> tuple[str, str]:
    """The Billing Administrators' alert for a sale whose gift code came up short, as ``(subject, body)``."""
    short = planned_cents - sale.credit_cents
    body = (
        f"A piece sold, but its gift code held less than it was to pay, so Past Lives covered the difference.\n\n"
        f"Piece: {sale.piece.title} by {sale.piece.public_artist_names}, collected ${sale.price:,.2f}.\n"
        f"Gift code {certificate.code} ({certificate.amount_display} certificate for {certificate.recipient_name}) "
        f"was to pay {_dollars(planned_cents)} and paid {_dollars(sale.credit_cents)}.\n"
        f"Short: {_dollars(short)}. The sale is recorded at what was collected, and its shares split that.\n\n"
        f"The card was already charged when the code was found short, so the sale stands. "
        f"Check whether the code was spent twice or its payment was refunded or disputed.\n\n"
        f"Stripe payment: https://dashboard.stripe.com/payments/{sale.stripe_payment_intent_id}"
    )
    return f"Gift code short {_dollars(short)} on {sale.piece.title}", body


@task
def notify_code_short(sale_id: int, certificate_id: int, planned_cents: int) -> None:
    """``sell.gift_code_short`` to the Billing Administrators: a charged sale's gift code paid less than planned.

    :func:`sell.sales.settle` enqueues it once the sale commits. Forced email, safe to run twice: the
    period is the sale's own.
    """
    from billing.models import GiftCertificate
    from billing.webhook_handlers import _flat_html
    from core.events.registry import SELL_GIFT_CODE_SHORT
    from core.events.senders import emit_flat_email
    from sell.models import Sale

    sale = Sale.objects.select_related("piece").get(pk=sale_id)
    certificate = GiftCertificate.objects.get(pk=certificate_id)
    subject, body = code_short_text(sale, certificate=certificate, planned_cents=planned_cents)
    emit_flat_email(
        SELL_GIFT_CODE_SHORT,
        subject=subject,
        text_body=body,
        html_body=_flat_html(body),
        period=f"sale:{sale.pk}:short",
    )
