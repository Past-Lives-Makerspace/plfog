"""#1484 part 7: piece sales on Payments and Reconciliation, for admins and Billing Administrators only.

Each sale is a Piece line under a new Artists producer group: the artists' parts are fixed at the sale
with the card fee at 2.9% plus 30 cents (#1586), and Past Lives gets the net less those, so it covers
any fee Stripe charged above that; the lines always sum to the net. Payments lists each sale with no refund action. Guild leads,
staff and instructors see none. The Set up payouts invite reads right for an artist. Names are
factory strings no changelog could contain.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from billing.models import BillingSettings, PaymentRefund, Payout, PayoutAccount, StripeFeeRecord
from billing.notifications import _invite_timing, send_payouts_invite
from billing.payments_panel import PanelWindow, build_payments_ledger
from billing.payouts import LineState
from billing.reconciliation import RecipientKind, build_reconciliation
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from core.models import Notification
from membership.models import AdminCapability, Member
from membership.services.provisioning import provision_user_for_member
from sell.models import Sale
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

_DASHBOARD = "/billing/admin/dashboard/"
_PAYMENTS = f"{_DASHBOARD}?tab=payments"
_REPORTS = f"{_DASHBOARD}?tab=reconciliation"
_REPORTS_TABLE = "/billing/admin/reconciliation/table/"


@pytest.fixture(autouse=True)
def _mid_month() -> Iterator[None]:
    """The pages open on the current month, so a sale seeded days ago needs a day well inside one (#1949)."""
    moment = timezone.make_aware(datetime(2026, 11, 18, 12))
    with patch("django.utils.timezone.now", return_value=moment):
        yield


def _now() -> datetime:
    return timezone.now()


def _window() -> PanelWindow:
    today = timezone.localdate()
    return PanelWindow(start=today - timedelta(days=10), end=today)


def _artist(name: str, *, connected: bool = False) -> Member:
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


def _sale(artists: list[tuple[Member, int]], *, sold_at: datetime | None = None, pi: str = "pi_report") -> Sale:
    """A $28.00 sale of a piece by ``artists`` (member, share), the first its creator, as settle records it."""
    creator, _share = artists[0]
    piece = PieceFactory(created_by=creator, title="Thistledown Teapot")
    piece.set_artists([member for member, _ in artists[1:]], [share for _, share in artists])
    sale = Sale.record(piece, payment_intent=pi, session_id="cs_report", amount_cents=2800)
    Sale.objects.filter(pk=sale.pk).update(sold_at=sold_at or _now() - timedelta(days=3))
    sale.refresh_from_db()
    return sale


def _fee(sale: Sale, fee_cents: int = 111) -> None:
    StripeFeeRecord.objects.create(
        stripe_payment_intent_id=sale.stripe_payment_intent_id,
        status=StripeFeeRecord.Status.RECORDED,
        amount_cents=sale.price_cents,
        fee_cents=fee_cents,
        net_cents=sale.price_cents - fee_cents,
    )


def _percent(past_lives: int) -> None:
    BillingSettings.load()
    BillingSettings.objects.filter(pk=1).update(piece_artist_percent=100 - past_lives, piece_pl_percent=past_lives)


def _piece_line(result, sale: Sale):
    return next(line for line in result.lines if (line.source_kind, line.source_pk) == ("piece", sale.pk))


def _admin(client: Client) -> None:
    give_financials(
        User.objects.create_superuser(username="piece-boss", password="pass", email="piece-boss@example.com")
    )
    client.login(username="piece-boss", password="pass")


def _billing_admin(client: Client) -> Member:
    user = User.objects.create_user(username="piece-biller", password="pass", email="piece-biller@example.com")
    member: Member = user.member  # type: ignore[attr-defined]
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    client.login(username="piece-biller", password="pass")
    return member


def describe_reconciliation():
    def it_gives_past_lives_nothing_and_the_artists_the_whole_net_at_zero_percent():
        _percent(0)
        first, second = _artist("Ottoline Brackwater"), _artist("Peregrine Saltmarsh")
        sale = _sale([(first, 50), (second, 50)])
        _fee(sale, 111)
        line = _piece_line(build_reconciliation(window=_window()), sale)
        assert (line.gross_cents, line.refunded_cents, line.net_cents) == (2800, 0, 2689)
        assert line.shares == {("pl", None): 0, ("artist", first.pk): 1345, ("artist", second.pk): 1344}
        assert line.note == (
            "Card fee $1.11 (2.9% + 30c), Past Lives 0% of the rest: "
            "Past Lives $0.00, Ottoline Brackwater $13.45, Peregrine Saltmarsh $13.44"
        )

    def it_gives_past_lives_its_frozen_percent_of_the_net():
        _percent(20)
        artist = _artist("Quenby Hartwell")
        sale = _sale([(artist, 100)])
        _fee(sale, 111)
        _percent(50)  # a later change moves no sale already made
        result = build_reconciliation(window=_window())
        line = _piece_line(result, sale)
        assert line.shares == {("pl", None): 538, ("artist", artist.pk): 2151}
        assert sum(line.shares.values()) == line.net_cents
        [row] = result.groups[RecipientKind.ARTIST]
        assert (row.label, row.total_cents, row.transaction_count) == ("Quenby Hartwell", 2151, 1)
        assert result.groups[RecipientKind.PL][0].total_cents == 538
        assert result.grand_total_cents == 2689

    def it_splits_with_the_fixed_fee_and_follows_the_payout_rules_before_the_fee_is_read():
        _percent(20)
        artist = _artist("Rosalind Featherby", connected=True)
        sale = _sale([(artist, 100)], sold_at=_now() - timedelta(hours=10))
        result = build_reconciliation(window=_window())
        line = _piece_line(result, sale)
        assert (line.net_cents, line.shares) == (2689, {("pl", None): 538, ("artist", artist.pk): 2151})
        assert line.note.startswith("Card fee $1.11 (2.9% + 30c), Past Lives 20% of the rest: ")
        assert line.payout is not None and line.payout.state == LineState.NOT_DUE
        [row] = result.groups[RecipientKind.ARTIST]
        assert (row.not_due_cents, row.owed_now_cents, row.stripe_cents) == (2151, 0, 0)
        assert row.next_due_at == sale.sold_at + timedelta(hours=48)

    def it_has_past_lives_cover_a_fee_stripe_charged_above_the_fixed_one():
        _percent(20)
        artist = _artist("Saffron Illingworth")
        sale = _sale([(artist, 100)])
        _fee(sale, 175)  # a foreign card: 64 cents over 2.9% plus 30 cents
        line = _piece_line(build_reconciliation(window=_window()), sale)
        assert (line.net_cents, line.shares) == (2625, {("pl", None): 474, ("artist", artist.pk): 2151})
        assert line.note.startswith(
            "Card fee $1.11 (2.9% + 30c), Past Lives 20% of the rest; Stripe charged $1.75, so Past Lives covers $0.64: "
        )

    def it_gives_past_lives_the_cents_when_stripe_charged_less():
        _percent(20)
        artist = _artist("Tamsin Oakhurst")
        sale = _sale([(artist, 100)])
        _fee(sale, 100)
        line = _piece_line(build_reconciliation(window=_window()), sale)
        assert line.shares[("pl", None)] == 549
        assert "Stripe charged $1.00, so Past Lives keeps $0.11" in line.note

    def it_counts_an_unconnected_artist_owed_now_once_due_and_marks_it_paid(client: Client):
        artist = _artist("Saffron Inchbold")
        sale = _sale([(artist, 100)])
        _fee(sale)
        [row] = build_reconciliation(window=_window()).groups[RecipientKind.ARTIST]
        assert (row.owed_now_cents, row.owed_keys) == (2151, [("piece", sale.pk)])
        _admin(client)
        with patch("billing.notifications.send_payouts_invite"):
            response = client.post(
                f"/billing/admin/reconciliation/paid-by-hand/piece/{sale.pk}/", {"payee": artist.pk, "cents": 2151}
            )
        assert response.status_code == 204
        assert Payout.objects.get(sale=sale).is_paid_by_hand

    def it_pulls_in_an_earlier_sale_whose_share_fell_due_in_these_dates():
        artist = _artist("Tamsin Wolstenholme")
        today = timezone.localdate()
        sold = timezone.make_aware(datetime.combine(today - timedelta(days=11), datetime.min.time())) + timedelta(
            hours=22
        )
        sale = _sale([(artist, 100)], sold_at=sold)
        _fee(sale)
        result = build_reconciliation(window=_window())
        assert [(line.source_kind, line.source_pk) for line in result.due_earlier_lines] == [("piece", sale.pk)]
        assert result.groups[RecipientKind.ARTIST][0].owed_now_cents == 2151

    def it_shows_the_line_with_no_adjust_and_the_artists_group(client: Client):
        artist = _artist("Umberto Quillfeather")
        sale = _sale([(artist, 100)])
        _fee(sale)
        _admin(client)
        assert ">Artists<" in client.get(_REPORTS_TABLE).content.decode()
        content = client.get("/billing/admin/transactions/table/").content.decode()
        assert "Thistledown Teapot" in content
        assert f"/billing/admin/reconciliation/adjust/piece/{sale.pk}/form/" not in content


def describe_payments():
    def it_lists_each_sale_as_paid_with_no_refund_action(client: Client):
        sale = _sale([(_artist("Verity Moorcroft"), 100)])
        [row] = build_payments_ledger(window=_window()).rows
        assert (row.source_kind, row.source_pk, row.payer_name, row.item, row.amount_cents) == (
            "piece",
            sale.pk,
            "Shopper",
            "Thistledown Teapot",
            2800,
        )
        assert (row.status, row.can_refund, row.source_label) == ("paid", False, "Piece sale")
        assert row.item_url.endswith(f"/p/{sale.piece.uuid}/")
        _admin(client)
        content = client.get(f"{_PAYMENTS}&source=piece").content.decode()
        assert "All sales are final" in content and 'data-payments-source="piece"' in content
        assert ">Refund<" not in content

    def it_filters_to_piece_sales_only():
        _sale([(_artist("Wilhelmina Tarrant"), 100)])
        assert build_payments_ledger(window=_window(), source="class").rows == ()


def describe_who_sees_piece_sales():
    def it_lists_them_to_a_billing_administrator_on_payments_with_the_amount_hidden(client: Client):
        # #1892: a piece's sale is nobody's guild or class, so only a holder of Financials sees its amount.
        sale = _sale([(_artist("Xanthe Copperfield"), 100)])
        _fee(sale)
        _billing_admin(client)
        payments = client.get(_PAYMENTS).context["ledger"].rows
        assert [(row.source_kind, row.source_pk, row.amount_cents) for row in payments] == [("piece", sale.pk, None)]

    def it_keeps_reports_closed_to_a_billing_administrator_even_after_a_piece_sells(client: Client):
        _sale([(_artist("Xanthe Copperfield"), 100)])
        _billing_admin(client)
        assert client.get(_REPORTS).status_code == 403

    def it_shows_them_on_reports_to_a_holder_of_financials(client: Client):
        artist = _artist("Xanthe Copperfield")
        sale = _sale([(artist, 100)])
        _fee(sale)
        give_financials(_billing_admin(client).user)  # type: ignore[arg-type]
        result = client.get(_REPORTS).context["reconciliation"]
        assert [(line.source_kind, line.source_pk) for line in result.lines] == [("piece", sale.pk)]
        assert [row.label for row in result.groups[RecipientKind.ARTIST]] == ["Xanthe Copperfield"]

    def it_shows_none_to_a_guild_lead_or_an_instructor(client: Client):
        sale = _sale([(_artist("Yseult Ravensworth"), 100)])
        _fee(sale)
        lead = User.objects.create_user(username="piece-lead", password="pass", email="piece-lead@example.com")
        GuildStaffMembershipFactory(guild=GuildFactory(name="Piece Lead Guild"), member=lead.member)  # type: ignore[attr-defined]
        client.login(username="piece-lead", password="pass")
        assert [row.source_kind for row in client.get(_PAYMENTS).context["ledger"].rows] == []
        result = client.get(_REPORTS).context["reconciliation"]
        assert [line.source_kind for line in result.lines] == []
        assert result.groups[RecipientKind.ARTIST] == []
        instructor = PaymentsScope(everything=False, instructor_id=lead.member.pk)  # type: ignore[attr-defined]
        assert not instructor.restrict("piece", Sale.objects.all()).exists()

    def it_restricts_an_unscoped_viewer_to_every_sale():
        sale = _sale([(_artist("Zephyrine Ashcombe"), 100)])
        assert list(PaymentsScope(everything=True).restrict("piece", Sale.objects.all())) == [sale]


def describe_the_set_up_payouts_invite():
    def _invite_for(payout: Payout) -> Notification:
        send_payouts_invite(payout)
        return Notification.objects.get(user=payout.payee.user, trigger="billing.payouts_invite")

    def it_tells_an_artist_they_are_paid_after_a_piece_sells():
        artist = _artist("Aurelio Thistlewood")
        provision_user_for_member(artist)
        artist.refresh_from_db()
        payout = Payout.objects.create(
            sale=_sale([(artist, 100)]), payee=artist, amount_cents=2151, due_at=_now(), status=Payout.Status.PENDING
        )
        bell = _invite_for(payout)
        assert bell.title == "Get paid a few days after a piece sells"
        assert "48 hours after a piece sells" in bell.body and "teach" not in bell.body

    def it_keeps_the_teaching_words_for_anyone_else():
        class _NoSale:
            sale_id = None
            fine_id = None

        assert _invite_timing(_NoSale())["earned_when"] == "you teach"  # type: ignore[arg-type]


def _sale_refund(sale: Sale, cents: int, status: str, refund_id: str) -> PaymentRefund:
    """A Stripe dashboard refund of ``cents`` on ``sale``, as the refund webhook records it (#1744)."""
    return PaymentRefund.objects.create(
        sale=sale,
        stripe_refund_id=refund_id,
        amount_cents=cents,
        status=status,
        source=PaymentRefund.Source.STRIPE_DASHBOARD,
        settled_at=_now() if status == PaymentRefund.Status.SUCCEEDED else None,
    )


def _piece_row(**filters: str):
    [row] = build_payments_ledger(window=_window(), **filters).rows
    return row


def describe_a_refunded_sale_on_payments():
    def it_reads_refunded_when_the_card_part_is_all_sent_back(client: Client):
        sale = _sale([(_artist("Orsolya Bramblecote"), 100)])
        _sale_refund(sale, 2800, PaymentRefund.Status.SUCCEEDED, "re_bramble")
        row = _piece_row()
        assert (row.status, row.status_label, row.can_refund) == ("refunded", "Refunded", False)
        assert [refund.amount_cents for refund in row.succeeded_refunds] == [2800]
        _admin(client)
        content = client.get(f"{_PAYMENTS}&source=piece").content.decode()
        assert '<span class="pl-status-badge pl-status-badge--muted">Refunded</span>' in content
        assert "− $28.00 refunded" in content
        assert ">Refund<" not in content

    def it_reads_partially_refunded_when_some_of_it_stands():
        sale = _sale([(_artist("Peregrine Hollowell"), 100)])
        _sale_refund(sale, 1000, PaymentRefund.Status.SUCCEEDED, "re_hollow")
        assert _piece_row().status == "partial"

    def it_reads_refund_pending_and_refund_failed_like_other_payments():
        sale = _sale([(_artist("Rosalind Thornbury"), 100)])
        failed = _sale_refund(sale, 2800, PaymentRefund.Status.FAILED, "re_thorn_failed")
        assert _piece_row().status == "refund_failed"
        PaymentRefund.objects.filter(pk=failed.pk).update(status=PaymentRefund.Status.PENDING)
        row = _piece_row()
        assert (row.status, row.pending_age) == ("refund_pending", "0 m")

    def it_reads_paid_when_a_gift_code_paid_it_all_and_nothing_went_back():
        sale = _sale([(_artist("Sabine Quillfeather"), 100)])
        Sale.objects.filter(pk=sale.pk).update(credit_cents=sale.price_cents)
        assert _piece_row().status == "paid"

    def it_counts_the_refund_in_the_header_and_the_refunded_filter():
        sale = _sale([(_artist("Tamsin Wrenfield"), 100)])
        _sale_refund(sale, 2800, PaymentRefund.Status.SUCCEEDED, "re_wren")
        ledger = build_payments_ledger(window=_window(), status="refunded")
        assert [(row.source_kind, row.source_pk) for row in ledger.rows] == [("piece", sale.pk)]
        assert (ledger.collected_cents, ledger.refunded_cents, ledger.net_cents) == (2800, 2800, 0)
        assert build_payments_ledger(window=_window(), status="paid").rows == ()

    def it_puts_the_refund_in_the_csv(client: Client):
        sale = _sale([(_artist("Ulrika Fernsby"), 100)])
        _sale_refund(sale, 2800, PaymentRefund.Status.SUCCEEDED, "re_ferns")
        _admin(client)
        response = client.get("/billing/admin/payments/export/csv/?source=piece")
        body = b"".join(response.streaming_content).decode()
        assert (
            "Piece sale,Shopper,Thistledown Teapot,28.00,0.00,Refunded,Succeeded,28.00,1,Issued in Stripe dashboard"
            in body
        )

    def it_reads_every_sale_s_refunds_in_one_query(django_assert_num_queries):
        for index, name in enumerate(("Vesper Ashdown", "Wynne Coldharbour", "Xenia Larkspur")):
            sale = _sale([(_artist(name), 100)], pi=f"pi_many_{index}")
            _sale_refund(sale, 2800, PaymentRefund.Status.SUCCEEDED, f"re_many_{index}")
        from billing.payments_panel import _piece_rows

        with django_assert_num_queries(2):
            rows = _piece_rows(_window(), scope=PaymentsScope(everything=True))
        assert [row.status for row in rows] == ["refunded"] * 3
