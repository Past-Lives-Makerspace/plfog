"""BDD specs for the payouts of a fine's labor and parts (#1676, part 3): one share per payee, due 48 hours after the fine
is paid, never more than the fine keeps, and nothing about the fine on the payee's own page."""

from __future__ import annotations

import importlib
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
            find_payout_transfer=lambda **_asked: None,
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


def _change(fine: Fine, by: Member, amount: str | None = None, *, share_decision: str = "") -> Fine:
    """Void it, or reduce it to ``amount``."""
    return fines.decide(
        fine,
        by=by,
        decision="void" if amount is None else "reduce",
        note="Shared.",
        amount=None if amount is None else D(amount),
        share_decision=share_decision,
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


def describe_a_change_after_the_share_was_sent():
    def it_takes_back_exactly_what_the_payees_no_longer_have_a_claim_to(
        wood, executor, bank, django_capture_on_commit_callbacks
    ):
        # $33.33 of parts and 1.37 hours: every line rounds, so a proportion of what was sent would be a cent out.
        fine = _fine(wood, parts_cost=D("33.33"), labor_hours=D("1.37"))
        run_payouts()
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, "40.01", share_decision=Decision.TAKE_BACK)
        owed = {
            split.member.full_legal_name: int(split.amount * 100) for split in fine.splits.filter(member__isnull=False)
        }
        assert _held() == owed
        with django_capture_on_commit_callbacks(execute=True):
            _change(Fine.objects.get(), executor, "7.77", share_decision=Decision.TAKE_BACK)
        assert _held() == {
            split.member.full_legal_name: int(split.amount * 100) for split in fine.splits.filter(member__isnull=False)
        }
        with django_capture_on_commit_callbacks(execute=True):
            _change(Fine.objects.get(), executor, share_decision=Decision.TAKE_BACK)
        assert set(_held().values()) == {0}
        assert {row.status for row in Payout.objects.all()} == {"taken_back"}
        assert ShareReversal.objects.count() == 6
        assert all(refund.stripe_transfer_reversal_id for refund in PaymentRefund.objects.all())

    def it_lets_the_payee_keep_it_when_past_lives_covers_it(wood, executor, bank, django_capture_on_commit_callbacks):
        fine = _fine(wood)
        run_payouts()
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, share_decision=Decision.PL_COVERS)
        assert not bank.taken and _held() == {"Pip Parts": 10000, "Wendy Worker": 3500}
        [line] = build_reconciliation(window=_window()).lines
        assert line.payee_kept_share and "an admin chose Past Lives covers it" in line.note

    def it_takes_back_only_its_own_part_after_one_past_lives_covered(
        wood, executor, bank, django_capture_on_commit_callbacks
    ):
        fine = _fine(wood)
        run_payouts()
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, "85", share_decision=Decision.PL_COVERS)
            _change(Fine.objects.get(), executor, share_decision=Decision.TAKE_BACK)
        assert _held() == {"Pip Parts": 5000, "Wendy Worker": 1750}

    def it_retries_a_take_back_stripe_did_not_answer_and_takes_each_refunds_own_part(
        wood, executor, bank, django_capture_on_commit_callbacks
    ):
        fine = _fine(wood)
        run_payouts()
        bank.take_error = stripe.APIConnectionError("Timed out.")
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, "85", share_decision=Decision.TAKE_BACK)
            _change(Fine.objects.get(), executor, share_decision=Decision.TAKE_BACK)
        assert _held() == {"Pip Parts": 10000, "Wendy Worker": 3500}
        bank.take_error = None
        first, second = PaymentRefund.objects.order_by("pk")
        payouts.take_back(first.pk)
        assert _held() == {"Pip Parts": 5000, "Wendy Worker": 1750}
        payouts.take_back(first.pk)
        run_payouts()
        assert _held() == {"Pip Parts": 0, "Wendy Worker": 0} and len(bank.taken) == 4

    def it_takes_back_only_when_the_refund_went(wood, executor, bank, django_capture_on_commit_callbacks):
        fine = _fine(wood)
        run_payouts()
        bank.refusing = True
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, share_decision=Decision.TAKE_BACK)
        assert not bank.taken
        bank.refusing = False
        with django_capture_on_commit_callbacks(execute=True):
            refunds.retry_refund(PaymentRefund.objects.get())
        assert sorted(cents for _transfer, cents in bank.taken) == [3500, 10000]

    def it_takes_back_nothing_for_a_later_refund_stripe_refused(
        wood, executor, bank, django_capture_on_commit_callbacks
    ):
        fine = _fine(wood)
        run_payouts()
        bank.take_error = stripe.APIConnectionError("Timed out.")
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, "85", share_decision=Decision.TAKE_BACK)
        bank.refusing = True
        with django_capture_on_commit_callbacks(execute=True):
            _change(Fine.objects.get(), executor, share_decision=Decision.TAKE_BACK)
        bank.take_error = None
        run_payouts()
        assert _held() == {"Pip Parts": 5000, "Wendy Worker": 1750}

    def it_flags_a_refund_nobody_was_asked_about(wood, bank):
        fine = _fine(wood)
        run_payouts()
        refunds.reconcile_dashboard_refund(fine, stripe_refund_id="re_d", amount_cents=1700, stripe_status="succeeded")
        assert PaymentRefund.objects.get().share_decision == Decision.NOT_ASKED
        assert not bank.taken and build_reconciliation(window=_window()).kept_share_count == 1

    def it_flags_a_refund_that_landed_while_the_share_was_on_its_way(wood, executor, bank):
        """The replay of an unanswered transfer keeps its amount, so the difference is Past Lives' and is flagged."""
        fine = _fine(wood)
        bank.send_error = stripe.APIConnectionError("Timed out.")
        run_payouts()
        _change(fine, executor, "85")
        assert PaymentRefund.objects.get().share_decision == Decision.NOT_APPLICABLE
        bank.send_error = None
        run_payouts()
        assert PaymentRefund.objects.get().share_decision == Decision.NOT_ASKED
        [line] = build_reconciliation(window=_window()).lines
        assert line.payee_kept_share

    def it_leaves_a_share_paid_by_hand_marked_and_flags_nothing(wood, executor, bank):
        """No transfer to reverse: that money was handed over outside Stripe, as for every other share."""
        fine = _fine(wood, labor_payee=_payee("Handy Hal", connected=False), parts_payee=_payee("Handy Hal2"))
        run_payouts()
        mark_paid_by_hand([("fine", fine.pk, fine.labor_payee_id)], by=None)
        _change(fine, executor, "85")
        row = Payout.objects.get(payee=fine.labor_payee)
        assert row.is_paid_by_hand and row.amount_cents == 3500
        assert _states(fine)["Handy Hal"] == "paid_by_hand"


def describe_the_decision_form():
    def _page(client: Client, fine: Fine, **post: Any) -> str:
        if post:
            return client.post(f"/fines/{fine.pk}/decide/", post, follow=True).content.decode()
        return client.get(f"/fines/{fine.pk}/").content.decode()

    def it_asks_nothing_about_a_share_before_one_was_sent(wood, executor):
        fine = _fine(wood)
        page = _page(_as(executor), fine)
        assert "data-fine-decide" in page
        assert 'name="share_decision"' not in page and "data-fine-share-taken-back" not in page

    def it_asks_a_decider_who_may_refund_and_needs_an_answer(wood, executor, bank, django_capture_on_commit_callbacks):
        executor.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        fine, client = _fine(wood), _as(executor)
        run_payouts()
        assert 'name="share_decision"' in _page(client, fine)
        refused = _page(client, fine, decision="void", note="Not theirs.")
        assert "Choose whether to take the share back" in refused and not PaymentRefund.objects.exists()
        with django_capture_on_commit_callbacks(execute=True):
            _page(client, fine, decision="void", note="Not theirs.", share_decision="pl_covers")
        assert PaymentRefund.objects.get().share_decision == Decision.PL_COVERS and not bank.taken

    def it_takes_it_back_for_a_decider_who_may_not_refund(wood, executor, bank, django_capture_on_commit_callbacks):
        fine, client = _fine(wood), _as(executor)
        run_payouts()
        page = _page(client, fine)
        assert "data-fine-share-taken-back" in page and 'name="share_decision"' not in page
        with django_capture_on_commit_callbacks(execute=True):
            _page(client, fine, decision="void", note="Not theirs.", share_decision="pl_covers")
        assert PaymentRefund.objects.get().share_decision == Decision.TAKE_BACK and len(bank.taken) == 2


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
        assert client.post(url, {"payee": hal.pk}).status_code == 204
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
            {"start": window.start.isoformat(), "end": window.end.isoformat(), "lines": f"fine:{fine.pk}"},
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

    def it_shows_what_was_taken_back(wood, executor, bank, django_capture_on_commit_callbacks):
        fine = _fine(wood)
        run_payouts()
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor, share_decision=Decision.TAKE_BACK)
        lines = {(row.state, row.amount_cents) for row in payee_earnings(fine.labor_payee).rows}
        assert lines == {("sent", 3500), ("taken_back", -3500)}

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
