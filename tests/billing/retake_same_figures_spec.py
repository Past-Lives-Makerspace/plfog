"""Retaking a snapshot with nothing changed since gives the same figures, line for line (#1916)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.db.models import F

from billing.models import Payout, ReconciliationSnapshot, TourCredit, TransactionAdjustment
from billing.payments_panel import PanelWindow
from billing.payouts import mark_paid_by_hand, owed_after_snapshot, snapshotted_by_due, undo_paid_by_hand
from billing.reconciliation import FIRST_TAKEN_KEY, SPLIT_BY_DUE_KEY, build_reconciliation, result_from_snapshot
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from tests.billing.ledger_world import World, _Builder, add_settled_states, build_world, person

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
OCTOBER = PanelWindow(start=date(2026, 10, 1), end=date(2026, 10, 31))
NOVEMBER = PanelWindow(start=date(2026, 11, 1), end=date(2026, 11, 30))
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
JANUARY = PanelWindow(start=date(2027, 1, 1), end=date(2027, 1, 31))
CREDIT = Payout.PaidAs.CREDIT


class _Clock:
    """The frozen time; ``at`` moves it."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def at(self, *when: int) -> None:
        self.now = datetime(*when, tzinfo=UTC)  # type: ignore[misc]  # year, month, day, hour


@pytest.fixture(autouse=True)
def clock() -> Iterator[_Clock]:
    ticking = _Clock()
    with (
        patch("django.utils.timezone.now", side_effect=ticking),
        patch("billing.stripe_utils.find_payout_transfers", return_value=[]),
    ):
        yield ticking


def _take(window: PanelWindow) -> ReconciliationSnapshot:
    return ReconciliationSnapshot.take(period_start=window.start, period_end=window.end)


def _frozen(snapshot: ReconciliationSnapshot) -> dict[str, Any]:
    """Everything the snapshot stores but when it was first taken, as the database gives it back."""
    results = ReconciliationSnapshot.objects.get(pk=snapshot.pk).results
    return {key: value for key, value in results.items() if key != FIRST_TAKEN_KEY}


def _live(window: PanelWindow) -> dict[str, int]:
    """Today's Owed now, Paid by hand and Paid by credit in ``window``."""
    result = build_reconciliation(window=window)
    return {
        "owed": result.owed_now_total_cents,
        "hand": sum(alloc.paid_by_hand_cents for rows in result.groups.values() for alloc in rows),
        "credit": sum(row.credit_cents for row in result.tour_credit_rows),
    }


def _credit(name: str, *, recorded: datetime) -> TourCredit:
    credit = _Builder(recorded, "").tour_credit(person(name), "Olivia Vantongeren", recorded=0)
    credit.refresh_from_db()
    return credit


def _mark(credit: TourCredit, paid_as: str = Payout.PaidAs.CASH) -> None:
    mark_paid_by_hand([("tour_credit", credit.pk, credit.earner_id)], by=None, paid_as=paid_as)


def _every_credit_state() -> dict[str, TourCredit]:
    """Four people's credits recorded Dec 5: owed, paid by hand, paid by credit and sent through Stripe."""
    recorded = datetime(2026, 12, 5, 18, tzinfo=UTC)
    states = ("owed", "hand", "credit", "sent")
    credits = {state: _credit(f"{state.title()} Vale", recorded=recorded) for state in states}
    _mark(credits["hand"])
    _mark(credits["credit"], CREDIT)
    Payout.objects.create(
        tour_credit=credits["sent"],
        payee=credits["sent"].earner,
        amount_cents=5000,
        due_at=recorded + timedelta(hours=48),
        status=Payout.Status.SENT,
        stripe_transfer_id="tr_1916",
        sent_at=recorded + timedelta(hours=50),
    )
    return credits


@pytest.fixture
def world(clock: _Clock) -> World:
    """Every kind of share, in every payout state, in the 15 days ending Dec 20; read the day after."""
    made = build_world(NOW)
    made.rows |= add_settled_states(made, None)
    clock.at(2026, 12, 21, 18)
    return made


def describe_a_retake_with_nothing_changed():
    @pytest.mark.parametrize("state", ["owed", "hand", "credit", "sent"])
    def it_keeps_the_figure_of_a_credit_in_each_state(clock: _Clock, state: str):
        credits = _every_credit_state()
        clock.at(2027, 1, 1, 18)
        first = _take(DECEMBER)
        before = _frozen(first)

        after = _frozen(first.retake())

        def row(results: dict[str, Any]) -> dict[str, Any]:
            return next(r for r in results["tour_credit_rows"] if r["member_pk"] == credits[state].earner_id)

        assert row(after) == row(before)
        column = {"owed": "owed_cents", "credit": "credit_cents"}.get(state, "paid_cents")
        assert row(after)[column] == 5000

    def it_stores_the_same_rows_totals_and_lines_for_every_kind_of_share(world: World):
        first = _take(world.window)
        before = _frozen(first)
        kinds = {line["source_kind"] for line in before["audit_lines"]}
        assert {"class", "orientation", "reservation", "cubby", "piece", "tour_credit", "fine"} <= kinds

        second = first.retake()
        after = _frozen(second)
        again = _frozen(second.retake())

        assert after == before
        assert again == before

    def it_stores_the_same_after_shares_owed_then_are_paid(world: World):
        first = _take(world.window)
        key = ("class", world.rows["owed"].pk, world.by_hand.pk)
        mark_paid_by_hand([key], by=None)
        second = first.retake()
        after = _frozen(second)
        assert _frozen(second.retake()) == after


def describe_a_retake_after_a_correction():
    def it_changes_only_what_the_correction_touches(world: World):
        first = _take(world.window)
        before = _frozen(first)
        gone = world.rows["cubby"]
        type(gone).objects.filter(pk=gone.pk).update(amount_cents=1000)

        after = _frozen(first.retake())

        def lines(results: dict[str, Any]) -> dict[tuple[str, int], Any]:
            return {(line["source_kind"], line["source_pk"]): line for line in results["audit_lines"]}

        was, now = lines(before), lines(after)
        assert {key for key in was.keys() | now.keys() if was.get(key) != now.get(key)} == {("cubby", gone.pk)}
        assert after["grand_total_cents"] == before["grand_total_cents"] - 1000
        assert after["tour_credit_rows"] == before["tour_credit_rows"]


def describe_the_dates_a_share_counts_in():
    def it_never_asks_again_for_a_share_a_retaken_snapshot_counted(clock: _Clock):
        credit = _every_credit_state()["owed"]
        clock.at(2027, 1, 1, 18)

        replacement = _take(DECEMBER).retake()

        assert Payout.objects.get(tour_credit=credit).counted_owed_in == replacement
        assert [_live(window)["owed"] for window in (DECEMBER, JANUARY)] == [5000, 0]

    def it_keeps_a_share_paid_since_the_snapshot_in_the_dates_that_counted_it(clock: _Clock):
        credit = _every_credit_state()["owed"]
        clock.at(2027, 1, 1, 18)
        first = _take(DECEMBER)
        clock.at(2027, 1, 3, 18)
        _mark(credit)
        replacement = first.retake()
        assert Payout.objects.get(tour_credit=credit).counted_owed_in == replacement
        assert [_live(window)["hand"] for window in (DECEMBER, JANUARY)] == [10000, 0]

    def it_owes_a_share_the_retake_left_out_in_the_next_open_month(clock: _Clock):
        """Omitted when the month was retaken, then put back: no snapshot asks for it, so January must."""
        when = datetime(2026, 12, 5, 18, tzinfo=UTC)
        offering = ClassOfferingFactory(instructor=person("Casey Lund"))
        ClassSessionFactory(class_offering=offering, starts_at=when)
        signup = RegistrationFactory(class_offering=offering, amount_paid_cents=10000, confirmed_at=when)
        share = _live(DECEMBER)["owed"]
        assert share > 0
        clock.at(2027, 1, 1, 18)
        first = _take(DECEMBER)
        clock.at(2027, 1, 3, 18)
        omitted = TransactionAdjustment.objects.create(source_kind="class", source_pk=signup.pk, is_omitted=True)
        replacement = first.retake()
        omitted.delete()
        assert result_from_snapshot(replacement).owed_now_total_cents == 0
        assert Payout.objects.get(registration=signup).counted_owed_in is None
        clock.at(2027, 2, 1, 18)
        assert result_from_snapshot(_take(JANUARY)).owed_now_total_cents == share

    def it_owes_a_credit_stripe_gave_up_after_the_retake_in_the_month_it_gave_up(clock: _Clock):
        credit = _every_credit_state()["owed"]
        clock.at(2027, 1, 1, 18)
        first = _take(DECEMBER)
        clock.at(2027, 1, 2, 18)
        payout = Payout.objects.get(tour_credit=credit)
        payout.status, payout.stripe_chosen_at = Payout.Status.PENDING, clock.now
        payout.save()
        first.retake()
        clock.at(2027, 1, 10, 18)
        payout.refresh_from_db()
        payout.give_up("No such destination.")
        assert [_live(window)["owed"] for window in (DECEMBER, JANUARY)] == [0, 5000]

    def it_reads_no_share_paid_before_the_dates_began(clock: _Clock):
        """Else every report would load each share ever paid by hand, only to leave it out."""
        credits = _every_credit_state()
        clock.at(2027, 1, 1, 18)
        _take(OCTOBER)
        rows = TourCredit.objects.annotate(due_base=F("created_at"))
        found = rows.filter(owed_after_snapshot(JANUARY.start_dt, snapshotted_by_due()))
        assert list(found) == [credits["owed"]]

    def it_keeps_a_share_paid_since_a_snapshot_from_before_owed_now_in_its_own_month(clock: _Clock):
        """A snapshot from before #985 tied no share to itself, so its first freeze must not move one on."""
        clock.at(2027, 1, 1, 18)
        first = _take(DECEMBER)
        first.results.pop(SPLIT_BY_DUE_KEY)
        first.save(update_fields=["results"])
        clock.at(2027, 1, 3, 18)
        _every_credit_state()  # recorded in December, paid after the snapshot
        first.retake()
        assert _live(DECEMBER) == {"owed": 5000, "hand": 5000, "credit": 5000}

    def it_leaves_a_share_paid_before_the_snapshot_in_its_own_month(clock: _Clock):
        _every_credit_state()
        paid = {"owed": 5000, "hand": 5000, "credit": 5000}
        assert _live(DECEMBER) == paid
        clock.at(2027, 1, 1, 18)
        first = _take(DECEMBER)
        assert _live(DECEMBER) == paid
        first.retake()
        assert _live(DECEMBER) == paid
        assert _live(JANUARY) == {"owed": 0, "hand": 0, "credit": 0}

    def it_owes_a_share_again_in_the_next_open_month_when_its_payment_is_undone(clock: _Clock):
        credit = _every_credit_state()["hand"]
        clock.at(2027, 1, 1, 18)
        _take(DECEMBER)
        clock.at(2027, 1, 5, 18)
        undo_paid_by_hand("tour_credit", credit.pk, credit.earner_id)
        assert [_live(window)["owed"] for window in (DECEMBER, JANUARY)] == [5000, 5000]

    def it_keeps_a_share_from_a_corrected_date_in_the_month_it_was_paid_from(clock: _Clock):
        """#993: a class corrected into frozen October is owed in November; paying it leaves it there, through a
        retake of either month."""
        clock.at(2026, 11, 1, 18)
        teacher = person("Casey Lund")
        signup = RegistrationFactory(
            class_offering=ClassOfferingFactory(instructor=teacher),
            amount_paid_cents=10000,
            confirmed_at=datetime(2026, 9, 20, 18, tzinfo=UTC),
        )
        meets = datetime(2026, 11, 20, 18, tzinfo=UTC)
        session = ClassSessionFactory(class_offering=signup.class_offering, starts_at=meets)
        october = _take(OCTOBER)
        clock.at(2026, 11, 5, 18)
        type(session).objects.filter(pk=session.pk).update(starts_at=datetime(2026, 10, 10, 18, tzinfo=UTC))
        share = _live(NOVEMBER)["owed"]
        assert share > 0
        mark_paid_by_hand([("class", signup.pk, teacher.pk)], by=None)
        assert [_live(window)["hand"] for window in (OCTOBER, NOVEMBER, DECEMBER)] == [0, share, 0]

        clock.at(2026, 11, 8, 18)
        october.retake()
        assert [_live(window)["hand"] for window in (OCTOBER, NOVEMBER, DECEMBER)] == [0, share, 0]

        clock.at(2026, 12, 2, 18)
        november = _take(NOVEMBER)
        before = _frozen(november)
        assert _frozen(november.retake()) == before
        assert [_live(window)["hand"] for window in (OCTOBER, NOVEMBER, DECEMBER)] == [0, share, 0]
