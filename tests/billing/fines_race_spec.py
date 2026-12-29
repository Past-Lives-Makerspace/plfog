"""Fines under real concurrency (#1676): one notice, one invoice and one payment, whatever races them.

SQLite takes no row locks, so these run in CI's ``postgres-only`` job on PostgreSQL.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import connection
from django.utils import timezone

from billing import fines, refunds
from billing.exceptions import RefundError
from billing.models import BillingSettings, Fine, PaymentRefund, Payout, PayoutAccount
from billing.payouts import mark_paid_by_hand, run_payouts
from billing.webhook_handlers import handle_fine_checkout_completed
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fines_spec import _draft, _executor, _labor, _person

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]


def _at_once(*moves: Callable[[], object]) -> list[str]:
    """Run every move at the same moment on its own connection; each one's refusal, or "" when it went through."""
    gate = threading.Barrier(len(moves))
    said = [""] * len(moves)

    def _run(index: int, move: Callable[[], object]) -> None:
        try:
            gate.wait(timeout=20)
            move()
        except fines.FineError as error:
            said[index] = str(error)
        finally:
            connection.close()

    threads = [threading.Thread(target=_run, args=pair) for pair in enumerate(moves)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return sorted(said)


def it_sends_one_notice_when_sent_twice_at_once():
    fine = _draft()
    said = _at_once(*(lambda: fines.submit(Fine.objects.get(pk=fine.pk)) for _ in range(2)))
    assert said == ["", "This fine was already sent."]
    assert (Fine.objects.get().status, len(mail.outbox)) == ("sent", 1)


def it_records_one_contest_and_one_decision():
    executor, fine = _executor(), _draft()
    fines.submit(fine)
    assert _at_once(*(lambda: fines.contest(fine, text="Not me.") for _ in range(2))) == [
        "",
        "You already contested this fine.",
    ]
    said = _at_once(
        lambda: fines.decide(fine, by=executor, decision="void", note="A"),
        lambda: fines.decide(fine, by=executor, decision="void", note="B"),
    )
    assert said == ["", "This fine is not waiting for a decision."]


def it_cancels_once_or_is_contested_and_never_both():
    executor, writer = _executor(), _person("Wri Ter")
    fine = _draft(issued_by=writer)
    fines.submit(fine)
    said = _at_once(lambda: fines.cancel(fine, by=writer), lambda: fines.contest(fine, text="Not me."))
    fine.refresh_from_db()
    refusals = {
        "cancelled": "This fine was cancelled. You owe nothing.",
        "contested": "The member contested this fine, so it can't be cancelled. It waits for a decision.",
    }
    assert said == ["", refusals[fine.status]]
    assert (fine.cancelled_at is None) is (fine.contested_at is not None)
    # Each side emails only for the move that went through: the notice, then one more.
    assert [message.to for message in mail.outbox[1:]] == [
        [(fine.member if fine.is_cancelled else executor).user.email]
    ]


def it_cancels_once_when_cancelled_twice_at_once():
    writer = _person("Wri Ter")
    fine = _draft(issued_by=writer)
    fines.submit(fine)
    said = _at_once(*(lambda: fines.cancel(fine, by=writer) for _ in range(2)))
    assert said == ["", "This fine was already cancelled."]
    assert len(mail.outbox) == 2


def it_never_deletes_a_fine_being_sent():
    fine = _draft()
    said = _at_once(
        lambda: fines.submit(Fine.objects.get(pk=fine.pk)), lambda: fines.delete_unsent(Fine.objects.get(pk=fine.pk))
    )
    assert said.count("") == 1
    assert Fine.objects.count() == len(mail.outbox)


def _due_invoice() -> Fine:
    """A sent fine whose 48 hours have just run out."""
    fine = fines.submit(_draft())
    Fine.objects.update(sent_at=fine.sent_at - fines.CONTEST_WINDOW, contest_deadline=fine.sent_at)
    mail.outbox.clear()
    return Fine.objects.get(pk=fine.pk)


def _payable() -> Fine:
    fine = _due_invoice()
    assert fines.invoice(fine) == "sent"
    mail.outbox.clear()
    return Fine.objects.get(pk=fine.pk)


def it_sends_one_invoice_when_two_runs_overlap():
    _due_invoice()
    assert _at_once(fines.send_due_invoices, fines.send_due_invoices) == ["", ""]
    assert [message.subject for message in mail.outbox] == ["Invoice for your $20.00 fine"]


@pytest.mark.parametrize("move", ["contest", "cancel"])
def it_invoices_or_is_contested_or_cancelled_and_never_both(move):
    """The deadline passes while both wait: whichever holds the row first decides, and the other sees it."""
    writer = _person("Wri Ter")
    fine = fines.submit(_draft(issued_by=writer))
    Fine.objects.update(contest_deadline=timezone.now() + timedelta(milliseconds=300))
    fine = Fine.objects.get()
    taking_back = (
        (lambda: fines.contest(fine, text="Not me.")) if move == "contest" else (lambda: fines.cancel(fine, by=writer))
    )

    def _at_deadline(run: Callable[[], object], *, early: float = 0) -> Callable[[], object]:
        def _run() -> object:
            time.sleep(max(0.0, (fine.contest_deadline - timezone.now()).total_seconds() - early))
            return run()

        return _run

    _at_once(_at_deadline(taking_back, early=0.01), _at_deadline(lambda: fines.invoice(fine)))
    assert fines.invoice(fine) != "failed"
    fine.refresh_from_db()
    assert (fine.invoiced_at is None) is (fine.status != "sent")


def it_opens_one_checkout_for_two_windows():
    fine, stripe = _payable(), FakeStripe()
    pages: list[str] = []
    with stripe.patched():
        assert _at_once(*(lambda: pages.append(fines.start_checkout(fine)) for _ in range(2))) == ["", ""]
    assert len(stripe.opened) == 1 and pages[0] == pages[1]


def it_records_one_payment_when_the_webhook_and_the_return_page_race():
    fine, stripe = _payable(), FakeStripe()
    with stripe.patched():
        fines.start_checkout(fine)
        fine.refresh_from_db()
        event = stripe.pay("cs_1")
        _at_once(lambda: handle_fine_checkout_completed(event), lambda: fines.reconcile(fine))
    assert [message.subject for message in mail.outbox] == ["Receipt for your fine"]
    assert Fine.objects.get().paid_cents == 2000


@pytest.mark.parametrize(("decision", "keeps"), [("void", 0), ("reduce", 500)])
def it_keeps_only_what_is_owed_when_a_payment_races_a_change(decision, keeps):
    executor, fine, stripe = _executor(), _payable(), FakeStripe()
    with stripe.patched():
        fines.start_checkout(fine)
        event = stripe.pay("cs_1")
        said = _at_once(
            lambda: handle_fine_checkout_completed(event),
            lambda: fines.decide(
                fine, by=executor, decision=decision, note="Less.", amount=Decimal(5) if keeps else None
            ),
        )
    fine.refresh_from_db()
    assert said == ["", ""]
    assert (fine.decision, fine.paid_cents, fine.due_back_cents) == (decision, 2000, 0)
    assert stripe.refunds == [("pi_cs_1", 2000 - keeps)]


def it_never_leaves_a_page_at_the_old_amount_when_pay_races_a_reduction():
    executor, fine, stripe = _executor(), _payable(), FakeStripe()
    with stripe.patched():
        _at_once(
            lambda: fines.start_checkout(fine),
            lambda: fines.decide(fine, by=executor, decision="reduce", note="Less.", amount=Decimal(5)),
        )
    still_open = [session["amount_total"] for session in stripe.sessions.values() if session["status"] == "open"]
    assert still_open in ([], [500])


def it_never_sends_more_than_is_owed_when_a_retry_races_a_decision():
    """A $50 refund was refused on a $100 fine; Retry and a void at once send the whole $100 and no more."""
    executor, stripe = _executor(), FakeStripe()
    fine = fines.submit(_labor("2"))
    Fine.objects.update(contest_deadline=fine.sent_at)
    with stripe.patched():
        assert fines.invoice(Fine.objects.get()) == "sent"
        fines.mark_paid(Fine.objects.get(), payment_intent="pi_r", session_id="cs_r", amount_total=10000)
        stripe.refusing = True
        failed = fines.decide(fine, by=executor, decision="reduce", note="Half.", amount=Decimal(50)).failed_refunds
        stripe.refusing = False
        said = _at_once(
            lambda: refunds.retry_refund(PaymentRefund.objects.get(pk=failed[0].refund.pk)),
            lambda: fines.decide(fine, by=executor, decision="void", note="None."),
        )
    fine.refresh_from_db()
    assert said == ["", ""]
    assert sum(cents for _intent, cents in stripe.refunds) == 10000
    assert (fine.due_back_cents, fine.refund_state) == (0, "full")


def it_sends_a_refused_refund_once_when_retried_twice_at_once():
    executor, stripe, fine = _executor(), FakeStripe(), _payable()
    with stripe.patched():
        fines.mark_paid(fine, payment_intent="pi_r", session_id="cs_r", amount_total=2000)
        stripe.refusing = True
        [owed] = fines.decide(fine, by=executor, decision="void", note="None.").failed_refunds
        stripe.refusing = False

        def _retry() -> None:
            try:
                refunds.retry_refund(PaymentRefund.objects.get(pk=owed.refund.pk))
            except RefundError as error:
                raise fines.FineError(str(error)) from error

        said = _at_once(_retry, _retry)
    assert said == ["", "Only a failed refund can be retried."]
    assert stripe.refunds == [("pi_r", 2000)]


def _paid_labor() -> Fine:
    """A $100 fine paid three days ago, its $70 of labor due to someone Stripe pays."""
    now = timezone.now()
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.update(payouts_on_since=now - timedelta(days=60))
    worker = _person("Pat Fixer")
    PayoutAccount.objects.create(
        member=worker,
        stripe_account_id="acct_w",
        livemode=False,
        status=PayoutAccount.Status.ACTIVE,
        active_since=now - timedelta(days=50),
    )
    fine = fines.submit(_labor("2", labor_payee=worker))
    Fine.objects.update(contest_deadline=fine.sent_at - timedelta(seconds=1))
    assert fines.invoice(Fine.objects.get()) == "sent"
    fines.mark_paid(Fine.objects.get(), payment_intent="pi_w", session_id="cs_w", amount_total=10000)
    Fine.objects.update(paid_at=now - timedelta(days=3))
    return Fine.objects.get()


@pytest.fixture
def sent() -> Iterator[list[int]]:
    """The cents of every transfer asked for; each takes a moment, as Stripe does."""
    asked: list[int] = []

    def _transfer(*, amount_cents: int, **_asked: object) -> str:
        time.sleep(0.05)
        asked.append(amount_cents)
        return f"tr_{len(asked)}"

    with patch.multiple(
        "billing.stripe_utils",
        find_payout_transfer=lambda **_asked: None,
        charge_for_payment_intent=lambda **_asked: "ch_w",
        create_transfer=_transfer,
        find_transfer_reversal=lambda **_asked: None,
        reverse_transfer=lambda **_asked: "trr_1",
    ):
        yield asked


def it_sends_a_share_once_when_two_payout_runs_overlap(sent):
    _paid_labor()
    assert _at_once(run_payouts, run_payouts) == ["", ""]
    assert sent == [7000] and Payout.objects.get().status == "sent"


def it_never_sends_the_old_share_while_a_refused_refund_is_being_asked_for(sent):
    """The change holds the fine while Stripe is asked, and the send job runs right then."""
    executor, fine, stripe = _executor(), _paid_labor(), FakeStripe()
    Payout.objects.create(
        fine=fine, payee=fine.labor_payee, amount_cents=7000, due_at=timezone.now() - timedelta(hours=1)
    )
    stripe.refusing = True
    asking = threading.Event()

    def _slow_refund(**asked: object) -> object:
        asking.set()
        time.sleep(0.5)
        return FakeStripe.refund(stripe, **asked)  # type: ignore[arg-type]

    def _send() -> None:
        assert asking.wait(timeout=20)
        run_payouts()

    with stripe.patched(), patch("billing.stripe_utils.create_refund", side_effect=_slow_refund):
        _at_once(lambda: fines.decide(fine, by=executor, decision="reduce", note="Half.", amount=Decimal(50)), _send)
    assert sent == []  # it was locked, so the job left it for its next run
    run_payouts()
    assert sent == [3500]


@pytest.mark.parametrize("choice", ["take_back", "pl_covers"])
def it_settles_the_share_when_a_send_races_a_void(sent, choice):
    """Either the share never went, or it went and the void took it back or left Past Lives covering it."""
    executor, fine, stripe = _executor(), _paid_labor(), FakeStripe()
    with stripe.patched():
        _at_once(
            run_payouts,
            lambda: fines.decide(fine, by=executor, decision="void", note="No.", share_decision=choice),
        )
        run_payouts()
    payout = Payout.objects.first()
    if not sent:
        assert payout is None or payout.status == "nothing_due"
        return
    assert payout is not None and sent == [7000]
    assert payout.reversed_cents == (7000 if choice == "take_back" else 0)
    assert PaymentRefund.objects.get().share_decision != ""


def it_is_marked_paid_by_hand_or_sent_and_never_both(sent):
    fine = _paid_labor()
    PayoutAccount.objects.all().delete()

    def _mark() -> None:
        try:
            mark_paid_by_hand([("fine", fine.pk, fine.labor_payee_id)], by=None)
        except ValueError as error:
            raise fines.FineError(str(error)) from error

    said = _at_once(_mark, _mark, run_payouts)
    payout = Payout.objects.get()
    assert not sent and payout.status == "owed_manually"
    assert payout.is_paid_by_hand is (said.count("") > 1)
