"""#1003: signups the old class site took show apart, badged Drupal / pre-CMS, and count in no plfog total or payout."""

from __future__ import annotations

import csv
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.forms.models import model_to_dict
from django.test import Client
from django.urls import reverse

from billing import payouts
from billing.models import BillingSettings, Payout, PayoutAccount, ReconciliationSnapshot
from billing.payments_panel import PanelWindow, build_payments_ledger
from billing.payouts import NOT_OWED_PRE_CMS, LineState, PayoutBadge, ShareNotOwedError
from billing.reconciliation import (
    RecipientKind,
    ReconciliationResult,
    build_reconciliation,
    owed_shares,
    registration_payouts,
    result_from_snapshot,
    stream_reconciliation_csv,
)
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import LEGACY_SIGNUP_SOURCE, ClassOffering, CmsActivity, Registration
from membership.models import Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 10, 20, 18, 0, tzinfo=UTC)
CONNECTED = NOW - timedelta(days=20)
OCTOBER = PanelWindow(start=date(2026, 10, 1), end=date(2026, 10, 31))
OCTOBER_QUERY = {"start": "2026-10-01", "end": "2026-10-31"}
CLOSED = (date(2026, 10, 1), date(2026, 10, 19))  # a snapshot may only freeze dates that are over


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture
def stripe_calls():
    """The Stripe calls a send makes, recorded; a pre-CMS share must never reach them."""
    transfers: list[dict[str, Any]] = []

    def transfer(**kwargs: Any) -> str:
        transfers.append(kwargs)
        return f"tr_{len(transfers)}"

    with (
        patch("billing.stripe_utils.find_payout_transfer", return_value=None),
        patch("billing.stripe_utils.charge_for_payment_intent", return_value="ch_1"),
        patch("billing.stripe_utils.create_transfer", side_effect=transfer),
    ):
        yield transfers


def _turn_on() -> None:
    bs = BillingSettings.load()
    bs.connect_enabled = True
    bs.class_instructor_percent = Decimal("70")
    bs.class_guild_percent = Decimal("10")
    bs.class_pl_percent = Decimal("20")
    bs.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=NOW - timedelta(days=30))


def _instructor(*, connected: bool = False) -> Member:
    member = MemberFactory()
    if connected:
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=CONNECTED,
        )
    return member


def _offering(instructor: Member, *, class_at: datetime | None = NOW - timedelta(days=3)) -> ClassOffering:
    """An offering copied from the old class site; ``class_at=None`` leaves it with no sessions."""
    offering = ClassOfferingFactory(instructor=instructor, legacy_cms_id="77")
    if class_at is not None:
        ClassSessionFactory(class_offering=offering, starts_at=class_at)
    return offering


def _signup(
    offering: ClassOffering,
    *,
    imported: bool,
    paid_at: datetime = NOW - timedelta(days=10),
    amount: int = 10000,
    payer: str = "Pat",
) -> Registration:
    """A paid signup; ``imported`` stamps the old class site's import marker on it. Both carry a ``pi_`` id."""
    reg = RegistrationFactory(
        class_offering=offering,
        amount_paid_cents=amount,
        stripe_payment_id=f"pi_{'old' if imported else 'plfog'}_{payer}",
        first_name=payer,
        last_name="Payer",
    )
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=paid_at)
    if imported:
        CmsActivity.objects.create(
            kind=CmsActivity.Kind.REGISTRATION_CREATED,
            registration=reg,
            payload={"source": LEGACY_SIGNUP_SOURCE, "legacy_signup_uuid": f"old-{payer}"},
        )
    reg.refresh_from_db()
    return reg


def _owed_row(reg: Registration, **fields: Any) -> Payout:
    """An owed by hand row like the ones already recorded on imported signups."""
    values: dict[str, Any] = {
        "registration": reg,
        "payee": reg.class_offering.instructor,
        "amount_cents": 7000,
        "due_at": NOW - timedelta(days=1),
        "status": Payout.Status.OWED_MANUALLY,
        **fields,
    }
    return Payout.objects.create(**values)


def _line(result: ReconciliationResult, reg: Registration) -> Any:
    return next(line for line in result.lines if (line.source_kind, line.source_pk) == ("class", reg.pk))


def _instructor_row(result: ReconciliationResult, instructor: Member) -> Any:
    return next((a for a in result.groups[RecipientKind.INSTRUCTOR] if a.recipient_id == instructor.pk), None)


def _admin(client: Client) -> Client:
    give_financials(User.objects.create_superuser(username="treasurer", password="pass", email="treasurer@example.com"))
    client.login(username="treasurer", password="pass")
    return client


def _frozen(payout: Payout) -> dict[str, Any]:
    payout.refresh_from_db()
    return model_to_dict(payout)


def describe_reconciliation():
    def it_lists_an_imported_signup_marked_pre_cms_under_its_own_subtotal():
        reg = _signup(_offering(_instructor()), imported=True)
        result = build_reconciliation(window=OCTOBER, adjustments={})
        assert _line(result, reg).pre_cms is True
        assert result.pre_cms_lines == [_line(result, reg)]
        assert (result.pre_cms_count, result.pre_cms_total_cents) == (1, 10000)
        assert result.has_any is True

    def it_counts_an_imported_signup_in_no_plfog_total():
        instructor = _instructor()
        _signup(_offering(instructor), imported=True)
        result = build_reconciliation(window=OCTOBER, adjustments={})
        assert result.grand_total_cents == 0
        assert result.producers_total_cents == 0
        assert result.pl_total_cents == 0
        assert not any(result.groups[kind] for kind in RecipientKind)
        assert owed_shares(result) == []

    def it_counts_only_the_plfog_paid_signup_on_a_mixed_imported_class():
        instructor = _instructor()
        offering = _offering(instructor)
        old = _signup(offering, imported=True, payer="Old")
        new = _signup(offering, imported=False, payer="New", amount=5000)
        result = build_reconciliation(window=OCTOBER, adjustments={})
        assert (_line(result, old).pre_cms, _line(result, new).pre_cms) == (True, False)
        assert result.grand_total_cents == 5000
        assert (result.pre_cms_count, result.pre_cms_total_cents) == (1, 10000)
        row = _instructor_row(result, instructor)
        assert (row.total_cents, row.transaction_count, row.owed_now_cents) == (3500, 1, 3500)
        assert [line.source_pk for line, _key in owed_shares(result)] == [new.pk]

    def it_badges_a_recorded_payout_on_an_imported_signup_not_owed():
        instructor = _instructor()
        reg = _signup(_offering(instructor), imported=True)
        _owed_row(reg)
        result = build_reconciliation(window=OCTOBER, adjustments={})
        payout = _line(result, reg).payout
        assert payout.state == LineState.PRE_CMS
        assert payout.badge == PayoutBadge("Not owed", "muted")
        assert (payout.owed, payout.through_stripe, payout.not_due, payout.paid_by_hand) == (False,) * 4
        assert _instructor_row(result, instructor) is None

    def it_says_not_owed_for_an_imported_signup_on_a_class_with_no_sessions():
        reg = _signup(_offering(_instructor(), class_at=None), imported=True)
        result = build_reconciliation(window=OCTOBER, adjustments={})
        assert _line(result, reg).payout == NOT_OWED_PRE_CMS

    def it_leaves_an_imported_signup_out_of_paid_earlier_fell_due_now():
        instructor = _instructor()
        offering = _offering(instructor, class_at=NOW - timedelta(days=5))
        old = _signup(offering, imported=True, paid_at=NOW - timedelta(days=40), payer="Old")
        new = _signup(offering, imported=False, paid_at=NOW - timedelta(days=40), payer="New")
        result = build_reconciliation(window=OCTOBER, adjustments={})
        assert [line.source_pk for line in result.due_earlier_lines] == [new.pk]
        assert old.pk not in {line.source_pk for line, _key in owed_shares(result)}

    def it_gives_transaction_detail_the_same_not_owed_state():
        reg = _signup(_offering(_instructor()), imported=True)
        [part] = registration_payouts([reg.pk])[reg.pk]
        assert part.payout.state == LineState.PRE_CMS

    def describe_scoped_reports():
        def it_gives_the_instructor_no_share_of_an_imported_signup():
            instructor = _instructor()
            offering = _offering(instructor)
            old = _signup(offering, imported=True, payer="Old")
            new = _signup(offering, imported=False, payer="New", amount=5000)
            scope = PaymentsScope(everything=False, instructor_id=instructor.pk, member_id=instructor.pk)
            result = scope.scope_reconciliation(build_reconciliation(window=OCTOBER, adjustments={}))
            assert (_line(result, old).viewer_share_cents, _line(result, new).viewer_share_cents) == (0, 3500)
            assert result.viewer_share_total_cents == 3500
            assert result.grand_total_cents == 5000
            assert (result.pre_cms_count, result.pre_cms_total_cents, result.omitted_count) == (1, 10000, 0)

        def it_lists_an_imported_line_once_in_the_scoped_csv_under_the_pre_cms_section():
            instructor = _instructor()
            offering = _offering(instructor)
            _signup(offering, imported=True, payer="Oldpayer")
            _signup(offering, imported=False, payer="Newpayer", amount=5000)
            scope = PaymentsScope(everything=False, instructor_id=instructor.pk, member_id=instructor.pk)
            result = scope.scope_reconciliation(build_reconciliation(window=OCTOBER, adjustments={}))
            body = b"".join(stream_reconciliation_csv(result, scoped=True).streaming_content).decode()
            rows = list(csv.reader(body.splitlines()))
            old_rows = [row for row in rows if "Oldpayer Payer" in row]
            assert len(old_rows) == 1
            assert old_rows[0][1] == "Drupal / pre-CMS"
            transactions = rows.index(["Transactions"])
            assert "Oldpayer Payer" not in {row[2] for row in rows[transactions:] if len(row) > 2}
            assert any("Newpayer Payer" in row for row in rows[transactions:])


def describe_reconciliation_pages():
    def it_badges_the_line_and_shows_the_subtotal_below_the_grand_total(client: Client):
        instructor = _instructor()
        offering = _offering(instructor)
        old = _signup(offering, imported=True, payer="Old")
        _owed_row(old)
        _signup(offering, imported=False, payer="New", amount=5000)
        admin = _admin(client)
        tab = admin.get(reverse("billing_admin_reconciliation_table"), OCTOBER_QUERY).content.decode()
        assert tab.index('data-money-tile="collected"') < tab.index("data-recon-pre-cms-subtotal")
        page = admin.get(reverse("billing_admin_transactions_table"), OCTOBER_QUERY).content.decode()
        assert page.count("data-recon-pre-cms>Drupal / pre-CMS") == 1
        assert 'data-line-payout-state="pre_cms"' in page
        # Only the plfog signup's owed share offers Mark paid.
        assert page.count("data-recon-mark-paid") == 1

    def it_leaves_imported_signups_out_of_payouts_needing_attention(client: Client):
        offering = _offering(_instructor())
        _owed_row(_signup(offering, imported=True, payer="Failed"), status=Payout.Status.FAILED)
        _owed_row(
            _signup(offering, imported=True, payer="Given"),
            owed_reason=Payout.OwedReason.TRANSFER_FAILED,
        )
        assert not Payout.objects.needs_attention().exists()
        page = _admin(client).get(reverse("billing_admin_reconciliation_table"), OCTOBER_QUERY).content.decode()
        assert "data-payouts-attention" not in page
        # A plfog signup's failed transfer is still flagged.
        plfog = _owed_row(_signup(offering, imported=False, payer="Plfog"), status=Payout.Status.FAILED)
        assert list(Payout.objects.needs_attention()) == [plfog]

    def it_refuses_to_undo_paid_by_hand_on_an_imported_signup(client: Client):
        reg = _signup(_offering(_instructor()), imported=True)
        admin = _admin(client)
        row = _owed_row(reg, paid_by_hand_at=NOW - timedelta(days=1), paid_by_hand_by=User.objects.get())
        before = _frozen(row)
        response = admin.post(
            reverse("billing_reconciliation_undo_paid", args=["class", reg.pk]), {"payee": row.payee_id}
        )
        assert response.status_code == 204
        assert "not owed" in response.headers["HX-Trigger"]
        assert _frozen(row) == before
        with pytest.raises(ShareNotOwedError):
            payouts.undo_paid_by_hand("class", reg.pk, row.payee_id)
        assert _frozen(row) == before

    def it_lists_the_imported_signup_and_its_subtotal_on_the_print_view(client: Client):
        _signup(_offering(_instructor()), imported=True, payer="Oldpayer")
        printed = _admin(client).get(reverse("billing_admin_reconciliation_print"), OCTOBER_QUERY).content.decode()
        section = printed[printed.index("data-recon-pre-cms-subtotal") :]
        assert "Oldpayer Payer" in section
        assert "Drupal / pre-CMS subtotal (1)" in section

    def it_puts_the_imported_signup_under_its_own_subtotal_in_the_csv(client: Client):
        offering = _offering(_instructor())
        _signup(offering, imported=True, payer="Oldpayer")
        _signup(offering, imported=False, payer="Newpayer", amount=5000)
        response = _admin(client).get(reverse("billing_admin_reconciliation_csv"), OCTOBER_QUERY)
        rows = list(csv.reader(b"".join(response.streaming_content).decode().splitlines()))
        heading = rows.index(["Drupal / pre-CMS", "Paid on the old class site; not in any total above"])
        assert rows[heading + 2] == [
            "2026-10-10",
            "Drupal / pre-CMS",
            "Oldpayer Payer",
            offering.title,
            "100.00",
            "0.00",
            "100.00",
        ]
        assert rows[heading + 3] == ["Drupal / pre-CMS subtotal", "", "1", "100.00"]
        assert not any("Newpayer" in cell for row in rows for cell in row)

    def it_writes_no_pre_cms_section_when_there_is_none(client: Client):
        _signup(_offering(_instructor()), imported=False)
        response = _admin(client).get(reverse("billing_admin_reconciliation_csv"), OCTOBER_QUERY)
        assert "pre-CMS" not in b"".join(response.streaming_content).decode()


def describe_snapshots():
    def it_records_no_payout_for_an_imported_signup_and_one_for_the_plfog_signup():
        _turn_on()
        offering = _offering(_instructor())
        old = _signup(offering, imported=True, payer="Old")
        new = _signup(offering, imported=False, payer="New")
        ReconciliationSnapshot.take(period_start=CLOSED[0], period_end=CLOSED[1], title="Oct")
        assert list(Payout.objects.values_list("registration_id", flat=True)) == [new.pk]
        assert not Payout.objects.filter(registration=old).exists()

    def it_leaves_a_payout_row_already_on_an_imported_signup_untouched():
        offering = _offering(_instructor())
        earlier = _owed_row(_signup(offering, imported=True, paid_at=NOW - timedelta(days=40), payer="Earlier"))
        inside = _owed_row(_signup(offering, imported=True, payer="Inside"), status=Payout.Status.FAILED)
        before = (_frozen(earlier), _frozen(inside))
        ReconciliationSnapshot.take(period_start=CLOSED[0], period_end=CLOSED[1], title="Oct")
        assert (_frozen(earlier), _frozen(inside)) == before

    def it_keeps_the_subtotal_apart_in_the_snapshot(client: Client):
        offering = _offering(_instructor())
        _signup(offering, imported=True, payer="Old")
        _signup(offering, imported=False, payer="New", amount=5000)
        snapshot = ReconciliationSnapshot.take(period_start=CLOSED[0], period_end=CLOSED[1], title="Oct")
        frozen = result_from_snapshot(snapshot)
        assert (frozen.grand_total_cents, frozen.pre_cms_count, frozen.pre_cms_total_cents) == (5000, 1, 10000)
        page = _admin(client).get(reverse("billing_reconciliation_snapshot_detail", args=[snapshot.pk]))
        assert "data-recon-pre-cms-subtotal" in page.content.decode()

    def it_reads_no_pre_cms_subtotal_from_a_snapshot_taken_before_it():
        _signup(_offering(_instructor()), imported=False)
        snapshot = ReconciliationSnapshot.take(period_start=CLOSED[0], period_end=CLOSED[1], title="Oct")
        results = dict(snapshot.results)
        del results["pre_cms_total_cents"], results["pre_cms_count"]
        ReconciliationSnapshot.objects.filter(pk=snapshot.pk).update(results=results)
        snapshot.refresh_from_db()
        assert (result_from_snapshot(snapshot).pre_cms_count, result_from_snapshot(snapshot).pre_cms_total_cents) == (
            0,
            0,
        )


def describe_run_payouts():
    def it_never_records_or_sends_a_share_of_an_imported_signup(stripe_calls: list[dict[str, Any]]):
        _turn_on()
        offering = _offering(_instructor(connected=True))
        old = _signup(offering, imported=True, payer="Old")
        new = _signup(offering, imported=False, payer="New")
        run = payouts.run_payouts(NOW)
        assert (run.created, run.sent) == (1, 1)
        assert list(Payout.objects.values_list("registration_id", flat=True)) == [new.pk]
        assert not Payout.objects.filter(registration=old).exists()
        assert len(stripe_calls) == 1

    def it_neither_sends_gives_up_nor_redates_a_row_already_on_an_imported_signup(
        stripe_calls: list[dict[str, Any]],
    ):
        _turn_on()
        offering = _offering(_instructor(connected=True))
        due = _owed_row(_signup(offering, imported=True, payer="Due"), status=Payout.Status.PENDING)
        stale = _owed_row(
            _signup(offering, imported=True, payer="Stale"),
            status=Payout.Status.PENDING,
            due_at=NOW - timedelta(days=5),
        )
        waiting = _owed_row(
            _signup(offering, imported=True, payer="Waiting"),
            status=Payout.Status.PENDING,
            due_at=NOW + timedelta(days=9),
        )
        before = [_frozen(p) for p in (due, stale, waiting)]
        run = payouts.run_payouts(NOW)
        assert (run.created, run.sent, run.gave_up) == (0, 0, 0)
        assert [_frozen(p) for p in (due, stale, waiting)] == before
        assert stripe_calls == []

    def it_refuses_to_mark_an_imported_share_paid_by_hand():
        reg = _signup(_offering(_instructor()), imported=True)
        row = _owed_row(reg)
        with pytest.raises(ShareNotOwedError):
            payouts.mark_paid_by_hand([("class", reg.pk, row.payee_id)], by=None, now=NOW)
        assert Payout.objects.get(registration=reg).paid_by_hand_at is None


def describe_payouts_tab():
    def it_shows_every_imported_earning_not_owed_and_outside_every_total():
        instructor = _instructor()
        offering = _offering(instructor)
        _owed_row(_signup(offering, imported=True, payer="Recorded"))
        _signup(offering, imported=True, payer="Unrecorded")
        _signup(offering, imported=False, payer="New", amount=5000)
        earnings = payouts.payee_earnings(instructor, NOW)
        by_state = {row.state: row for row in earnings.rows}
        assert set(by_state) == {"not_owed", "owed"}
        assert (by_state["not_owed"].label, by_state["not_owed"].badge, by_state["not_owed"].count) == (
            "Not owed",
            "muted",
            2,
        )
        assert (earnings.owed_cents, earnings.upcoming_cents, earnings.sent_this_month_cents) == (3500, 0, 0)


def describe_payments_panel():
    def it_badges_an_imported_signup_and_leaves_it_out_of_the_stats(client: Client):
        offering = _offering(_instructor())
        _signup(offering, imported=True, payer="Old")
        _signup(offering, imported=False, payer="New", amount=5000)
        ledger = build_payments_ledger(window=OCTOBER, source="class")
        assert sorted(row.pre_cms for row in ledger.rows) == [False, True]
        assert (ledger.collected_cents, ledger.total_count) == (5000, 2)
        page = _admin(client).get(reverse("billing_admin_payments_table"), OCTOBER_QUERY).content.decode()
        assert page.count("data-payments-pre-cms") == 1
