"""#1744: a refunded piece sale leaves earnings, reads Refunded, and its piece returns to Draft.

A ``charge.refunded`` on a sale's payment is recorded on the refund ledger against the sale; a full
refund puts the copy back and the piece back to Draft once; the artist's Payouts tab and Sell Your
Work read Refunded at $0, and a share already sent is taken back or covered by Past Lives as for
classes. The deploy backfill records refunds the fee sync already read. Names are factory strings no
changelog could contain.
"""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.core import mail
from django.utils import timezone

from billing import payouts
from billing.models import BillingSettings, PaymentRefund, Payout, PayoutAccount, StripeFeeRecord, StripeFeeRefund
from billing.reconciliation import ShareSource, _piece_line, piece_sales
from billing.refunds import _refund_admin_url, apply_refund_update, issue_refund, source_field_name
from classes.webhook_handlers import _refundable_source_for_payment_intent, handle_charge_refunded
from membership.models import Member
from sell.models import Piece, Sale
from tests.membership.factories import MemberFactory
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

BACKFILL = importlib.import_module("billing.migrations.0048_backfill_piece_sale_refunds")


def _now() -> datetime:
    return timezone.now()


def _artist(name: str = "Quillon Ashgrove") -> Member:
    member = MemberFactory(full_legal_name=name, preferred_name="")
    PayoutAccount.objects.create(
        member=member,
        stripe_account_id=f"acct_{member.pk}",
        livemode=False,
        status=PayoutAccount.Status.ACTIVE,
        active_since=_now() - timedelta(days=20),
    )
    return member


def _sale(artist: Member, *, pi: str = "pi_lantern", price_cents: int = 2800, days_ago: int = 3) -> Sale:
    """The one copy of a piece by ``artist`` sold, as settle records it: the piece is Sold."""
    piece = PieceFactory(created_by=artist, title="Marrowfen Lantern")
    sale = Sale.record(piece, payment_intent=pi, session_id="cs_lantern", amount_cents=price_cents)
    Sale.objects.filter(pk=sale.pk).update(sold_at=_now() - timedelta(days=days_ago))
    sale.refresh_from_db()
    return sale


def _event(pi: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"data": {"object": {"payment_intent": pi, "refunds": {"data": items}}}}


def _refund(sale: Sale, cents: int | None = None, refund_id: str = "re_lantern") -> None:
    """Stripe reporting a dashboard refund of ``cents`` (the whole card part by default) on ``sale``."""
    amount = sale.card_cents if cents is None else cents
    handle_charge_refunded(
        _event(sale.stripe_payment_intent_id, [{"id": refund_id, "amount": amount, "status": "succeeded"}])
    )


def _share(sale: Sale) -> int:
    return sale.split().artists[0][1]


def _sent(sale: Sale, artist: Member) -> Payout:
    return Payout.objects.create(
        sale=sale,
        payee=artist,
        amount_cents=_share(sale),
        due_at=_now() - timedelta(days=1),
        status=Payout.Status.SENT,
        stripe_transfer_id="tr_lantern",
        sent_at=_now(),
    )


def _turn_on() -> None:
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=_now() - timedelta(days=30))


def _piece(sale: Sale) -> Piece:
    return Piece.objects.get(pk=sale.piece_id)


def describe_a_refund_on_a_piece_sale():
    def it_finds_the_sale_by_its_payment_intent():
        sale = _sale(_artist())
        assert _refundable_source_for_payment_intent("pi_lantern") == sale
        assert source_field_name(sale) == "sale"

    def it_records_a_dashboard_refund_against_the_sale_and_emails_nobody(django_capture_on_commit_callbacks):
        sale = _sale(_artist())
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            _refund(sale)
        refund = PaymentRefund.objects.get()
        assert (refund.sale, refund.source, refund.status, refund.amount_cents) == (
            sale,
            PaymentRefund.Source.STRIPE_DASHBOARD,
            PaymentRefund.Status.SUCCEEDED,
            2800,
        )
        assert (refund.source_kind, refund.source_object) == ("piece", sale)
        assert list(PaymentRefund.objects.for_source(sale)) == [refund]
        assert mail.outbox == []

    def it_records_it_once_when_stripe_sends_the_event_twice():
        sale = _sale(_artist())
        _refund(sale)
        _refund(sale)
        assert sale.refunds.count() == 1


def describe_the_piece_coming_back():
    def it_returns_a_fully_refunded_piece_to_draft_with_its_copy_back():
        sale = _sale(_artist())
        assert _piece(sale).status == Piece.Status.SOLD
        _refund(sale)
        piece = _piece(sale)
        assert (piece.status, piece.quantity, piece.is_hidden) == (Piece.Status.DRAFT, 1, True)
        sale.refresh_from_db()
        assert sale.refunded_at is not None
        assert sale.refundable_cents == 0

    def it_leaves_the_piece_sold_on_a_partial_refund():
        sale = _sale(_artist())
        _refund(sale, 1000)
        assert _piece(sale).status == Piece.Status.SOLD
        sale.refresh_from_db()
        assert sale.refunded_at is None

    def it_restocks_once_when_a_second_refund_follows_the_full_one():
        sale = _sale(_artist())
        _refund(sale)
        _refund(sale, 100, refund_id="re_lantern_again")
        assert _piece(sale).quantity == 1

    def it_restocks_when_two_partial_refunds_reach_the_whole_card_part():
        sale = _sale(_artist())
        _refund(sale, 1400)
        _refund(sale, 1400, refund_id="re_lantern_rest")
        assert _piece(sale).quantity == 1


def describe_the_artist_s_earnings():
    def it_shows_a_refunded_sale_as_refunded_at_zero_on_sell_your_work():
        artist = _artist()
        sale = _sale(artist)
        _refund(sale)
        (row,) = payouts.artist_sales(artist)[sale.piece_id]
        assert (row.label, row.share_cents, row.badge) == ("Refunded", 0, "muted")

    def it_shows_a_refunded_sale_as_refunded_at_zero_on_the_payouts_tab_and_counts_it_nowhere():
        artist = _artist()
        sale = _sale(artist)
        _refund(sale)
        earnings = payouts.payee_earnings(artist)
        (row,) = earnings.rows
        assert (row.state, row.label, row.amount_cents) == ("refunded", "Refunded", 0)
        assert (earnings.upcoming_cents, earnings.owed_cents) == (0, 0)

    def it_lowers_the_share_on_a_partial_refund():
        artist = _artist()
        sale = _sale(artist)
        full = _share(sale)
        _refund(sale, 1000)
        (row,) = payouts.artist_sales(artist)[sale.piece_id]
        assert 0 < row.share_cents < full
        assert row.share_cents == sale.split(1000).artists[0][1]

    def it_reads_nothing_due_never_sending_for_a_share_with_nothing_left():
        artist = _artist()
        sale = _sale(artist)
        Payout.objects.create(sale=sale, payee=artist, amount_cents=0, due_at=_now(), status=Payout.Status.NOTHING_DUE)
        (row,) = payouts.artist_sales(artist)[sale.piece_id]
        assert (row.label, row.badge) == ("Nothing due", "muted")

    def it_reads_refunded_for_a_nothing_due_share_of_a_refunded_sale():
        artist = _artist()
        sale = _sale(artist)
        Payout.objects.create(sale=sale, payee=artist, amount_cents=0, due_at=_now(), status=Payout.Status.NOTHING_DUE)
        _refund(sale)
        (row,) = payouts.artist_sales(artist)[sale.piece_id]
        assert (row.label, row.share_cents) == ("Refunded", 0)

    def it_records_no_share_for_a_sale_refunded_before_it_fell_due():
        _turn_on()
        sale = _sale(_artist())
        _refund(sale)
        payouts.run_payouts()
        assert not Payout.objects.exists()

    def it_sends_nothing_for_a_pending_share_once_the_sale_is_refunded():
        artist = _artist()
        sale = _sale(artist)
        payout = Payout.objects.create(
            sale=sale, payee=artist, amount_cents=_share(sale), due_at=_now(), status=Payout.Status.PENDING
        )
        _refund(sale)
        with patch("billing.stripe_utils.find_payout_transfers", return_value=[]):
            assert payouts._refresh_amount(payout) is False
        payout.refresh_from_db()
        assert payout.status == Payout.Status.NOTHING_DUE


def describe_a_share_already_sent():
    def it_records_past_lives_covering_a_dashboard_refund_and_flags_the_line():
        artist = _artist()
        sale = _sale(artist)
        _sent(sale, artist)
        _refund(sale)
        refund = PaymentRefund.objects.get()
        assert refund.share_decision == PaymentRefund.ShareDecision.NOT_ASKED
        line = _piece_line(piece_sales().get(pk=sale.pk))
        notes = payouts.kept_share_notes([line])
        assert notes[("piece", sale.pk)].startswith("Payee kept a share already sent")
        (row,) = payouts.artist_sales(artist)[sale.piece_id]
        assert row.label.startswith("Sent")

    def it_takes_the_share_back_when_the_refund_asks_to(django_capture_on_commit_callbacks):
        artist = _artist()
        sale = _sale(artist)
        payout = _sent(sale, artist)
        reversals: list[dict[str, Any]] = []

        def reverse(**kwargs: Any) -> str:
            reversals.append(kwargs)
            return "trr_lantern"

        def refund(**kwargs: Any) -> dict[str, Any]:
            return {"id": "re_lantern_app", "status": "succeeded", "amount": kwargs["amount_cents"]}

        with (
            patch("billing.stripe_utils.create_refund", side_effect=refund),
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", side_effect=reverse),
            django_capture_on_commit_callbacks(execute=True),
        ):
            issue_refund(sale, share_decision=PaymentRefund.ShareDecision.TAKE_BACK)
        assert [r["amount_cents"] for r in reversals] == [payout.amount_cents]
        payout.refresh_from_db()
        assert payout.status == Payout.Status.TAKEN_BACK

    def it_records_not_asked_when_the_send_lands_after_the_refund():
        artist = _artist()
        sale = _sale(artist)
        _refund(sale)
        payout = _sent(sale, artist)
        payouts.flag_refunds_past_a_send(payout)
        assert PaymentRefund.objects.get().share_decision == PaymentRefund.ShareDecision.NOT_ASKED

    def it_reads_each_artist_s_share_after_refunds():
        artist = _artist()
        sale = _sale(artist)
        payout = _sent(sale, artist)
        assert ShareSource().for_payout(payout) == _share(sale)
        assert ShareSource.for_sale(sale, artist.pk, refunded_cents=2800) == 0
        assert ShareSource.for_sale(sale, artist.pk + 999) == 0


def describe_reconciliation():
    def it_takes_the_refund_off_the_line_and_leaves_past_lives_the_fee_short():
        sale = _sale(_artist())
        _refund(sale)
        line = _piece_line(piece_sales().get(pk=sale.pk))
        fee = sale.split().fee_cents
        assert (line.gross_cents, line.refunded_cents, line.net_cents) == (2800, 2800, -fee)
        assert line.shares[("pl", None)] == -fee
        assert sum(line.shares.values()) == line.net_cents


def describe_a_refund_that_fails_later():
    def it_alerts_the_billing_administrators_with_the_sale_s_payments_row():
        sale = _sale(_artist())
        _refund(sale)
        refund = PaymentRefund.objects.get()
        with patch("core.events.emit.emit") as emit:
            apply_refund_update(refund, stripe_status="failed", failure_reason="card closed")
        refund.refresh_from_db()
        assert refund.status == PaymentRefund.Status.FAILED
        assert emit.call_args.kwargs["context"]["item_title"] == "Marrowfen Lantern"
        assert "source=piece" in _refund_admin_url(refund)


def describe_the_deploy_backfill():
    def _settled(sale: Sale, amount_cents: int, refund_id: str = "re_settled") -> StripeFeeRefund:
        record = StripeFeeRecord.objects.create(
            stripe_payment_intent_id=sale.stripe_payment_intent_id,
            status=StripeFeeRecord.Status.RECORDED,
            amount_cents=sale.price_cents,
            fee_cents=111,
            net_cents=sale.price_cents - 111,
        )
        return StripeFeeRefund.objects.create(
            record=record,
            stripe_refund_id=refund_id,
            stripe_balance_transaction_id=f"txn_{refund_id}",
            amount_cents=-amount_cents,
            fee_cents=0,
            net_cents=-amount_cents,
            available_on=_now(),
        )

    def _run() -> None:
        BACKFILL.backfill(django_apps, None)

    def it_records_a_settled_refund_and_returns_the_piece_to_draft():
        artist = _artist()
        sale = _sale(artist)
        settled = _settled(sale, 2800)
        _run()
        refund = PaymentRefund.objects.get()
        assert (refund.sale_id, refund.stripe_refund_id, refund.amount_cents, refund.status, refund.settled_at) == (
            sale.pk,
            "re_settled",
            2800,
            PaymentRefund.Status.SUCCEEDED,
            settled.created_at,
        )
        assert refund.share_decision == ""
        piece = _piece(sale)
        assert (piece.status, piece.quantity) == (Piece.Status.DRAFT, 1)
        (row,) = payouts.artist_sales(artist)[sale.piece_id]
        assert row.label == "Refunded"

    def it_writes_nothing_the_second_time():
        sale = _sale(_artist())
        _settled(sale, 2800)
        _run()
        _run()
        assert PaymentRefund.objects.count() == 1
        assert _piece(sale).quantity == 1

    def it_skips_a_refund_the_ledger_already_has():
        sale = _sale(_artist())
        _refund(sale, refund_id="re_settled")
        _settled(sale, 2800)
        _run()
        assert PaymentRefund.objects.count() == 1
        assert _piece(sale).quantity == 1

    def it_records_not_asked_when_a_share_was_already_sent():
        artist = _artist()
        sale = _sale(artist)
        _sent(sale, artist)
        _settled(sale, 2800)
        _run()
        assert PaymentRefund.objects.get().share_decision == PaymentRefund.ShareDecision.NOT_ASKED

    def it_leaves_the_piece_sold_on_a_partial_refund():
        sale = _sale(_artist())
        _settled(sale, 1000)
        _run()
        assert PaymentRefund.objects.get().amount_cents == 1000
        assert _piece(sale).status == Piece.Status.SOLD

    def it_takes_the_refund_and_the_restock_back_out_on_reverse():
        sale = _sale(_artist())
        _settled(sale, 2800)
        _run()
        BACKFILL.unbackfill(django_apps, None)
        assert not PaymentRefund.objects.exists()
        piece = _piece(sale)
        assert (piece.status, piece.quantity) == (Piece.Status.SOLD, 0)
        sale.refresh_from_db()
        assert sale.refunded_at is None

    def it_does_nothing_without_a_piece_sale():
        _run()
        assert not PaymentRefund.objects.exists()
