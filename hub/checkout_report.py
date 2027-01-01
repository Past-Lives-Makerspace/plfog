"""The Checkout report (#1937): how far people get in the class sign-up form, what stops them, and who
reached the payment page without paying (#1951), by class and week by week.

The page, its CSV and its print page all read :class:`CheckoutReport`, so they never disagree. The
numbers are the daily totals of :class:`classes.models.CheckoutCount` and
:class:`classes.models.ClassCheckoutCount`, which hold nothing about anybody; what counts and when is
``classes/checkout_visits.py``. The carts are ``hub/abandoned_carts.py``. Drawn from the shared pieces of
:mod:`core.reports`, with the Growth page's weeks.
"""

from __future__ import annotations

import csv
import math
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import accumulate
from typing import TYPE_CHECKING

from django.db.models import Sum
from django.http import HttpResponse
from django.utils import timezone

from classes.models import CheckoutCount, ClassCheckoutCount
from core.csv_cells import neutralise_formula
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
    money,
    percent,
    previous_window,
    report_months,
    steps,
)
from hub.abandoned_carts import AbandonedCart, carts_in, first_cart_on
from hub.growth import DateRange, bucket_keys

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


#: What a figure reads when nothing was counted to work it out from.
NOT_COUNTED = "—"
#: How many carts show before Show all.
NEWEST_CARTS = 4


@dataclass(frozen=True)
class CartList:
    """The Abandoned Carts card: the line above the list and the carts, newest first."""

    sub: str
    carts: tuple[AbandonedCart, ...]
    newest: int = NEWEST_CARTS

    @property
    def has_more(self) -> bool:
        """Whether the card holds some carts back behind Show all."""
        return len(self.carts) > self.newest


@dataclass(frozen=True)
class ClassRow:
    """One class in By Class."""

    title: str
    opened: int
    signed_up: int
    abandoned: int

    @property
    def opened_label(self) -> str:
        """Who opened its form; a class with only carts was never counted, so that is not known."""
        return f"{self.opened:,}" if self.opened else NOT_COUNTED

    @property
    def signed_up_label(self) -> str:
        """Who signed up, known only for a class that was counted."""
        return f"{self.signed_up:,}" if self.opened else NOT_COUNTED

    @property
    def finished_label(self) -> str:
        """The percent of those who opened it that signed up."""
        return f"{percent(self.signed_up, self.opened)}%" if self.opened else NOT_COUNTED


@dataclass(frozen=True)
class Bar:
    """One bar of the week chart, with its figure over it."""

    slot: str
    value: int
    x: int
    y: int
    height: int
    label_x: int
    label_y: int


@dataclass(frozen=True)
class WeekRow:
    """One week of the period: its name, its two figures and, in the chart, its two bars."""

    starts_on: date
    name: str
    title: str
    opened: int
    signed_up: int
    bars: tuple[Bar, Bar]
    label: str
    label_x: int


@dataclass(frozen=True)
class WeekChart:
    """Week by Week: every week the period touches, and the chart's measures."""

    weeks: tuple[WeekRow, ...]
    bar_width: int
    shows_values: bool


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
    carts: CartList
    classes: tuple[ClassRow, ...]
    weeks: WeekChart

    @property
    def is_counted(self) -> bool:
        """Whether any visit was counted in the period. One with carts alone shows only those, and by class."""
        return bool(self.opened)

    @property
    def is_empty(self) -> bool:
        """Whether the period has neither a counted visit nor an abandoned cart."""
        return not self.is_counted and not self.carts.carts

    @property
    def finished(self) -> int:
        """The percent of the people who opened the checkout page who signed up."""
        return percent(self.signed_up, self.opened)


def _in_order(totals: Mapping[str, int]) -> dict[str, int]:
    """``totals`` with no part above the one before it.

    A browser report crossing the sign-up it came with can count a part twice, and the sign-up is never
    held up to prevent it. Everything the page, its CSV and its print page show reads these.
    """
    return dict(totals) | dict(zip(Part, accumulate((totals.get(part, 0) for part in Part), min), strict=True))


def _totals(period: ReportPeriod) -> dict[str, int]:
    """The period's totals."""
    return _in_order(CheckoutCount.objects.totals(timezone.localdate(period.month_start), period.last_day))


def _points(number: int) -> str:
    return f"{number} point{'s' if number != 1 else ''}"


def _finished_delta(now: int, before: int, versus: str, *, opened_before: int) -> Delta:
    """The change in Finished, in points. A period people opened the form in compares even when none finished."""
    if opened_before and not before:
        return Delta("up", f"▲ {_points(now)}", versus) if now else Delta("same", "", versus)
    return delta(now, before, versus, show=_points, percent_from=101)  # a percent of a percent says nothing


def _unpaid(carts: tuple[AbandonedCart, ...]) -> str:
    return f"{money(sum(cart.unpaid_cents for cart in carts))} unpaid"


def _carts_tile(now: tuple[AbandonedCart, ...], before: tuple[AbandonedCart, ...], versus: str) -> Tile:
    change = delta(len(now), len(before), versus)
    return Tile("abandoned", "6", "cart", "Abandoned carts", f"{len(now):,}", change, unit=_unpaid(now))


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


def _cart_list(period: ReportPeriod, carts: tuple[AbandonedCart, ...]) -> CartList:
    """The carts under the line that sums them: how many, what they are worth and how many came back."""
    if not carts:
        return CartList("Nobody who reached the payment page left without paying.", carts)
    when = f"in {timezone.localdate(period.month_start):%B}" if period.is_whole_month else period.when_label
    back = sum(cart.came_back for cart in carts)
    returned = f"{back:,} came back and paid" if back else "none came back"
    return CartList(
        f"People who reached the payment page and did not pay. {len(carts):,} {when}, {_unpaid(carts)}; {returned}.",
        carts,
    )


def _classes(period: ReportPeriod, carts: tuple[AbandonedCart, ...]) -> tuple[ClassRow, ...]:
    """Every class with a counted visit or a cart in the period, the most opened first."""
    rows = (
        ClassCheckoutCount.objects.filter(day__gte=timezone.localdate(period.month_start), day__lte=period.last_day)
        .order_by()
        .values("class_record", "class_record__title", "part")
        .annotate(total=Sum("count"))
    )
    titles = {cart.class_record_id: cart.class_title for cart in carts}
    counts: dict[int, dict[str, int]] = {}
    for row in rows:
        titles[row["class_record"]] = row["class_record__title"]
        counts.setdefault(row["class_record"], {})[row["part"]] = row["total"]
    abandoned = Counter(cart.class_record_id for cart in carts)
    totals = {pk: _in_order(counts.get(pk, {})) for pk in titles}
    classes = (ClassRow(titles[pk], of[Part.OPENED], of[Part.SIGNED_UP], abandoned[pk]) for pk, of in totals.items())
    return tuple(sorted(classes, key=lambda row: (-row.opened, -row.abandoned, row.title)))


#: The week chart in its viewBox of 1040 by 210: its left edge and span, the line the bars stand on, the
#: tallest bar, the widest, and the gap between a week's two.
_CHART_LEFT, _CHART_SPAN, _BASE, _TALLEST, _WIDEST, _BAR_GAP = 20, 1020, 170, 128, 66, 6


def _weeks(period: ReportPeriod) -> WeekChart:
    """Every week the period touches, a quiet one at zero, each counting only its days in the period."""
    days = CheckoutCount.objects.by_day(timezone.localdate(period.month_start), period.last_day)
    weeks = bucket_keys(DateRange(timezone.localdate(period.month_start), period.last_day), "week")
    sums = {week.key: Counter[str]() for week in weeks}
    for day, totals in days.items():
        sums[day - timedelta(days=day.weekday())].update(totals)
    counts = [_in_order(sums[week.key]) for week in weeks]
    top = max(max(of[Part.OPENED] for of in counts), 1)
    slot = _CHART_SPAN / len(weeks)
    width, gap = min(_WIDEST, max(1, int(slot * 0.36))), min(_BAR_GAP, slot * 0.1)
    every = math.ceil(56 / slot)  # a date every few weeks once they would run together

    def bar(of: dict[str, int], part: Part, slot_name: str, x: float) -> Bar:
        height = round(of[part] * _TALLEST / top)
        y = _BASE - height
        return Bar(slot_name, of[part], round(x), y, height, round(x + width / 2), y - 8)

    rows = []
    for i, (week, of) in enumerate(zip(weeks, counts, strict=True)):
        middle = _CHART_LEFT + slot * (i + 0.5)
        name = week.label("week")
        rows.append(
            WeekRow(
                starts_on=week.key,
                name=name,
                title=week.title("week", timezone.localdate()),
                opened=of[Part.OPENED],
                signed_up=of[Part.SIGNED_UP],
                bars=(
                    bar(of, Part.OPENED, "1", middle - gap / 2 - width),
                    bar(of, Part.SIGNED_UP, "3", middle + gap / 2),
                ),
                label="" if i % every else f"Week of {name}" if slot >= 110 else name,
                label_x=round(middle),
            )
        )
    return WeekChart(tuple(rows), width, shows_values=slot >= 80)


def report_form(query: QueryDict, began_on: date | None) -> ReportPeriodForm:
    """The period the page asks for; the month picker goes back to the first count or abandoned cart."""
    first = min((day for day in (began_on, first_cart_on()) if day is not None), default=None)
    return ReportPeriodForm(query, months=report_months(local_midnight(first) if first else None))


def checkout_report(form: ReportPeriodForm) -> CheckoutReport:
    """The report a valid ``form`` asks for."""
    period = ReportPeriod(*form.window)
    previous = ReportPeriod(*previous_window(period))
    versus, compared_with = compared_labels(period, previous)
    totals = _totals(period)
    rows = steps([(str(part.label), totals.get(part, 0)) for part in Part])
    opened, signed_up = totals[Part.OPENED], totals[Part.SIGNED_UP]
    carts = carts_in(period)
    carts_tile = _carts_tile(carts, carts_in(previous), versus)
    return CheckoutReport(
        period=period,
        compared_with=compared_with,
        opened=opened,
        signed_up=signed_up,
        answer=_answer(rows),
        tiles=(*_tiles(totals, _totals(previous), versus), carts_tile) if opened else (carts_tile,),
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
        carts=_cart_list(period, carts),
        classes=_classes(period, carts),
        weeks=_weeks(period),
    )


def _dollars(cents: int) -> str:
    return f"{cents / 100:.2f}"


def checkout_csv(report: CheckoutReport) -> HttpResponse:
    """The page's lists as a CSV named for the period: ``checkout-2027-02.csv``.

    As on the page, a period with no counted visit has no steps, reasons or weeks.
    """
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="checkout-{report.period.file_stamp}.csv"'
    writer = csv.writer(response)
    if report.is_counted:
        writer.writerow(["Part of the form", "Reached", "Left here"])
        writer.writerows([step.name, step.reached, step.left] for step in report.steps.steps)
        writer.writerow([report.steps.foot[0], report.signed_up, ""])
        writer.writerow(["Finished", f"{report.finished}%", ""])
        writer.writerow([])
        writer.writerow(["Reason", "Part of the form", "Times"])
        writer.writerows([row.name, row.meta, row.value_label.replace(",", "")] for row in report.reasons.rows)
        writer.writerow([])
    carts = report.carts.carts
    writer.writerow(["Abandoned cart", "Class", "When", "Unpaid", "Since then"])
    for cart in carts:
        when = f"{timezone.localtime(cart.when):%Y-%m-%d %H:%M}"
        names = [neutralise_formula(cart.person), neutralise_formula(cart.class_title)]
        writer.writerow([*names, when, _dollars(cart.unpaid_cents), cart.since_label])
    writer.writerow([f"{len(carts)} abandoned", "", "", _dollars(sum(cart.unpaid_cents for cart in carts)), ""])
    writer.writerow([])
    writer.writerow(["Class", "Opened", "Signed up", "Abandoned carts", "Finished"])
    for row in report.classes:
        counted = [row.opened, row.signed_up] if row.opened else ["", ""]
        finished = row.finished_label if row.opened else ""
        writer.writerow([neutralise_formula(row.title), *counted, row.abandoned, finished])
    if report.is_counted:
        writer.writerow([])
        writer.writerow(["Week of", "Opened the checkout page", "Signed up"])
        writer.writerows([week.starts_on, week.opened, week.signed_up] for week in report.weeks.weeks)
    return response
