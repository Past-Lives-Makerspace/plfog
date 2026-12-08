"""#1484 part 6: a piece sale's artists paid through ``Payout``, net of Stripe's fee.

The Billing Settings pair (artists / Past Lives, 80/20, summing to 100); each artist's part as a
``Payout`` from the sale, due 48 hours after payment and sent only once the sale's fee is recorded;
an artist without payouts owed at month end and invited; a snapshot before the fee counting the
share Not yet due; the Webmasters told once when a fee is still unread a week on; piece sales in
the fee sync. Names are factory strings no changelog could contain.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.utils import timezone

from billing import payouts, stripe_fees
from billing.forms import ReconciliationSettingsForm
from billing.models import BillingSettings, Payout, PayoutAccount, ReconciliationSnapshot, StripeFeeRecord
from billing.notifications import _payout_item, alert_piece_fee_waiting
from billing.payments_panel import PanelWindow
from billing.payouts import LineState
from billing.reconciliation import TransactionLine
from core.events.registry import AUTOMATION_FAILED
from core.models import Notification
from membership.models import AdminCapability, Member
from sell.models import Sale
from tests.membership.factories import MemberFactory, UserFactory
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db


def _now() -> datetime:
    return timezone.now()


def _window() -> PanelWindow:
    today = timezone.localdate()
    return PanelWindow(start=today - timedelta(days=40), end=today)


def _artist(name: str, *, connected: bool = True) -> Member:
    member = MemberFactory(full_legal_name=name, preferred_name="")
    if connected:
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=_now() - timedelta(days=20),
        )
    return member


def _sale(
    artists: list[tuple[Member, int]],
    *,
    sold_at: datetime | None = None,
    pi: str = "pi_piece",
    price_cents: int = 2800,
) -> Sale:
    """A sale of a piece by ``artists`` (member, share), the first its creator, as settle records it."""
    creator, _share = artists[0]
    piece = PieceFactory(created_by=creator, title="Brindlewick Lantern")
    piece.set_artists([member for member, _ in artists[1:]], [share for _, share in artists])
    sale = Sale.record(piece, payment_intent=pi, session_id="cs_piece", amount_cents=price_cents)
    Sale.objects.filter(pk=sale.pk).update(sold_at=sold_at or _now() - timedelta(days=3))
    sale.refresh_from_db()
    return sale


def _fee(sale: Sale, fee_cents: int = 111) -> StripeFeeRecord:
    """The fee sync having read ``sale``'s charge: Stripe kept ``fee_cents``."""
    return StripeFeeRecord.objects.create(
        stripe_payment_intent_id=sale.stripe_payment_intent_id,
        status=StripeFeeRecord.Status.RECORDED,
        amount_cents=sale.price_cents,
        fee_cents=fee_cents,
        net_cents=sale.price_cents - fee_cents,
    )


def _turn_on() -> None:
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=_now() - timedelta(days=30))


def _line(sale: Sale) -> TransactionLine:
    """The Reconciliation line part 7 lists a sale on, as far as ``line_payouts`` reads it."""
    return TransactionLine(
        source_kind="piece",
        source_pk=sale.pk,
        date=sale.sold_at,
        payer_name="Shopper",
        item=sale.piece.title,
        gross_cents=sale.price_cents,
        refunded_cents=0,
        net_cents=sale.price_cents,
        shares={},
        labels={},
        stripe_payment_intent_id=sale.stripe_payment_intent_id,
    )


class _Stripe:
    """The Stripe calls a send makes, mocked."""

    def __init__(self) -> None:
        self.transfers: list[dict[str, Any]] = []

    def __enter__(self) -> _Stripe:
        def transfer(**kwargs: Any) -> str:
            self.transfers.append(kwargs)
            return f"tr_{len(self.transfers)}"

        self._patches = [
            patch("billing.stripe_utils.find_payout_transfer", return_value=None),
            patch("billing.stripe_utils.charge_for_payment_intent", return_value="ch_piece"),
            patch("billing.stripe_utils.create_transfer", side_effect=transfer),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


def _webmaster() -> User:
    user = UserFactory(username="piece-webmaster", email="piece-webmaster@example.com")
    user.member.admin_capabilities.create(capability=AdminCapability.Capability.WEBMASTER)  # type: ignore[attr-defined]
    return user  # type: ignore[no-any-return]


def describe_the_piece_split_setting():
    def _data(**overrides: str) -> dict[str, str]:
        data = {
            "orientation_orientator_percent": "70",
            "orientation_guild_percent": "15",
            "orientation_pl_percent": "15",
            "class_instructor_percent": "70",
            "class_guild_percent": "10",
            "class_pl_percent": "20",
            "reservation_manager_percent": "70",
            "reservation_guild_percent": "15",
            "reservation_pl_percent": "15",
            "cubby_guild_percent": "85",
            "cubby_pl_percent": "15",
            "piece_artist_percent": "100",
            "piece_pl_percent": "0",
        }
        data.update(overrides)
        return data

    def it_defaults_to_80_for_the_artists_and_20_for_past_lives():
        settings_obj = BillingSettings.load()
        assert (settings_obj.piece_artist_percent, settings_obj.piece_pl_percent) == (80, 20)

    def it_saves_a_pair_that_adds_up_to_100():
        form = ReconciliationSettingsForm(_data(), instance=BillingSettings.load())
        assert form.is_valid(), form.errors
        form.save()
        settings_obj = BillingSettings.load()
        assert (settings_obj.piece_artist_percent, settings_obj.piece_pl_percent) == (100, 0)

    def it_refuses_a_pair_that_does_not_add_up():
        form = ReconciliationSettingsForm(_data(piece_pl_percent="5"), instance=BillingSettings.load())
        assert not form.is_valid()
        assert form.errors["piece_artist_percent"] == ["Piece sale percentages must add up to 100 (currently 105)."]
        assert form.errors["piece_pl_percent"] == ["Piece sale percentages must add up to 100 (currently 105)."]

    def it_shows_the_pair_on_the_settings_tab(client: Client):
        User.objects.create_superuser(username="piecesplit", password="pass", email="piecesplit@example.com")
        client.login(username="piecesplit", password="pass")
        content = client.get("/billing/admin/dashboard/?tab=settings").content.decode()
        assert "Piece Sale Splits (= 100%)" in content
        assert 'name="piece_artist_percent"' in content and 'name="piece_pl_percent"' in content
        assert "data-piece-split-note" in content


def describe_payouts():
    def it_sends_each_artist_their_part_of_the_net_once_the_fee_is_recorded():
        _turn_on()
        first, second, third = _artist("Oriel Fenwhistle"), _artist("Pell Tamsworth"), _artist("Quill Arbury")
        sale = _sale([(first, 34), (second, 33), (third, 33)])
        _fee(sale, 111)
        with _Stripe() as fake:
            run = payouts.run_payouts(_now())
            again = payouts.run_payouts(_now())
        assert (run.created, run.sent, again.created, again.sent) == (3, 3, 0, 0)
        rows = list(Payout.objects.order_by("pk"))
        assert [(row.payee, row.amount_cents, row.status) for row in rows] == [
            (first, 733, Payout.Status.SENT),
            (second, 709, Payout.Status.SENT),
            (third, 709, Payout.Status.SENT),
        ]
        # $28.00 less the $1.11 fee is $26.89; Past Lives keeps 20% ($5.38), the artists $21.51.
        assert sum(row.amount_cents for row in rows) == 2151
        assert [t["amount_cents"] for t in fake.transfers] == [733, 709, 709]
        assert {t["source_transaction"] for t in fake.transfers} == {"ch_piece"}
        payout = rows[0]
        assert payout.due_at == sale.sold_at + timedelta(hours=48)
        assert (payout.source, payout.source_kind, payout.paid_on) == (sale, "piece", sale.sold_at)

    def it_pays_the_artists_the_whole_net_at_zero_percent():
        _turn_on()
        BillingSettings.objects.filter(pk=1).update(piece_artist_percent=100, piece_pl_percent=0)
        artist = _artist("Rook Halloway")
        _fee(_sale([(artist, 100)]), 111)
        with _Stripe():
            payouts.run_payouts(_now())
        assert Payout.objects.get().amount_cents == 2689

    def it_skips_a_due_share_waiting_on_its_fee_then_sends_it_on_the_next_run():
        _turn_on()
        sale = _sale([(_artist("Sorrel Plimsoll"), 100)])
        with _Stripe() as fake:
            waiting = payouts.run_payouts(_now())
            assert (waiting.created, waiting.sent, fake.transfers, Payout.objects.count()) == (0, 0, [], 0)
            _fee(sale, 111)
            after = payouts.run_payouts(_now())
        assert (after.created, after.sent) == (1, 1)
        assert Payout.objects.get().amount_cents == 2151

    def it_waits_until_48_hours_after_payment():
        _turn_on()
        _fee(_sale([(_artist("Tansy Overbeck"), 100)], sold_at=_now() - timedelta(hours=10)))
        with _Stripe():
            assert payouts.run_payouts(_now()).created == 0

    def it_owes_by_hand_an_artist_without_payouts_and_invites_them():
        _turn_on()
        on, off = _artist("Umber Lockridge"), _artist("Vesper Caddell", connected=False)
        _fee(_sale([(on, 60), (off, 40)]), 111)
        with _Stripe() as fake, patch("billing.notifications.send_payouts_invite") as invite:
            payouts.run_payouts(_now())
        sent = Payout.objects.get(payee=on)
        owed = Payout.objects.get(payee=off)
        assert (sent.status, sent.amount_cents) == (Payout.Status.SENT, 1291)
        assert (owed.status, owed.owed_reason, owed.amount_cents) == (
            Payout.Status.OWED_MANUALLY,
            Payout.OwedReason.NOT_CONNECTED,
            860,
        )
        assert [t["amount_cents"] for t in fake.transfers] == [1291]
        invite.assert_called_once_with(owed)

    def it_never_sends_a_recorded_share_whose_fee_is_not_read():
        _turn_on()
        artist = _artist("Wren Ashdown")
        sale = _sale([(artist, 100)])
        payout = Payout.objects.create(sale=sale, payee=artist, amount_cents=2151, due_at=_now() - timedelta(hours=1))
        with _Stripe() as fake:
            payouts.run_payouts(_now())
        payout.refresh_from_db()
        assert (payout.status, fake.transfers) == (Payout.Status.PENDING, [])

    def it_marks_an_owed_artist_share_paid_by_hand():
        artist = _artist("Yarrow Penhallow", connected=False)
        sale = _sale([(artist, 100)])
        _fee(sale)
        admin = User.objects.create_superuser(username="piecehand", password="pass", email="piecehand@example.com")
        assert payouts.mark_paid_by_hand([("piece", sale.pk, artist.pk)], by=admin) == 1
        payout = Payout.objects.get()
        assert (payout.sale, payout.is_paid_by_hand, payout.amount_cents) == (sale, True, 2151)

    def it_lists_the_share_on_the_artists_payouts_tab():
        artist = _artist("Zinnia Marchbank")
        sale = _sale([(artist, 100)])
        assert payouts.has_earning(artist)  # the tab shows from the sale, so the artist can set up payouts
        assert payouts.payee_earnings(artist).rows == []  # the share shows once its fee is read
        _fee(sale)
        [row] = payouts.payee_earnings(artist).rows
        assert (row.item, row.kind, row.amount_cents, row.detail) == (
            "Brindlewick Lantern",
            "piece",
            2151,
            "Piece sale",
        )

    def it_names_a_co_artists_share_on_the_payouts_tab():
        first, second = _artist("Aster Wolcott"), _artist("Bramble Ostrander")
        _fee(_sale([(first, 70), (second, 30)]))
        [row] = payouts.payee_earnings(second).rows
        assert (row.amount_cents, row.detail) == (645, "Piece sale, your 30% share")

    def it_names_the_piece_in_the_admins_payout_alert():
        artist = _artist("Cobalt Verrill")
        payout = Payout.objects.create(sale=_sale([(artist, 100)]), payee=artist, amount_cents=2151, due_at=_now())
        assert _payout_item(payout) == "Brindlewick Lantern sale"

    def it_labels_a_piece_payout_needing_attention_on_reconciliation(client: Client):
        User.objects.create_superuser(username="pieceattn", password="pass", email="pieceattn@example.com")
        client.login(username="pieceattn", password="pass")
        artist = _artist("Dace Hollinger")
        Payout.objects.create(
            sale=_sale([(artist, 100)]),
            payee=artist,
            amount_cents=2151,
            due_at=_now(),
            status=Payout.Status.FAILED,
            failure_reason="Declined",
        )
        content = client.get("/billing/admin/dashboard/?tab=reconciliation").content.decode()
        assert "Brindlewick Lantern sale" in content

    def it_never_flags_a_refund_on_a_piece_share():
        artist = _artist("Ember Kittridge")
        sale = _sale([(artist, 100)])
        payout = Payout.objects.create(
            sale=sale, payee=artist, amount_cents=2151, due_at=_now(), status=Payout.Status.SENT, sent_at=_now()
        )
        payouts.flag_refunds_past_a_send(payout)  # all sales are final: there is no refund to flag
        assert payouts.sent_payouts_for(sale) == [payout]


def describe_snapshots_and_reconciliation():
    def _snapshot() -> ReconciliationSnapshot:
        return ReconciliationSnapshot.objects.create(
            period_start=_window().start, period_end=_window().end, results={}, grand_total_cents=0
        )

    def it_freezes_nothing_for_a_sale_still_waiting_on_its_fee():
        _sale([(_artist("Fennel Gaskin"), 100)])
        payouts.freeze_split(_snapshot(), _window())
        assert not Payout.objects.exists()

    def it_freezes_each_artists_share_once_the_fee_is_read():
        first, second = _artist("Gorse Tilbury"), _artist("Heath Pomfrey", connected=False)
        sale = _sale([(first, 50), (second, 50)])
        _fee(sale)
        with patch("billing.notifications.send_payouts_invite"):
            payouts.freeze_split(_snapshot(), _window())
        assert sorted(Payout.objects.filter(sale=sale).values_list("amount_cents", flat=True)) == [1075, 1076]

    def it_counts_a_share_waiting_on_its_fee_as_not_yet_due():
        _turn_on()
        artist = _artist("Ivy Brackenridge")
        sale = _sale([(artist, 100)])
        states = payouts.line_payouts([_line(sale)], payouts.producer_accounts([artist.pk]), _now())
        state = states[("piece", sale.pk, artist.pk)]
        assert (state.state, state.not_due, state.owed, state.through_stripe) == (
            LineState.FEE_PENDING,
            True,
            False,
            False,
        )
        assert state.due_at == sale.sold_at + timedelta(hours=48)
        assert (state.badge.label, state.badge.tone) == ("Not yet due, waiting on Stripe's fee", "warn")

    def it_follows_the_payout_rules_once_the_fee_is_read():
        _turn_on()
        artist = _artist("Juniper Ashworth")
        sale = _sale([(artist, 100)])
        _fee(sale)
        states = payouts.line_payouts([_line(sale)], payouts.producer_accounts([artist.pk]), _now())
        assert states[("piece", sale.pk, artist.pk)].state == LineState.SENDING  # due, and Stripe sends it


def describe_the_fee_wait_alert():
    def it_tells_the_webmasters_once_a_week_after_payment(
        settings: Any, django_capture_on_commit_callbacks: Any
    ) -> None:
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        webmaster = _webmaster()
        sale = _sale([(_artist("Kestrel Wainwright"), 100)], sold_at=_now() - timedelta(days=8), pi="pi_slow")
        with django_capture_on_commit_callbacks(execute=True):
            first = payouts.run_payouts(_now())
        with django_capture_on_commit_callbacks(execute=True):
            second = payouts.run_payouts(_now())
        assert (first.fee_alerts, second.fee_alerts) == (1, 0)
        sale.refresh_from_db()
        assert sale.fee_wait_alerted_at is not None
        [bell] = Notification.objects.filter(user=webmaster, trigger=AUTOMATION_FAILED)
        assert bell.title == "Stripe's fee for a Brindlewick Lantern sale is still unread"
        [message] = [m for m in mail.outbox if webmaster.email in m.to]
        assert "pi_slow" in message.body and "/manage/automations/" in message.body

    def it_names_the_sale_and_where_to_look_in_the_alert():
        webmaster = _webmaster()
        sale = _sale([(_artist("Kittiwake Romney"), 100)], sold_at=_now() - timedelta(days=8), pi="pi_named_alert")
        alert_piece_fee_waiting.call(sale.pk)
        alert_piece_fee_waiting.call(sale.pk)  # safe to run twice: the sale's own period
        [bell] = Notification.objects.filter(user=webmaster, trigger=AUTOMATION_FAILED)
        assert bell.title == "Stripe's fee for a Brindlewick Lantern sale is still unread"
        assert "pi_named_alert" in bell.body and "$28.00" in bell.body
        assert bell.url.endswith("/manage/automations/")

    def it_waits_a_week_before_alerting():
        _sale([(_artist("Linnet Saltash"), 100)], sold_at=_now() - timedelta(days=6))
        assert payouts.alert_fee_waits(_now()) == 0

    def it_says_nothing_for_a_sale_whose_fee_was_read():
        _fee(_sale([(_artist("Marram Pendry"), 100)], sold_at=_now() - timedelta(days=8)))
        assert payouts.alert_fee_waits(_now()) == 0

    def it_sends_nothing_when_the_fee_is_read_before_the_alert_runs():
        webmaster = _webmaster()
        sale = _sale([(_artist("Nettle Arkwright"), 100)], sold_at=_now() - timedelta(days=8))
        _fee(sale)
        alert_piece_fee_waiting.call(sale.pk)
        assert not Notification.objects.filter(user=webmaster, trigger=AUTOMATION_FAILED).exists()


def describe_stripe_fees():
    def it_adds_a_fee_record_for_a_piece_sale():
        sale = _sale([(_artist("Osier Blackmore"), 100)], pi="pi_piece_fee")
        assert "piece" in stripe_fees.paid_sources()
        stripe_fees.add_missing_records()
        assert StripeFeeRecord.objects.filter(stripe_payment_intent_id=sale.stripe_payment_intent_id).exists()

    def it_keeps_every_other_source():
        assert set(stripe_fees.paid_sources()) == {
            "tab",
            "class",
            "orientation",
            "reservation",
            "late_fee",
            "cubby",
            "piece",
        }
