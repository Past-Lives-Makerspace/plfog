"""A send whose database connection really drops after Stripe accepted it, and what runs beside the search for it (#1920).

SQLite takes no row locks and has no connection to lose, so these run in CI's ``postgres-only`` job on PostgreSQL.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from billing import fines
from billing.models import BillingSettings, PaymentRefund, Payout
from billing.payouts import run_payouts
from billing.refunds import issue_refund
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fines_race_spec import _paid_labor
from tests.billing.fines_spec import _executor
from tests.billing.payout_stripe import TransferStripe
from tests.billing.payouts_race_spec import _paid_seat

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]

Decision = PaymentRefund.ShareDecision


@pytest.fixture
def bank() -> Iterator[TransferStripe]:
    with TransferStripe(timezone.now()).answering() as bank, FakeStripe().patched():
        yield bank


@pytest.fixture(params=["class", "fine"])
def give_back(request: Any, bank: TransferStripe) -> Callable[[], object]:
    """A $100 payment whose $70 share is due; calling it sends the whole payment back."""
    if request.param == "class":
        seat = _paid_seat()
        return lambda: issue_refund(seat)
    fine, executor = _paid_labor(), _executor()
    return lambda: fines.decide(fine, by=executor, decision="void", note="No.")


def _apart(move: Callable[[], object]) -> tuple[threading.Thread, list[BaseException]]:
    """Start ``move`` on its own connection."""
    errors: list[BaseException] = []

    def _run() -> None:
        try:
            move()
        except BaseException as error:  # the specs read it; a thread's exception is otherwise lost
            errors.append(error)
        finally:
            connection.close()

    thread = threading.Thread(target=_run)
    thread.start()
    return thread, errors


def _send_and_lose_the_database(bank: TransferStripe) -> None:
    """A run whose connection PostgreSQL ends the moment Stripe has the transfer."""
    accept = bank._create

    def _create(**asked: Any) -> Any:
        made = accept(**asked)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            pid = cursor.fetchone()[0]
        killer, _errors = _apart(lambda: _end(pid))
        killer.join(timeout=20)
        return made

    with patch.object(bank, "_create", side_effect=_create):
        sender, errors = _apart(lambda: run_payouts(bank.now))
        sender.join(timeout=60)
    assert errors, "The run lost its database and never noticed."


def _end(pid: int) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [pid])


def _refund_reads(payout: Payout) -> str:
    refund = PaymentRefund.objects.get()
    assert refund.status == PaymentRefund.Status.SUCCEEDED
    return Decision.PL_COVERS if payout.fine_id else Decision.NOT_ASKED


@pytest.mark.parametrize("later", [timedelta(minutes=15), timedelta(hours=25)], ids=["same day", "after 24 hours"])
def it_finds_a_transfer_whose_connection_dropped_after_a_full_refund(bank, give_back, later):
    _send_and_lose_the_database(bank)
    payout = Payout.objects.get()
    assert (bank.sent, payout.status, payout.attempted_at) == ([7000], "pending", None)  # no trace of it here
    give_back()
    bank.now += later
    run_payouts(bank.now)
    payout.refresh_from_db()
    assert (bank.sent, payout.status, payout.amount_cents) == ([7000], "sent", 7000)
    assert PaymentRefund.objects.get().share_decision == _refund_reads(payout)


@pytest.mark.parametrize("payouts_on", [True, False])
def it_finds_it_while_the_payment_is_being_refunded(bank, give_back, payouts_on):
    """Neither the send nor the give up of a stale share reads a payment somebody is changing, and neither deadlocks."""
    _send_and_lose_the_database(bank)
    BillingSettings.objects.update(connect_enabled=payouts_on)
    bank.now += timedelta(minutes=15) if payouts_on else timedelta(days=4)
    asking, ran = threading.Event(), threading.Event()
    real = FakeStripe()

    def _slow_refund(**asked: Any) -> Any:
        asking.set()
        assert ran.wait(timeout=30)
        return real.refund(**asked)

    with patch("billing.stripe_utils.create_refund", side_effect=_slow_refund):
        refunding, errors = _apart(give_back)
        assert asking.wait(timeout=30)
        run_payouts(bank.now)
        assert Payout.objects.get().status == "pending"  # left for the next run
        ran.set()
        refunding.join(timeout=60)
    assert errors == []
    run_payouts(bank.now)
    payout = Payout.objects.get()
    assert (bank.sent, payout.status, payout.amount_cents) == ([7000], "sent", 7000)
    assert PaymentRefund.objects.get().share_decision == _refund_reads(payout)


def it_sends_once_when_two_runs_overlap(bank, give_back):
    """The second run starts while the first waits on Stripe, and leaves the share alone."""
    accept = bank._create
    asking, ran = threading.Event(), threading.Event()

    def _slow(**asked: Any) -> Any:
        asking.set()
        assert ran.wait(timeout=30)
        return accept(**asked)

    with patch.object(bank, "_create", side_effect=_slow):
        first, errors = _apart(lambda: run_payouts(bank.now))
        assert asking.wait(timeout=30)
        run_payouts(bank.now)
        ran.set()
        first.join(timeout=60)
    assert errors == []
    run_payouts(bank.now)
    assert (bank.sent, Payout.objects.get().status) == ([7000], "sent")
