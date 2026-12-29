"""#1311 part 2: tour and referral credits on Reconciliation.

Each credit is a $50 line with no payment behind it. Its money is held once: in its earner's first
producer row (instructor, orientor, manager, cubby payee, artist), else in their own Tour and
Referral Credits row, which the page shows as a card. The card reads the same lines and only
displays. Credits count in no Collected, guild or Past Lives figure. Names are made up.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from billing.models import BillingSettings, Payout, ReconciliationSnapshot, TourCredit
from billing.payments_panel import PanelWindow
from billing.payouts import LineState, ShareNotOwedError, freeze_split
from billing.reconciliation import (
    RecipientKind,
    ReconciliationResult,
    build_reconciliation,
    mark_row_paid_by_hand,
    result_from_snapshot,
    stream_reconciliation_csv,
)
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from membership.models import Member, OrientationBooking
from tests.membership.factories import MemberFactory, OrientationBookingFactory, OrientationSlotFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 14, 20, 0, tzinfo=UTC)
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
NOVEMBER = PanelWindow(start=date(2026, 11, 1), end=date(2026, 11, 30))
_TABLE = "/billing/admin/reconciliation/table/"
_CREDITS = "/billing/admin/credits/table/"
_TRANSACTIONS = "/billing/admin/transactions/table/"
_QUERY = {"start": "2026-12-01", "end": "2026-12-31"}


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture(autouse=True)
def _split() -> None:
    """The 70/10/20 class split; payouts stay off, so every share and credit is owed by hand."""
    settings_obj = BillingSettings.load()
    settings_obj.class_instructor_percent = Decimal("70")
    settings_obj.class_guild_percent = Decimal("10")
    settings_obj.class_pl_percent = Decimal("20")
    settings_obj.save()


def _member(name: str, **kwargs: Any) -> Member:
    return MemberFactory(full_legal_name=name, preferred_name="", **kwargs)


def _credit(earner: Member, *, kind: str = TourCredit.Kind.TOUR, recorded: datetime | None = None) -> TourCredit:
    joined = _member("Olivia Vantongeren", join_date=date(2026, 11, 30))
    credit = TourCredit.objects.create(
        kind=kind,
        earner=earner,
        new_member=joined,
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
    reg = RegistrationFactory(class_offering=offering, amount_paid_cents=10000, stripe_payment_id="pi_1311")
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=datetime(2026, 12, 2, 18, tzinfo=UTC))
    reg.refresh_from_db()
    return reg


def _booking(orientor: Member) -> OrientationBooking:
    slot_at = datetime(2026, 12, 6, 18, tzinfo=UTC)
    slot = OrientationSlotFactory(starts_at=slot_at, ends_at=slot_at + timedelta(hours=1))
    booking = OrientationBookingFactory(
        slot=slot,
        oriented_by=orientor,
        amount_paid_cents=10000,
        stripe_payment_id="pi_1311o",
        status=OrientationBooking.Status.CONFIRMED,
    )
    OrientationBooking.objects.filter(pk=booking.pk).update(requested_at=datetime(2026, 12, 3, 18, tzinfo=UTC))
    return booking


def _row(result: ReconciliationResult, kind: RecipientKind, member: Member) -> Any:
    return next(alloc for alloc in result.groups[kind] if alloc.recipient_id == member.pk)


def _credit_line(result: ReconciliationResult, credit: TourCredit) -> Any:
    lines = [*result.lines, *result.due_earlier_lines]
    return next(line for line in lines if (line.source_kind, line.source_pk) == ("tour_credit", credit.pk))


def _admin(client: Client) -> None:
    give_financials(
        User.objects.create_superuser(username="credit-boss", password="pass", email="credit-boss@example.com")
    )
    client.login(username="credit-boss", password="pass")


def _csv_rows(result: ReconciliationResult, *, scoped: bool = False) -> list[list[str]]:
    body = b"".join(stream_reconciliation_csv(result, scoped=scoped).streaming_content).decode()  # type: ignore[arg-type]
    return list(csv.reader(io.StringIO(body)))


def describe_a_credit_with_no_other_row():
    def it_is_a_fifty_dollar_line_naming_what_it_is_for_and_held_in_its_own_row():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        result = build_reconciliation(window=DECEMBER)
        line = _credit_line(result, credit)
        assert line.item == "Tour credit: toured Olivia V., joined Nov 30"
        assert (line.gross_cents, line.net_cents, line.payer_name) == (0, 0, "Past Lives")
        assert line.payout.state == LineState.OWED
        row = _row(result, RecipientKind.TOUR_CREDIT, earner)
        assert (row.total_cents, row.owed_now_cents, row.transaction_count) == (5000, 5000, 1)
        assert row.owed_keys == [("tour_credit", credit.pk)]

    def it_counts_in_no_collected_producer_or_past_lives_total():
        earner = _member("Wren Halvorsen")
        _credit(earner)
        result = build_reconciliation(window=DECEMBER)
        assert (result.grand_total_cents, result.producers_total_cents, result.pl_total_cents) == (0, 0, 0)
        assert result.tour_credit_total_cents == 5000
        assert RecipientKind.TOUR_CREDIT not in [kind for kind, _heading, _rows in result.ordered_groups()]

    def it_lists_the_member_on_the_card_owed_first():
        paid = _member("Aster Quill")
        owed = _member("Wren Halvorsen")
        _credit(owed)
        settled = _credit(paid)
        Payout.objects.create(
            tour_credit=settled,
            payee=paid,
            amount_cents=5000,
            due_at=settled.created_at + timedelta(hours=48),
            status=Payout.Status.SENT,
            sent_at=NOW,
        )
        result = build_reconciliation(window=DECEMBER)
        rows = [(row.label, row.count, row.owed_cents, row.paid_cents) for row in result.tour_credit_rows]
        assert rows == [("Wren Halvorsen", 1, 5000, 0), ("Aster Quill", 1, 0, 5000)]


def describe_a_credit_for_a_member_with_a_producer_row():
    def it_is_held_in_their_instructor_row_once():
        earner = _member("Wren Halvorsen")
        _registration(earner)
        credit = _credit(earner)
        result = build_reconciliation(window=DECEMBER)
        row = _row(result, RecipientKind.INSTRUCTOR, earner)
        assert (row.total_cents, row.owed_now_cents) == (7000 + 5000, 7000 + 5000)
        assert row.tour_credit_texts == ["Tour credit: toured Olivia V., joined Nov 30"]
        assert ("tour_credit", credit.pk) in row.owed_keys
        assert result.groups[RecipientKind.TOUR_CREDIT] == []
        (card,) = result.tour_credit_rows
        assert (card.label, card.owed_cents) == ("Wren Halvorsen", 5000)
        # Collected less the producers and Past Lives still balances: the credit is no payment.
        assert result.producers_total_cents + result.pl_total_cents == result.grand_total_cents

    def it_picks_the_first_row_in_group_order():
        earner = _member("Wren Halvorsen")
        _booking(earner)
        _registration(earner)
        _credit(earner)
        result = build_reconciliation(window=DECEMBER)
        assert _row(result, RecipientKind.INSTRUCTOR, earner).tour_credit_texts
        assert _row(result, RecipientKind.ORIENTATOR, earner).tour_credit_texts == []
        assert _row(result, RecipientKind.ORIENTATOR, earner).total_cents == 7000

    def it_is_paid_once_by_mark_all_paid_on_the_row():
        earner = _member("Wren Halvorsen")
        reg = _registration(earner)
        credit = _credit(earner)
        keys = {("class", reg.pk), ("tour_credit", credit.pk)}
        assert mark_row_paid_by_hand(DECEMBER, ("instructor", earner.pk), keys, by=None) == 2
        result = build_reconciliation(window=DECEMBER)
        row = _row(result, RecipientKind.INSTRUCTOR, earner)
        assert (row.owed_now_cents, row.paid_by_hand_cents) == (0, 12000)
        (card,) = result.tour_credit_rows
        assert (card.owed_cents, card.paid_cents) == (0, 5000)

    def it_pays_only_the_credits_from_the_card():
        earner = _member("Wren Halvorsen")
        _registration(earner)
        credit = _credit(earner)
        count = mark_row_paid_by_hand(DECEMBER, ("tour_credit", earner.pk), {("tour_credit", credit.pk)}, by=None)
        assert count == 1
        row = _row(build_reconciliation(window=DECEMBER), RecipientKind.INSTRUCTOR, earner)
        assert (row.owed_now_cents, row.paid_by_hand_cents) == (7000, 5000)
        with pytest.raises(ShareNotOwedError):
            mark_row_paid_by_hand(DECEMBER, ("tour_credit", earner.pk), {("tour_credit", credit.pk)}, by=None)


def describe_dates():
    def it_counts_an_earlier_credit_in_the_owed_now_of_the_dates_it_fell_due():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner, recorded=datetime(2026, 11, 30, 20, tzinfo=UTC))
        december = build_reconciliation(window=DECEMBER)
        assert _credit_line(december, credit) in december.due_earlier_lines
        assert _row(december, RecipientKind.TOUR_CREDIT, earner).owed_now_cents == 5000
        assert [row.owed_cents for row in december.tour_credit_rows] == [5000]
        november = build_reconciliation(window=NOVEMBER)
        assert _row(november, RecipientKind.TOUR_CREDIT, earner).owed_now_cents == 0

    def it_freezes_a_credit_into_a_month_end_snapshot():
        earner = _member("Wren Halvorsen")
        credit = _credit(earner, recorded=datetime(2026, 11, 10, 20, tzinfo=UTC))
        snapshot = ReconciliationSnapshot.objects.create(
            period_start=NOVEMBER.start, period_end=NOVEMBER.end, grand_total_cents=0, results={}
        )
        freeze_split(snapshot, NOVEMBER)
        assert Payout.objects.get(tour_credit=credit).status == Payout.Status.OWED_MANUALLY
        result = build_reconciliation(window=NOVEMBER)
        snapshot.results = result.to_snapshot_dict()
        snapshot.save(update_fields=["results"])
        frozen = result_from_snapshot(snapshot)
        assert _row(frozen, RecipientKind.TOUR_CREDIT, earner).owed_now_cents == 5000


def describe_the_csv_and_print():
    def it_lists_the_credit_row_and_the_card_section():
        earner = _member("Wren Halvorsen")
        _credit(earner)
        rows = _csv_rows(build_reconciliation(window=DECEMBER))
        held = [row for row in rows if row[:2] == ["Tour and Referral Credits", "Wren Halvorsen"]]
        assert [row[2:4] + row[7:8] for row in held] == [["1", "50.00", "50.00"]]
        start = rows.index(["Tour and Referral Credits", "By member; each credit is in one row above"])
        assert rows[start + 1] == ["Member", "Credits", "Owed", "Paid", "Paid by credit"]
        assert rows[start + 2] == ["Wren Halvorsen", "1", "50.00", "0.00", "0.00"]

    def it_prints_the_card_and_the_credit_under_its_row(client: Client):
        _admin(client)
        earner = _member("Wren Halvorsen")
        _registration(earner)
        _credit(earner)
        content = client.get("/billing/admin/reconciliation/print/", _QUERY).content.decode()
        assert "Tour and Referral Credits" in content
        assert "Tour credit: toured Olivia V., joined Nov 30" in content


def describe_the_page():
    def it_shows_the_card_on_credits_with_mark_paid_and_the_failed_transfer_on_reconciliation(client: Client):
        _admin(client)
        earner = _member("Wren Halvorsen")
        _registration(earner)
        credit = _credit(earner)
        Payout.objects.create(
            tour_credit=_credit(_member("Aster Quill"), kind=TourCredit.Kind.REFERRAL),
            payee=Member.objects.get(full_legal_name="Aster Quill"),
            amount_cents=5000,
            due_at=NOW - timedelta(days=1),
            status=Payout.Status.FAILED,
            failure_reason="Insufficient funds in your Stripe balance.",
        )
        tab = client.get(_TABLE, _QUERY).content.decode()
        assert tab.index("data-payouts-attention") < tab.index("Instructors")
        assert "data-tour-credits" not in tab
        assert "Referral credit: referred Olivia V." in tab  # the attention card's For
        assert "data-recon-tour-credit>Includes 1 tour or referral credit<" in tab
        content = client.get(_CREDITS, _QUERY).content.decode()
        assert f'id="tour-credit-{credit.pk}"' in content
        assert 'pl-status-badge pl-status-badge--warn">$50.00' in content
        assert "data-tour-credit-mark-paid" in content
        assert "data-tour-credit-send" not in content  # payouts are off
        assert reverse("billing_reconciliation_mark_row_paid", args=["tour_credit", earner.pk]) in content
        assert "Tour credit: toured Olivia V., joined Nov 30" in client.get(_TRANSACTIONS, _QUERY).content.decode()

    def it_shows_no_card_without_a_credit(client: Client):
        _admin(client)
        _registration(_member("Wren Halvorsen"))
        assert "data-tour-credits" not in client.get(_CREDITS, _QUERY).content.decode()

    def it_marks_paid_from_the_card_and_refuses_a_stale_confirm(client: Client):
        _admin(client)
        earner = _member("Wren Halvorsen")
        credit = _credit(earner)
        url = reverse("billing_reconciliation_mark_row_paid", args=["tour_credit", earner.pk])
        data = {**_QUERY, "lines": f"tour_credit:{credit.pk}"}
        response = client.post(url, data)
        assert response.status_code == 204
        assert Payout.objects.get(tour_credit=credit).is_paid_by_hand
        again = client.post(url, data)
        assert "error" in again.headers["HX-Trigger"]


def describe_scoped_reports():
    def _teacher(username: str) -> Member:
        user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
        Member.objects.filter(user=user).update(instructor_slug=username, status=Member.Status.ACTIVE)
        return Member.objects.get(user=user)

    def it_shows_a_viewer_only_their_own_credits(client: Client):
        viewer = _teacher("wren-teach")
        _registration(viewer)
        mine = _credit(viewer)
        _credit(_member("Aster Quill"))
        client.login(username="wren-teach", password="pass")
        content = client.get(_CREDITS, _QUERY).content.decode()
        assert "data-tour-credits" in content
        assert viewer.finance_name in content
        assert "Aster Quill" not in content
        assert "data-tour-credit-mark-paid" not in content
        assert f'id="tour-credit-{mine.pk}"' in content

    def it_adds_credits_to_a_teachers_dashboard_and_still_opens_on_payments(client: Client):
        viewer = _teacher("wren-dash")
        _registration(viewer)
        _credit(viewer)
        client.login(username="wren-dash", password="pass")
        dashboard = client.get("/billing/admin/dashboard/")
        assert dashboard.status_code == 200
        assert dashboard.context["active_tab"] == "payments"
        assert dashboard.context["dashboard_tabs"] == [
            ("payments", "Payments"),
            ("transactions", "Transactions"),
            ("reconciliation", "Reports"),
            ("credits", "Credits"),
        ]
        assert client.get("/billing/admin/payments/table/").status_code == 200

    def it_counts_the_credit_in_the_viewers_share():
        viewer = _teacher("wren-share")
        _registration(viewer)
        _credit(viewer)
        _credit(_member("Aster Quill"))
        scope = PaymentsScope(everything=False, instructor_id=viewer.pk, member_id=viewer.pk)
        result = scope.scope_reconciliation(build_reconciliation(window=DECEMBER))
        assert [row.member_pk for row in result.tour_credit_rows] == [viewer.pk]
        assert result.viewer_share_total_cents == 7000 + 5000
        assert _row(result, RecipientKind.INSTRUCTOR, viewer).tour_credit_texts == [
            "Tour credit: toured Olivia V., joined Nov 30"
        ]
        assert result.groups[RecipientKind.TOUR_CREDIT] == []
        rows = _csv_rows(result, scoped=True)
        assert ["Tour credit", "Past Lives", "Tour credit: toured Olivia V., joined Nov 30"] in [
            row[1:4] for row in rows
        ]

    def it_opens_reports_but_not_payments_to_a_member_whose_only_earning_is_a_credit(client: Client):
        user = User.objects.create_user(username="wren-credit", password="pass", email="wren-credit@example.com")
        viewer: Member = user.member  # type: ignore[attr-defined]
        mine = _credit(viewer)
        _credit(_member("Aster Quill"))
        client.login(username="wren-credit", password="pass")
        # The dashboard opens on Reports; Payments stays closed: a credit is no payment.
        dashboard = client.get("/billing/admin/dashboard/")
        assert dashboard.status_code == 200
        assert dashboard.context["active_tab"] == "reconciliation"
        assert dashboard.context["dashboard_tabs"] == [
            ("transactions", "Transactions"),
            ("reconciliation", "Reports"),
            ("credits", "Credits"),
        ]
        assert client.get("/billing/admin/dashboard/", {"tab": "payments"}).status_code == 403
        assert client.get("/billing/admin/payments/table/").status_code == 403
        assert client.get("/billing/admin/payments/export/csv/").status_code == 403
        assert "tour and referral credits are on the" in client.get(_TABLE, _QUERY).content.decode().lower()
        table = client.get(_CREDITS, _QUERY)
        assert table.status_code == 200
        content = table.content.decode()
        assert f'id="tour-credit-{mine.pk}"' in content
        assert viewer.finance_name in content
        assert "Aster Quill" not in content
        assert client.get("/billing/admin/reconciliation/export/csv/", _QUERY).status_code == 200


def describe_a_snapshot():
    def it_keeps_credits_out_of_disbursed_and_shows_every_member_who_earned_one(client: Client):
        teacher = _member("Wren Halvorsen")
        _registration(teacher)
        _credit(teacher)
        _credit(_member("Aster Quill"), kind=TourCredit.Kind.REFERRAL)
        live = build_reconciliation(window=DECEMBER)
        snapshot = ReconciliationSnapshot.objects.create(
            period_start=DECEMBER.start,
            period_end=DECEMBER.end,
            grand_total_cents=live.grand_total_cents,
            results=live.to_snapshot_dict(),
        )
        frozen = result_from_snapshot(snapshot)
        assert frozen.tour_credit_total_cents == 10000
        # $100 collected: $70 to the instructor and, with no guild set, $30 to Past Lives. The two $50 credits are no
        # payment's money.
        assert (frozen.grand_total_cents, frozen.producers_total_cents, frozen.pl_total_cents) == (10000, 7000, 3000)
        assert frozen.producers_total_cents + frozen.pl_total_cents == frozen.grand_total_cents
        assert [(row.label, row.owed_cents) for row in frozen.tour_credit_rows] == [
            ("Aster Quill", 5000),
            ("Wren Halvorsen", 5000),
        ]
        assert _row(
            frozen, RecipientKind.TOUR_CREDIT, Member.objects.get(full_legal_name="Aster Quill")
        ).total_cents == (5000)
        _admin(client)
        content = client.get(f"/billing/admin/reconciliation/snapshots/{snapshot.pk}/").content.decode()
        card = content[content.index("data-tour-credits") :]
        assert "Aster Quill" in card and "Wren Halvorsen" in card
        assert "data-tour-credit-mark-paid" not in content
        disbursed = content[: content.index("Disbursed To Producers")]
        assert disbursed.rstrip().endswith('<div class="pl-stat__value">$70.00</div><div class="pl-stat__label">')

    def it_reads_a_snapshot_taken_before_credits_as_having_none():
        snapshot = ReconciliationSnapshot.objects.create(
            period_start=NOVEMBER.start, period_end=NOVEMBER.end, grand_total_cents=0, results={"groups": []}
        )
        frozen = result_from_snapshot(snapshot)
        assert (frozen.tour_credit_total_cents, frozen.tour_credit_rows) == (0, [])
