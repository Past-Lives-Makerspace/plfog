"""#1490 part 5: a class paid partly or wholly with gift credit pays its payees their full share, and Reconciliation
shows the credit part, the card part, Stripe's fee on the card part only, and a Gift Credit card."""

from __future__ import annotations

import csv
import io
import itertools
import threading
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
import stripe
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.urls import reverse

from billing import payouts
from billing.credit_spend import give_back, hold_for_registration, paid_parts, retake_for_paid_registration
from billing.models import (
    BillingSettings,
    Credit,
    GiftCertificate,
    PaymentRefund,
    Payout,
    PayoutAccount,
    PayoutTransfer,
    ReconciliationSnapshot,
    ShareReversal,
    StripeFeeRecord,
)
from billing.payments_panel import PanelWindow
from billing.reconciliation import (
    GiftCreditSummary,
    build_reconciliation,
    gift_credit_summary,
    result_from_snapshot,
    stream_reconciliation_csv,
)
from billing.scope import PaymentsScope
from billing.stripe_utils import SentTransfer
from billing import stripe_fees
from billing.spec.financials import give_financials
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.billing.factories import PaymentRefundFactory
from tests.billing.payout_fakes import sent_transfer
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
_codes = itertools.count(1)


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
    bs.save()


def _turn_on() -> None:
    BillingSettings.objects.filter(pk=1).update(connect_enabled=True, payouts_on_since=NOW - timedelta(days=60))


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


def _certificate(cents: int = 10000, *, issued_at: datetime = NOW - timedelta(days=30)) -> GiftCertificate:
    number = next(_codes)
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Jordan",
        buyer_name="Jordan Lee",
        buyer_email="jordan@example.com",
        code=f"PL-TEST-{number:04d}",
        stripe_payment_id=f"pi_cert{number}",
        issued_at=issued_at,
    )
    line = Credit.objects.create(
        unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT
    )
    Credit.objects.filter(pk=line.pk).update(created_at=issued_at)
    return certificate


def _redeem(member: Member, certificate: GiftCertificate, *, at: datetime = NOW - timedelta(days=29)) -> None:
    cents = certificate.amount_cents
    lines = [
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=-cents, certificate=certificate, kind=Credit.Kind.REDEEMED
        ),
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=cents, member=member, certificate=certificate, kind=Credit.Kind.REDEEMED
        ),
    ]
    Credit.objects.filter(pk__in=[line.pk for line in lines]).update(created_at=at)


def _spend(registration: Registration, cents: int, certificate: GiftCertificate | None, *, at: datetime) -> None:
    line = Credit.objects.create(
        unit=Credit.Unit.DOLLARS,
        amount=-cents,
        member=registration.member,
        certificate=certificate,
        kind=Credit.Kind.SPENT,
        registration=registration,
    )
    Credit.objects.filter(pk=line.pk).update(created_at=at)


def _class_paid(
    instructor: Member,
    *,
    price: int = 8500,
    credit: list[tuple[GiftCertificate | None, int]] | None = None,
    pi: str = "pi_card",
    paid_at: datetime = NOW - timedelta(days=10),
    class_at: datetime = NOW - timedelta(days=3),
    title: str = "",
) -> Registration:
    """A confirmed signup paid ``price``: ``credit`` from these certificates (None for credit with none), the card the rest."""
    credit = [] if credit is None else credit
    offering = ClassOfferingFactory(instructor=instructor, title=title or f"Gift Paid Class {next(_codes)}")
    ClassSessionFactory(class_offering=offering, starts_at=class_at)
    student = MemberFactory()
    credit_cents = sum(cents for _, cents in credit)
    reg: Registration = RegistrationFactory(
        class_offering=offering,
        member=student,
        amount_paid_cents=price,
        credit_cents=credit_cents,
        stripe_payment_id=pi if price > credit_cents else "",
    )
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=paid_at)
    reg.refresh_from_db()
    for certificate, cents in credit:
        _spend(reg, cents, certificate, at=paid_at)
    return reg


class _Stripe:
    """The Stripe calls a share's send makes, mocked. ``refuse`` names the certificate (or "card") whose transfer is
    refused; ``unanswered`` makes every transfer time out; ``found`` is what the lookup returns."""

    def __init__(
        self, *, refuse: Any = None, unanswered: bool = False, found: list[SentTransfer] | None = None
    ) -> None:
        self.refuse = refuse
        self.unanswered = unanswered
        self.found = found or []
        self.transfers: list[dict[str, Any]] = []
        self.lookups: list[int] = []

    def __enter__(self) -> _Stripe:
        def transfer(**kwargs: Any) -> str:
            self.transfers.append(kwargs)
            part = kwargs["metadata"].get("certificate_pk", "card")
            if self.unanswered:
                raise stripe.APIConnectionError("Request timed out.")
            if self.refuse is not None and part == str(self.refuse):
                raise stripe.InvalidRequestError("Insufficient funds in your Stripe balance.", param=None)
            return f"tr_{len(self.transfers)}"

        def lookup(*, payout_pk: int, created_after: Any) -> list[SentTransfer]:
            self.lookups.append(payout_pk)
            return self.found

        self._patches = [
            patch("billing.stripe_utils.find_payout_transfers", side_effect=lookup),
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
# Every spend line names the certificate whose money it spends
# ---------------------------------------------------------------------------


def describe_a_members_spend():
    def it_draws_the_oldest_certificate_first_one_line_per_certificate():
        member = MemberFactory()
        older, newer = _certificate(3000), _certificate(5000)
        _redeem(member, older, at=NOW - timedelta(days=20))
        _redeem(member, newer, at=NOW - timedelta(days=10))
        reg = RegistrationFactory(status=Registration.Status.PENDING, member=member)

        hold_for_registration(reg, member, price_cents=4000, shown_cents=4000)

        spent = list(Credit.objects.held_by(reg).order_by("pk").values_list("certificate_id", "amount"))
        assert spent == [(older.pk, -3000), (newer.pk, -1000)]

    def it_draws_credit_with_no_certificate_behind_it_last():
        member = MemberFactory()
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=2000, member=member, kind=Credit.Kind.REFUNDED)
        certificate = _certificate(3000)
        _redeem(member, certificate)
        reg = RegistrationFactory(status=Registration.Status.PENDING, member=member)

        hold_for_registration(reg, member, price_cents=4000, shown_cents=4000)

        spent = list(Credit.objects.held_by(reg).order_by("pk").values_list("certificate_id", "amount"))
        assert spent == [(certificate.pk, -3000), (None, -1000)]

    def it_leaves_a_newer_certificate_alone_when_the_oldest_covers_the_spend():
        member = MemberFactory()
        older, newer = _certificate(5000), _certificate(5000)
        _redeem(member, older, at=NOW - timedelta(days=20))
        _redeem(member, newer, at=NOW - timedelta(days=10))
        reg = RegistrationFactory(status=Registration.Status.PENDING, member=member)

        hold_for_registration(reg, member, price_cents=4000, shown_cents=4000)

        assert list(Credit.objects.held_by(reg).values_list("certificate_id", "amount")) == [(older.pk, -4000)]

    def it_takes_a_paid_signups_credit_again_oldest_first():
        member = MemberFactory()
        certificate = _certificate(3000)
        _redeem(member, certificate)
        reg = RegistrationFactory(member=member)

        taken = retake_for_paid_registration(reg, member_id=member.pk, cents=2500)

        assert taken == 2500
        assert list(Credit.objects.held_by(reg).values_list("certificate_id", "amount")) == [(certificate.pk, -2500)]

    def it_gives_credit_back_to_the_certificate_it_was_drawn_from():
        member = MemberFactory()
        certificate = _certificate(5000)
        _redeem(member, certificate)
        reg = RegistrationFactory(status=Registration.Status.PENDING, member=member)
        hold_for_registration(reg, member, price_cents=4000, shown_cents=4000)

        give_back(reg, 1500)

        restored = Credit.objects.get(kind=Credit.Kind.RESTORED)
        assert (restored.member_id, restored.certificate_id, restored.amount) == (member.pk, certificate.pk, 1500)
        assert Credit.objects.member_sources(member.pk) == [(certificate.pk, 2500)]


def describe_paid_parts():
    def it_splits_a_signup_into_its_card_part_and_each_certificates_credit():
        older, newer = _certificate(), _certificate()
        reg = _class_paid(_payee(), price=8500, credit=[(older, 2500), (newer, 1500)])

        parts = paid_parts(reg)

        assert parts.card_cents == 4500
        assert parts.credit_cents_by_certificate == {older.pk: 2500, newer.pk: 1500}
        assert (parts.has_credit, parts.credit_without_certificate) == (True, False)

    def it_takes_off_card_refunds_and_credit_given_back():
        certificate = _certificate()
        reg = _class_paid(_payee(), price=8500, credit=[(certificate, 4000)])
        PaymentRefundFactory(registration=reg, amount_cents=1000, status=PaymentRefund.Status.SUCCEEDED)
        # A card part refunded as credit is new credit for the member, not money this signup was paid with.
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=500, member=reg.member, kind=Credit.Kind.REFUNDED, registration=reg
        )
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=4000,
            member=reg.member,
            certificate=certificate,
            kind=Credit.Kind.RESTORED,
            registration=reg,
        )

        parts = paid_parts(reg)

        assert (parts.card_cents, parts.credit_cents_by_certificate) == (3500, {})

    def it_has_no_card_part_without_a_stripe_payment():
        reg = _class_paid(_payee(), price=4000, credit=[(None, 4000)])

        parts = paid_parts(reg)

        assert (parts.card_cents, parts.credit_without_certificate) == (0, True)


# ---------------------------------------------------------------------------
# The payee rule: a branch of goes_through_stripe, never a second rule
# ---------------------------------------------------------------------------


def _earning(reg: Registration) -> payouts.Earning:
    return payouts._earnings(payouts._registrations().filter(pk=reg.pk), [])[0]


def describe_the_payee_rule():
    def it_sends_a_share_paid_by_card_and_certificate_credit_through_stripe():
        reg = _class_paid(_payee(), credit=[(_certificate(), 4000)])
        assert _earning(reg).paid_through_stripe is True

    def it_sends_a_share_paid_all_in_credit_through_stripe():
        reg = _class_paid(_payee(), price=4000, credit=[(_certificate(), 4000)])
        assert reg.stripe_payment_id == ""
        assert _earning(reg).paid_through_stripe is True

    def it_owes_by_hand_a_share_paid_with_credit_no_certificate_is_behind():
        reg = _class_paid(_payee(), credit=[(None, 4000)])
        assert _earning(reg).paid_through_stripe is False

    def it_owes_by_hand_a_card_part_that_never_went_through_stripe():
        reg = _class_paid(_payee(), credit=[(_certificate(), 4000)], pi="legacy-1")
        assert _earning(reg).paid_through_stripe is False


# ---------------------------------------------------------------------------
# Sending: the card part from the class's charge, each credit part from its certificate's
# ---------------------------------------------------------------------------


def describe_sending_a_credit_paid_share():
    def it_pays_the_full_share_in_a_card_transfer_and_a_certificate_transfer():
        _turn_on()
        instructor = _payee()
        certificate = _certificate()
        reg = _class_paid(instructor, price=8500, credit=[(certificate, 4000)])

        with _Stripe() as fake:
            run = payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert (run.created, run.sent) == (1, 1)
        assert (payout.amount_cents, payout.status, payout.stripe_transfer_id) == (5950, Payout.Status.SENT, "tr_1")
        assert fake.transfers == [
            {
                "amount_cents": 3150,
                "destination": f"acct_{instructor.pk}",
                "source_transaction": "ch_pi_card",
                "idempotency_key": f"payout-{payout.pk}-a1",
                "metadata": {"payout_pk": str(payout.pk)},
            },
            {
                "amount_cents": 2800,
                "destination": f"acct_{instructor.pk}",
                "source_transaction": f"ch_{certificate.stripe_payment_id}",
                "idempotency_key": f"payout-{payout.pk}-g{certificate.pk}-a1",
                "metadata": {"payout_pk": str(payout.pk), "certificate_pk": str(certificate.pk)},
            },
        ]
        row = PayoutTransfer.objects.get()
        assert (row.payout, row.certificate, row.amount_cents, row.stripe_transfer_id) == (
            payout,
            certificate,
            2800,
            "tr_2",
        )
        assert str(row) == f"$28.00 of payout {payout.pk} from certificate {certificate.pk}"

    def it_pays_a_share_paid_all_in_credit_from_the_certificate_alone():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), price=4000, credit=[(certificate, 4000)])

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.SENT, "")
        assert [(t["amount_cents"], t["source_transaction"]) for t in fake.transfers] == [
            (2800, f"ch_{certificate.stripe_payment_id}")
        ]

    def it_owes_by_hand_a_share_whose_credit_has_no_certificate():
        _turn_on()
        reg = _class_paid(_payee(), credit=[(None, 4000)])

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert (payout.status, payout.owed_reason) == (
            Payout.Status.OWED_MANUALLY,
            Payout.OwedReason.NOT_THROUGH_STRIPE,
        )
        assert fake.transfers == []

    def it_keeps_a_landed_part_and_retries_only_the_refused_one():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])

        with _Stripe(refuse=certificate.pk):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.FAILED, "tr_1")
        assert not PayoutTransfer.objects.exists()

        Payout.objects.filter(pk=payout.pk).update(attempted_at=NOW - timedelta(days=2))
        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout.refresh_from_db()
        assert payout.status == Payout.Status.SENT
        assert [t["idempotency_key"] for t in fake.transfers] == [f"payout-{payout.pk}-g{certificate.pk}-a2"]

    def it_stays_pending_when_stripe_does_not_answer_and_looks_each_part_up_next_time():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])

        with _Stripe(unanswered=True):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)
        assert payout.status == Payout.Status.PENDING

        with _Stripe(
            found=[sent_transfer("tr_card", 4200), sent_transfer("tr_gift", 2800, certificate_pk=certificate.pk)]
        ) as fake:
            payouts.run_payouts(NOW)

        payout.refresh_from_db()
        assert (payout.status, payout.stripe_transfer_id) == (Payout.Status.SENT, "tr_card")
        assert PayoutTransfer.objects.get().stripe_transfer_id == "tr_gift"
        assert fake.lookups == [payout.pk]
        assert fake.transfers == []

    def it_never_owes_by_hand_a_share_part_of_which_was_sent():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])
        with _Stripe(refuse=certificate.pk):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)

        with _Stripe():
            gave_up = payout.give_up("Given up by a snapshot.", lookup=False)

        assert gave_up is False
        assert payout.status == Payout.Status.FAILED
        assert "Part of this share was already sent" in payout.failure_reason

    def it_marks_the_share_sent_when_the_give_up_lookup_finds_every_part():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])
        with _Stripe(refuse=certificate.pk):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)

        with _Stripe(found=[sent_transfer("tr_late", 2800, certificate_pk=certificate.pk)]):
            gave_up = payout.give_up("Not sent within 3 days.")

        assert gave_up is False
        assert payout.status == Payout.Status.SENT
        assert PayoutTransfer.objects.get().stripe_transfer_id == "tr_late"

    def it_owes_by_hand_a_share_none_of_whose_parts_was_sent():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])
        with _Stripe(refuse="card"):
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)

        with _Stripe():
            gave_up = payout.give_up("Not sent within 3 days.")

        assert gave_up is True
        assert payout.status == Payout.Status.OWED_MANUALLY

    def it_refuses_a_part_that_would_take_a_certificate_past_what_it_was_paid():
        _turn_on()
        certificate = _certificate(5000)
        earlier = Payout.objects.create(
            registration=_class_paid(_payee(), price=4000, credit=[(certificate, 4000)]),
            payee=MemberFactory(),
            amount_cents=2800,
            due_at=NOW - timedelta(days=1),
            status=Payout.Status.SENT,
        )
        PayoutTransfer.objects.create(
            payout=earlier, certificate=certificate, amount_cents=4000, stripe_transfer_id="tr_old"
        )
        reg = _class_paid(_payee(), price=4000, credit=[(certificate, 4000)])

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert payout.status == Payout.Status.FAILED
        assert "would pass the $50.00 it was paid" in payout.failure_reason
        assert fake.transfers == []
        assert certificate.transfer_room_cents() == 1000


def describe_a_share_paid_partly_by_hand():
    """Fix round 1: money staff marked paid by hand never reached Stripe, so no share of it leaves a certificate."""

    def it_owes_the_share_by_hand_and_sends_nothing_from_the_certificate():
        _turn_on()
        certificate = _certificate(10000)
        reg = _class_paid(_payee(), price=10000, credit=[(certificate, 2000)], pi="")
        Registration.objects.filter(pk=reg.pk).update(hand_paid_cents=8000)

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert (payout.status, payout.owed_reason) == (
            Payout.Status.OWED_MANUALLY,
            Payout.OwedReason.NOT_THROUGH_STRIPE,
        )
        assert fake.transfers == []
        assert certificate.transfer_room_cents() == 10000


def describe_credit_a_refund_gave_back_spent_again():
    """Fix round 1: a refund gives credit back and reverses its share, so that credit can pay a share again."""

    def it_counts_reversed_parts_as_room_and_sends_from_the_balance_when_the_charge_is_used_up():
        _turn_on()
        certificate = _certificate(4000)
        first = Payout.objects.create(
            registration=_class_paid(_payee(), price=4000, credit=[(certificate, 4000)]),
            payee=MemberFactory(),
            amount_cents=2800,
            reversed_cents=2800,
            due_at=NOW - timedelta(days=5),
            status=Payout.Status.TAKEN_BACK,
        )
        PayoutTransfer.objects.create(
            payout=first, certificate=certificate, amount_cents=2800, reversed_cents=2800, stripe_transfer_id="tr_old"
        )
        reg = _class_paid(_payee(), price=4000, credit=[(certificate, 4000)])

        with _Stripe() as fake:
            payouts.run_payouts(NOW)

        payout = Payout.objects.get(registration=reg)
        assert payout.status == Payout.Status.SENT
        assert [(t["amount_cents"], t["source_transaction"]) for t in fake.transfers] == [(2800, None)]
        assert PayoutTransfer.objects.get(payout=payout).from_charge is False
        assert (certificate.transfer_room_cents(), certificate.charge_room_cents()) == (1200, 1200)

    def it_sends_without_a_source_charge_when_asked_to():
        from unittest.mock import MagicMock

        from billing import stripe_utils

        with patch("billing.stripe_utils._get_stripe_client") as client:
            client.return_value.v1.transfers.create.return_value = MagicMock(id="tr_bal")
            transfer_id = stripe_utils.create_transfer(
                amount_cents=2800, destination="acct_1", source_transaction=None, idempotency_key="k", metadata={}
            )

        assert transfer_id == "tr_bal"
        assert "source_transaction" not in client.return_value.v1.transfers.create.call_args.kwargs["params"]


def describe_two_shares_sent_from_one_certificate_at_once():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_never_lets_the_transfers_pass_the_certificates_charge():
        MembershipPlanFactory()  # a transactional spec runs after a flush, which took the migrations' seeded plan
        certificate = _certificate(5000)
        rows = []
        for _ in range(2):
            instructor = _payee()
            reg = _class_paid(instructor, price=4000, credit=[(certificate, 4000)])
            rows.append(
                Payout.objects.create(
                    registration=reg, payee=instructor, amount_cents=2800, due_at=NOW - timedelta(days=1)
                )
            )
        start = threading.Barrier(len(rows))

        def slow_transfer(**kwargs: Any) -> str:
            time.sleep(0.3)  # inside the certificate's lock: without it both would read $50 of room
            return f"tr_{kwargs['idempotency_key']}"

        def send(pk: int) -> None:
            try:
                start.wait()
                payouts._send_one(pk, NOW, [], payouts.PayoutRun())
            finally:
                connection.close()

        with (
            patch("billing.stripe_utils.find_payout_transfers", return_value=[]),
            patch("billing.stripe_utils.charge_for_payment_intent", return_value="ch_gift"),
            patch("billing.stripe_utils.create_transfer", side_effect=slow_transfer),
            patch("billing.notifications.notify_admins_payout_failed"),
        ):
            threads = [threading.Thread(target=send, args=(row.pk,)) for row in rows]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        assert PayoutTransfer.objects.filter(certificate=certificate).count() == 1
        assert sorted(Payout.objects.values_list("status", flat=True)) == [Payout.Status.FAILED, Payout.Status.SENT]
        assert certificate.transfer_room_cents() == 2200


def describe_the_stripe_calls_for_a_part():
    def it_finds_each_part_with_its_certificate():
        from unittest.mock import MagicMock

        from billing import stripe_utils

        card = MagicMock(id="tr_card", metadata={"payout_pk": "7"}, amount=4200, created=2)
        gift = MagicMock(id="tr_gift", metadata={"payout_pk": "7", "certificate_pk": "3"}, amount=2800, created=1)
        with patch("billing.stripe_utils._get_stripe_client") as client:
            client.return_value.v1.transfers.list.return_value.auto_paging_iter.side_effect = lambda: iter([card, gift])
            found = stripe_utils.find_payout_transfers(payout_pk=7, created_after=NOW)
        assert [(t.id, t.part, t.amount_cents) for t in found] == [
            ("tr_gift", (3, ""), 2800),
            ("tr_card", (None, ""), 4200),
        ]

    def it_keys_a_credit_parts_reversal_by_its_certificate():
        from billing import stripe_utils

        with patch("billing.stripe_utils._get_stripe_client") as client:
            client.return_value.v1.transfers.reversals.create.return_value.id = "trr_1"
            stripe_utils.reverse_transfer(
                transfer_id="tr_2", amount_cents=2800, refund_pk=5, payout_pk=7, certificate_pk=3
            )

        options = client.return_value.v1.transfers.reversals.create.call_args.kwargs["options"]
        assert options == {"idempotency_key": "payout-reversal-5-7-g3"}


# ---------------------------------------------------------------------------
# Taking a refunded share back, part by part
# ---------------------------------------------------------------------------


def describe_taking_back_a_credit_paid_share():
    def it_reverses_the_card_part_then_the_certificate_part():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])
        with _Stripe():
            payouts.run_payouts(NOW)
        payout = Payout.objects.get(registration=reg)
        refund = PaymentRefundFactory(
            registration=reg,
            amount_cents=8500,
            credit_cents=4000,
            status=PaymentRefund.Status.SUCCEEDED,
            share_decision=PaymentRefund.ShareDecision.TAKE_BACK,
        )
        reversals: list[dict[str, Any]] = []

        def reverse(**kwargs: Any) -> str:
            reversals.append(kwargs)
            return f"trr_{len(reversals)}"

        with (
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", side_effect=reverse),
        ):
            payouts.take_back(refund.pk, NOW)

        assert reversals == [
            {"transfer_id": "tr_1", "amount_cents": 3150, "refund_pk": refund.pk, "payout_pk": payout.pk},
            {
                "transfer_id": "tr_2",
                "amount_cents": 2800,
                "refund_pk": refund.pk,
                "payout_pk": payout.pk,
                "certificate_pk": certificate.pk,
            },
        ]
        payout.refresh_from_db()
        assert (payout.status, payout.reversed_cents) == (Payout.Status.TAKEN_BACK, 5950)
        assert PayoutTransfer.objects.get().reversed_cents == 2800
        assert list(ShareReversal.objects.values_list("transfer__certificate_id", "amount_cents")) == [
            (None, 3150),
            (certificate.pk, 2800),
        ]
        refund.refresh_from_db()
        assert (refund.share_reversed_cents, refund.stripe_transfer_reversal_id) == (5950, "trr_1")

    def it_reverses_the_credit_part_when_the_refund_gave_back_only_credit():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])
        with _Stripe():
            payouts.run_payouts(NOW)
        refund = PaymentRefundFactory(
            registration=reg,
            amount_cents=4000,
            credit_cents=4000,
            status=PaymentRefund.Status.SUCCEEDED,
            share_decision=PaymentRefund.ShareDecision.TAKE_BACK,
        )

        with (
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", return_value="trr_gift") as reverse,
        ):
            payouts.take_back(refund.pk, NOW)

        assert [(c.kwargs["transfer_id"], c.kwargs["amount_cents"]) for c in reverse.call_args_list] == [("tr_2", 2800)]

    def it_takes_from_the_other_part_what_the_returned_part_cannot_give():
        refund = PaymentRefund(amount_cents=1000, credit_cents=1000)
        card = payouts.ReversiblePart(None, "tr_card", 3000)
        gift = payouts.ReversiblePart(PayoutTransfer(certificate_id=1), "tr_gift", 500)

        plan = payouts._reversal_plan(refund, [card, gift], 1200)

        assert [(part.stripe_transfer_id, cents) for part, cents in plan] == [("tr_card", 700), ("tr_gift", 500)]

    def it_reverses_only_the_part_left_after_a_try_stripe_did_not_answer():
        _turn_on()
        certificate = _certificate()
        reg = _class_paid(_payee(), credit=[(certificate, 4000)])
        with _Stripe():
            payouts.run_payouts(NOW)
        refund = PaymentRefundFactory(
            registration=reg,
            amount_cents=8500,
            credit_cents=4000,
            status=PaymentRefund.Status.SUCCEEDED,
            share_decision=PaymentRefund.ShareDecision.TAKE_BACK,
        )
        answers = iter(["trr_card", stripe.APIConnectionError("Request timed out.")])

        def first_only(**kwargs: Any) -> str:
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with (
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", side_effect=first_only),
        ):
            payouts.take_back(refund.pk, NOW)
        assert ShareReversal.objects.count() == 1

        with (
            patch("billing.stripe_utils.find_transfer_reversal", return_value=None),
            patch("billing.stripe_utils.reverse_transfer", return_value="trr_gift") as reverse,
        ):
            payouts.take_back(refund.pk, NOW)

        assert [call.kwargs["transfer_id"] for call in reverse.call_args_list] == ["tr_2"]
        assert ShareReversal.objects.count() == 2


# ---------------------------------------------------------------------------
# Reconciliation: the credit part, the card part and Stripe's fee on the card part only
# ---------------------------------------------------------------------------


def _recorded_fee(pi: str, fee: int) -> None:
    StripeFeeRecord.objects.create(
        stripe_payment_intent_id=pi,
        status=StripeFeeRecord.Status.RECORDED,
        account=StripeFeeRecord.Account.ACTIVE,
        stripe_balance_transaction_id=f"txn_{pi}",
        amount_cents=4500,
        fee_cents=fee,
        net_cents=4500 - fee,
        available_on=NOW - timedelta(days=2),
    )


def _line(result: Any, reg: Registration) -> Any:
    return next(line for line in result.lines if (line.source_kind, line.source_pk) == ("class", reg.pk))


def describe_a_reconciliation_line_paid_with_credit():
    def it_counts_at_full_gross_with_its_credit_and_card_parts():
        reg = _class_paid(MemberFactory(), credit=[(_certificate(), 4000)])

        line = _line(build_reconciliation(window=DECEMBER), reg)

        assert (line.gross_cents, line.credit_cents, line.card_cents, line.net_cents) == (8500, 4000, 4500, 8500)

    def it_takes_stripes_fee_from_the_card_charge_alone():
        reg = _class_paid(MemberFactory(), credit=[(_certificate(), 4000)])
        _recorded_fee("pi_card", 161)

        assert _line(build_reconciliation(window=DECEMBER), reg).stripe_fee_cents == 161

    def it_counts_a_part_paid_by_hand_apart_from_the_card_with_no_fee_on_it():
        reg = _class_paid(MemberFactory(), price=8500, credit=[(_certificate(), 4000)])
        Registration.objects.filter(pk=reg.pk).update(hand_paid_cents=1500)
        hand_only = _class_paid(MemberFactory(), price=3000, credit=[(_certificate(), 1000)], pi="")
        Registration.objects.filter(pk=hand_only.pk).update(hand_paid_cents=2000)

        result = build_reconciliation(window=DECEMBER)
        line, other = _line(result, reg), _line(result, hand_only)

        assert (line.card_cents, line.credit_cents, line.hand_cents) == (3000, 4000, 1500)
        assert line.paid_parts == [(3000, "card"), (4000, "credit"), (1500, "by hand")]
        assert (other.card_cents, other.stripe_fee_cents, other.paid_parts) == (
            0,
            0,
            [(1000, "credit"), (2000, "by hand")],
        )

    def it_reads_no_fee_on_a_line_paid_all_in_credit():
        reg = _class_paid(MemberFactory(), price=3500, credit=[(_certificate(), 3500)])

        line = _line(build_reconciliation(window=DECEMBER), reg)

        assert (line.card_cents, line.stripe_fee_cents, line.stripe_net_cents) == (0, 0, 0)


# ---------------------------------------------------------------------------
# The Gift Credit card: sold, spent and outstanding
# ---------------------------------------------------------------------------


def _december_gifts() -> dict[str, Any]:
    """Nov: $100 sold and redeemed, $20 spent. Dec: $75 sold on two codes, $40 spent, $15 given back, $10 still a hold."""
    member = MemberFactory()
    november = _certificate(10000, issued_at=datetime(2026, 11, 10, 18, tzinfo=UTC))
    _redeem(member, november, at=datetime(2026, 11, 15, 18, tzinfo=UTC))
    earlier = _class_paid(MemberFactory(), price=2000, credit=[], paid_at=datetime(2026, 11, 20, 18, tzinfo=UTC))
    Registration.objects.filter(pk=earlier.pk).update(member=member)
    earlier.refresh_from_db()
    _spend(earlier, 2000, november, at=datetime(2026, 11, 20, 18, tzinfo=UTC))
    sold = [
        _certificate(5000, issued_at=datetime(2026, 12, 5, 18, tzinfo=UTC)),
        _certificate(2500, issued_at=datetime(2026, 12, 6, 18, tzinfo=UTC)),
    ]
    paid = _class_paid(
        MemberFactory(),
        price=8500,
        credit=[],
        paid_at=datetime(2026, 12, 8, 18, tzinfo=UTC),
        title="Wheel Throwing Basics",
    )
    Registration.objects.filter(pk=paid.pk).update(member=member, credit_cents=4000)
    paid.refresh_from_db()
    _spend(paid, 4000, november, at=datetime(2026, 12, 7, 18, tzinfo=UTC))
    hold = RegistrationFactory(status=Registration.Status.PENDING, member=member)
    _spend(hold, 1000, november, at=datetime(2026, 12, 9, 18, tzinfo=UTC))
    restored = Credit.objects.create(
        unit=Credit.Unit.DOLLARS,
        amount=1500,
        member=member,
        certificate=november,
        kind=Credit.Kind.RESTORED,
        registration=paid,
    )
    Credit.objects.filter(pk=restored.pk).update(created_at=datetime(2026, 12, 10, 18, tzinfo=UTC))
    return {"member": member, "sold": sold, "paid": paid}


def describe_the_gift_credit_summary():
    def it_is_not_shown_before_the_first_certificate_is_issued():
        assert gift_credit_summary(DECEMBER) is None
        assert build_reconciliation(window=DECEMBER).gift_credit is None

    def it_rolls_the_outstanding_total_forward_through_sold_returned_and_spent():
        _december_gifts()

        gift = gift_credit_summary(DECEMBER)

        assert gift is not None
        assert (gift.start_cents, gift.sold_cents, gift.sold_count) == (8000, 7500, 2)
        assert (gift.returned_cents, gift.returned_count, gift.spent_cents, gift.spent_count) == (1500, 1, 4000, 1)
        assert (gift.end_members_cents, gift.end_codes_cents, gift.end_cents) == (5500, 7500, 13000)
        assert gift.start_cents + gift.sold_cents + gift.returned_cents - gift.spent_cents == gift.end_cents
        assert gift.is_quiet is False

    def it_compares_with_the_month_before():
        _december_gifts()

        gift = gift_credit_summary(DECEMBER)

        assert gift is not None
        assert (gift.period_label, gift.previous_label) == ("December 2026", "November")
        assert (gift.sold_delta.direction, gift.sold_delta.cents, gift.sold_delta.arrow) == ("down", 2500, "▼")
        assert (gift.spent_delta.direction, gift.spent_delta.cents, gift.spent_delta.arrow) == ("up", 2000, "▲")
        assert (gift.outstanding_delta.direction, gift.outstanding_delta.cents) == ("up", 5000)
        assert gift.outstanding_delta.label == "Nov 30"

    def it_says_there_is_nothing_to_compare_with_and_when_nothing_changed():
        _december_gifts()

        november = gift_credit_summary(PanelWindow(start=date(2026, 11, 1), end=date(2026, 11, 30)))
        january = gift_credit_summary(PanelWindow(start=date(2027, 1, 1), end=date(2027, 1, 31)))

        assert november is not None and january is not None
        assert (november.sold_delta.direction, november.sold_delta.label) == ("none", "October")
        assert january.is_quiet is True
        assert (january.outstanding_delta.direction, january.outstanding_delta.label) == ("same", "Dec 31")

    def it_compares_other_dates_with_as_many_days_just_before_them():
        _december_gifts()

        gift = gift_credit_summary(PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 10)))

        assert gift is not None
        assert (gift.period_label, gift.previous_label) == ("these dates", "the previous 10 days")

    def it_shows_stripes_fee_on_certificates_sold_only_once_every_one_is_read():
        sold = _december_gifts()["sold"]
        _recorded_fee(sold[0].stripe_payment_id, 175)
        assert cast_gift(gift_credit_summary(DECEMBER)).fee_cents is None

        _recorded_fee(sold[1].stripe_payment_id, 103)

        assert cast_gift(gift_credit_summary(DECEMBER)).fee_cents == 278

    def it_is_frozen_in_a_snapshot_and_read_back():
        _december_gifts()
        result = build_reconciliation(window=DECEMBER)
        snapshot = ReconciliationSnapshot.objects.create(
            period_start=DECEMBER.start,
            period_end=DECEMBER.end,
            results=result.to_snapshot_dict(),
            grand_total_cents=result.grand_total_cents,
        )

        assert result_from_snapshot(snapshot).gift_credit == result.gift_credit
        snapshot.results = {**snapshot.results, "gift_credit": None}  # one taken before part 5 carries none
        snapshot.save(update_fields=["results"])
        assert result_from_snapshot(snapshot).gift_credit is None

    def it_is_never_shown_on_scoped_reports():
        _december_gifts()
        instructor = MemberFactory()
        scope = PaymentsScope(everything=False, instructor_id=instructor.pk, member_id=instructor.pk)

        assert scope.scope_reconciliation(build_reconciliation(window=DECEMBER)).gift_credit is None

    def it_reads_stripes_fee_on_every_issued_certificate():
        certificate = _certificate()
        queryset, field = stripe_fees.paid_sources()["gift_certificate"]
        assert list(queryset.values_list(field, flat=True)) == [certificate.stripe_payment_id]


def cast_gift(gift: GiftCreditSummary | None) -> GiftCreditSummary:
    assert gift is not None
    return gift


# ---------------------------------------------------------------------------
# The tab, the CSV and the print page
# ---------------------------------------------------------------------------


DECEMBER_QUERY = {"start": "2026-12-01", "end": "2026-12-31"}


def _login_admin(client: Client) -> None:
    give_financials(User.objects.create_superuser(username="treasurer", password="pass", email="treasurer@example.com"))
    client.login(username="treasurer", password="pass")


def describe_the_reconciliation_pages():
    @pytest.fixture
    def gifts() -> dict[str, Any]:
        found = _december_gifts()
        _recorded_fee("pi_card", 161)
        return found

    def it_shows_the_credit_parts_the_fee_and_the_gift_credit_card_on_the_tab(client: Client, gifts: dict[str, Any]):
        _login_admin(client)

        lines = client.get(reverse("billing_admin_transactions_table"), DECEMBER_QUERY).content.decode()

        assert '$45.00 card</span> · <span class="pl-recon-part">$40.00 credit' in lines
        assert "Stripe fee $1.61 on the card part" in lines
        page = client.get(reverse("billing_admin_credits_table"), DECEMBER_QUERY).content.decode()
        assert "data-recon-gift" in page
        assert "Outstanding on Dec 31" in page
        assert "$55.00 on members' balances, $75.00 on codes not yet redeemed" in page

    def it_says_the_total_is_unchanged_in_dates_with_no_gift_credit(client: Client, gifts: dict[str, Any]):
        _login_admin(client)

        page = client.get(reverse("billing_admin_credits_table"), {"start": "2027-01-01", "end": "2027-01-31"})

        assert "No gift certificates were sold or spent in January 2027" in page.content.decode()

    def it_lists_credit_lines_and_the_gift_credit_rows_in_the_csv(gifts: dict[str, Any]):
        result = build_reconciliation(window=DECEMBER)

        body = b"".join(stream_reconciliation_csv(result).streaming_content).decode()
        rows = list(csv.reader(io.StringIO(body)))

        assert ["Paid with credit", "In the total above"] in rows
        assert [
            "2026-12-08",
            gifts["paid"].member.finance_name,
            "Wheel Throwing Basics",
            "85.00",
            "45.00",
            "40.00",
            "0.00",
            "1.61",
        ] in rows
        assert ["Paid with credit (1)", "", "", "85.00", "45.00", "40.00", "0.00", "1.61"] in rows
        assert ["Gift credit", "Spent on payments", "1", "-40.00"] in rows
        assert ["Gift credit", "Outstanding on 2026-12-31", "", "130.00"] in rows
        assert ["Gift credit", "Stripe fee on certificates sold", "", ""] in rows

    def it_prints_the_credit_lines_and_the_gift_credit_roll_forward(client: Client, gifts: dict[str, Any]):
        _login_admin(client)

        printed = client.get(reverse("billing_admin_reconciliation_print"), DECEMBER_QUERY).content.decode()

        assert "Paid with Credit (in the total above)" in printed
        assert "Gift Credit (not in the total above)" in printed
        assert "= Outstanding on Dec 31" in printed
