"""A send cut off after Stripe accepted it (#1920): found on the next run, never sent twice, never forgotten."""

from __future__ import annotations

import random
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.core.management import CommandError, call_command
from django.db import OperationalError

from billing import fines, payouts
from billing.models import (
    PAYOUT_LOOKUP_UNREACHABLE,
    BillingSettings,
    PaymentRefund,
    Payout,
    PayoutTransfer,
    ReconciliationSnapshot,
)
from billing.refunds import issue_refund
from classes.models import Registration
from tests.billing import credit_payouts_spec, payouts_sending_spec
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fines_race_spec import _paid_labor
from tests.billing.fines_spec import _executor
from tests.billing.payout_stripe import CUTS, ProcessKilled, TransferStripe

pytestmark = pytest.mark.django_db

NOW = payouts_sending_spec.NOW
Status = Payout.Status
Decision = PaymentRefund.ShareDecision
SAME_DAY = timedelta(minutes=15)
NEXT_DAY = timedelta(hours=25)


@pytest.fixture
def bank() -> Iterator[TransferStripe]:
    with TransferStripe(NOW).answering() as bank, FakeStripe().patched():
        yield bank


@pytest.fixture(params=["class", "orientation"])
def paid(request: Any, bank: TransferStripe) -> Any:
    """A $100 payment whose $70 share is due now: a class signup, or an orientation booking."""
    payouts_sending_spec._turn_on()
    payee = payouts_sending_spec._payee()
    if request.param == "class":
        return payouts_sending_spec._registration(payee)
    return payouts_sending_spec._booking(payee, amount=10000)


def _run(bank: TransferStripe, after: timedelta = timedelta(0)) -> payouts.PayoutRun | None:
    """The send job, ``after`` later; None when it was cut off."""
    bank.now += after
    try:
        return payouts.run_payouts(bank.now)
    except (ProcessKilled, OperationalError):
        return None


def _cut_off(bank: TransferStripe, how: str, *, nth: int = 1) -> None:
    bank.cut, bank.cut_after = CUTS[how], nth
    _run(bank)
    assert bank.cut is None, "Nothing was sent, so nothing was cut off."


def _refund(source: Any, cents: int | None, **chosen: Any) -> PaymentRefund:
    return issue_refund(type(source).objects.get(pk=source.pk), amount_cents=cents, **chosen)


def _paid_in_parts() -> Registration:
    """A $100 class due now, $60 of it on a card and $40 with gift credit."""
    certificate = credit_payouts_spec._certificate(issued_at=NOW - timedelta(days=20))
    with patch.object(credit_payouts_spec, "NOW", NOW):
        payee = credit_payouts_spec._payee()
    when = {"paid_at": NOW - timedelta(days=10), "class_at": NOW - timedelta(days=3)}
    return credit_payouts_spec._class_paid(payee, price=10000, credit=[(certificate, 4000)], **when)


def _payout() -> Payout:
    return Payout.objects.get()


@pytest.mark.parametrize("later", [SAME_DAY, NEXT_DAY], ids=["same day", "after 24 hours"])
@pytest.mark.parametrize("how", CUTS)
def describe_a_transfer_whose_answer_was_lost():
    @pytest.mark.parametrize("refunded", [0, 4000, 10000], ids=["kept", "partly refunded", "fully refunded"])
    def it_is_found_at_what_stripe_sent_and_when(bank, paid, how, later, refunded):
        _cut_off(bank, how)
        made = bank.now
        if refunded:
            refund = _refund(paid, refunded)
        run = _run(bank, later)
        payout = _payout()
        assert bank.sent == [7000]
        assert (payout.status, payout.stripe_transfer_id, payout.amount_cents) == (Status.SENT, "tr_1", 7000)
        assert (payout.sent_at, payout.livemode, payout.failure_reason) == (made, False, "")
        assert run is not None and run.sent == 1
        if refunded:  # flagged as a refund after a payout is
            refund.refresh_from_db()
            assert refund.share_decision == Decision.NOT_ASKED
        _run(bank, NEXT_DAY)
        assert bank.sent == [7000]

    def it_is_found_before_a_retry(bank, paid, how, later):
        """The second attempt is the one cut off: the row still says the first was rejected."""
        bank.refusing = True
        _run(bank)
        bank.refusing = False
        bank.now += NEXT_DAY
        _cut_off(bank, how)
        _refund(paid, 4000)
        _run(bank, later)
        payout = _payout()
        assert bank.sent == [7000]
        assert (payout.status, payout.amount_cents) == (Status.SENT, 7000)


@pytest.mark.parametrize("how", ["killed", "database dropped"])
def describe_a_lost_transfer_and_the_other_ways_out():
    def it_is_found_when_payouts_were_turned_off_until_the_share_was_stale(bank, paid, how):
        _cut_off(bank, how)
        BillingSettings.objects.update(connect_enabled=False)
        run = _run(bank, timedelta(days=4))
        assert run is not None and run.gave_up == 0
        assert (_payout().status, bank.sent) == (Status.SENT, [7000])

    def it_is_found_when_a_month_ends_on_a_rejected_share(bank, paid, how):
        bank.refusing = True
        _run(bank)
        bank.refusing = False
        bank.now += NEXT_DAY
        _cut_off(bank, how)
        assert _payout().status == Status.FAILED
        ReconciliationSnapshot.take(period_start=date(2026, 10, 1), period_end=date(2026, 10, 20), title="Oct")
        assert (_payout().status, _payout().owed_since) == (Status.SENT, None)


def describe_a_month_that_ends_on_a_rejected_share():
    def _take(bank: TransferStripe) -> None:
        bank.refusing = True
        _run(bank)
        bank.now += NEXT_DAY
        ReconciliationSnapshot.take(period_start=date(2026, 10, 1), period_end=date(2026, 10, 20), title="Oct")

    def it_owes_it_by_hand_once_stripe_says_it_was_never_sent(bank, paid):
        _take(bank)
        assert (_payout().status, _payout().owed_since) == (Status.OWED_MANUALLY, None)

    def it_leaves_it_to_the_send_job_when_stripe_cannot_be_asked(bank, paid):
        bank.down = stripe.APIConnectionError("down")
        with patch.object(bank, "down", None):
            bank.refusing = True
            _run(bank)
        bank.now += NEXT_DAY
        ReconciliationSnapshot.take(period_start=date(2026, 10, 1), period_end=date(2026, 10, 20), title="Oct")
        _run(bank)
        assert _payout().status == Status.FAILED
        bank.down = None
        _run(bank)
        assert (_payout().status, _payout().owed_since) == (Status.OWED_MANUALLY, bank.now)

    def it_leaves_one_whose_payment_is_being_refunded(bank, paid):
        with patch("billing.payouts._hold_source", side_effect=[True, False]):
            _take(bank)
        assert _payout().status == Status.FAILED


def describe_a_request_stripe_never_got():
    @pytest.mark.parametrize("later", [SAME_DAY, NEXT_DAY], ids=["same day", "after 24 hours"])
    @pytest.mark.parametrize("how", CUTS)
    @pytest.mark.parametrize(
        ("refunded", "sent", "status"),
        [(0, [7000], "sent"), (4000, [4200], "sent"), (10000, [], "nothing_due")],
        ids=["kept", "partly refunded", "fully refunded"],
    )
    def it_sends_what_is_owed_now(bank, paid, how, later, refunded, sent, status):
        bank.unreached = True
        _cut_off(bank, how)
        if refunded:
            _refund(paid, refunded)
        _run(bank, later)
        assert bank.sent == sent
        assert _payout().status == status
        if sent:
            assert _payout().amount_cents == sent[0]


def describe_a_key_stripe_already_used():
    def it_sends_the_new_amount_under_a_new_key_when_the_lost_answer_was_a_refusal(bank, paid):
        bank.refusing = True
        _cut_off(bank, "killed")
        bank.refusing = False
        _refund(paid, 4000)
        _run(bank, SAME_DAY)  # Stripe refuses the old key for the new amount, so nothing goes out yet
        assert (bank.sent, _payout().status, _payout().attempt) == ([], Status.PENDING, 2)
        _run(bank, SAME_DAY)
        assert (bank.sent, _payout().status, _payout().amount_cents) == ([4200], Status.SENT, 4200)

    @pytest.mark.parametrize("refunded", [0, 4000])
    def it_never_pays_twice_when_the_first_request_was_still_on_its_way(bank, paid, refunded):
        """The lookup ran before the transfer landed: the same key is what stops the second one."""
        bank.in_flight = True
        _cut_off(bank, "database dropped")
        if refunded:
            _refund(paid, refunded)
        _run(bank)
        _run(bank, SAME_DAY)
        assert (bank.sent, _payout().status, _payout().amount_cents) == ([7000], Status.SENT, 7000)


def describe_when_stripe_cannot_be_asked():
    REFUSED = stripe.AuthenticationError("Invalid API key")
    DOWN = stripe.APIConnectionError("down")

    @pytest.mark.parametrize("error", [DOWN, REFUSED], ids=["no answer", "refused"])
    @pytest.mark.parametrize("refunded", [0, 10000], ids=["kept", "fully refunded"])
    def it_sends_and_writes_off_nothing_until_it_can(bank, paid, error, refunded):
        _cut_off(bank, "killed")
        if refunded:
            _refund(paid, refunded)
        bank.down = error
        for day in range(6):  # past the 3 days after which a waiting share is given up
            _run(bank, timedelta(days=1))
            assert (_payout().status, bank.sent) == (Status.PENDING, [7000]), f"day {day}"
        assert _payout().failure_reason == PAYOUT_LOOKUP_UNREACHABLE
        bank.down = None
        _run(bank, SAME_DAY)
        assert (_payout().status, bank.sent) == (Status.SENT, [7000])

    @pytest.mark.parametrize(("error", "told"), [(DOWN, False), (REFUSED, True)], ids=["no answer", "refused"])
    def it_tells_the_admins_at_once_only_when_waiting_will_not_help(bank, paid, error, told):
        bank.down = error
        _run(bank)
        _run(bank, SAME_DAY)
        assert bank.sent == []
        assert Payout.objects.needs_attention().exists() is told

    def it_retries_a_rejected_share_only_once_it_can_ask(bank, paid):
        bank.refusing = True
        _run(bank)
        bank.refusing = False
        bank.down = REFUSED
        _run(bank, NEXT_DAY)
        assert (_payout().status, _payout().attempt, bank.sent) == (Status.FAILED, 1, [])
        bank.down = None
        _run(bank, SAME_DAY)
        assert (_payout().status, _payout().attempt, bank.sent) == (Status.SENT, 2, [7000])


def describe_an_ordinary_send():
    def it_asks_stripe_three_times(bank, paid):
        _run(bank)
        assert bank.calls == ["list", "intent", "transfer"]

    def it_asks_once_and_sends_nothing_when_nothing_is_due(bank, paid):
        payout = Payout.objects.create(
            **{payouts._SOURCE_FIELDS["class" if isinstance(paid, Registration) else "orientation"]: paid},
            payee=payouts_sending_spec._payee(),
            amount_cents=7000,
            due_at=NOW,
        )
        assert payout.stripe_transfer_id == ""
        _refund(paid, None)
        _run(bank)
        assert (bank.calls, _payout().status) == (["list"], Status.NOTHING_DUE)

    @pytest.mark.parametrize("give_up", [payouts._give_up_stale, payouts._give_up_rejected_choice, None])
    def it_waits_for_whoever_holds_the_payment(bank, paid, give_up):
        run = payouts.PayoutRun()
        bank.refusing = True
        _run(bank)
        with patch("billing.payouts._hold_source", return_value=False):
            if give_up is None:
                payouts._send_one(_payout().pk, bank.now, [], run)
            else:
                give_up(_payout().pk, bank.now, run)
        assert (bank.calls, run) == (["list", "intent", "transfer"], payouts.PayoutRun())


def describe_a_share_sent_in_parts():
    """$100 paid with a $60 card and $40 of gift credit: $42 from the card's charge, $28 from the certificate's."""

    @pytest.fixture
    def signup(bank: TransferStripe) -> Registration:
        payouts_sending_spec._turn_on()
        return _paid_in_parts()

    def _parts() -> tuple[int, int]:
        """What the row says the card's charge and the certificate's sent."""
        payout = _payout()
        credit = sum(row.amount_cents for row in PayoutTransfer.objects.all())
        return payout.amount_cents - credit, credit

    @pytest.mark.parametrize("later", [SAME_DAY, NEXT_DAY], ids=["same day", "after 24 hours"])
    @pytest.mark.parametrize("how", CUTS)
    @pytest.mark.parametrize("landed", [1, 2])
    def it_sends_only_the_part_that_never_went(bank, signup, how, later, landed):
        _cut_off(bank, how, nth=landed)
        _run(bank, later)
        assert bank.sent == [4200, 2800]
        assert (_payout().status, _parts()) == (Status.SENT, (4200, 2800))

    @pytest.mark.parametrize("how", CUTS)
    @pytest.mark.parametrize("later", [SAME_DAY, NEXT_DAY], ids=["same day", "after 24 hours"])
    @pytest.mark.parametrize(
        ("landed", "refunded", "parts"),
        [
            (1, 10000, (4200, 0)),  # nothing is owed: what went out is what they were paid
            (1, 5000, (4200, 0)),  # $35 is owed and $42 went out
            (1, 2000, (4200, 1400)),  # $56 is owed: the rest of it, not the certificate's old $28
            (2, 5000, (4200, 2800)),
            (2, 10000, (4200, 2800)),
        ],
    )
    def it_never_passes_what_is_owed_after_a_refund(bank, signup, how, later, landed, refunded, parts):
        _cut_off(bank, how, nth=landed)
        refund = _refund(signup, refunded)
        _run(bank, later)
        _run(bank, SAME_DAY)
        assert (_payout().status, _parts(), sum(bank.sent)) == (Status.SENT, parts, sum(parts))
        refund.refresh_from_db()
        over = sum(parts) > (10000 - refunded) * 0.7
        assert refund.share_decision == (Decision.NOT_ASKED if over else Decision.NOT_APPLICABLE)

    @pytest.mark.parametrize("month_over", [False, True])
    def it_still_sends_the_rest_when_only_part_went_and_it_waited_too_long(bank, signup, month_over):
        _cut_off(bank, "killed")
        BillingSettings.objects.update(connect_enabled=False)
        _run(bank, timedelta(days=4))  # stale: never owed by hand, since part of it went out
        assert (_payout().status, bank.sent) == (Status.FAILED, [4200])
        BillingSettings.objects.update(connect_enabled=True)
        if month_over:
            ReconciliationSnapshot.take(period_start=date(2026, 10, 1), period_end=date(2026, 10, 23), title="Oct")
        _run(bank, NEXT_DAY)
        assert (_payout().status, bank.sent, _parts()) == (Status.SENT, [4200, 2800], (4200, 2800))

    def it_keeps_the_oldest_of_two_transfers_for_one_part(bank, signup):
        """Money already sent twice is a person's to take back: the check command lists the second."""
        _run(bank)
        twice = bank.transfers[1]
        bank.transfers.append(type(twice)(**{**vars(twice), "id": "tr_twice", "amount": 100}))
        Payout.objects.update(status=Status.PENDING, stripe_transfer_id="", sent_at=None)
        PayoutTransfer.objects.all().delete()
        _run(bank, NEXT_DAY)
        assert (_payout().status, _parts()) == (Status.SENT, (4200, 2800))
        assert PayoutTransfer.objects.get().stripe_transfer_id == "tr_2"


def describe_a_fines_labor():
    @pytest.mark.parametrize("later", [SAME_DAY, NEXT_DAY], ids=["same day", "after 24 hours"])
    @pytest.mark.parametrize("how", CUTS)
    def it_is_theirs_to_keep_when_the_fine_was_voided_before_it_was_found(bank, how, later):
        fine = _paid_labor()
        _cut_off(bank, how)
        fines.decide(fine, by=_executor(), decision="void", note="No.")
        _run(bank, later)
        payout = _payout()
        assert (bank.sent, bank.reversals) == ([7000], [])
        assert (payout.status, payout.amount_cents, payout.reversed_cents) == (Status.SENT, 7000, 0)
        assert PaymentRefund.objects.get().share_decision == Decision.PL_COVERS


# ---------------------------------------------------------------------------
# Anything, in any order
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def it_pays_everyone_exactly_once_whatever_is_cut_off(bank, seed):
    """Cut offs, refusals, outages, refunds and payouts switched off and on, in a random order, then a quiet week."""
    dice = random.Random(seed)
    payouts_sending_spec._turn_on()
    sources = [
        payouts_sending_spec._registration(payouts_sending_spec._payee()),
        payouts_sending_spec._booking(payouts_sending_spec._payee(), amount=10000),
        _paid_in_parts(),
    ]

    def _some_refund() -> None:
        source = dice.choice(sources)
        left = type(source).objects.get(pk=source.pk).refundable_cents
        if left:
            chosen = dice.choice(["", Decision.TAKE_BACK, Decision.PL_COVERS])
            _refund(source, dice.choice([None, min(left, 100 * dice.randint(1, 60))]), share_decision=chosen)

    def _some_cut() -> None:
        bank.cut, bank.cut_after = CUTS[dice.choice(list(CUTS))], dice.randint(1, 3)
        bank.unreached = dice.random() < 0.3

    def _flip(name: str, value: Any) -> Callable[[], None]:
        return lambda: setattr(
            bank, name, value if not getattr(bank, name) else type(value)() if value is True else None
        )

    def _switch() -> None:
        on = BillingSettings.load().connect_enabled
        BillingSettings.objects.update(connect_enabled=not on)

    moves = [
        _some_refund,
        _some_cut,
        _some_cut,
        _flip("refusing", True),
        _flip("down", stripe.APIError("500")),
        _switch,
    ]
    for _step in range(25):
        dice.choice(moves)()
        _run(bank, dice.choice([SAME_DAY, timedelta(hours=5), NEXT_DAY]))
    bank.cut, bank.refusing, bank.down = None, False, None
    BillingSettings.objects.update(connect_enabled=True)
    for _day in range(7):
        _run(bank, NEXT_DAY)

    for payout in Payout.objects.all():
        by_part = [(t.metadata["payout_pk"], t.metadata.get("certificate_pk")) for t in bank.transfers]
        assert len(by_part) == len(set(by_part)), "a part was sent twice"
        sent = bank.sent_for(payout.pk)
        due = payouts._current_earnings(payout)[0].share_cents if payouts._current_earnings(payout) else 0
        if payout.status in payouts._SENT_STATUSES:
            assert payout.amount_cents == sent, "recorded at another amount than Stripe sent"
            kept = sent - payout.reversed_cents
            covered = payout.source.refunds.exclude(share_decision=Decision.NOT_APPLICABLE).exists()
            assert kept == due or (kept > due and covered)
        else:
            assert payout.status in (Status.OWED_MANUALLY, Status.NOTHING_DUE)
            assert sent == 0, "sent, and also owed by hand or written off"
            assert (payout.status == Status.NOTHING_DUE) == (due == 0) or payout.status == Status.OWED_MANUALLY


# ---------------------------------------------------------------------------
# The check command
# ---------------------------------------------------------------------------


def describe_check_payout_transfers():
    def _check() -> list[str]:
        out = StringIO()
        call_command("check_payout_transfers", stdout=out)
        return out.getvalue().splitlines()

    def it_finds_nothing_when_both_agree(bank, paid):
        _run(bank)
        bank.now += SAME_DAY
        assert _check() == ["0 to look at. Compared 1 payouts with 1 test mode transfers."]

    def it_says_when_there_is_nothing_to_check(bank):
        assert _check() == ["No payouts to check."]

    def it_lists_what_differs_by_payout_and_writes_nothing(bank, paid):
        payouts_sending_spec._registration(payouts_sending_spec._payee(), pi="pi_two")
        payouts_sending_spec._registration(payouts_sending_spec._payee(), pi="pi_three")
        _run(bank)
        lost, moved, gone = Payout.objects.order_by("pk")
        Payout.objects.filter(pk=lost.pk).update(status=Status.NOTHING_DUE, stripe_transfer_id="", sent_at=None)
        Payout.objects.filter(pk=moved.pk).update(amount_cents=4200)
        Payout.objects.filter(pk=gone.pk).update(stripe_transfer_id="tr_gone")
        stray = type(bank.transfers[0])(**{**vars(bank.transfers[0]), "id": "tr_hand", "metadata": None})
        deleted = type(stray)(**{**vars(stray), "id": "tr_old", "metadata": {"payout_pk": "999999"}})
        bank.transfers += [stray, deleted]
        bank.now += SAME_DAY
        before = list(Payout.objects.order_by("pk").values())
        bank.calls.clear()
        when = "sent 2026-10-20 18:00 UTC."
        assert sorted(_check()) == sorted(
            [
                f"Payout {lost.pk} (Nothing left to send): the portal has no record of tr_1, $70.00 {when}",
                f"Payout {moved.pk}: tr_2 sent $70.00, recorded as $42.00.",
                f"Payout {gone.pk}: Stripe doesn't have its recorded transfer tr_gone.",
                f"Payout {gone.pk} (Sent): the portal has no record of tr_3, $70.00 {when}",
                f"No payout named: the portal has no record of tr_hand, $70.00 {when}",
                f"Payout 999999 (not in the portal): the portal has no record of tr_old, $70.00 {when}",
                "6 to look at. Compared 3 payouts with 5 test mode transfers.",
            ]
        )
        assert list(Payout.objects.order_by("pk").values()) == before
        assert bank.calls == ["list"]

    def it_reads_each_part_and_leaves_an_unfinished_shares_card_part_alone(bank):
        payouts_sending_spec._turn_on()
        _paid_in_parts()
        bank.unreached = True
        _cut_off(bank, "timed out", nth=2)  # the card part is recorded, the certificate's never went
        assert _payout().stripe_transfer_id == "tr_1"
        bank.now += SAME_DAY
        assert _check()[-1].startswith("0 to look at.")
        _run(bank)
        bank.now += SAME_DAY
        assert _check()[-1] == "0 to look at. Compared 1 payouts with 2 test mode transfers."

    def it_skips_transfers_of_the_other_stripe_mode_and_ones_sent_since_it_asked(bank, paid):
        payouts_sending_spec._registration(payouts_sending_spec._payee(), pi="pi_two")
        _run(bank)
        first, second = Payout.objects.order_by("pk")
        Payout.objects.filter(pk=first.pk).update(livemode=True)
        Payout.objects.filter(pk=second.pk).update(sent_at=bank.now + SAME_DAY)
        bank.transfers.clear()
        assert _check() == [
            "0 to look at. Compared 2 payouts with 0 test mode transfers.",
            "1 transfers recorded in the other Stripe mode were not checked.",
        ]

    def it_reads_the_previous_account_too(bank, paid):
        _run(bank)
        settings_obj = BillingSettings.load()
        settings_obj.test_previous_secret_key = "sk_test_before"
        settings_obj.save()
        before = TransferStripe(NOW)
        before.transfers, bank.transfers = bank.transfers, []
        bank.now += SAME_DAY
        with patch("billing.stripe_utils.stripe.StripeClient", side_effect=lambda _key: before.client()):
            assert _check() == ["0 to look at. Compared 1 payouts with 1 test mode transfers."]

    def it_compares_nothing_when_stripe_cannot_be_asked(bank, paid):
        _run(bank)
        bank.down = stripe.APIConnectionError("down")
        with pytest.raises(CommandError, match="nothing was compared"):
            _check()
