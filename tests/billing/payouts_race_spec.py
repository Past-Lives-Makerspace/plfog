"""Sending a share while its payment is being refunded, reduced or voided (#1676): neither side may kill the other.

A transfer takes Stripe a moment, and PostgreSQL looks for a deadlock one second into a wait. So each race runs with
the answer landing before that second is up and after it, which is what decides which side a deadlock would kill.
SQLite takes no row locks, so these run in CI's ``postgres-only`` job on PostgreSQL.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.utils import timezone

from billing import fines
from billing.models import BillingSettings, Fine, PaymentRefund, Payout, PayoutAccount, ShareReversal
from billing.payouts import run_payouts, take_back
from billing.refunds import issue_refund
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from classes.webhook_handlers import handle_charge_refunded, handle_refund_updated
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fines_race_spec import _paid_labor
from tests.billing.fines_spec import _executor, _person

pytestmark = [pytest.mark.postgres_only, pytest.mark.django_db(transaction=True)]

TAKE_BACK = PaymentRefund.ShareDecision.TAKE_BACK
#: Seconds Stripe still takes once the other side waits: short of PostgreSQL's one second deadlock check, and past it.
SLOW = pytest.mark.parametrize("still_takes", [0.3, 1.6])


class SlowStripe(FakeStripe):
    """Transfers and reversals that answer only ``still_takes`` seconds after another connection waits on this one."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[int] = []
        self.taken: list[int] = []
        self.still_takes: float | None = None  # None answers at once
        self.asked = threading.Event()

    def _answer_slowly(self) -> None:
        if self.still_takes is None:
            return
        still_takes, self.still_takes = self.still_takes, None  # only the first call is slow
        self.asked.set()
        deadline = time.monotonic() + 20
        while not _someone_waits_on_us():
            assert time.monotonic() < deadline, "Nothing ever waited on the transfer."
            time.sleep(0.02)
        time.sleep(still_takes)

    def transfer(self, *, amount_cents: int, **_asked: Any) -> str:
        self._answer_slowly()
        self.sent.append(amount_cents)
        return f"tr_{len(self.sent)}"

    def take(self, *, amount_cents: int, **_asked: Any) -> str:
        self._answer_slowly()
        self.taken.append(amount_cents)
        return f"trr_{len(self.taken)}"


def _someone_waits_on_us() -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        )
        return bool(cursor.fetchone()[0])


@pytest.fixture
def bank() -> Iterator[SlowStripe]:
    bank = SlowStripe()
    with (
        bank.patched(),
        patch.multiple(
            "billing.stripe_utils",
            find_payout_transfer=lambda **_asked: None,
            charge_for_payment_intent=lambda **_asked: "ch_1",
            create_transfer=bank.transfer,
            find_transfer_reversal=lambda **_asked: None,
            reverse_transfer=bank.take,
        ),
    ):
        yield bank


def _while_asking(bank: SlowStripe, first: Callable[[], object], then: Callable[[], object]) -> None:
    """Run ``then`` while ``first`` waits on Stripe, each on its own connection; whatever either raised is raised here."""
    errors: list[BaseException] = []

    def _run(move: Callable[[], object]) -> None:
        try:
            move()
        except BaseException as error:  # raised again below; a thread's exception is otherwise lost
            errors.append(error)
        finally:
            connection.close()

    def _then() -> None:
        assert bank.asked.wait(timeout=20)
        then()

    threads = [threading.Thread(target=_run, args=[move]) for move in (first, _then)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    if errors:
        raise errors[0]


def _paid_seat(payment: str = "pi_seat") -> Registration:
    """A $100 signup for a class held three days ago, its $70 share due to a teacher Stripe pays."""
    now = timezone.now()
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.update(payouts_on_since=now - timedelta(days=60))
    teacher = _person("Tea Cher")
    PayoutAccount.objects.create(
        member=teacher,
        stripe_account_id="acct_t",
        livemode=False,
        status=PayoutAccount.Status.ACTIVE,
        active_since=now - timedelta(days=50),
    )
    offering = ClassOfferingFactory(instructor=teacher)
    ClassSessionFactory(class_offering=offering, starts_at=now - timedelta(days=3))
    return _seat(offering, payment)


def _seat(offering: Any, payment: str) -> Registration:
    return RegistrationFactory(
        class_offering=offering,
        amount_paid_cents=10000,
        stripe_payment_id=payment,
        status=Registration.Status.CONFIRMED,
        confirmed_at=timezone.now() - timedelta(days=10),
    )


def _void(fine: Fine) -> Callable[[], object]:
    executor = _executor()
    return lambda: fines.decide(fine, by=executor, decision="void", note="No.", share_decision=TAKE_BACK)


def _dashboard_refund(payment: str, cents: int) -> dict[str, Any]:
    items = [{"id": "re_dash", "amount": cents, "status": "succeeded"}]
    return {"data": {"object": {"payment_intent": payment, "amount_refunded": cents, "refunds": {"data": items}}}}


@SLOW
def it_voids_a_fine_while_its_share_is_being_sent(bank, still_takes):
    void = _void(_paid_labor())
    bank.still_takes = still_takes
    _while_asking(bank, run_payouts, void)
    payout = Payout.objects.get()
    assert (bank.sent, bank.taken, bank.refunds) == ([7000], [7000], [("pi_w", 10000)])
    assert (payout.stripe_transfer_id, payout.status, payout.reversed_cents) == ("tr_1", "taken_back", 7000)
    assert Fine.objects.get().decision == "void"


@SLOW
def it_refunds_a_class_while_its_share_is_being_sent(bank, still_takes):
    seat = _paid_seat()
    bank.still_takes = still_takes
    _while_asking(bank, run_payouts, lambda: issue_refund(seat, share_decision=TAKE_BACK))
    payout = Payout.objects.get()
    assert (bank.sent, bank.taken, bank.refunds) == ([7000], [7000], [("pi_seat", 10000)])
    assert (payout.stripe_transfer_id, payout.status, payout.reversed_cents) == ("tr_1", "taken_back", 7000)
    seat.refresh_from_db()
    assert seat.status == "refunded"


@SLOW
@pytest.mark.parametrize("news", ["dashboard", "order", "settled"])
def it_hears_of_a_refund_from_stripe_while_the_share_is_being_sent(bank, still_takes, news):
    """A refund made in the Stripe dashboard, one on an order of two seats, and a pending one that went through."""
    seat = _paid_seat()
    refunded = 10000
    if news == "order":
        _seat(seat.class_offering, "pi_seat")
        refunded = 20000
    if news == "settled":
        PaymentRefund.objects.create(registration=seat, amount_cents=10000, stripe_refund_id="re_dash")
        event = {"data": {"object": {"id": "re_dash", "status": "succeeded"}}}
        hear: Callable[[], object] = lambda: handle_refund_updated(event)  # noqa: E731
    else:
        hear = lambda: handle_charge_refunded(_dashboard_refund("pi_seat", refunded))  # noqa: E731
    bank.still_takes = still_takes
    _while_asking(bank, run_payouts, hear)
    assert bank.sent[0] == 7000
    assert set(Registration.objects.values_list("status", flat=True)) == {"refunded"}
    assert Payout.objects.get(stripe_transfer_id="tr_1").status == "sent"
    assert "not_asked" in PaymentRefund.objects.values_list("share_decision", flat=True)


@SLOW
def it_refunds_the_rest_of_a_class_while_a_first_refunds_share_is_taken_back(bank, still_takes):
    """Taking a share back holds the share's row too, and its refund is waited on by the next one."""
    seat = _paid_seat()
    run_payouts()
    with patch("billing.payouts.take_back"):  # Stripe did not answer the first time, so the send job tries again
        first = issue_refund(seat, amount_cents=5000, share_decision=TAKE_BACK)
    bank.still_takes = still_takes
    _while_asking(bank, lambda: take_back(first.pk), lambda: issue_refund(seat, share_decision=TAKE_BACK))
    assert (bank.taken, sum(cents for _intent, cents in bank.refunds)) == ([3500, 3500], 10000)
    assert ShareReversal.objects.count() == 2
    assert Payout.objects.get().reversed_cents == 7000


def it_never_sends_a_share_first_recorded_while_its_fine_is_being_reduced(bank):
    """No row to lock yet, and the refund is refused: a share sent at the old amount would never be taken back."""
    executor, fine = _executor(), _paid_labor()
    bank.refusing = True
    asking = threading.Event()

    def _slow_refund(**asked: Any) -> object:
        asking.set()
        time.sleep(1)
        return bank.refund(**asked)

    def _send() -> None:
        assert asking.wait(timeout=20)
        run_payouts()

    bank.asked.set()
    with patch("billing.stripe_utils.create_refund", side_effect=_slow_refund):
        _while_asking(
            bank, lambda: fines.decide(fine, by=executor, decision="reduce", note="Half.", amount=Decimal(50)), _send
        )
    run_payouts()
    assert bank.sent == [3500]
