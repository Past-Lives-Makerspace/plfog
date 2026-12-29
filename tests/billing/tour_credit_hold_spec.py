"""#1896: a tour or referral credit waits in Owed now until an admin picks how it is paid.

Stripe never sends one on its own, whatever its earner's payout account. An admin picks Send through Stripe (only
when the earner has automatic payouts on), Paid by hand or Paid by credit. Names are made up.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing import payouts
from billing.models import (
    PAYOUT_LOOKUP_UNREACHABLE,
    BillingSettings,
    Payout,
    PayoutAccount,
    ReconciliationSnapshot,
    TourCredit,
)
from billing.payments_panel import PanelWindow
from billing.payouts import CreditNotSendableError, LineState, ShareNotOwedError
from billing.reconciliation import build_reconciliation, result_from_snapshot
from billing.spec.financials import give_financials
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from core.events.channels import DigestAdapter
from core.events.resolvers import open_request_urls
from core.models import EventDelivery, Notification
from membership.models import AdminCapability, Member
from tests.billing.payout_fakes import sent_transfer
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
NOVEMBER = PanelWindow(start=date(2026, 11, 1), end=date(2026, 11, 30))
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
JANUARY = PanelWindow(start=date(2027, 1, 1), end=date(2027, 1, 31))
_TABLE = "/billing/admin/reconciliation/table/"
_CREDITS = "/billing/admin/credits/table/"
_TRANSACTIONS = "/billing/admin/transactions/table/"
_QUERY = {"start": "2026-12-01", "end": "2026-12-31"}
CREDIT = Payout.PaidAs.CREDIT
CHANGED = "Owed now changed since the page loaded"
SHORT = stripe.InvalidRequestError("Insufficient funds in your Stripe balance.", None, code="balance_insufficient")


class _Clock:
    """The frozen time; ``at`` moves it."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def at(self, when: datetime) -> datetime:
        self.now = when
        return when


@pytest.fixture(autouse=True)
def clock():
    ticking = _Clock()
    with patch("django.utils.timezone.now", side_effect=ticking):
        yield ticking


@pytest.fixture(autouse=True)
def _payouts_on() -> None:
    settings_obj = BillingSettings.load()
    settings_obj.connect_enabled = True
    settings_obj.save()
    BillingSettings.objects.filter(pk=1).update(payouts_on_since=NOW - timedelta(days=90))


def _payouts_off() -> None:
    BillingSettings.objects.filter(pk=1).update(connect_enabled=False)


def _member(name: str, **kwargs: Any) -> Member:
    return MemberFactory(full_legal_name=name, preferred_name="", **kwargs)


def _connect(member: Member, status: str = PayoutAccount.Status.ACTIVE) -> PayoutAccount:
    return PayoutAccount.objects.create(
        member=member,
        stripe_account_id=f"acct_{member.pk}",
        livemode=False,
        status=status,
        active_since=NOW - timedelta(days=80),
    )


def _connected(name: str = "Wren Halvorsen") -> Member:
    member = _member(name)
    _connect(member)
    return member


def _credit(earner: Member, *, recorded: datetime | None = None) -> TourCredit:
    """A tour credit recorded at ``recorded`` (default three days ago, so it fell due yesterday)."""
    credit = TourCredit.objects.create(
        kind=TourCredit.Kind.TOUR,
        earner=earner,
        new_member=_member("Olivia Vantongeren", join_date=date(2026, 11, 30)),
        matched_by=TourCredit.MatchedBy.EMAIL,
        origin=TourCredit.Origin.JOINED,
    )
    TourCredit.objects.filter(pk=credit.pk).update(created_at=recorded or NOW - timedelta(days=3))
    credit.refresh_from_db()
    return credit


class _Stripe:
    """Stripe's answers to a send: ``error`` is raised by every transfer, ``found`` answers the lookup."""

    def __init__(self, error: Exception | None = None, found: str | None = None) -> None:
        self.error, self.found = error, found
        self.transfers: list[dict[str, Any]] = []
        self.lookups = 0

    def __enter__(self) -> _Stripe:
        def transfer(**kwargs: Any) -> str:
            if self.error is not None:
                raise self.error
            self.transfers.append(kwargs)
            return f"tr_{len(self.transfers)}"

        def find(**_kwargs: Any) -> list[Any]:
            self.lookups += 1
            return [sent_transfer(self.found, 5000)] if self.found else []

        self._patches = [
            patch("billing.stripe_utils.find_payout_transfers", side_effect=find),
            patch("billing.stripe_utils.create_transfer", side_effect=transfer),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


def _run(when: datetime = NOW, **stripe_answers: Any) -> _Stripe:
    """One payout run at ``when``, with Stripe answering as ``_Stripe`` is told."""
    with _Stripe(**stripe_answers) as fake:
        payouts.run_payouts(when)
    return fake


def _send(credit: TourCredit, now: datetime | None = None) -> int:
    return payouts.send_credits_through_stripe([credit.pk], payee_pk=credit.earner_id, by=None, now=now)


def _mark(credit: TourCredit, paid_as: str = Payout.PaidAs.CASH) -> int:
    return payouts.mark_paid_by_hand([("tour_credit", credit.pk, credit.earner_id)], by=None, paid_as=paid_as)


def _payout(credit: TourCredit) -> Payout:
    return Payout.objects.get(tour_credit=credit)


def _state(credit: TourCredit, window: PanelWindow = DECEMBER) -> Any:
    result = build_reconciliation(window=window)
    lines = [*result.lines, *result.due_earlier_lines]
    states = [line.payout for line in lines if (line.source_kind, line.source_pk) == ("tour_credit", credit.pk)]
    return states[0].state if states else None


def _owed_cents(window: PanelWindow) -> int:
    return build_reconciliation(window=window).owed_now_total_cents


def _admin(client: Client) -> User:
    user = User.objects.create_superuser(username="credit-boss", password="pass", email="credit-boss@example.com")
    give_financials(user)
    client.login(username="credit-boss", password="pass")
    return user


def _biller() -> Member:
    user = User.objects.create_user(username="credit-biller", password="pass", email="credit-biller@example.com")
    member: Member = user.member  # type: ignore[attr-defined]
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _digest_rows() -> list[EventDelivery]:
    return list(EventDelivery.objects.filter(event_key="billing.tour_credit_owed_admin", channel="digest"))


def _still_listed() -> bool:
    return bool(open_request_urls("billing.tour_credit_owed_admin", _digest_rows()))


def _send_url(member: Member) -> str:
    return reverse("billing_reconciliation_send_credits", args=[member.pk])


def describe_the_hold():
    def it_records_a_due_credit_as_owed_and_calls_no_stripe_however_often_the_job_runs():
        credit = _credit(_connected())
        for hours in (0, 1, 24 * 5, 24 * 40):
            fake = _run(NOW + timedelta(hours=hours))
            assert (fake.transfers, fake.lookups) == ([], 0)
        payout = _payout(credit)
        assert (payout.status, payout.owed_reason, payout.attempted_at) == (
            Payout.Status.OWED_MANUALLY,
            Payout.OwedReason.AWAITING_CHOICE,
            None,
        )
        assert _state(credit) == LineState.OWED

    def it_is_not_due_and_cannot_be_sent_for_two_days_after_it_is_recorded():
        credit = _credit(_connected(), recorded=NOW - timedelta(hours=47))
        assert _state(credit) == LineState.NOT_DUE
        with pytest.raises(ShareNotOwedError, match=CHANGED):
            _send(credit)
        assert not Payout.objects.exists()

    def it_still_sends_a_class_share_on_its_own():
        teacher = _connected()
        offering = ClassOfferingFactory(instructor=teacher)
        ClassSessionFactory(class_offering=offering, starts_at=NOW - timedelta(days=3))
        reg = RegistrationFactory(class_offering=offering, amount_paid_cents=10000, stripe_payment_id="pi_1896")
        Registration.objects.filter(pk=reg.pk).update(confirmed_at=NOW - timedelta(days=5))
        with patch("billing.stripe_utils.charge_for_payment_intent", return_value="ch_1896"):
            assert len(_run().transfers) == 1

    def it_leaves_a_credit_recorded_as_pending_before_the_hold_to_the_old_rules():
        credit = _credit(_connected())
        Payout.objects.create(
            tour_credit=credit, payee=credit.earner, amount_cents=5000, due_at=NOW - timedelta(days=1)
        )
        assert len(_run().transfers) == 1
        assert _payout(credit).status == Payout.Status.SENT


def describe_send_through_stripe():
    def it_makes_one_transfer_in_the_next_run():
        user = User.objects.create_user(username="chooser", email="chooser@example.com")
        credit = _credit(_connected())
        _run()
        payouts.send_credits_through_stripe([credit.pk], payee_pk=credit.earner_id, by=user)
        payout = _payout(credit)
        assert (payout.status, payout.stripe_chosen_at, payout.stripe_chosen_by, payout.owed_reason) == (
            Payout.Status.PENDING,
            NOW,
            user,
            Payout.OwedReason.NOT_APPLICABLE,
        )
        assert _state(credit) == LineState.SENDING
        (sent,) = _run().transfers
        assert (sent["amount_cents"], sent["source_transaction"]) == (5000, None)
        assert sent["idempotency_key"] == f"payout-{payout.pk}-a1"
        assert _run(NOW + timedelta(days=2)).transfers == []
        assert _payout(credit).status == Payout.Status.SENT

    def it_sends_a_credit_that_fell_due_weeks_ago(clock: _Clock):
        credit = _credit(_connected())
        _run()
        later = clock.at(NOW + timedelta(days=45))
        _send(credit)
        assert len(_run(later).transfers) == 1
        assert _payout(credit).status == Payout.Status.SENT

    def it_sends_a_credit_the_job_has_not_recorded_yet():
        credit = _credit(_connected())
        _send(credit)
        assert len(_run().transfers) == 1

    def it_sends_a_credit_whose_earner_connected_after_it_was_recorded():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        _run()
        assert _payout(credit).owed_reason == Payout.OwedReason.NOT_CONNECTED
        _connect(earner)
        _send(credit)
        assert len(_run().transfers) == 1

    def it_sends_every_credit_named_or_none():
        earner = _connected()
        first, second = _credit(earner), _credit(earner)
        _run()
        _mark(second)
        with pytest.raises(ShareNotOwedError, match=CHANGED):
            payouts.send_credits_through_stripe([first.pk, second.pk], payee_pk=earner.pk, by=None)
        assert _payout(first).status == Payout.Status.OWED_MANUALLY

    def it_gives_up_a_chosen_credit_unsent_for_three_days_from_the_choice(clock: _Clock):
        credit = _credit(_connected(), recorded=NOW - timedelta(days=30))
        _run()
        _send(credit)
        _payouts_off()
        _run(clock.at(NOW + timedelta(days=2)))
        assert _payout(credit).status == Payout.Status.PENDING
        _run(clock.at(NOW + timedelta(days=4)))
        payout = _payout(credit)
        assert (payout.status, payout.owed_reason) == (Payout.Status.OWED_MANUALLY, Payout.OwedReason.TRANSFER_FAILED)
        assert payout.failure_reason == "Not sent within 3 days of being chosen: payouts were off."


def describe_never_paying_twice():
    def it_refuses_a_second_press():
        credit = _credit(_connected())
        _send(credit)
        with pytest.raises(ShareNotOwedError, match=CHANGED):
            _send(credit)
        assert len(_run().transfers) == 1
        with pytest.raises(ShareNotOwedError, match=CHANGED):
            _send(credit)

    @pytest.mark.parametrize("paid_as", [Payout.PaidAs.CASH, CREDIT])
    def it_refuses_a_credit_just_marked_paid(paid_as: str):
        credit = _credit(_connected())
        _run()
        _mark(credit, paid_as)
        with pytest.raises(ShareNotOwedError, match=CHANGED):
            _send(credit)
        assert _run().transfers == []

    @pytest.mark.parametrize("paid_as", [Payout.PaidAs.CASH, CREDIT])
    @pytest.mark.parametrize("error", [None, SHORT, stripe.APIConnectionError("timeout")])
    def it_refuses_to_mark_paid_a_credit_stripe_has(paid_as: str, error: Exception | None):
        credit = _credit(_connected())
        _send(credit)
        with pytest.raises(ShareNotOwedError):
            _mark(credit, paid_as)
        _run(error=error)
        with pytest.raises(ShareNotOwedError):
            _mark(credit, paid_as)
        with pytest.raises(ValueError, match="not marked paid"):
            payouts.undo_paid_by_hand("tour_credit", credit.pk, credit.earner_id)

    def it_reads_the_row_again_under_its_lock():
        credit = _credit(_connected())
        _run()
        real = payouts._line_state

        def settled_meanwhile(*args: Any) -> LineState:
            state = real(*args)
            Payout.objects.filter(tour_credit=credit).update(paid_by_hand_at=NOW)
            return state

        with patch("billing.payouts._line_state", side_effect=settled_meanwhile):
            with pytest.raises(ShareNotOwedError, match=CHANGED):
                _send(credit)
        assert _payout(credit).stripe_chosen_at is None

    def it_refuses_when_the_job_records_the_credit_first():
        credit = _credit(_connected())
        real = payouts._line_state

        def recorded_meanwhile(*args: Any) -> LineState:
            state = real(*args)
            Payout.objects.create(tour_credit=credit, payee=credit.earner, amount_cents=5000, due_at=NOW)
            return state

        with patch("billing.payouts._line_state", side_effect=recorded_meanwhile):
            with pytest.raises(ShareNotOwedError, match=CHANGED):
                _send(credit)

    @pytest.mark.postgres_only
    def it_locks_the_row_before_changing_it():
        credit = _credit(_connected())
        _run()
        with CaptureQueriesContext(connection) as captured:
            _send(credit)
        assert any("FOR UPDATE" in query["sql"] for query in captured.captured_queries)

    def it_refuses_to_send_anything_but_an_owed_credit():
        payout = Payout(payee=_member("Wren Halvorsen"), amount_cents=1, due_at=NOW, status=Payout.Status.OWED_MANUALLY)
        with pytest.raises(ValueError, match="not a tour or referral credit"):
            payout.choose_stripe(by=None, at=NOW)


def describe_who_can_be_sent():
    @pytest.mark.parametrize("status", [None, PayoutAccount.Status.NEEDS_INFO, PayoutAccount.Status.PAUSED])
    def it_refuses_an_earner_with_no_active_account(status: str | None):
        earner = _member("Wren Halvorsen")
        if status is not None:
            _connect(earner, status)
        credit = _credit(earner)
        with pytest.raises(CreditNotSendableError):
            _send(credit)
        assert not Payout.objects.exists()

    def it_refuses_while_payouts_are_off():
        credit = _credit(_connected())
        _payouts_off()
        with pytest.raises(CreditNotSendableError):
            _send(credit)

    def it_refuses_someone_elses_credit_and_no_credit():
        credit = _credit(_connected())
        other = _connected("Aster Quill")
        for pks in ([credit.pk], []):
            with pytest.raises(ShareNotOwedError):
                payouts.send_credits_through_stripe(pks, payee_pk=other.pk, by=None)


def describe_a_rejected_transfer():
    def it_reads_stripe_retrying_and_is_tried_again_a_day_later(clock: _Clock):
        credit = _credit(_connected())
        _send(credit)
        _run(error=SHORT)
        assert _payout(credit).status == Payout.Status.FAILED
        assert _state(credit) == LineState.RETRYING
        assert _run(clock.at(NOW + timedelta(hours=1))).transfers == []
        (sent,) = _run(clock.at(NOW + timedelta(days=1))).transfers
        assert sent["idempotency_key"].endswith("-a2")
        assert _payout(credit).status == Payout.Status.SENT

    def it_keeps_retrying_a_credit_whose_own_month_was_already_frozen(clock: _Clock):
        credit = _credit(_connected(), recorded=datetime(2026, 11, 20, 20, tzinfo=UTC))
        ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        _send(credit)
        _run(error=SHORT)
        _run(clock.at(NOW + timedelta(days=1)), error=SHORT)
        assert (_payout(credit).status, _payout(credit).attempt) == (Payout.Status.FAILED, 2)

    def it_is_owed_again_once_the_month_it_was_chosen_in_is_frozen(clock: _Clock):
        _biller()
        credit = _credit(_connected(), recorded=datetime(2026, 11, 20, 20, tzinfo=UTC))
        ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        _send(credit)
        _run(error=SHORT)
        january = clock.at(datetime(2027, 1, 2, 20, tzinfo=UTC))
        with _Stripe():
            ReconciliationSnapshot.take(period_start=DECEMBER.start, period_end=DECEMBER.end)
        assert _run(january).transfers == []
        assert _payout(credit).status == Payout.Status.OWED_MANUALLY
        # November counted it, so it is owed there only.
        assert [_owed_cents(window) for window in (NOVEMBER, DECEMBER, JANUARY)] == [5000, 0, 0]
        assert _still_listed()

    def it_can_be_chosen_again_after_stripe_gave_up_looking_for_an_earlier_transfer_first(clock: _Clock):
        credit = _credit(_connected())
        _send(credit)
        _run(error=SHORT)
        assert _payout(credit).give_up("Stripe kept refusing it.", lookup=False)
        clock.at(NOW + timedelta(days=5))
        _send(credit)
        payout = _payout(credit)
        assert (payout.attempt, payout.failure_reason, payout.livemode) == (2, "", None)
        fake = _run(clock.now)
        assert fake.lookups == 1
        (sent,) = fake.transfers
        assert sent["idempotency_key"] == f"payout-{payout.pk}-a2"

    def it_never_sends_again_a_transfer_that_had_landed(clock: _Clock):
        credit = _credit(_connected())
        _send(credit)
        # Never recorded as tried: a crash rolled that back, and Stripe refused the lookup.
        assert _payout(credit).give_up("Stripe refused the check.", lookup=False)
        _send(credit)
        fake = _run(found="tr_landed")
        assert fake.transfers == []
        assert (_payout(credit).status, _payout(credit).stripe_transfer_id) == (Payout.Status.SENT, "tr_landed")

    def it_is_retried_not_owed_at_once_when_a_snapshot_had_counted_the_last_choice_as_sent(clock: _Clock):
        credit = _credit(_connected())
        _run()
        clock.at(datetime(2026, 12, 31, 20, tzinfo=UTC))
        _send(credit)
        january = clock.at(datetime(2027, 1, 1, 20, tzinfo=UTC))
        december = ReconciliationSnapshot.take(period_start=DECEMBER.start, period_end=DECEMBER.end)
        assert _payout(credit).counted_as_stripe_in == december
        _run(january, error=SHORT)
        assert _payout(credit).status == Payout.Status.OWED_MANUALLY
        _send(credit)
        assert _payout(credit).counted_as_stripe_in is None
        _run(january, error=SHORT)
        assert _payout(credit).status == Payout.Status.FAILED

    def it_alerts_again_when_a_credit_chosen_again_is_rejected_again(clock: _Clock):
        _biller()
        credit = _credit(_connected())
        for day in (0, 5):
            clock.at(NOW + timedelta(days=day))
            _send(credit)
            _run(clock.now, error=SHORT)
            assert _payout(credit).give_up(lookup=False)
        sent = EventDelivery.objects.filter(event_key="billing.payout_failed_admin", channel="email")
        pk = _payout(credit).pk
        assert set(sent.values_list("period", flat=True)) == {
            f"payout:{pk}:{kind}:{day}200000" for kind in ("failed", "owed") for day in ("20261214", "20261219")
        }

    def it_says_a_credit_waits_for_a_choice_and_never_to_pay_it_by_hand():
        _biller()
        credit = _credit(_connected())
        _send(credit)
        _run(error=SHORT)
        _payout(credit).give_up(lookup=False)
        failed, owed = [message.body for message in mail.outbox if "Stripe rejected a payout" in message.body]
        assert "it waits for you to choose again" in failed
        assert "it waits for you to choose money or credit" in owed
        assert "by hand" not in failed + owed

    def it_clears_an_unreachable_flag_when_chosen_again():
        credit = _credit(_connected())
        _run()
        Payout.objects.filter(tour_credit=credit).update(failure_reason=PAYOUT_LOOKUP_UNREACHABLE)
        _send(credit)
        assert _state(credit) == LineState.SENDING


def describe_a_rejected_credit_while_payouts_are_off():
    def _rejected(clock: _Clock) -> TourCredit:
        """Recorded and counted in November, chosen on Dec 14, rejected, and then payouts are switched off."""
        _biller()
        credit = _credit(_connected(), recorded=datetime(2026, 11, 20, 20, tzinfo=UTC))
        ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        _send(credit)
        _run(error=SHORT)
        _payouts_off()
        return credit

    def it_is_owed_again_three_days_after_the_choice(clock: _Clock):
        credit = _rejected(clock)
        _run(clock.at(NOW + timedelta(days=2)))
        assert _payout(credit).status == Payout.Status.FAILED
        fake = _run(clock.at(NOW + timedelta(days=4)))
        assert (fake.lookups, fake.transfers) == (1, [])
        assert _payout(credit).status == Payout.Status.OWED_MANUALLY
        assert [_owed_cents(window) for window in (NOVEMBER, DECEMBER)] == [5000, 0]
        assert _still_listed()
        assert _mark(credit) == 1

    def it_is_sent_when_an_earlier_transfer_had_landed(clock: _Clock):
        credit = _rejected(clock)
        _run(clock.at(NOW + timedelta(days=4)), found="tr_landed")
        assert _payout(credit).status == Payout.Status.SENT

    def it_waits_while_stripe_cannot_say(clock: _Clock):
        credit = _rejected(clock)
        with patch("billing.stripe_utils.find_payout_transfers", side_effect=stripe.APIConnectionError("timeout")):
            payouts.run_payouts(clock.at(NOW + timedelta(days=4)))
        assert _payout(credit).status == Payout.Status.FAILED

    def it_leaves_a_row_another_run_has_already_moved(clock: _Clock):
        credit = _rejected(clock)
        run = payouts.PayoutRun()
        Payout.objects.filter(tour_credit=credit).update(status=Payout.Status.SENT)
        payouts._give_up_rejected_choice(_payout(credit).pk, NOW + timedelta(days=4), run)
        assert run.gave_up == 0

    def it_is_owed_at_the_snapshot_of_the_month_it_was_chosen_in(clock: _Clock):
        credit = _rejected(clock)
        clock.at(datetime(2027, 1, 2, 20, tzinfo=UTC))
        with _Stripe():
            december = ReconciliationSnapshot.take(period_start=DECEMBER.start, period_end=DECEMBER.end)
        assert _payout(credit).status == Payout.Status.OWED_MANUALLY
        assert result_from_snapshot(december).owed_now_total_cents == 0
        assert _owed_cents(NOVEMBER) == 5000


def describe_snapshots():
    def it_counts_a_waiting_credit_once_and_not_again_when_it_is_sent_later(clock: _Clock):
        credit = _credit(_connected(), recorded=datetime(2026, 11, 20, 20, tzinfo=UTC))
        november = ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        assert result_from_snapshot(november).owed_now_total_cents == 5000
        assert _payout(credit).counted_owed_in == november
        assert [_owed_cents(window) for window in (NOVEMBER, DECEMBER)] == [5000, 0]
        _send(credit)
        assert len(_run().transfers) == 1
        assert _state(credit, NOVEMBER) == LineState.SENT
        assert [_owed_cents(window) for window in (NOVEMBER, DECEMBER)] == [0, 0]
        clock.at(datetime(2027, 1, 2, 20, tzinfo=UTC))
        december = ReconciliationSnapshot.take(period_start=DECEMBER.start, period_end=DECEMBER.end)
        assert result_from_snapshot(december).owed_now_total_cents == 0
        assert result_from_snapshot(december).stripe_total_cents == 0
        november.refresh_from_db()
        assert result_from_snapshot(november).owed_now_total_cents == 5000

    def it_counts_a_credit_nobody_settles_in_the_month_it_fell_due_only(clock: _Clock):
        _credit(_connected(), recorded=datetime(2026, 11, 30, 2, tzinfo=UTC))
        clock.at(datetime(2026, 12, 1, 10, tzinfo=UTC))
        november = ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        clock.at(datetime(2027, 1, 2, 20, tzinfo=UTC))
        december = ReconciliationSnapshot.take(period_start=DECEMBER.start, period_end=DECEMBER.end)
        clock.at(datetime(2027, 2, 2, 20, tzinfo=UTC))
        january = ReconciliationSnapshot.take(period_start=JANUARY.start, period_end=JANUARY.end)
        owed = [result_from_snapshot(snapshot).owed_now_total_cents for snapshot in (november, december, january)]
        assert owed == [0, 5000, 0]

    @pytest.mark.parametrize(
        ("recorded", "taken_for"),
        [
            pytest.param(datetime(2026, 11, 20, 20, tzinfo=UTC), NOVEMBER, id="recorded in the month"),
            pytest.param(datetime(2026, 11, 29, 20, tzinfo=UTC), DECEMBER, id="fell due in the month"),
        ],
    )
    def it_never_owes_a_credit_the_job_sent_while_the_snapshot_was_being_taken(
        clock: _Clock, recorded: datetime, taken_for: PanelWindow
    ):
        credit = _credit(_connected(), recorded=recorded)
        _run()
        _send(credit)
        _run(error=SHORT)
        assert _payout(credit).status == Payout.Status.FAILED
        clock.at(datetime(2027, 1, 2, 20, tzinfo=UTC))
        read_accounts = payouts._accounts

        def sent_meanwhile(earnings: Any) -> Any:
            """The job's retry lands after the snapshot read the rows and before it changes them."""
            Payout.objects.update(status=Payout.Status.SENT, stripe_transfer_id="tr_meanwhile", sent_at=clock.now)
            return read_accounts(earnings)

        with patch("billing.payouts._accounts", side_effect=sent_meanwhile):
            snapshot = ReconciliationSnapshot.take(period_start=taken_for.start, period_end=taken_for.end)
        assert _payout(credit).status == Payout.Status.SENT
        assert result_from_snapshot(snapshot).owed_now_total_cents == 0

    @pytest.mark.postgres_only
    def it_locks_the_rows_a_snapshot_gives_up():
        credit = _credit(_connected(), recorded=datetime(2026, 11, 20, 20, tzinfo=UTC))
        _run()
        _send(credit)
        _run(error=SHORT)
        with CaptureQueriesContext(connection) as captured:
            ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        assert any('FOR UPDATE OF "billing_payout"' in query["sql"] for query in captured.captured_queries)


def describe_the_digest():
    def it_lists_a_connected_earners_waiting_credit_and_asks_for_the_choice():
        _biller()
        credit = _credit(_connected())
        _run()
        (row,) = _digest_rows()
        assert "money or credit" in row.body and "Tour credit: toured Olivia V." in row.body
        assert "by hand" not in row.title + row.body
        assert _still_listed()
        _send(credit)
        assert not _still_listed()

    def it_lists_a_credit_a_snapshot_recorded_early_only_once_it_falls_due(clock: _Clock):
        _biller()
        credit = _credit(_connected(), recorded=datetime(2026, 11, 30, 20, tzinfo=UTC))
        clock.at(datetime(2026, 12, 1, 10, tzinfo=UTC))
        ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        assert _payout(credit).status == Payout.Status.OWED_MANUALLY
        _run(clock.now)
        assert _digest_rows() == []
        due = clock.at(datetime(2026, 12, 2, 21, tzinfo=UTC))
        _run(due)
        _run(due)
        assert len(_digest_rows()) == 1 and _still_listed()

    def it_does_not_list_a_line_queued_before_the_credit_is_due(clock: _Clock):
        _biller()
        credit = _credit(_connected())
        _run()
        Payout.objects.filter(tour_credit=credit).update(due_at=NOW + timedelta(hours=1))
        assert not _still_listed()

    def it_still_matches_a_line_queued_with_the_old_link():
        _biller()
        credit = _credit(_connected())
        _run()
        old = f"/billing/admin/dashboard/?tab=reconciliation#tour-credit-{credit.pk}"
        EventDelivery.objects.filter(channel="digest").update(url=old)
        assert open_request_urls("billing.tour_credit_owed_admin", _digest_rows()) == {old}

    def it_lists_it_again_when_stripe_gives_up_after_the_line_was_dropped(clock: _Clock):
        _biller()
        credit = _credit(_connected())
        _run()
        _send(credit)
        EventDelivery.objects.update(created_at=NOW)
        DigestAdapter.flush_due(clock.at(NOW + timedelta(days=1)))
        assert _digest_rows() == []
        with _Stripe():
            _payout(credit).give_up("Stripe kept refusing it.")
        assert _still_listed()

    def it_lists_it_again_when_a_mark_is_undone_after_the_line_was_dropped(clock: _Clock):
        _biller()
        credit = _credit(_connected())
        _run()
        _mark(credit, CREDIT)
        EventDelivery.objects.update(created_at=NOW)
        DigestAdapter.flush_due(clock.at(NOW + timedelta(days=1)))
        assert _digest_rows() == []
        payouts.undo_paid_by_hand("tour_credit", credit.pk, credit.earner_id)
        assert _still_listed()


def describe_the_earner():
    def _earner() -> Member:
        user = User.objects.create_user(username="wren", password="pass", email="wren@example.com")
        return user.member  # type: ignore[attr-defined]

    def _rows(earner: Member) -> list[tuple[str, str]]:
        return [(row.state, row.label) for row in payouts.payee_earnings(earner).rows]

    def it_promises_no_day_or_bank_until_someone_chooses(client: Client):
        earner = _earner()
        _connect(earner)
        credit = _credit(earner)
        assert _rows(earner) == [("waiting", "Not paid yet")]
        _run()
        assert _rows(earner) == [("waiting", "Not paid yet")]
        totals = payouts.payee_earnings(earner)
        assert (totals.waiting_cents, totals.owed_cents, totals.upcoming_cents) == (5000, 0, 0)
        client.login(username="wren", password="pass")
        content = client.get(f"{reverse('hub_user_settings')}?tab=payouts").content.decode()
        assert "data-payouts-waiting" in content and "Credits not paid yet" in content
        assert "Paid at month end" not in content and "Sends " not in content
        _send(credit)
        assert _rows(earner) == [("upcoming", "Sending")]
        _run()
        assert _rows(earner) == [("sent", "Sent Dec 14")]
        assert "data-payouts-waiting" not in client.get(f"{reverse('hub_user_settings')}?tab=payouts").content.decode()

    @pytest.mark.parametrize(
        ("paid_as", "label"), [(Payout.PaidAs.CASH, "Paid by hand Dec 14"), (CREDIT, "Paid by credit Dec 14")]
    )
    def it_says_how_a_credit_was_settled_and_counts_it_as_owed_no_longer(paid_as: str, label: str):
        credit = _credit(_connected())
        _mark(credit, paid_as)
        earnings = payouts.payee_earnings(credit.earner)
        assert [(row.state, row.label) for row in earnings.rows] == [("paid", label)]
        assert (earnings.waiting_cents, earnings.owed_cents) == (0, 0)

    @pytest.mark.parametrize("status", [None, *PayoutAccount.Status.values])
    def it_promises_month_end_only_for_what_they_teach_or_run(client: Client, status: str | None):
        earner = _earner()
        if status is not None:
            _connect(earner, status)
        _credit(earner)
        client.login(username="wren", password="pass")
        content = client.get(f"{reverse('hub_user_settings')}?tab=payouts").content.decode()
        assert f'data-payouts-state="{status or "not_set_up"}"' in content
        lead = content[content.index('class="pl-payouts__lead">') :].split("</p>")[0]
        assert "you're paid by hand" not in lead and "nything you earn" not in lead
        assert ("month" not in lead) or ("your share of anything you teach or run" in lead.lower())

    def it_tells_them_they_earned_it_with_no_day_or_bank():
        from billing.notifications import send_tour_credit_earned

        earner = _earner()
        send_tour_credit_earned(_credit(earner))
        (message,) = mail.outbox
        bell = Notification.objects.get(user=earner.user)
        for text in (message.body, str(message.alternatives[0][0]), bell.body):
            assert "tour credit" in text
            assert not any(word in text.lower() for word in ("month end", "end of the month", "bank", "48 hours"))

    def it_invites_only_someone_not_connected_and_does_not_say_when_the_credit_is_paid():
        earner = _earner()
        _credit(earner)
        _credit(_connected("Aster Quill"))
        _run()
        (delivery,) = EventDelivery.objects.filter(event_key="billing.payouts_invite", channel="email")
        assert delivery.target_ref == f"user:{earner.user_id}"
        (message,) = [sent for sent in mail.outbox if "Set up payouts" in sent.body]
        assert "Past Lives pays it as money or as credit on your membership." in message.body
        assert "end of the month" not in message.body


def describe_the_page():
    def it_offers_the_three_choices_on_the_card_and_the_line_behind_a_confirm(client: Client):
        _admin(client)
        credit = _credit(_connected())
        card, line = (client.get(url, _QUERY).content.decode() for url in (_CREDITS, _TRANSACTIONS))
        for label in ("Send through Stripe", "Paid by Hand", "Paid by Credit"):
            assert card.count(f">{label}</button>") == line.count(f">{label}</button>") == 1
        content = card + line
        assert (
            f"send-credits-{credit.earner_id}" in content
            and f"tx-send-tour_credit-{credit.pk}-{credit.earner_id}" in content
        )
        assert _send_url(credit.earner) in content
        for marker in ("data-tour-credit-send-confirm", "data-credit-line-send-confirm"):
            confirm = content[content.index(marker) :][:200]
            assert "Wren Halvorsen" in confirm and "$50.00" in confirm
        assert "Stripe starts sending it within 15 minutes" in content
        assert "Stripe starts sending them within 15 minutes" in content

    def it_names_the_credits_mark_all_paid_would_settle_as_cash(client: Client):
        _admin(client)
        earner = _connected()
        for days in (4, 6):  # one signup's share by hand: they were not paid through Stripe
            offering = ClassOfferingFactory(instructor=earner)
            ClassSessionFactory(class_offering=offering, starts_at=NOW - timedelta(days=days))
            reg = RegistrationFactory(class_offering=offering, amount_paid_cents=10000, stripe_payment_id="")
            Registration.objects.filter(pk=reg.pk).update(confirmed_at=NOW - timedelta(days=7))
        sentence = "This includes $50.00 of tour and referral credits."
        assert sentence not in client.get(_TABLE, _QUERY).content.decode()
        credit = _credit(earner)
        assert sentence in client.get(_TABLE, _QUERY).content.decode()
        _mark(credit)
        assert sentence not in client.get(_TABLE, _QUERY).content.decode()

    def it_says_in_the_lead_that_a_credit_waits_for_a_choice(client: Client):
        _admin(client)
        offering = ClassOfferingFactory(instructor=_connected())  # the lead stands over the people paid a share
        ClassSessionFactory(class_offering=offering, starts_at=NOW - timedelta(days=4))
        reg = RegistrationFactory(class_offering=offering, amount_paid_cents=10000, stripe_payment_id="")
        Registration.objects.filter(pk=reg.pk).update(confirmed_at=NOW - timedelta(days=7))
        content = client.get(_TABLE, _QUERY).content.decode()
        assert "A tour or referral credit waits for you to choose money or credit." in content

    def it_names_the_choice_in_the_guidance():
        from core.guidance import GUIDANCE

        steps = " ".join(GUIDANCE["admin.reconciliation"].steps)
        assert "Send through Stripe, Paid by Hand or Paid by Credit" in steps

    @pytest.mark.parametrize("why", ["no account", "paused", "payouts off"])
    def it_leaves_send_out_and_refuses_a_crafted_post_when_stripe_cannot_pay_them(client: Client, why: str):
        _admin(client)
        earner = _member("Wren Halvorsen")
        if why != "no account":
            _connect(earner, PayoutAccount.Status.PAUSED if why == "paused" else PayoutAccount.Status.ACTIVE)
        if why == "payouts off":
            _payouts_off()
        credit = _credit(earner)
        content = client.get(_CREDITS, _QUERY).content.decode()
        assert "data-tour-credit-mark-credit" in content
        assert "data-tour-credit-send" not in content and _send_url(earner) not in content
        response = client.post(_send_url(earner), {"lines": f"tour_credit:{credit.pk}"})
        assert "Automatic payouts are not on for this person" in response.headers["HX-Trigger"]
        assert not Payout.objects.exists()

    def it_chooses_and_then_says_it_changed(client: Client):
        user = _admin(client)
        credit = _credit(_connected())
        data = {"lines": f"tour_credit:{credit.pk}"}
        with _Stripe() as fake:
            response = client.post(_send_url(credit.earner), data)
        assert (response.status_code, fake.transfers) == (204, [])
        assert "Stripe starts sending 1 credit within 15 minutes." in response.headers["HX-Trigger"]
        assert _payout(credit).stripe_chosen_by == user
        assert CHANGED in client.post(_send_url(credit.earner), data).headers["HX-Trigger"]
        content = client.get(_TRANSACTIONS, _QUERY).content.decode()
        assert "Sending through Stripe" in content and "data-tour-credit-mark-paid" not in content

    def it_counts_several_credits_in_the_toast(client: Client):
        _admin(client)
        earner = _connected()
        lines = ",".join(f"tour_credit:{_credit(earner).pk}" for _ in range(2))
        response = client.post(_send_url(earner), {"lines": lines})
        assert "Stripe starts sending 2 credits within 15 minutes." in response.headers["HX-Trigger"]

    def it_answers_400_and_404_for_lines_that_are_not_credits(client: Client):
        _admin(client)
        url = _send_url(_connected())
        assert client.post(url, {"lines": "tour_credit:x"}).status_code == 400
        assert client.post(url, {"lines": "class:3"}).status_code == 404

    def it_marks_one_line_paid_by_hand_or_by_credit(client: Client):
        _admin(client)
        earner = _connected()
        by_hand, by_credit = _credit(earner), _credit(earner)
        urls = [reverse("billing_reconciliation_mark_paid", args=["tour_credit", c.pk]) for c in (by_hand, by_credit)]
        assert "Marked paid by hand." in client.post(urls[0], {"payee": earner.pk, "cents": 5000}).headers["HX-Trigger"]
        posted = client.post(urls[1], {"payee": earner.pk, "cents": 5000, "paid_as": "credit"})
        assert "Marked paid by credit." in posted.headers["HX-Trigger"]
        assert (_payout(by_hand).paid_as, _payout(by_credit).paid_as) == (Payout.PaidAs.CASH, CREDIT)

    def it_refuses_credit_on_another_kind_of_line_and_an_unknown_value(client: Client):
        _admin(client)
        url = reverse("billing_reconciliation_mark_paid", args=["class", 1])
        assert client.post(url, {"payee": 1, "paid_as": "credit"}).status_code == 404
        assert client.post(url, {"payee": 1, "paid_as": "barter"}).status_code == 400

    def it_refuses_anyone_who_cannot_mark_a_credit_paid(client: Client):
        credit = _credit(_connected())
        _biller()
        User.objects.create_user(username="plain", password="pass", email="plain@example.com")
        for username in ("plain", "credit-biller"):
            client.login(username=username, password="pass")
            data = {"lines": f"tour_credit:{credit.pk}"}
            assert client.post(_send_url(credit.earner), data).status_code == 403
            mark = reverse("billing_reconciliation_mark_row_paid", args=["tour_credit", credit.earner_id])
            assert client.post(mark, {**_QUERY, **data}).status_code == 403
        assert not Payout.objects.exists()


def describe_the_digest_link():
    def _link(credit: TourCredit) -> str:
        return reverse("billing_reconciliation_tour_credit", args=[credit.pk])

    def _lands(client: Client, credit: TourCredit) -> str:
        """Where the link redirects, less the dashboard's path."""
        return client.get(_link(credit)).url.partition("?tab=credits&")[2]

    def it_opens_the_month_the_credit_is_owed_in_with_the_choice(client: Client, clock: _Clock):
        _admin(client)
        _biller()
        credit = _credit(_connected(), recorded=datetime(2026, 11, 20, 20, tzinfo=UTC))
        _run(clock.at(datetime(2026, 11, 25, 20, tzinfo=UTC)))
        (row,) = _digest_rows()
        clock.at(NOW)
        response = client.get(row.url, follow=True)
        assert response.redirect_chain[0][0].endswith(f"start=2026-11-01&end=2026-11-30#tour-credit-{credit.pk}")
        content = response.content.decode()
        assert f'id="tour-credit-{credit.pk}"' in content and "data-tour-credit-send" in content

    def it_ends_today_in_the_current_month(client: Client):
        _admin(client)
        credit = _credit(_connected())
        assert _lands(client, credit) == f"start=2026-12-01&end=2026-12-14#tour-credit-{credit.pk}"

    def it_follows_the_month_that_counts_it(client: Client, clock: _Clock):
        """Recorded Nov 30 and due Dec 2: owed in December, though its line is November's before and once sent."""
        _admin(client)
        credit = _credit(_connected(), recorded=datetime(2026, 11, 30, 20, tzinfo=UTC))
        december, november = "start=2026-12-01", "start=2026-11-01&end=2026-11-30"
        clock.at(datetime(2026, 12, 1, 20, tzinfo=UTC))
        assert _lands(client, credit).startswith(november)
        clock.at(NOW)
        assert _lands(client, credit).startswith(december)
        _run()
        _mark(credit, CREDIT)
        assert _lands(client, credit).startswith(december)
        payouts.undo_paid_by_hand("tour_credit", credit.pk, credit.earner_id)
        _send(credit)
        _run()
        assert _lands(client, credit).startswith(november)
        assert _state(credit, NOVEMBER) == LineState.SENT

    def it_answers_404_for_no_such_credit_and_keeps_to_the_tabs_gate(client: Client):
        _admin(client)
        credit, other = _credit(_connected()), _credit(_member("Aster Quill"))
        assert client.get(reverse("billing_reconciliation_tour_credit", args=[other.pk + 1000])).status_code == 404
        User.objects.create_user(username="plain", password="pass", email="plain@example.com")
        client.login(username="plain", password="pass")
        assert client.get(_link(credit)).status_code == 403
        user = User.objects.create_user(username="earner", password="pass", email="earner@example.com")
        TourCredit.objects.filter(pk=credit.pk).update(earner=user.member)  # type: ignore[attr-defined]
        client.login(username="earner", password="pass")
        assert client.get(_link(credit)).status_code == 302
        assert client.get(_link(other)).status_code == 404
