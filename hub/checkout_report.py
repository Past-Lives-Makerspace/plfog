"""The Checkout report (#1937): how far people get in the class sign-up form, and what stops them.

The page, its CSV and its print page all read :class:`CheckoutReport`, so they never disagree. The
numbers are the daily totals of :class:`classes.models.CheckoutCount`, which hold nothing about anybody;
what counts and when is ``classes/checkout_visits.py``. Drawn from the shared pieces of :mod:`core.reports`.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date
from itertools import accumulate
from typing import TYPE_CHECKING

from django.http import HttpResponse
from django.utils import timezone

from classes.models import CheckoutCount
from core.forms import ReportPeriodForm
from core.reports import (
    Delta,
    RankList,
    RankRow,
    ReportPeriod,
    Step,
    StepList,
    Tile,
    bar_fill,
    compared_labels,
    delta,
    local_midnight,
    percent,
    previous_window,
    report_months,
    steps,
)

if TYPE_CHECKING:
    from django.http import QueryDict

Part = CheckoutCount.Part
Reason = CheckoutCount.Reason

#: How the sentence at the top says where people leave.
LEAVE_PHRASES: dict[str, str] = {
    Part.OPENED.label: "right after opening the checkout page",
    Part.DETAILS.label: "at Your Details",
    Part.QUESTIONS.label: "at the Questions",
    Part.WAIVER.label: "at the Waiver",
    Part.NEXT.label: "right after pressing Next",
    Part.PAYMENT.label: "at the Payment Page",
}


@dataclass(frozen=True)
class Answer:
    """The page's one plain sentence, and the numbers behind it."""

    headline: str
    detail: str


@dataclass(frozen=True)
class CheckoutReport:
    """Everything the Checkout page, its CSV and its print page show for one period."""

    period: ReportPeriod
    compared_with: str
    opened: int
    signed_up: int
    answer: Answer
    tiles: tuple[Tile, ...]
    steps: StepList
    reasons: RankList

    @property
    def is_empty(self) -> bool:
        """Whether nothing was counted in the period."""
        return not self.opened

    @property
    def finished(self) -> int:
        """The percent of the people who opened the checkout page who signed up."""
        return percent(self.signed_up, self.opened)


def _totals(period: ReportPeriod) -> dict[str, int]:
    """The period's totals, no part above the one before it.

    A browser report crossing the sign-up it came with can count a part twice, and the sign-up is never
    held up to prevent it. Everything the page, its CSV and its print page show reads these.
    """
    totals = CheckoutCount.objects.totals(timezone.localdate(period.month_start), period.last_day)
    return totals | dict(zip(Part, accumulate((totals.get(part, 0) for part in Part), min), strict=True))


def _points(number: int) -> str:
    return f"{number} point{'s' if number != 1 else ''}"


def _finished_delta(now: int, before: int, versus: str, *, opened_before: int) -> Delta:
    """The change in Finished, in points. A period people opened the form in compares even when none finished."""
    if opened_before and not before:
        return Delta("up", f"▲ {_points(now)}", versus) if now else Delta("same", "", versus)
    return delta(now, before, versus, show=_points, percent_from=101)  # a percent of a percent says nothing


def _tiles(now: dict[str, int], before: dict[str, int], versus: str) -> tuple[Tile, ...]:
    opened, signed_up = now.get(Part.OPENED, 0), now.get(Part.SIGNED_UP, 0)
    opened_before, signed_up_before = before.get(Part.OPENED, 0), before.get(Part.SIGNED_UP, 0)
    finished, finished_before = percent(signed_up, opened), percent(signed_up_before, opened_before)
    return (
        Tile("opened", "1", "form", "Opened the checkout page", f"{opened:,}", delta(opened, opened_before, versus)),
        Tile("signed_up", "3", "check", "Signed up", f"{signed_up:,}", delta(signed_up, signed_up_before, versus)),
        Tile(
            "finished",
            "5",
            "percent",
            "Finished",
            str(finished),
            _finished_delta(finished, finished_before, versus, opened_before=opened_before),
            unit="%",
        ),
    )


def _answer(rows: tuple[Step, ...]) -> Answer:
    """Where most people leave, in one plain sentence."""
    worst = [step for step in rows if step.is_worst]
    if not worst:
        return Answer("Everyone who opened the checkout page signed up.", "Nobody left part way through.")
    left = sum(step.left for step in rows)
    people = f"{left:,} people" if left != 1 else "1 person"
    if len(worst) > 1:
        places = [LEAVE_PHRASES[step.name] for step in worst]
        return Answer(
            f"Most people leave {', '.join(places[:-1])} and {places[-1]}.",
            f"{worst[0].left:,} stopped at each, of the {people} who did not finish.",
        )
    headline = f"More people leave {LEAVE_PHRASES[worst[0].name]} than anywhere else."
    if left == 1:
        return Answer(headline, "The 1 person who did not finish stopped there.")
    return Answer(headline, f"{worst[0].left:,} of the {people} who did not finish stopped there.")


def _reasons(totals: dict[str, int]) -> RankList:
    given = sorted(((reason, totals[reason]) for reason in Reason if reason in totals), key=lambda row: -row[1])
    top = given[0][1] if given else 0
    return RankList(
        key="reasons",
        slot="2",
        title="What Stopped Them",
        sub="Why pressing Next did not go through. Many people fix it and carry on.",
        head="Reason",
        value_head="Times",
        rows=tuple(
            RankRow(
                rank=rank,
                name=str(reason.label),
                value_label=f"{times:,}",
                fill=bar_fill(times, top),
                tip_value=f"{times:,} time{'s' if times != 1 else ''}",
                tip_more=str(Part(CheckoutCount.REASON_PARTS[reason]).label),
                meta=str(Part(CheckoutCount.REASON_PARTS[reason]).label),
            )
            for rank, (reason, times) in enumerate(given, start=1)
        ),
        shows_share=False,
        empty="Every press of Next went through.",
    )


def report_form(query: QueryDict, began_on: date | None) -> ReportPeriodForm:
    """The period the page asks for; the month picker goes back to the month counting began."""
    return ReportPeriodForm(query, months=report_months(local_midnight(began_on) if began_on else None))


def checkout_report(form: ReportPeriodForm) -> CheckoutReport:
    """The report a valid ``form`` asks for."""
    period = ReportPeriod(*form.window)
    previous = ReportPeriod(*previous_window(period))
    versus, compared_with = compared_labels(period, previous)
    totals = _totals(period)
    rows = steps([(str(part.label), totals.get(part, 0)) for part in Part])
    signed_up = totals.get(Part.SIGNED_UP, 0)
    return CheckoutReport(
        period=period,
        compared_with=compared_with,
        opened=totals.get(Part.OPENED, 0),
        signed_up=signed_up,
        answer=_answer(rows),
        tiles=_tiles(totals, _totals(previous), versus),
        steps=StepList(
            key="steps",
            slot="1",
            title="How Far People Get",
            sub="Each part of the sign-up form, in order.",
            head="Part of the form",
            steps=rows,
            foot=(str(Part.SIGNED_UP.label), f"{signed_up:,}"),
        ),
        reasons=_reasons(totals),
    )


def checkout_csv(report: CheckoutReport) -> HttpResponse:
    """The page's two lists as a CSV named for the period: ``checkout-2027-02.csv``."""
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="checkout-{report.period.file_stamp}.csv"'
    writer = csv.writer(response)
    writer.writerow(["Part of the form", "Reached", "Left here"])
    writer.writerows([step.name, step.reached, step.left] for step in report.steps.steps)
    writer.writerow([report.steps.foot[0], report.signed_up, ""])
    writer.writerow(["Finished", f"{report.finished}%", ""])
    writer.writerow([])
    writer.writerow(["Reason", "Part of the form", "Times"])
    writer.writerows([row.name, row.meta, row.value_label.replace(",", "")] for row in report.reasons.rows)
    return response
