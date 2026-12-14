"""#1702: a class signup paid with two card charges (#1583) sends each share from both charges, split by what each
holds, and Reconciliation reads Stripe's fee on both."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import stripe

from billing import payouts, stripe_fees, stripe_utils
from billing.models import (
    BillingSettings,
    Credit,
    GiftCertificate,
    PaymentRefund,
    Payout,
    PayoutAccount,
    PayoutTransfer,
    ShareReversal,
    StripeFeeRecord,
    TransferPart,
)
from billing.payments_panel import PanelWindow
from billing.reconciliation import build_reconciliation
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.billing.factories import PaymentRefundFactory
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
_serial = itertools.count(1)


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture(autouse=True)
def _split() -> None:
    bs = BillingSettings.load()
    bs.class_instructor_percent = Decimal("70")
    bs.class_guild_percent = Decimal("10")
    bs.class_pl_percent = Decimal("20")
    bs.connect_enabled = True
    bs.payouts_on_since = NOW - timedelta(days=60)
    bs.save()


def _payee() -> Member:
    member: Member = MemberFactory()
    PayoutAccount.objects.create(
        member=member,
        stripe_account_id=f"acct_{member.pk}",
        livemode=False,
        status=PayoutAccount.Status.ACTIVE,
        active_since=NOW - timedelta(days=50),
    )
    return member


def _paid_twice(instructor: Member, *, first: int = 4000, balance: int = 6000, credit: int = 0) -> Registration:
    """A confirmed signup paid ``first`` by card at checkout, then ``balance`` through a Payment Link."""
    offering = ClassOfferingFactory(instructor=instructor, title=f"Two Charge Class {next(_serial)}")
    ClassSessionFactory(class_offering=offering, starts_at=NOW - timedelta(days=3))
    reg: Registration = RegistrationFactory(
        class_offering=offering,
        member=MemberFactory(),
        amount_paid_cents=first + balance + credit,
        credit_cents=credit,
        stripe_payment_id="pi_first",
        balance_payment_id="pi_link" if balance else "",
        balance_paid_cents=balance,
    )
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=NOW - timedelta(days=10))
    reg.refresh_from_db()
    return reg


def _certificate(cents: int) -> GiftCertificate:
    number = next(_serial)
    return GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=f"PL-TWO-{number:04d}",
        stripe_payment_id=f"pi_cert{number}",
        issued_at=NOW - timedelta(days=30),
    )


def _card_refund(reg: Registration, cents: int, charge: str) -> None:
    PaymentRefundFactory(
        registration=reg, amount_cents=cents, payment_intent_id=charge, status=PaymentRefund.Status.SUCCEEDED
    )


def _part(transfer: dict[str, Any]) -> str:
    metadata = transfer["metadata"]
    return metadata.get("certificate_pk") or metadata.get("payment_intent") or "first"


class _Stripe:
    """The Stripe calls a share's send makes, mocked. ``refuse`` names the part refused ("first", a charge or a
    certificate pk); ``unanswered`` times every transfer out; ``found`` is the lookup's answer by (certificate, charge)."""

    def __init__(
        self,
        *,
        refuse: str | None = None,
        unanswered: bool = False,
        found: dict[tuple[int | None, str | None], str] | None = None,
    ) -> None:
        self.refuse = refuse
        self.unanswered = unanswered
        self.found = found or {}
        self.transfers: list[dict[str, Any]] = []
        self.lookups: list[tuple[int | None, str | None]] = []

    def __enter__(self) -> _Stripe:
        def transfer(**kwargs: Any) -> str:
            self.transfers.append(kwargs)
            if self.unanswered:
                raise stripe.APIConnectionError("Request timed out.")
            if _part(kwargs) == self.refuse:
                raise stripe.InvalidRequestError("Insufficient funds in your Stripe balance.", param=None)
            return f"tr_{len(self.transfers)}"

        def lookup(
            *,
            payout_pk: int,
            created_after: Any,
            certificate_pk: int | None = None,
            payment_intent_id: str | None = None,
        ) -> str | None:
            self.lookups.append((certificate_pk, payment_intent_id))
            return self.found.get((certificate_pk, payment_intent_id))

        self._patches = [
            patch("billing.stripe_utils.find_payout_transfer", side_effect=lookup),
            patch(
                "billing.stripe_utils.charge_for_payment_intent",
                side_effect=lambda payment_intent_id: f"ch_{payment_intent_id}",
            ),
            patch("billing.stripe_utils.create_transfer", side_effect=transfer),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for p in self._patches:
            p.stop()


# ---------------------------------------------------------------------------
# Sending: one transfer per charge, split by what each holds, the newest charge first
# ---------------------------------------------------------------------------


def describe_sending_a_share_paid_with_two_charges():
    def it_sends_one_transfer_from_each_charge_split_by_what_each_holds():
        instructor = _payee()
        reg = _paid_twice(instructor)

        with _Stripe() as fake:
            run = payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert (run.created, run.sent) == (1, 1)
        assert (payout.amount_cents, payout.status, payout.stripe_transfer_id) == (7000, Payout.Status.SENT, "tr_2")
        assert fake.transfers == [
            {
                "amount_cents": 4200,
                "destination": f"acct_{instructor.pk}",
                "source_transaction": "ch_pi_link",
                "idempotency_key": f"payout-{payout.pk}-b-a1",
                "metadata": {"payout_pk": str(payout.pk), "payment_intent": "pi_link"},
            },
            {
                "amount_cents": 2800,
                "destination": f"acct_{instructor.pk}",
                "source_transaction": "ch_pi_first",
                "idempotency_key": f"payout-{payout.pk}-a1",
                "metadata": {"payout_pk": str(payout.pk)},
            },
        ]
        row = PayoutTransfer.objects.get()
        assert (row.certificate_id, row.payment_intent_id, row.amount_cents, row.stripe_transfer_id) == (
            None,
            "pi_link",
            4200,
            "tr_1",
        )
        assert str(row) == f"$42.00 of payout {payout.pk} from pi_link"

    def it_never_asks_the_first_charge_for_more_than_it_holds():
        reg = _paid_twice(_payee(), first=1000, balance=9000)

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        assert [(_part(t), t["amount_cents"]) for t in fake.transfers] == [("pi_link", 6300), ("first", 700)]
        assert Payout.objects.get(registration=reg).status == Payout.Status.SENT

    def it_splits_by_what_each_charge_still_holds_after_a_refund():
        reg = _paid_twice(_payee())
        _card_refund(reg, 2000, "pi_link")

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert payout.amount_cents == 5600
        assert [(_part(t), t["amount_cents"]) for t in fake.transfers] == [("pi_link", 2800), ("first", 2800)]

    def it_sends_from_the_first_charge_alone_once_the_second_is_refunded_in_full():
        reg = _paid_twice(_payee())
        _card_refund(reg, 6000, "pi_link")

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert [(t["idempotency_key"], t["amount_cents"]) for t in fake.transfers] == [(f"payout-{payout.pk}-a1", 2800)]
        assert not PayoutTransfer.objects.exists()

    def it_sends_from_the_second_charge_alone_once_the_first_is_refunded_in_full():
        reg = _paid_twice(_payee())
        _card_refund(reg, 4000, "pi_first")

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert [(t["idempotency_key"], t["amount_cents"]) for t in fake.transfers] == [
            (f"payout-{payout.pk}-b-a1", 4200)
        ]
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.SENT, "")
        assert PayoutTransfer.objects.get().payment_intent_id == "pi_link"

    def it_sends_both_card_parts_before_a_certificates():
        certificate = _certificate(2000)
        reg = _paid_twice(_payee(), credit=2000)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=-2000,
            member=reg.member,
            certificate=certificate,
            kind=Credit.Kind.SPENT,
            registration=reg,
        )

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        assert [(_part(t), t["amount_cents"]) for t in fake.transfers] == [
            ("pi_link", 4200),
            ("first", 2800),
            (str(certificate.pk), 1400),
        ]

    def it_keeps_a_landed_part_and_retries_only_the_refused_one():
        reg = _paid_twice(_payee())

        with _Stripe(refuse="first"):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.FAILED, "")
        assert PayoutTransfer.objects.get().stripe_transfer_id == "tr_1"

        Payout.objects.filter(pk=payout.pk).update(attempted_at=NOW - timedelta(days=2))
        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout.refresh_from_db()
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.SENT, "tr_1")
        assert [t["idempotency_key"] for t in fake.transfers] == [f"payout-{payout.pk}-a2"]

    def it_looks_each_part_up_by_its_charge_after_stripe_gave_no_answer():
        reg = _paid_twice(_payee())

        with _Stripe(unanswered=True):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)
        assert payout.status == Payout.Status.PENDING

        with _Stripe(found={(None, "pi_link"): "tr_link", (None, None): "tr_first"}) as fake:
            payouts.run_payouts(NOW)

        payout.refresh_from_db()
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.SENT, "tr_first")
        assert PayoutTransfer.objects.get().stripe_transfer_id == "tr_link"
        assert fake.lookups == [(None, "pi_link"), (None, None)]
        assert fake.transfers == []

    def it_marks_the_share_sent_when_the_give_up_lookup_finds_both_parts():
        reg = _paid_twice(_payee())
        with _Stripe(refuse="pi_link"):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)

        assert not PayoutTransfer.objects.exists()

        with _Stripe(found={(None, "pi_link"): "tr_link", (None, None): "tr_first"}) as fake:
            gave_up = payout.give_up("Given up by a snapshot.")

        assert gave_up is False
        payout.refresh_from_db()
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.SENT, "tr_first")
        assert fake.lookups == [(None, "pi_link"), (None, None)]

    def it_sends_a_share_in_one_card_part_when_no_charge_holds_anything():
        reg = _paid_twice(_payee())
        _card_refund(reg, 6000, "pi_link")
        _card_refund(reg, 4000, "pi_first")

        assert Payout(registration=reg, amount_cents=500).transfer_parts() == [TransferPart(None, 500)]


# ---------------------------------------------------------------------------
# Taking back: both charges' transfers are card parts
# ---------------------------------------------------------------------------


def describe_taking_back_a_share_sent_from_two_charges():
    def it_reverses_the_second_charges_transfer_then_the_firsts():
        reg = _paid_twice(_payee())
        with _Stripe():
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)
        refund = PaymentRefundFactory(
            registration=reg,
            amount_cents=10000,
            status=PaymentRefund.Status.SUCCEEDED,
            share_decision=PaymentRefund.ShareDecision.TAKE_BACK,
        )

        with (
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", side_effect=lambda **kw: f"trr_{kw['transfer_id']}") as rev,
        ):
            payouts.take_back(refund.pk, NOW)

        assert [call.kwargs for call in rev.call_args_list] == [
            {
                "transfer_id": "tr_1",
                "amount_cents": 4200,
                "refund_pk": refund.pk,
                "payout_pk": payout.pk,
                "second_charge": True,
            },
            {"transfer_id": "tr_2", "amount_cents": 2800, "refund_pk": refund.pk, "payout_pk": payout.pk},
        ]
        payout.refresh_from_db()
        assert (payout.status, payout.reversed_cents) == (Payout.Status.TAKEN_BACK, 7000)
        assert PayoutTransfer.objects.get().reversed_cents == 4200
        assert ShareReversal.objects.count() == 2


def describe_the_stripe_calls_for_a_second_charges_part():
    def it_finds_the_part_sent_from_the_charge_it_was_asked_for():
        first = MagicMock(id="tr_first", metadata={"payout_pk": "7"})
        link = MagicMock(id="tr_link", metadata={"payout_pk": "7", "payment_intent": "pi_link"})
        with patch("billing.stripe_utils._get_stripe_client") as client:
            client.return_value.v1.transfers.list.return_value.auto_paging_iter.side_effect = lambda: iter(
                [link, first]
            )
            assert stripe_utils.find_payout_transfer(payout_pk=7, created_after=NOW) == "tr_first"
            assert stripe_utils.find_payout_transfer(payout_pk=7, created_after=NOW, payment_intent_id="pi_link") == (
                "tr_link"
            )
            assert stripe_utils.find_payout_transfer(payout_pk=7, created_after=NOW, payment_intent_id="pi_x") is None

    def it_keys_a_second_charges_reversal_apart_from_the_firsts():
        with patch("billing.stripe_utils._get_stripe_client") as client:
            client.return_value.v1.transfers.reversals.create.return_value.id = "trr_1"
            stripe_utils.reverse_transfer(
                transfer_id="tr_1", amount_cents=4200, refund_pk=5, payout_pk=7, second_charge=True
            )

        options = client.return_value.v1.transfers.reversals.create.call_args.kwargs["options"]
        assert options == {"idempotency_key": "payout-reversal-5-7-b"}

    def it_allows_one_row_per_charge_and_never_a_row_with_neither_source():
        from django.db import IntegrityError, transaction

        reg = _paid_twice(_payee())
        payout = Payout.objects.create(
            registration=reg, payee=reg.class_offering.instructor, amount_cents=7000, due_at=NOW
        )
        PayoutTransfer.objects.create(
            payout=payout, payment_intent_id="pi_link", amount_cents=4200, stripe_transfer_id="t"
        )
        with pytest.raises(IntegrityError), transaction.atomic():
            PayoutTransfer.objects.create(
                payout=payout, payment_intent_id="pi_link", amount_cents=1, stripe_transfer_id="u"
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            PayoutTransfer.objects.create(payout=payout, amount_cents=1, stripe_transfer_id="v")


# ---------------------------------------------------------------------------
# Stripe's fee: both charges' records, and the find pass lists the second charge
# ---------------------------------------------------------------------------


def _recorded_fee(pi: str, amount: int, fee: int) -> None:
    StripeFeeRecord.objects.create(
        stripe_payment_intent_id=pi,
        status=StripeFeeRecord.Status.RECORDED,
        account=StripeFeeRecord.Account.ACTIVE,
        stripe_balance_transaction_id=f"txn_{pi}",
        amount_cents=amount,
        fee_cents=fee,
        net_cents=amount - fee,
        available_on=NOW - timedelta(days=2),
    )


def _line(reg: Registration) -> Any:
    result = build_reconciliation(window=DECEMBER)
    return next(line for line in result.lines if (line.source_kind, line.source_pk) == ("class", reg.pk))


def describe_stripes_fee_on_a_signup_paid_with_two_charges():
    def it_adds_both_charges_fees_and_nets():
        reg = _paid_twice(MemberFactory())
        _recorded_fee("pi_first", 4000, 146)
        _recorded_fee("pi_link", 6000, 204)

        line = _line(reg)

        assert line.stripe_payment_intent_ids == ["pi_first", "pi_link"]
        assert (line.stripe_fee_cents, line.stripe_net_cents) == (350, 9650)

    def it_stays_unknown_while_either_charge_is_not_read():
        reg = _paid_twice(MemberFactory())
        _recorded_fee("pi_first", 4000, 146)
        StripeFeeRecord.objects.create(stripe_payment_intent_id="pi_link")

        line = _line(reg)

        assert (line.stripe_fee_cents, line.stripe_net_cents) == (None, None)

    def it_reads_one_charges_fee_on_a_signup_paid_once():
        reg = _paid_twice(MemberFactory(), first=10000, balance=0)
        _recorded_fee("pi_first", 10000, 320)

        line = _line(reg)

        assert line.stripe_payment_intent_ids == ["pi_first"]
        assert line.stripe_fee_cents == 320

    def it_adds_a_pending_record_for_the_second_charge():
        _paid_twice(MemberFactory())

        assert stripe_fees.add_missing_records() == 2
        assert set(StripeFeeRecord.objects.values_list("stripe_payment_intent_id", flat=True)) == {
            "pi_first",
            "pi_link",
        }
