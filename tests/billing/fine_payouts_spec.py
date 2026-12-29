"""BDD specs for the payouts of a fine's labor and parts (#1676, part 3): one share per payee, due 48 hours after the fine
is paid, never more than the fine keeps, and nothing about the fine on the payee's own page."""

from __future__ import annotations

import importlib
import random
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import Client
from django.utils import timezone

from billing import fines, payouts, refunds
from billing.exceptions import RefundError
from billing.models import (
    BillingSettings,
    Fine,
    PaymentRefund,
    Payout,
    PayoutAccount,
    ReconciliationSnapshot,
    ShareReversal,
    TourCredit,
)
from billing.notifications import _payout_item
from billing.payments_panel import PanelWindow
from billing.payouts import ShareNotOwedError, mark_paid_by_hand, payee_earnings, run_payouts, undo_paid_by_hand
from billing.reconciliation import RecipientKind, build_reconciliation
from billing.spec.financials import give_financials
from membership.models import AdminCapability, Guild, Member
from tests.billing.factories import FineFactory
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fines_spec import _executor, _person
from tests.billing.payout_fakes import sent_transfer
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db

D = Decimal
DAY = timedelta(days=1)
Status = Payout.Status
Decision = PaymentRefund.ShareDecision


class Transfers(FakeStripe):
    """Stripe's transfers and their reversals too: what each send and take back asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[dict[str, Any]] = []
        self.charges: list[str] = []
        self.taken: list[tuple[str, int]] = []
        self.send_error: Exception | None = None
        self.take_error: Exception | None = None

    def transfer(self, **asked: Any) -> str:
        self.sent.append(asked)
        if self.send_error is not None:
            raise self.send_error
        return f"tr_{asked['amount_cents']}"

    def charge(self, *, payment_intent_id: str) -> str:
        self.charges.append(payment_intent_id)
        return "ch_fine"

    def take(self, *, transfer_id: str, amount_cents: int, **_asked: Any) -> str:
        if self.take_error is not None:
            raise self.take_error
        self.taken.append((transfer_id, amount_cents))
        return f"trr_{len(self.taken)}"

    @property
    def sent_cents(self) -> list[int]:
        return sorted(asked["amount_cents"] for asked in self.sent)


@pytest.fixture(autouse=True)
def bank() -> Iterator[Transfers]:
    bank = Transfers()
    with (
        bank.patched(),
        patch.multiple(
            "billing.stripe_utils",
            find_payout_transfers=lambda **_asked: [],
            charge_for_payment_intent=bank.charge,
            create_transfer=bank.transfer,
            find_transfer_reversal=lambda **_asked: None,
            reverse_transfer=bank.take,
        ),
    ):
        yield bank


@pytest.fixture(autouse=True)
def payouts_on() -> None:
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.update(payouts_on_since=timezone.now() - 90 * DAY)


@pytest.fixture
def wood() -> Guild:
    return GuildFactory(name="Wood")


@pytest.fixture
def executor() -> Member:
    return _executor()


def _payee(name: str, *, connected: bool = True) -> Member:
    member = _person(name)
    if connected:
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=timezone.now() - 80 * DAY,
        )
    return member


def _fine(guild: Guild, *, paid: timedelta | None = 3 * DAY, **fields: Any) -> Fine:
    """A standing, invoiced fine, by default $170: $100 of Pip's parts and 20% on them, and an hour of Wendy's labor.

    ``paid`` is how long ago it was paid; None leaves it unpaid.
    """
    values = {"tier": Fine.Tier.DAMAGE, "parts_cost": D(100), "labor_hours": D(1), **fields}
    values.setdefault("parts_payee", _payee("Pip Parts"))
    values.setdefault("labor_payee", _payee("Wendy Worker"))
    fine = fines.save_draft(FineFactory(member=_person("Quinn Ellery"), guild=guild, **values))
    now = timezone.now()
    sent = now - (paid or DAY) - 3 * DAY
    stamps: dict[str, Any] = {}
    if paid is not None:
        cents = int(fine.amount * 100)
        stamps = {"paid_at": now - paid, "paid_cents": cents, "stripe_payment_id": f"pi_fine_{fine.pk}"}
    Fine.objects.filter(pk=fine.pk).update(
        status=Fine.Status.SENT,
        sent_at=sent,
        contest_deadline=sent + 2 * DAY,
        original_amount=fine.amount,
        invoiced_at=sent + 2 * DAY,
        **stamps,
    )
    mail.outbox.clear()
    return Fine.objects.get(pk=fine.pk)


def _change(fine: Fine, by: Member, amount: str | None = None) -> Fine:
    """Void it, or reduce it to ``amount``."""
    return fines.decide(
        fine,
        by=by,
        decision="void" if amount is None else "reduce",
        note="Shared.",
        amount=None if amount is None else D(amount),
    )


def _recorded() -> dict[str, tuple[int, str]]:
    return {row.payee.full_legal_name: (row.amount_cents, row.status) for row in Payout.objects.select_related("payee")}


def _held() -> dict[str, int]:
    """What each payee was sent and still holds."""
    return {row.payee.full_legal_name: row.amount_cents - row.reversed_cents for row in Payout.objects.all()}


def _window(back: int = 40) -> PanelWindow:
    today = timezone.localdate()
    return PanelWindow(start=today - back * DAY, end=today)


def _states(fine: Fine, window: PanelWindow | None = None) -> dict[str, str]:
    result = build_reconciliation(window=window or _window())
    line = next(line for line in [*result.lines, *result.due_earlier_lines] if line.source_pk == fine.pk)
    return {line.labels[key]: state.state.value for key, state in line.payouts.items()}


def _as(member: Member) -> Client:
    client = Client()
    client.force_login(member.user)
    return client


def _holder() -> Client:
    member = _person("Hol Der", admin=True)
    give_financials(member.user)
    return _as(member)


def describe_when_a_fine_is_paid():
    def it_sends_the_labor_and_the_parts_to_whoever_they_belong_to(wood, bank):
        fine = _fine(wood)
        run = run_payouts()
        assert (run.created, run.sent) == (2, 2)
        assert _recorded() == {"Pip Parts": (10000, "sent"), "Wendy Worker": (3500, "sent")}
        for payout in Payout.objects.all():
            assert (payout.source, payout.source_kind, payout.paid_on) == (fine, "fine", fine.paid_at)
            assert payout.due_at == fine.paid_at + 2 * DAY
            [asked] = [asked for asked in bank.sent if asked["amount_cents"] == payout.amount_cents]
            assert asked == {
                "amount_cents": payout.amount_cents,
                "destination": f"acct_{payout.payee_id}",
                "source_transaction": "ch_fine",
                "idempotency_key": f"payout-{payout.pk}-a1",
                "metadata": {"payout_pk": str(payout.pk)},
            }
        assert set(bank.charges) == {fine.stripe_payment_id}

    def it_sends_once_however_often_the_job_runs(wood, bank):
        _fine(wood)
        run_payouts()
        run = run_payouts(timezone.now() + 5 * DAY)
        assert (run.created, run.sent, len(bank.sent)) == (0, 0, 2)

    def it_sends_one_payout_to_someone_who_did_both(wood, bank):
        both = _payee("Bo Th")
        _fine(
            wood,
            tier=Fine.Tier.NAMED,
            named_fine="sawstop",
            parts_cost=None,
            labor_hours=None,
            parts_payee=both,
            labor_payee=both,
        )
        run_payouts()
        assert bank.sent_cents == [20000] and _recorded() == {"Bo Th": (20000, "sent")}

    def it_pays_the_sawstop_replacer_25_dollars(wood, bank):
        _fine(wood, tier=Fine.Tier.NAMED, named_fine="sawstop", parts_cost=None, labor_hours=None)
        run_payouts()
        assert _recorded() == {"Pip Parts": (17500, "sent"), "Wendy Worker": (2500, "sent")}

    def it_is_due_exactly_48_hours_after_it_is_paid(wood):
        fine = _fine(wood, paid=DAY)
        assert fine.paid_at is not None
        assert run_payouts(fine.paid_at + 2 * DAY - timedelta(microseconds=1)).created == 0
        assert run_payouts(fine.paid_at + 2 * DAY).sent == 2

    def it_pays_nobody_on_a_fine_that_names_no_member(wood, bank):
        fine = fines.save_draft(FineFactory(guild=wood, member=_person("Quinn Ellery")), nuisance_amount=D(20))
        at = timezone.now() - 9 * DAY
        Fine.objects.filter(pk=fine.pk).update(
            status="sent",
            sent_at=at,
            contest_deadline=at,
            original_amount=20,
            invoiced_at=at,
            paid_at=at,
            paid_cents=2000,
            stripe_payment_id="pi_plain",
        )
        assert run_payouts().created == 0 and not bank.sent

    def it_keeps_one_row_per_payee_and_one_source_per_row(wood):
        fine = _fine(wood)
        run_payouts()
        payout = Payout.objects.first()
        assert payout is not None
        fields = {"payee": payout.payee, "amount_cents": 1, "due_at": payout.due_at}
        for source in ({"fine": fine}, {}):
            with pytest.raises(IntegrityError), transaction.atomic():
                Payout.objects.create(**source, **fields)


def describe_a_fine_nobody_is_paid_for():
    def it_pays_nothing_before_the_fine_is_paid(wood, bank):
        fine = _fine(wood, paid=None)
        assert run_payouts(timezone.now() + 30 * DAY).created == 0
        assert not payouts.has_earning(fine.labor_payee)

    def it_pays_nothing_on_a_voided_one(wood, executor, bank):
        fine = _fine(wood)
        _change(fine, executor)
        run_payouts()
        assert not Payout.objects.exists() and not bank.sent
        assert payee_earnings(fine.labor_payee).rows == []

    def it_pays_nothing_on_a_cancelled_one(wood, bank):
        fine = _fine(wood, paid=None)
        Fine.objects.update(
            status="cancelled", invoiced_at=None, cancelled_at=fine.sent_at, cancelled_by=fine.issued_by
        )
        assert run_payouts(timezone.now() + 30 * DAY).created == 0 and not bank.sent


def describe_a_change_before_the_share_is_sent():
    def it_pays_only_what_stands_after_a_reduction(wood, executor, bank):
        _change(_fine(wood), executor, "85")
        run_payouts()
        assert _recorded() == {"Pip Parts": (5000, "sent"), "Wendy Worker": (1750, "sent")}

    @pytest.mark.parametrize("refund", ["failed", "pending"])
    @pytest.mark.parametrize(("amount", "sent"), [("85", [1750, 5000]), (None, [])])
    def it_never_sends_more_than_the_fine_kept_while_its_refund_waits(wood, executor, bank, refund, amount, sent):
        fine = _fine(wood)
        bank.refusing = refund == "failed"
        answer = {"id": "re_slow", "status": "pending", "amount": 0}
        with patch("billing.stripe_utils.create_refund", side_effect=bank.refund if bank.refusing else None) as ask:
            ask.return_value = answer
            _change(fine, executor, amount)
        assert PaymentRefund.objects.get().status == refund
        run_payouts()
        assert bank.sent_cents == sent

    def it_reads_the_fine_again_for_a_share_already_recorded(wood, executor, bank):
        """A snapshot records a share before it falls due, and a refused transfer waits a day for its retry."""
        fine = _fine(wood, paid=DAY)
        ReconciliationSnapshot.take(
            period_start=timezone.localdate(fine.paid_at), period_end=timezone.localdate(fine.paid_at)
        )
        assert {row.status for row in Payout.objects.all()} == {"pending"}
        _change(fine, executor, "85")
        run_payouts(timezone.now() + DAY)
        assert bank.sent_cents == [1750, 5000]

    def it_owes_nothing_on_a_refused_transfer_once_voided(wood, executor, bank):
        fine = _fine(wood)
        bank.send_error = stripe.InvalidRequestError("No balance.", None)
        run_payouts()
        assert set(_states(fine).values()) == {"retrying"}
        _change(fine, executor)
        run_payouts(timezone.now() + 2 * DAY)
        assert {row.status for row in Payout.objects.all()} == {"nothing_due"} and len(bank.sent) == 2

    def it_locks_the_shares_before_it_refunds(wood, executor):
        """The send job skips a locked share, so none goes out at the old amount while Stripe is asked."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        fine = _fine(wood)
        with CaptureQueriesContext(connection) as queries:
            _change(fine, executor)
        asked = [query["sql"] for query in queries]
        first_payouts = next(i for i, sql in enumerate(asked) if 'FROM "billing_payout"' in sql)
        refund = next(i for i, sql in enumerate(asked) if sql.startswith('INSERT INTO "billing_paymentrefund"'))
        assert first_payouts < refund


def _line(fine: Fine) -> Any:
    """The fine's Reconciliation line, after checking that everything on the page adds up."""
    result = build_reconciliation(window=_window())
    assert result.audit_report().ties
    [line] = [line for line in result.lines if line.source_pk == fine.pk]
    assert sum(line.shares.values()) == line.net_cents
    return line


def _shares(fine: Fine) -> dict[str, int]:
    line = _line(fine)
    return {line.labels[key]: cents for key, cents in line.shares.items()}


def describe_a_change_after_someone_was_paid():
    """They keep it, whatever the fine comes to later: Past Lives covers it, and nobody is asked (Felix, 2026-12-29)."""

    @pytest.fixture(autouse=True)
    def on_commit_runs_now(django_capture_on_commit_callbacks, bank) -> Iterator[None]:
        """Anything a refund leaves for after its commit has run by the end, and Stripe was asked for nothing back."""
        with django_capture_on_commit_callbacks(execute=True):
            yield
        run_payouts(timezone.now() + 2 * DAY)
        assert not bank.taken and not ShareReversal.objects.exists()

    KEPT = {"Pip Parts": 10000, "Wendy Worker": 3500}

    def it_leaves_a_void_to_past_lives(wood, executor, bank):
        fine = _fine(wood)
        run_payouts()
        _change(fine, executor)
        assert _held() == KEPT and bank.refunds == [(fine.stripe_payment_id, 17000)]
        assert _shares(fine) == {**KEPT, "Wood": 0, "Past Lives": -13500}
        line = _line(fine)
        assert line.payee_kept_share
        assert line.note == (
            "Pip Parts was already paid $100.00 and keeps it; Wendy Worker was already paid $35.00 and keeps it; "
            "Past Lives covered $135.00 of it"
        )
        assert set(_states(fine).values()) == {"sent"}
        assert PaymentRefund.objects.get().share_decision == Decision.PL_COVERS

    def it_covers_only_the_part_each_reduction_took(wood, executor, bank):
        fine = _fine(wood)
        run_payouts()
        for amount, guild, past_lives in (("85", 1175, -6175), ("17", 235, -12035)):
            _change(Fine.objects.get(), executor, amount)
            assert _shares(fine) == {**KEPT, "Wood": guild, "Past Lives": past_lives}
        assert "Past Lives covered $121.50 of it" in _line(fine).note

    def it_follows_a_reduction_refused_then_sent_retried_and_voided(wood, executor, bank):
        fine = _fine(wood)
        bank.refusing = True
        _change(fine, executor, "85")
        run_payouts()
        paid = {"Pip Parts": 5000, "Wendy Worker": 1750}
        assert _held() == paid
        assert _shares(fine) == {**paid, "Wood": 1175, "Past Lives": 9075}  # its $5.75, and the $85 still owed back
        assert not _line(fine).payee_kept_share
        bank.refusing = False
        refunds.retry_refund(PaymentRefund.objects.get())
        assert _shares(fine) == {**paid, "Wood": 1175, "Past Lives": 575}
        _change(Fine.objects.get(), executor)
        assert _held() == paid and _shares(fine) == {**paid, "Wood": 0, "Past Lives": -6750}

    @pytest.mark.parametrize("settles", ["before", "after"])
    def it_reads_the_same_whenever_a_pending_refund_settles(wood, executor, bank, settles):
        fine = _fine(wood)
        run_payouts()
        with patch("billing.stripe_utils.create_refund", return_value={"id": "re_slow", "status": "pending"}):
            _change(fine, executor, "85")
        if settles == "after":
            line = _line(fine)
            assert _shares(fine) == {**KEPT, "Wood": 1175, "Past Lives": 2325}
            assert line.payee_kept_share and "Past Lives covered $67.50 of it" in line.note
            assert "Past Lives holds $85.00 until its refund goes back" in line.note
        refunds.apply_refund_update(PaymentRefund.objects.get(), stripe_status="succeeded")
        assert _held() == KEPT and _shares(fine) == {**KEPT, "Wood": 1175, "Past Lives": -6175}

    def it_sends_the_new_share_to_whoever_was_not_paid_yet(wood, executor, bank):
        fine = _fine(wood, labor_payee=_payee("Handy Hal", connected=False))
        run_payouts()
        _change(fine, executor, "85")
        assert _shares(fine) == {"Pip Parts": 10000, "Handy Hal": 1750, "Wood": 1175, "Past Lives": -4425}
        assert _states(fine) == {"Pip Parts": "sent", "Handy Hal": "by_hand"}
        _change(Fine.objects.get(), executor)
        assert _shares(fine) == {"Pip Parts": 10000, "Handy Hal": 0, "Wood": 0, "Past Lives": -10000}
        assert _states(fine) == {"Pip Parts": "sent"}

    def it_counts_a_dashboard_refund_made_before_the_share_was_sent(wood, executor, bank):
        fine = _fine(wood)
        refunds.reconcile_dashboard_refund(fine, stripe_refund_id="re_d", amount_cents=8500, stripe_status="succeeded")
        assert PaymentRefund.objects.get().share_decision == Decision.PL_COVERS
        run_payouts()
        paid = {"Pip Parts": 5000, "Wendy Worker": 1750}
        assert _held() == paid and not _line(fine).payee_kept_share  # nobody kept more than their part
        _change(Fine.objects.get(), executor)
        assert _held() == paid and _shares(fine) == {**paid, "Wood": 0, "Past Lives": -6750}

    def it_says_so_for_a_dashboard_refund_made_after(wood, bank):
        fine = _fine(wood)
        run_payouts()
        refunds.reconcile_dashboard_refund(fine, stripe_refund_id="re_d", amount_cents=1700, stripe_status="succeeded")
        assert PaymentRefund.objects.get().share_decision == Decision.PL_COVERS
        assert _shares(fine) == {**KEPT, "Wood": 2115, "Past Lives": -315}
        assert build_reconciliation(window=_window()).kept_share_count == 1
        assert "Past Lives covered $13.50 of it" in _line(fine).note

    def it_finds_a_refund_that_timed_out_but_landed(wood, executor, bank):
        fine = _fine(wood)
        run_payouts()
        bank.timing_out = True
        _change(fine, executor, "85")
        bank.timing_out = False
        with pytest.raises(RefundError):  # Retry finds it at Stripe, so there is nothing left to send
            refunds.retry_refund(PaymentRefund.objects.get(status="failed"))
        assert {row.share_decision for row in PaymentRefund.objects.all()} == {Decision.PL_COVERS}
        assert len(bank.refunds) == 1 and _shares(fine) == {**KEPT, "Wood": 1175, "Past Lives": -6175}

    def it_covers_a_transfer_that_was_on_its_way_when_the_fine_changed(wood, executor, bank):
        """The answers were lost, but the transfers went: they are found at what Stripe sent."""
        fine = _fine(wood)
        bank.send_error = stripe.APIConnectionError("Timed out.")
        run_payouts()
        _change(fine, executor, "85")
        bank.send_error = None
        went = {asked["metadata"]["payout_pk"]: asked["amount_cents"] for asked in bank.sent}

        def _find(*, payout_pk: int, **_asked: Any) -> list[Any]:
            return [sent_transfer("tr_went", went[str(payout_pk)])]

        with patch("billing.stripe_utils.find_payout_transfers", side_effect=_find):
            run_payouts()
        assert len(bank.sent) == len(went)
        assert _held() == KEPT and _shares(fine) == {**KEPT, "Wood": 1175, "Past Lives": -6175}

    def it_keeps_a_share_paid_by_hand_on_the_books(wood, executor, bank):
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, labor_payee=hal, parts_payee=hal)
        run_payouts()
        mark_paid_by_hand([("fine", fine.pk, hal.pk)], by=None)
        _change(fine, executor)
        assert _shares(fine) == {"Handy Hal": 13500, "Wood": 0, "Past Lives": -13500}
        assert _states(fine) == {"Handy Hal": "paid_by_hand"}
        [row] = _rows()
        assert row.paid_by_hand_cents == 13500 and "Past Lives covered $135.00 of it" in _line(fine).note
        [earned] = payee_earnings(hal).rows
        assert earned.amount_cents == 13500
        undo_paid_by_hand("fine", fine.pk, hal.pk)  # it was never handed over after all, so nothing is owed on a void
        assert _shares(fine) == {"Handy Hal": 0, "Wood": 0, "Past Lives": 0}

    def it_freezes_what_was_paid_and_what_past_lives_covered(wood, executor, bank):
        fine = _fine(wood)
        run_payouts()
        _change(fine, executor)
        window = _window()
        snapshot = ReconciliationSnapshot.take(period_start=window.start, period_end=window.end - DAY)
        rows = {row["label"]: row["total_cents"] for group in snapshot.results["groups"] for row in group["rows"]}
        assert rows == {**KEPT, "Past Lives": -13500}

    def it_shows_them_what_they_got(wood, executor, bank):
        fine = _fine(wood)
        run_payouts()
        _change(fine, executor)
        [row] = payee_earnings(fine.labor_payee).rows
        assert (row.item, row.state, row.amount_cents) == ("Labor", "sent", 3500)

    def it_asks_the_decider_nothing(wood, executor, bank):
        executor.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        fine, client = _fine(wood), _as(executor)
        run_payouts()
        page = client.get(f"/fines/{fine.pk}/").content.decode()
        assert "data-fine-decide" in page and "share_decision" not in page and "taken back" not in page
        posted = {"decision": "void", "note": "Not theirs.", "share_decision": "take_back"}
        client.post(f"/fines/{fine.pk}/decide/", posted)
        assert PaymentRefund.objects.get().share_decision == Decision.PL_COVERS and _held() == KEPT

    @pytest.mark.parametrize("seed", range(6))
    def it_holds_in_any_order(wood, executor, bank, seed):
        """Changes, refunds that go, wait, are refused or time out, and payouts, in a random order."""
        pick = random.Random(seed)
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, labor_payee=hal, parts_cost=D("33.33"), labor_hours=D("1.37"))
        paid: dict[int, int] = {}
        dashboard = 0

        def _refund(**asked: Any) -> dict[str, Any]:
            how = pick.choice(["went", "refused", "timed out", "pending"])
            if how == "pending":
                return {"id": f"re_wait_{pick.random()}", "status": "pending", "amount": asked["amount_cents"]}
            bank.refusing, bank.timing_out = how == "refused", how == "timed out"
            try:
                return bank.refund(**asked)
            finally:
                bank.refusing = bank.timing_out = False

        for _ in range(12):
            now = Fine.objects.get()
            move = pick.choice(["reduce", "reduce", "void", "pay", "by hand", "retry", "dashboard", "settle"])
            waiting = now.refunds.filter(status="pending").first()
            with patch("billing.stripe_utils.create_refund", side_effect=_refund):
                try:
                    if move == "reduce":
                        _change(now, executor, f"{pick.randint(100, max(101, now.owed_cents - 1)) / 100:.2f}")
                    elif move == "void" and pick.random() < 0.3:
                        _change(now, executor)
                    elif move == "pay":
                        run_payouts()
                    elif move == "by hand":
                        mark_paid_by_hand([("fine", now.pk, hal.pk)], by=None)
                    elif move == "retry" and now.failed_refunds:
                        refunds.retry_refund(now.failed_refunds[0].refund)
                    elif (
                        move == "dashboard" and now.refundable_cents > 1000 and not dashboard and not now.refunds.all()
                    ):
                        dashboard = 500
                        refunds.reconcile_dashboard_refund(
                            now, stripe_refund_id="re_dash", amount_cents=500, stripe_status="succeeded"
                        )
                    elif move == "settle" and waiting is not None:
                        refunds.apply_refund_update(waiting, stripe_status=pick.choice(["succeeded", "failed"]))
                except (fines.FineError, RefundError, ShareNotOwedError):
                    pass
            for row in Payout.objects.all():
                if row.status == "sent" or row.is_paid_by_hand:
                    assert paid.setdefault(row.payee_id, row.amount_cents) == row.amount_cents
            line = _line(fine)
            now = Fine.objects.get()
            assert {key[1]: line.shares[key] for key in line.shares if key[1] in paid} == paid
            unpaid = sum(cents for key, cents in line.shares.items() if key[0] == "fine_payee" and key[1] not in paid)
            assert unpaid <= now.owed_cents


def describe_a_share_stripe_does_not_send():
    def it_is_owed_by_hand_marked_paid_and_put_back(wood, bank):
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, labor_payee=hal, parts_payee=hal)
        run_payouts()
        row = Payout.objects.get()
        assert (row.status, row.owed_reason, row.amount_cents) == ("owed_manually", "not_connected", 13500)
        assert not bank.sent and _states(fine) == {"Handy Hal": "by_hand"}
        client = _holder()
        url = f"/billing/admin/reconciliation/paid-by-hand/fine/{fine.pk}/"
        assert client.post(url, {"payee": hal.pk, "cents": 13500}).status_code == 204
        assert _states(fine) == {"Handy Hal": "paid_by_hand"}
        with pytest.raises(ShareNotOwedError):
            mark_paid_by_hand([("fine", fine.pk, hal.pk)], by=None)
        run_payouts(timezone.now() + 5 * DAY)
        assert not bank.sent
        assert client.post(f"{url}undo/", {"payee": hal.pk}).status_code == 204
        assert _states(fine) == {"Handy Hal": "by_hand"}

    def it_records_what_is_owed_when_it_is_marked_again_after_a_reduction(wood, executor):
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, labor_payee=hal, parts_payee=hal)
        share = ("fine", fine.pk, hal.pk)
        run_payouts()
        mark_paid_by_hand([share], by=None)
        _change(fine, executor, "85")
        assert Payout.objects.get().amount_cents == 13500  # what was handed over then stays on record
        undo_paid_by_hand(*share)
        mark_paid_by_hand([share], by=None)
        assert Payout.objects.get().amount_cents == 6750

    def it_records_both_payees_when_one_is_marked_before_the_job_saw_it(wood, bank):
        fine = _fine(wood, labor_payee=_payee("Handy Hal", connected=False))
        mark_paid_by_hand([("fine", fine.pk, fine.labor_payee_id)], by=None)
        assert _recorded() == {"Handy Hal": (3500, "owed_manually"), "Pip Parts": (10000, "pending")}
        run_payouts()
        assert bank.sent_cents == [10000]
        undo_paid_by_hand("fine", fine.pk, fine.labor_payee_id)
        run_payouts()
        assert bank.sent_cents == [10000]

    def it_waits_while_payouts_are_off(wood, bank):
        BillingSettings.objects.update(connect_enabled=False)
        fine = _fine(wood)
        assert run_payouts().created == 0
        assert set(_states(fine).values()) == {"by_hand"}
        assert "Paid by hand" in {alloc.payout_badge.label for alloc in _rows()}

    def it_retries_a_refused_transfer_under_a_new_key(wood, bank):
        fine = _fine(wood, labor_payee=_payee("Pip Parts"))
        fine.splits.filter(reason="parts").update(member=fine.labor_payee)
        bank.send_error = stripe.InvalidRequestError("No balance.", None)
        run_payouts()
        bank.send_error = None
        run_payouts(timezone.now() + 2 * DAY)
        payout = Payout.objects.get()
        assert [asked["idempotency_key"] for asked in bank.sent] == [f"payout-{payout.pk}-a1", f"payout-{payout.pk}-a2"]
        assert payout.status == "sent"

    def it_names_the_work_and_the_guild_to_the_billing_administrators_and_the_payee(wood):
        hal = _payee("Handy Hal", connected=False)
        _fine(wood, labor_payee=hal, parts_payee=hal)
        run_payouts()
        assert _payout_item(Payout.objects.get()) == "Labor and parts, Wood"
        [invite] = mail.outbox
        assert invite.to == [hal.user.email]
        assert invite.subject == "Get paid a few days after your work or parts are paid for"
        assert "You earned $135.00 for Labor and parts, Wood." in invite.body
        for body in (invite.body, invite.alternatives[0][0]):
            assert "fine" not in body.lower().split() and "Quinn" not in body


def describe_fines_paid_before_payouts_covered_them():
    """Until now Reconciliation said the portal paid none of these, so someone may have paid one already."""

    def it_owes_by_hand_a_share_that_fell_due_before(wood, bank):
        _fine(wood, paid=9 * DAY)
        BillingSettings.objects.update(fine_payouts_since=timezone.now() - DAY)
        run_payouts()
        assert not bank.sent
        assert {(row.status, row.owed_reason) for row in Payout.objects.all()} == {("owed_manually", "not_connected")}
        assert not mail.outbox  # both are connected, so there is nothing to invite them to

    def it_sends_one_that_falls_due_after(wood, bank):
        _fine(wood, paid=3 * DAY)
        BillingSettings.objects.update(fine_payouts_since=timezone.now() - 2 * DAY)
        run_payouts()
        assert bank.sent_cents == [3500, 10000]

    def it_counts_once_when_a_snapshot_already_froze_the_day_it_fell_due(wood, bank):
        """The month was frozen while nothing paid fines out, so its shares are owed from the day after it."""
        fine = _fine(wood, paid=9 * DAY, labor_payee=_payee("Handy Hal", connected=False))
        frozen = PanelWindow(start=timezone.localdate(fine.paid_at), end=timezone.localdate() - 3 * DAY)
        ReconciliationSnapshot.take(period_start=frozen.start, period_end=frozen.end)
        Payout.objects.all().delete()  # as a snapshot taken before this left it
        run_payouts()
        later = PanelWindow(start=frozen.end + DAY, end=timezone.localdate())
        assert build_reconciliation(window=later).owed_now_total_cents == 3500
        assert build_reconciliation(window=frozen).owed_now_total_cents == 0
        assert bank.sent_cents == [10000]

    def it_stamps_only_the_settings_already_on_file():
        migration = importlib.import_module("billing.migrations.0054_fine_payouts").Migration
        [added, settled] = [op for op in migration.operations if getattr(op, "name", "") == "fine_payouts_since"]
        assert added.field.default is timezone.now and not settled.field.has_default()
        assert BillingSettings.load().fine_payouts_since is None


def _rows() -> list[Any]:
    return build_reconciliation(window=_window()).groups[RecipientKind.FINE_PAYEE]


def describe_reconciliation():
    def it_counts_each_share_by_its_state_and_ties(wood, bank):
        _fine(wood, paid=DAY)
        result = build_reconciliation(window=_window())
        assert (result.not_due_total_cents, result.stripe_total_cents) == (13500, 0)
        assert result.audit_report().ties
        run_payouts(timezone.now() + 2 * DAY)
        result = build_reconciliation(window=_window())
        assert (result.not_due_total_cents, result.stripe_total_cents, result.owed_now_total_cents) == (0, 13500, 0)
        assert result.audit_report().ties
        assert {alloc.payout_badge.label.split(" since")[0] for alloc in _rows()} == {"Automatic payouts on"}

    def it_owes_it_in_the_dates_it_fell_due_and_once(wood):
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, paid=10 * DAY, labor_payee=hal, parts_payee=hal)
        run_payouts()
        paid_on = timezone.localdate(fine.paid_at)
        before = PanelWindow(start=paid_on - DAY, end=paid_on)
        after = PanelWindow(start=paid_on + DAY, end=timezone.localdate() - DAY)
        assert build_reconciliation(window=before).owed_now_total_cents == 0
        result = build_reconciliation(window=after)
        assert (result.owed_now_total_cents, result.lines) == (13500, []) and len(result.due_earlier_lines) == 1
        ReconciliationSnapshot.take(period_start=after.start, period_end=after.end)
        assert Payout.objects.get().counted_owed_in is not None
        today = PanelWindow(start=timezone.localdate(), end=timezone.localdate())
        assert build_reconciliation(window=today).owed_now_total_cents == 0

    def it_freezes_a_share_paid_for_before_the_snapshots_dates_that_fell_due_in_them(wood):
        """No row was made for it yet, so the snapshot must find it by the day it fell due."""
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, paid=10 * DAY, labor_payee=hal, parts_payee=hal)
        start = timezone.localdate(fine.paid_at) + DAY
        snapshot = ReconciliationSnapshot.take(period_start=start, period_end=timezone.localdate() - DAY)
        row = Payout.objects.get()
        assert (row.fine_id, row.amount_cents, row.status) == (fine.pk, 13500, "owed_manually")
        assert row.counted_owed_in == snapshot

    def it_marks_a_whole_row_paid(wood):
        hal = _payee("Handy Hal", connected=False)
        fine = _fine(wood, labor_payee=hal, parts_payee=hal)
        window = _window()
        response = _holder().post(
            f"/billing/admin/reconciliation/paid-by-hand/row/fine_payee/{hal.pk}/",
            {
                "start": window.start.isoformat(),
                "end": window.end.isoformat(),
                "lines": f"fine:{fine.pk}",
                "cents": 13500,
            },
        )
        assert response.status_code == 204
        assert _states(fine) == {"Handy Hal": "paid_by_hand"}

    def it_lists_a_refused_transfer_as_needing_attention(wood, bank):
        _fine(wood)
        bank.send_error = stripe.InvalidRequestError("No balance.", None)
        run_payouts()
        page = _holder().get("/billing/admin/dashboard/?tab=reconciliation").content.decode()
        attention = page.split("data-payouts-attention")[1].split("</section>")[0]
        assert attention.count("Fine, Tier 3: Negligent damage, Wood") == 2


def describe_what_a_payee_sees():
    def it_shows_their_own_share_and_nothing_about_the_fine(wood, bank):
        fine = _fine(wood, description="Ran the planer over a nail.")
        run_payouts()
        client = _as(fine.labor_payee)
        page = client.get("/settings/?tab=payouts")
        [row] = page.context["payouts_tab"].earnings.rows
        assert (row.item, row.detail, row.amount_cents, row.state) == ("Labor", "Wood", 3500, "sent")
        assert row.payers == [""]
        card = page.content.decode().split("data-payouts-earnings")[1].split("</table>")[0]
        assert "$35.00" in card and "$100.00" not in card
        for secret in ("Quinn", "Ellery", "planer", "fine", "Fine", "Pip", "Tier"):
            assert secret not in card, secret
        assert client.get(f"/fines/{fine.pk}/").status_code == 404
        assert client.get("/billing/admin/dashboard/?tab=payments").status_code == 403

    @pytest.mark.parametrize(("payees", "words"), [("labor", "Labor"), ("parts", "Parts"), ("both", "Labor and parts")])
    def it_says_what_the_share_is_for(wood, payees, words):
        me = _payee("Me Myself")
        named = {"labor": ["labor_payee"], "parts": ["parts_payee"], "both": ["labor_payee", "parts_payee"]}[payees]
        _fine(wood, **dict.fromkeys(named, me))
        [row] = payee_earnings(me).rows
        assert (row.item, row.state) == (words, "upcoming")

    def it_opens_the_payouts_tab_for_someone_with_no_other_share(wood):
        fine = _fine(wood)
        assert fine.labor_payee is not None
        assert payouts.has_earning(fine.labor_payee) and not payouts.has_earning(fine.member)

    def it_says_when_a_share_is_sent_to_someone_with_only_labor_or_parts(wood):
        """And keeps the words about classes for anyone who teaches, runs orientations or earned another way."""

        def _lead(member: Member) -> str:
            page = _as(member).get("/settings/?tab=payouts").content.decode()
            return page.split('class="pl-payouts__lead">')[1].split("</p>")[0]

        usual = (
            "Your share is sent 48 hours after each class, orientation or reservation starts, "
            "and Stripe deposits it in your bank daily."
        )
        wendy, officer, guide = _payee("Wendy Worker"), _payee("Offi Cer"), _payee("Gui De")
        teacher = _payee("Tea Cher")
        Member.objects.filter(pk=teacher.pk).update(instructor_oriented_at=timezone.now())
        GuildStaffMembershipFactory(guild=wood, member=officer)
        TourCredit.objects.create(kind="tour", earner=guide, new_member=_person("New Bee"), matched_by="email")
        for member in (wendy, officer, guide, teacher):
            _fine(wood, labor_payee=member)
        assert _lead(wendy) == (
            "Your share is sent 48 hours after your work or parts are paid for, "
            "and Stripe deposits it in your bank daily."
        )
        assert [_lead(member) for member in (officer, guide, teacher)] == [usual] * 3

    def it_adds_an_officers_own_labor_to_their_reports_where_they_may_open_the_fine(wood):
        officer = _payee("Offi Cer")
        GuildStaffMembershipFactory(guild=wood, member=officer, role="treasurer")
        _fine(wood, labor_payee=officer)
        metal = GuildFactory(name="Metal")
        _fine(metal, labor_payee=officer)
        window = _window()
        query = f"start={window.start}&end={window.end}"
        result = _as(officer).get(f"/billing/admin/dashboard/?tab=reconciliation&{query}").context["reconciliation"]
        [line] = result.lines
        assert line.viewer_share_cents == 2350 + 3500
        [row] = result.groups[RecipientKind.FINE_PAYEE]
        assert (row.label, row.total_cents, row.transaction_count) == ("Offi Cer", 3500, 1)


def it_reads_the_same_number_of_queries_for_any_number_of_fines(wood):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    def _count() -> int:
        with CaptureQueriesContext(connection) as queries:
            build_reconciliation(window=_window(8))
            payee_earnings(me)
        return len(queries)

    me = _payee("Me Myself")
    _fine(wood, labor_payee=me)
    _fine(wood, labor_payee=me, paid=20 * DAY)
    run_payouts()
    _count()
    few = _count()
    for _ in range(3):
        _fine(wood, labor_payee=me)
        _fine(wood, labor_payee=me, paid=20 * DAY)
    run_payouts()
    assert _count() == few
