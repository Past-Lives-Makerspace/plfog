"""#780: a class's instructor share splits evenly among its instructors.

The roster is read when the class's Payout rows are made; once made, those rows are who is paid,
whatever the class's instructors list says later.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from billing import payouts
from billing.models import BillingSettings, PaymentRefund, Payout, PayoutAccount, ReconciliationSnapshot, ShareReversal
from billing.payments_panel import PanelWindow
from billing.reconciliation import (
    RecipientKind,
    ShareSource,
    TransactionLine,
    build_reconciliation,
    mark_row_paid_by_hand,
    result_from_snapshot,
    split_evenly,
)
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from classes.exports import stream_registrations_query_csv
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering, ClassSession, Registration
from membership.models import Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 10, 20, 18, 0, tzinfo=UTC)
OCTOBER = PanelWindow(start=date(2026, 10, 1), end=date(2026, 10, 31))
SEPTEMBER = PanelWindow(start=date(2026, 9, 1), end=date(2026, 9, 30))
OCTOBER_POST = {"start": "2026-10-01", "end": "2026-10-31"}
TAKE_BACK = PaymentRefund.ShareDecision.TAKE_BACK


@pytest.fixture(autouse=True)
def _frozen_now() -> Iterator[None]:
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture(autouse=True)
def _split() -> None:
    """The 70/10/20 class split; payouts stay off unless a spec turns them on, so every share is by hand."""
    bs = BillingSettings.load()
    bs.class_instructor_percent = Decimal("70")
    bs.class_guild_percent = Decimal("10")
    bs.class_pl_percent = Decimal("20")
    bs.save()


@pytest.fixture
def admin(client: Client) -> User:
    user = User.objects.create_superuser(username="treasurer", password="pass", email="treasurer@example.com")
    give_financials(user)
    client.login(username="treasurer", password="pass")
    return user


def _member(name: str, *, connected: bool = False) -> Member:
    member = MemberFactory(full_legal_name=name, preferred_name="")
    if connected:
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=NOW - timedelta(days=20),
        )
    return member


def _turn_on() -> None:
    bs = BillingSettings.load()
    bs.connect_enabled = True
    bs.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=NOW - timedelta(days=30))


def _class(*instructors: Member, class_at: datetime = NOW - timedelta(days=5)) -> ClassOffering:
    offering = ClassOfferingFactory(instructor=instructors[0], instructors=list(instructors))
    ClassSessionFactory(class_offering=offering, starts_at=class_at)
    return offering


def _paid(
    offering: ClassOffering, *, amount: int = 10000, paid_at: datetime = NOW - timedelta(days=10)
) -> Registration:
    """A paid registration; by default its class was Oct 15, so its share fell due Oct 17 and is Owed now."""
    reg = RegistrationFactory(class_offering=offering, amount_paid_cents=amount, stripe_payment_id="pi_780")
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=paid_at)
    reg.refresh_from_db()
    return reg


def _line(result: Any, reg: Registration) -> TransactionLine:
    return next(
        line
        for line in [*result.lines, *result.due_earlier_lines]
        if (line.source_kind, line.source_pk) == ("class", reg.pk)
    )


def _rows(reg: Registration) -> list[tuple[int, int]]:
    """``reg``'s rows as (payee pk, cents), in the order they were made."""
    return list(reg.payouts.order_by("pk").values_list("payee_id", "amount_cents"))


def _instructor_row(result: Any, member: Member) -> Any:
    return next(alloc for alloc in result.groups[RecipientKind.INSTRUCTOR] if alloc.recipient_id == member.pk)


class _Transfers:
    """The Stripe calls a send makes, mocked."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __enter__(self) -> _Transfers:
        def transfer(**kwargs: Any) -> str:
            self.sent.append(kwargs)
            return f"tr_{len(self.sent)}"

        self._patches = [
            patch("billing.stripe_utils.find_payout_transfer", return_value=None),
            patch("billing.stripe_utils.charge_for_payment_intent", return_value="ch_780"),
            patch("billing.stripe_utils.create_transfer", side_effect=transfer),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


class _Reversals:
    """Mocked Stripe refund, reversal lookup and reversal create; ``errors`` raise in turn, None succeeds."""

    def __init__(self, errors: list[Exception | None] | None = None) -> None:
        self.errors = list(errors or [])
        self.created: list[dict[str, Any]] = []

    def __enter__(self) -> _Reversals:
        def refund(*, payment_intent_id: str, amount_cents: int | None, idempotency_key: str) -> dict[str, Any]:
            return {"id": f"re_{idempotency_key}", "status": "succeeded", "amount": amount_cents}

        def create(**kwargs: Any) -> str:
            self.created.append(kwargs)
            error = self.errors.pop(0) if self.errors else None
            if error is not None:
                raise error
            return f"trr_{kwargs['payout_pk']}"

        self._patches = [
            patch("billing.stripe_utils.create_refund", side_effect=refund),
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", side_effect=create),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


def describe_split_evenly() -> None:
    def it_makes_whole_cent_parts_that_sum_exactly_with_the_odd_cents_first() -> None:
        assert split_evenly(7000, 2) == [3500, 3500]
        assert split_evenly(7001, 2) == [3501, 3500]
        assert split_evenly(7001, 3) == [2335, 2333, 2333]
        assert sum(split_evenly(7001, 3)) == 7001

    def it_gives_a_single_part_the_whole() -> None:
        assert split_evenly(7001, 1) == [7001]


def describe_the_reconciliation_line() -> None:
    def it_credits_each_instructor_an_equal_part_and_leaves_guild_and_past_lives_alone() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        solo = _paid(_class(_member("Cy Solo")), amount=10001)
        split = _paid(_class(ada, bo), amount=10001)
        result = build_reconciliation(window=OCTOBER, adjustments={})
        one, two = _line(result, solo), _line(result, split)
        assert two.shares[("instructor", ada.pk)] == 3501
        assert two.shares[("instructor", bo.pk)] == 3500
        instructor_cents = sum(cents for key, cents in one.shares.items() if key[0] == "instructor")
        assert instructor_cents == 7001 == 3501 + 3500
        others = {key[0]: cents for key, cents in one.shares.items() if key[0] != "instructor"}
        assert others == {key[0]: cents for key, cents in two.shares.items() if key[0] != "instructor"}
        assert sum(two.shares.values()) == 10001

    def it_splits_three_ways_with_the_odd_cents_to_the_first_listed() -> None:
        ada, bo, cy = _member("Ada Split"), _member("Bo Split"), _member("Cy Split")
        reg = _paid(_class(bo, ada, cy), amount=10001)
        line = _line(build_reconciliation(window=OCTOBER, adjustments={}), reg)
        parts = [line.shares[("instructor", member.pk)] for member in (bo, ada, cy)]
        assert parts == [2335, 2333, 2333]

    def it_pays_a_one_instructor_class_exactly_as_before() -> None:
        cy = _member("Cy Solo")
        reg = _paid(_class(cy))
        line = _line(build_reconciliation(window=OCTOBER, adjustments={}), reg)
        assert line.shares[("instructor", cy.pk)] == 7000
        assert line.is_split is False
        assert line.payout is not None
        assert line.payout.owed is True

    def it_badges_each_part_and_refuses_one_payout_off_a_split_line() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        line = _line(build_reconciliation(window=OCTOBER, adjustments={}), reg)
        assert line.is_split is True
        assert [(part.payee_pk, part.label, part.payout.owed) for part in line.payout_parts] == [
            (ada.pk, "Ada Split", True),
            (bo.pk, "Bo Split", True),
        ]
        with pytest.raises(ValueError, match="2 producer shares"):
            _ = line.payout

    def it_shows_each_instructor_their_own_part_on_scoped_reports() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        scope = PaymentsScope(everything=False, instructor_id=bo.pk, member_id=bo.pk)
        result = scope.scope_reconciliation(build_reconciliation(window=OCTOBER, adjustments={}))
        assert _line(result, reg).viewer_share_cents == 3500
        assert [alloc.recipient_id for alloc in result.groups[RecipientKind.INSTRUCTOR]] == [bo.pk]


def describe_recording_the_shares() -> None:
    def it_records_a_row_per_instructor_in_listed_order_and_sends_each() -> None:
        _turn_on()
        ada, bo = _member("Ada Split", connected=True), _member("Bo Split", connected=True)
        reg = _paid(_class(bo, ada), amount=10001)
        with _Transfers() as fake:
            run = payouts.run_payouts(NOW)
        assert (run.created, run.sent) == (2, 2)
        assert _rows(reg) == [(bo.pk, 3501), (ada.pk, 3500)]
        assert set(reg.payouts.values_list("status", flat=True)) == {Payout.Status.SENT}
        assert sorted(t["destination"] for t in fake.sent) == sorted([f"acct_{ada.pk}", f"acct_{bo.pk}"])

    def it_records_nothing_twice_on_a_rerun() -> None:
        _turn_on()
        reg = _paid(_class(_member("Ada Split", connected=True), _member("Bo Split", connected=True)))
        with _Transfers():
            payouts.run_payouts(NOW)
            again = payouts.run_payouts(NOW)
        assert (again.created, again.sent) == (0, 0)
        assert reg.payouts.count() == 2

    def it_owes_by_hand_only_the_part_of_an_instructor_not_connected() -> None:
        _turn_on()
        ada, bo = _member("Ada Split", connected=True), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        with _Transfers() as fake:
            payouts.run_payouts(NOW)
        rows = {row.payee_id: row for row in reg.payouts.all()}
        assert rows[ada.pk].status == Payout.Status.SENT
        assert (rows[bo.pk].status, rows[bo.pk].owed_reason) == (
            Payout.Status.OWED_MANUALLY,
            Payout.OwedReason.NOT_CONNECTED,
        )
        assert [t["destination"] for t in fake.sent] == [f"acct_{ada.pk}"]

    def it_makes_every_part_or_none() -> None:
        reg = _paid(_class(_member("Ada Split"), _member("Bo Split")))
        _turn_on()
        with (
            patch("billing.payouts._invite_if_unconnected", side_effect=[None, RuntimeError("crash")]),
            pytest.raises(RuntimeError),
        ):
            payouts.run_payouts(NOW)
        assert not reg.payouts.exists()

    def it_never_moves_a_recorded_share_when_the_instructors_change() -> None:
        _turn_on()
        ada, bo, cy = _member("Ada Split", connected=True), _member("Bo Split"), _member("Cy Late")
        offering = _class(ada, bo)
        reg = _paid(offering)
        with _Transfers():
            payouts.run_payouts(NOW)
        offering.set_instructors([cy, ada])
        with _Transfers():
            payouts.run_payouts(NOW)
        assert _rows(reg) == [(ada.pk, 3500), (bo.pk, 3500)]
        line = _line(build_reconciliation(window=OCTOBER, adjustments={}), reg)
        assert {key for key in line.shares if key[0] == "instructor"} == {("instructor", ada.pk), ("instructor", bo.pk)}
        assert payouts.has_earning(cy) is False
        assert payouts.payee_earnings(cy).rows == []

    def it_keeps_a_row_recorded_before_the_split_paying_its_one_payee_in_full() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        offering = _class(ada)
        reg = _paid(offering)
        row = Payout.objects.create(
            registration=reg, payee=ada, amount_cents=7000, due_at=NOW - timedelta(days=3), status="owed_manually"
        )
        offering.set_instructors([ada, bo])
        line = _line(build_reconciliation(window=OCTOBER, adjustments={}), reg)
        assert {key: cents for key, cents in line.shares.items() if key[0] == "instructor"} == {
            ("instructor", ada.pk): 7000
        }
        assert ShareSource().for_payout(row) == 7000

    def it_re_dates_only_a_waiting_stripe_part_when_the_class_moves() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        offering = _class(ada, bo, class_at=NOW + timedelta(days=5))
        reg = _paid(offering)
        due = NOW + timedelta(days=7)
        waiting = Payout.objects.create(registration=reg, payee=ada, amount_cents=3500, due_at=due, status="pending")
        owed = Payout.objects.create(registration=reg, payee=bo, amount_cents=3500, due_at=due, status="owed_manually")
        ClassSession.objects.filter(class_offering=offering).update(
            starts_at=NOW + timedelta(days=10), ends_at=NOW + timedelta(days=10, hours=2)
        )
        assert payouts.refresh_unsent_due_dates(NOW) == 1
        waiting.refresh_from_db()
        owed.refresh_from_db()
        assert (waiting.due_at, owed.due_at) == (NOW + timedelta(days=12), due)


def describe_the_payees_own_lists() -> None:
    def it_lists_each_instructor_only_their_own_part() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        _paid(_class(ada, bo))
        for member in (ada, bo):
            earnings = payouts.payee_earnings(member, NOW)
            assert [(row.amount_cents, row.count) for row in earnings.rows] == [(3500, 1)]
        assert payouts.payee_earnings(_member("Nobody"), NOW).rows == []


def describe_marking_paid_by_hand() -> None:
    def it_marks_one_part_and_records_the_other_with_it_in_listed_order() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        assert payouts.mark_paid_by_hand([("class", reg.pk, bo.pk)], by=None) == 1
        rows = list(reg.payouts.order_by("pk"))
        assert [(row.payee_id, row.status, row.paid_by_hand_at) for row in rows] == [
            (ada.pk, Payout.Status.OWED_MANUALLY, None),
            (bo.pk, Payout.Status.OWED_MANUALLY, NOW),
        ]
        assert payouts.mark_paid_by_hand([("class", reg.pk, ada.pk)], by=None) == 1

    def it_marks_a_producer_row_for_that_instructor_only() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        assert mark_row_paid_by_hand(OCTOBER, ("instructor", ada.pk), {("class", reg.pk)}, by=None) == 1
        result = build_reconciliation(window=OCTOBER)
        assert (_instructor_row(result, ada).paid_by_hand_cents, _instructor_row(result, ada).owed_now_cents) == (
            3500,
            0,
        )
        assert (_instructor_row(result, bo).paid_by_hand_cents, _instructor_row(result, bo).owed_now_cents) == (
            0,
            3500,
        )

    def it_shows_a_badge_and_a_mark_paid_per_instructor(client: Client, admin: User) -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        content = client.get(reverse("billing_admin_transactions_table"), OCTOBER_POST).content.decode()
        for member in (ada, bo):
            assert (
                f'data-line-payout-payee="{member.pk}"><span class="pl-tx-sub">{member.full_legal_name}</span>'
                in content
            )
            assert f">{member.full_legal_name} Paid by Hand</button>" in content
            assert f"'tx-paid-class-{reg.pk}-{member.pk}'" in content
            assert f"values: {{payee: &#x27;{member.pk}&#x27;, cents: &#x27;3500&#x27;}}" in content

    def it_marks_and_undoes_one_part_from_the_line(client: Client, admin: User) -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        reg = _paid(_class(ada, bo))
        mark = reverse("billing_reconciliation_mark_paid", args=["class", reg.pk])
        assert client.post(mark, {"payee": bo.pk, "cents": 3500}).status_code == 204
        assert reg.payouts.get(payee=bo).paid_by_hand_by == admin
        assert reg.payouts.get(payee=ada).paid_by_hand_at is None
        content = client.get(reverse("billing_admin_transactions_table"), OCTOBER_POST).content.decode()
        assert "Undo Bo Split Paid by Hand" in content
        undo = reverse("billing_reconciliation_undo_paid", args=["class", reg.pk])
        assert client.post(undo, {"payee": bo.pk}).status_code == 204
        assert reg.payouts.get(payee=bo).paid_by_hand_at is None

    def it_answers_400_when_the_payee_is_missing_or_not_a_number(client: Client, admin: User) -> None:
        reg = _paid(_class(_member("Ada Split")))
        for name in ("billing_reconciliation_mark_paid", "billing_reconciliation_undo_paid"):
            url = reverse(name, args=["class", reg.pk])
            assert client.post(url).status_code == 400
            assert client.post(url, {"payee": "x"}).status_code == 400
        assert not reg.payouts.exists()


def describe_the_month_end_snapshot() -> None:
    def it_records_and_counts_each_part_and_retakes_to_the_same_numbers_after_the_list_changes() -> None:
        ada, bo = _member("Ada Split"), _member("Bo Split")
        offering = _class(ada, bo, class_at=datetime(2026, 9, 20, 18, tzinfo=UTC))
        reg = _paid(offering, paid_at=datetime(2026, 9, 10, 18, tzinfo=UTC))
        snapshot = ReconciliationSnapshot.take(period_start=SEPTEMBER.start, period_end=SEPTEMBER.end, title="Sep")
        assert _rows(reg) == [(ada.pk, 3500), (bo.pk, 3500)]
        assert set(reg.payouts.values_list("counted_owed_in", flat=True)) == {snapshot.pk}
        frozen = result_from_snapshot(snapshot)
        assert [_instructor_row(frozen, m).owed_now_cents for m in (ada, bo)] == [3500, 3500]
        offering.set_instructors([ada, bo, _member("Cy Late")])
        retaken = result_from_snapshot(snapshot.retake())
        assert [_instructor_row(retaken, m).owed_now_cents for m in (ada, bo)] == [3500, 3500]
        assert len(retaken.groups[RecipientKind.INSTRUCTOR]) == 2
        assert _rows(reg) == [(ada.pk, 3500), (bo.pk, 3500)]


def _both_sent() -> tuple[Registration, Payout, Payout]:
    ada, bo = _member("Ada Split", connected=True), _member("Bo Split", connected=True)
    reg = _paid(_class(ada, bo))
    rows = [
        Payout.objects.create(
            registration=reg,
            payee=member,
            amount_cents=3500,
            due_at=NOW - timedelta(days=3),
            status=Payout.Status.SENT,
            stripe_transfer_id=f"tr_{member.pk}",
            sent_at=NOW - timedelta(days=3),
        )
        for member in (ada, bo)
    ]
    return reg, rows[0], rows[1]


def _refund(reg: Registration, cents: int, *, settled: datetime = NOW) -> PaymentRefund:
    return PaymentRefund.objects.create(
        registration=reg,
        amount_cents=cents,
        status=PaymentRefund.Status.SUCCEEDED,
        share_decision=TAKE_BACK,
        settled_at=settled,
    )


def describe_refunds_after_both_parts_were_sent() -> None:
    def it_reverses_each_part_in_the_same_proportion() -> None:
        reg, first, second = _both_sent()
        refund = _refund(reg, 5000)
        with _Reversals() as fake:
            payouts.take_back(refund.pk, NOW)
        assert [(c["transfer_id"], c["amount_cents"], c["payout_pk"]) for c in fake.created] == [
            (first.stripe_transfer_id, 1750, first.pk),
            (second.stripe_transfer_id, 1750, second.pk),
        ]
        refund.refresh_from_db()
        assert (refund.share_reversed_cents, refund.stripe_transfer_reversal_id) == (3500, f"trr_{first.pk}")
        assert list(ShareReversal.objects.values_list("payout_id", "amount_cents")) == [
            (first.pk, 1750),
            (second.pk, 1750),
        ]
        for row in (first, second):
            row.refresh_from_db()
            assert (row.reversed_cents, row.status) == (1750, Payout.Status.TAKEN_BACK)

    def it_reverses_only_the_other_part_on_a_retry_after_one_landed() -> None:
        reg, first, second = _both_sent()
        refund = _refund(reg, 5000)
        with _Reversals([None, stripe.APIConnectionError("timeout")]):
            payouts.take_back(refund.pk, NOW)
        refund.refresh_from_db()
        assert (refund.share_reversed_cents, refund.stripe_transfer_reversal_id) == (1750, "")
        with _Reversals() as fake:
            payouts.take_back(refund.pk, NOW)
        assert [c["payout_pk"] for c in fake.created] == [second.pk]
        refund.refresh_from_db()
        assert refund.share_reversed_cents == 3500
        assert ShareReversal.objects.filter(refund=refund).count() == 2

    def it_alerts_naming_the_part_stripe_refused() -> None:
        reg, first, second = _both_sent()
        refund = _refund(reg, 5000, settled=NOW - timedelta(days=4))
        with (
            _Reversals([None, stripe.InvalidRequestError("No such transfer", param=None)]),
            patch("billing.notifications.notify_admins_reversal_failed") as alert,
        ):
            payouts.take_back(refund.pk, NOW)
        refund.refresh_from_db()
        assert refund.share_reversal_error == "No such transfer"
        assert alert.call_args.args[2] == second
        assert ShareReversal.objects.get().payout == first

    def it_alerts_on_the_part_stripe_has_not_answered_for_three_days() -> None:
        reg, first, _second = _both_sent()
        refund = _refund(reg, 5000, settled=NOW - timedelta(days=4))
        Payout.objects.filter(registration=reg).update(sent_at=NOW - timedelta(days=5))
        with (
            _Reversals([stripe.APIConnectionError("timeout")]),
            patch("billing.notifications.notify_admins_reversal_failed") as alert,
        ):
            payouts.take_back(refund.pk, NOW)
        assert alert.call_args.args[2] == first
        assert not ShareReversal.objects.exists()

    def it_takes_a_refunded_cent_only_from_the_part_that_loses_it() -> None:
        # $70.00 split 3500/3500; refunding one cent leaves $69.99, split 3500/3499.
        reg, first, second = _both_sent()
        refund = _refund(reg, 1)
        with _Reversals() as fake:
            payouts.take_back(refund.pk, NOW)
        assert [(c["payout_pk"], c["amount_cents"]) for c in fake.created] == [(second.pk, 1)]
        reversal = ShareReversal.objects.get()
        assert str(reversal) == f"$0.01 taken back from payout {second.pk} for refund {refund.pk}"
        first.refresh_from_db()
        assert (first.reversed_cents, first.status) == (0, Payout.Status.SENT)

    def it_skips_a_part_whose_send_changed_before_the_lock() -> None:
        reg, first, second = _both_sent()
        refund = _refund(reg, 5000)
        stale = Payout.objects.get(pk=first.pk)
        Payout.objects.filter(pk=first.pk).update(status=Payout.Status.NOTHING_DUE)
        with patch("billing.payouts.sent_payouts_for", return_value=[stale, second]), _Reversals() as fake:
            payouts.take_back(refund.pk, NOW)
        assert [c["payout_pk"] for c in fake.created] == [second.pk]

    def it_reverses_a_part_that_lands_after_the_take_back_closed() -> None:
        # Bo's send was waiting on a retry with its amount pinned when the refund took Ada's part back.
        reg, first, second = _both_sent()
        Payout.objects.filter(pk=second.pk).update(
            status=Payout.Status.PENDING, stripe_transfer_id="", sent_at=None, attempted_at=NOW
        )
        refund = _refund(reg, 5000)
        with _Reversals() as fake:
            payouts.take_back(refund.pk, NOW)
        assert [c["payout_pk"] for c in fake.created] == [first.pk]
        refund.refresh_from_db()
        assert refund.stripe_transfer_reversal_id == f"trr_{first.pk}"
        Payout.objects.get(pk=second.pk).mark_sent(f"tr_{second.payee_id}")
        refund.refresh_from_db()
        assert refund.stripe_transfer_reversal_id == ""  # reopened for the send run
        with _Reversals() as fake:
            payouts.take_back(refund.pk, NOW)
        assert [(c["payout_pk"], c["amount_cents"]) for c in fake.created] == [(second.pk, 1750)]
        refund.refresh_from_db()
        assert (refund.share_reversed_cents, refund.stripe_transfer_reversal_id) == (3500, f"trr_{first.pk}")
        kept = [row.amount_cents - row.reversed_cents for row in reg.payouts.order_by("pk")]
        assert kept == [1750, 1750]
        assert sum(kept) == ShareSource().for_payout(first) + ShareSource().for_payout(second)

    def it_says_which_part_came_back_when_stripe_refused_the_other() -> None:
        reg, _first, _second = _both_sent()
        refund = _refund(reg, 5000)
        with (
            _Reversals([None, stripe.InvalidRequestError("No such transfer", param=None)]),
            patch("billing.notifications.notify_admins_reversal_failed"),
        ):
            payouts.take_back(refund.pk, NOW)
        note = _line(build_reconciliation(window=OCTOBER, adjustments={}), reg).note
        assert note.endswith(
            "Taken back from the sent shares: Ada Split's part ($17.50); Stripe refused to take back the rest "
            "(No such transfer), so that payee kept it and Past Lives covered that part"
        )

    def it_waits_three_days_from_a_late_part_s_send_before_alerting() -> None:
        reg, first, _second = _both_sent()
        refund = _refund(reg, 5000, settled=NOW - timedelta(days=10))
        Payout.objects.filter(pk=first.pk).update(sent_at=NOW - timedelta(days=1))
        with (
            _Reversals([stripe.APIConnectionError("timeout")]),
            patch("billing.notifications.notify_admins_reversal_failed") as alert,
        ):
            payouts.take_back(refund.pk, NOW)
        assert not alert.called
        Payout.objects.filter(pk=first.pk).update(sent_at=NOW - timedelta(days=4))
        with (
            _Reversals([stripe.APIConnectionError("timeout")]),
            patch("billing.notifications.notify_admins_reversal_failed") as alert,
        ):
            payouts.take_back(refund.pk, NOW)
        assert alert.call_args.args[2].pk == first.pk

    def it_asks_once_naming_both_instructors_and_takes_both_back(
        client: Client, admin: User, django_capture_on_commit_callbacks: Any
    ) -> None:
        reg, _first, _second = _both_sent()
        form = client.get(reverse("classes:admin_registration_refund_form", args=[reg.pk])).content.decode()
        assert "The shares of Ada Split and Bo Split were already sent ($70.00 in all)" in form
        assert "Take it back from Ada Split and Bo Split." in form
        with _Reversals() as fake, django_capture_on_commit_callbacks(execute=True):
            response = client.post(
                reverse("classes:admin_registration_refund", args=[reg.pk]),
                {"amount": "100.00", "reason": "", "share_decision": "take_back"},
            )
        assert response.status_code == 204
        assert [c["amount_cents"] for c in fake.created] == [3500, 3500]
        assert PaymentRefund.objects.get().share_reversed_cents == 7000


def describe_the_registrations_export() -> None:
    def it_names_each_instructor_in_the_payout_cell() -> None:
        reg = _paid(_class(_member("Ada Split"), _member("Bo Split")))
        response = stream_registrations_query_csv(Registration.objects.filter(pk=reg.pk), filename_stem="regs")
        body = b"".join(response.streaming_content).decode()  # type: ignore[arg-type]
        assert "Ada Split: Owed now, fell due 2026-10-17; Bo Split: Owed now, fell due 2026-10-17" in body
