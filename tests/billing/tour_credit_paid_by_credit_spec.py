"""#1774: a tour or referral credit can be marked Paid by credit.

The earner took the $50 as credit on their membership, so the credit closes like Paid by hand but no money left Past
Lives: it counts on the Tour and Referral Credits card apart from cash paid, and in no cash Paid by hand total.
Names are made up.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from billing import payouts
from billing.models import Payout, ReconciliationSnapshot, TourCredit
from billing.payments_panel import PanelWindow
from billing.payouts import LinePayout, LineState
from billing.reconciliation import (
    RecipientKind,
    AuditStatus,
    ReconciliationResult,
    build_reconciliation,
    mark_row_paid_by_hand,
    result_from_snapshot,
    stream_reconciliation_csv,
)
from billing.spec.financials import give_financials
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
_TABLE = "/billing/admin/reconciliation/table/"
_PRINT = "/billing/admin/reconciliation/print/"
_QUERY = {"start": "2026-12-01", "end": "2026-12-31"}
CREDIT = Payout.PaidAs.CREDIT


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


def _member(name: str, **kwargs: Any) -> Member:
    return MemberFactory(full_legal_name=name, preferred_name="", **kwargs)


def _credit(earner: Member, *, recorded: datetime | None = None) -> TourCredit:
    """A $50 tour credit; payouts are off, so it is owed by hand."""
    credit = TourCredit.objects.create(
        kind=TourCredit.Kind.TOUR,
        earner=earner,
        new_member=_member("Olivia Vantongeren", join_date=date(2026, 11, 30)),
        matched_by=TourCredit.MatchedBy.EMAIL,
        origin=TourCredit.Origin.JOINED,
    )
    TourCredit.objects.filter(pk=credit.pk).update(created_at=recorded or NOW - timedelta(days=5))
    credit.refresh_from_db()
    return credit


def _registration(instructor: Member) -> Registration:
    """A $100 signup paid Dec 2 for a class held Dec 5: $70 to ``instructor``, owed now."""
    offering = ClassOfferingFactory(instructor=instructor)
    ClassSessionFactory(class_offering=offering, starts_at=datetime(2026, 12, 5, 18, tzinfo=UTC))
    reg = RegistrationFactory(class_offering=offering, amount_paid_cents=10000, stripe_payment_id="pi_1774")
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=datetime(2026, 12, 2, 18, tzinfo=UTC))
    reg.refresh_from_db()
    return reg


def _row(result: ReconciliationResult, kind: RecipientKind, member: Member) -> Any:
    return next(alloc for alloc in result.groups[kind] if alloc.recipient_id == member.pk)


def _admin(client: Client) -> User:
    user = User.objects.create_superuser(username="credit-boss", password="pass", email="credit-boss@example.com")
    give_financials(user)
    client.login(username="credit-boss", password="pass")
    return user


def _mark_url(kind: str, member: Member) -> str:
    return reverse("billing_reconciliation_mark_row_paid", args=[kind, member.pk])


def describe_paid_by_credit():
    def it_closes_the_credit_and_keeps_it_out_of_every_cash_total():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        keys = {("tour_credit", credit.pk)}
        assert mark_row_paid_by_hand(DECEMBER, ("tour_credit", earner.pk), keys, by=None, paid_as=CREDIT) == 1
        result = build_reconciliation(window=DECEMBER)
        (card,) = result.tour_credit_rows
        assert (card.owed_cents, card.paid_cents, card.credit_cents) == (0, 0, 5000)
        row = _row(result, RecipientKind.TOUR_CREDIT, earner)
        assert (row.owed_now_cents, row.paid_by_hand_cents) == (0, 0)
        assert result.paid_by_hand_total_cents == 0

    def it_leaves_the_earners_class_share_owed_and_cash_untouched():
        earner = _member("Wren Halvorsen")
        _registration(earner)
        credit = _credit(earner)
        mark_row_paid_by_hand(
            DECEMBER, ("tour_credit", earner.pk), {("tour_credit", credit.pk)}, by=None, paid_as=CREDIT
        )
        row = _row(build_reconciliation(window=DECEMBER), RecipientKind.INSTRUCTOR, earner)
        assert (row.owed_now_cents, row.paid_by_hand_cents) == (7000, 0)

    def it_counts_an_earlier_credit_paid_by_credit_in_the_dates_it_was_owed():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner, recorded=datetime(2026, 11, 30, 20, tzinfo=UTC))
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, earner.pk)], by=None, paid_as=CREDIT)
        (card,) = build_reconciliation(window=DECEMBER).tour_credit_rows
        assert (card.owed_cents, card.credit_cents) == (0, 5000)

    def it_says_paid_by_credit_and_the_day_on_the_line():
        line = LinePayout(LineState.PAID_BY_CREDIT, paid_by_hand_at=NOW)
        assert (line.badge.label, line.export_label, line.paid_by_credit) == (
            "Paid by credit Dec 14",
            "Paid by credit 2026-12-14",
            True,
        )


def describe_refusals():
    def it_refuses_credit_for_any_share_but_a_tour_credit():
        earner = _member("Wren Halvorsen")
        reg = _registration(earner)
        with pytest.raises(ValueError, match="Only a tour or referral credit"):
            payouts.mark_paid_by_hand([("class", reg.pk, earner.pk)], by=None, paid_as=CREDIT)
        with pytest.raises(ValueError, match="Tour and Referral Credits row"):
            mark_row_paid_by_hand(DECEMBER, ("instructor", earner.pk), {("class", reg.pk)}, by=None, paid_as=CREDIT)
        assert not reg.payouts.exists()

    def it_refuses_credit_on_a_payout_row_with_no_tour_credit():
        earner = _member("Wren Halvorsen")
        payout = Payout(
            registration=_registration(earner),
            payee=earner,
            amount_cents=7000,
            due_at=NOW,
            status=Payout.Status.OWED_MANUALLY,
        )
        with pytest.raises(ValueError, match="cannot be paid by credit"):
            payout.mark_paid_by_hand(by=None, at=NOW, due_at=NOW, amount_cents=5000, paid_as=CREDIT)

    def it_answers_404_for_credit_on_another_row_kind_and_400_for_a_bad_value(client: Client):
        _admin(client)
        earner = _member("Wren Halvorsen")
        reg = _registration(earner)
        lines = {**_QUERY, "lines": f"class:{reg.pk}"}
        assert client.post(_mark_url("instructor", earner), {**lines, "paid_as": "credit"}).status_code == 404
        assert client.post(_mark_url("instructor", earner), {**lines, "paid_as": "barter"}).status_code == 400
        assert not reg.payouts.exists()


def describe_the_page():
    def it_offers_paid_by_credit_beside_mark_paid_behind_a_confirm(client: Client):
        _admin(client)
        earner = _member("Wren Halvorsen")
        _credit(earner)
        content = client.get("/billing/admin/credits/table/", _QUERY).content.decode()
        assert content.index("data-tour-credit-mark-paid>Paid by Hand<") < content.index(
            "data-tour-credit-mark-credit>Paid by Credit<"
        )
        assert f"mark-credits-credit-{earner.pk}" in content
        assert "data-tour-credit-credit-confirm" in content
        assert "paid_as: &#x27;credit&#x27;" in content or "paid_as: 'credit'" in content
        assert '<th scope="col" class="pl-tx-num">Paid by credit</th>' in content

    def it_records_who_and_when_and_undo_puts_it_back_in_owed(client: Client):
        user = _admin(client)
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        data = {**_QUERY, "lines": f"tour_credit:{credit.pk}", "cents": 5000, "paid_as": "credit"}
        response = client.post(_mark_url("tour_credit", earner), data)
        assert response.status_code == 204
        assert "Marked 1 credit paid by credit." in response.headers["HX-Trigger"]
        payout = Payout.objects.get(tour_credit=credit)
        assert (payout.paid_as, payout.paid_by_hand_at, payout.paid_by_hand_by) == (CREDIT, NOW, user)
        assert payout.is_paid_by_credit
        content = client.get("/billing/admin/transactions/table/", _QUERY).content.decode()
        assert "data-recon-undo-credit" in content
        assert "Paid by credit Dec 14" in content
        undo = reverse("billing_reconciliation_undo_paid", args=["tour_credit", credit.pk])
        assert client.post(undo, {"payee": earner.pk}).status_code == 204
        payout.refresh_from_db()
        assert (payout.paid_as, payout.paid_by_hand_at, payout.paid_by_hand_by) == (Payout.PaidAs.CASH, None, None)
        (card,) = build_reconciliation(window=DECEMBER).tour_credit_rows
        assert (card.owed_cents, card.credit_cents) == (5000, 0)

    def it_prints_the_paid_by_credit_column(client: Client):
        _admin(client)
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, earner.pk)], by=None, paid_as=CREDIT)
        response = client.get(_PRINT, _QUERY)
        assert response.status_code == 200
        content = response.content.decode()
        assert '<th class="r">Paid by credit</th>' in content
        assert "Paid by credit Dec 14" in content


def describe_snapshots():
    def _snapshot(results: dict[str, Any]) -> ReconciliationSnapshot:
        return ReconciliationSnapshot.objects.create(
            period_start=DECEMBER.start, period_end=DECEMBER.end, grand_total_cents=0, results=results
        )

    def it_freezes_paid_by_credit_on_the_card():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, earner.pk)], by=None, paid_as=CREDIT)
        frozen = result_from_snapshot(_snapshot(build_reconciliation(window=DECEMBER).to_snapshot_dict()))
        assert [row.credit_cents for row in frozen.tour_credit_rows] == [5000]

    def it_reads_a_snapshot_taken_before_paid_by_credit_as_none():
        _credit(_member("Wren Halvorsen"))
        results = build_reconciliation(window=DECEMBER).to_snapshot_dict()
        for row in results["tour_credit_rows"]:
            del row["credit_cents"]
        frozen = result_from_snapshot(_snapshot(results))
        assert [row.credit_cents for row in frozen.tour_credit_rows] == [0]


def describe_the_csv_and_audit():
    def it_exports_a_credit_paid_by_credit_in_its_own_column():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, earner.pk)], by=None, paid_as=CREDIT)
        response = stream_reconciliation_csv(build_reconciliation(window=DECEMBER), scoped=False)
        body = b"".join(response.streaming_content).decode()  # type: ignore[arg-type]
        rows = list(csv.reader(io.StringIO(body)))
        header = rows.index(["Member", "Credits", "Owed", "Paid", "Paid by credit"])
        assert rows[header + 1] == ["Wren Halvorsen", "1", "0.00", "0.00", "50.00"]

    def it_keeps_an_earlier_credit_paid_by_credit_in_the_audit():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner, recorded=datetime(2026, 11, 30, 20, tzinfo=UTC))
        payouts.mark_paid_by_hand([("tour_credit", credit.pk, earner.pk)], by=None, paid_as=CREDIT)
        audit = build_reconciliation(window=DECEMBER).audit_lines
        (line,) = [line for line in audit if (line.source_kind, line.source_pk) == ("tour_credit", credit.pk)]
        assert [(share.cents, share.status) for share in line.shares] == [(5000, AuditStatus.PAID_BY_CREDIT)]
