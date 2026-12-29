"""What the tabs of the Payments Dashboard share (#1897): their dates, their period bar and Reconciliation's tiles.

Every tab reads its dates from one :class:`DashboardPeriod`, so a link from one tab opens another on the same days, and
the page, its refresh and its CSV never disagree about them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.db.models import Min
from django.utils import timezone

from billing.payments_panel import PanelWindow, parse_window
from classes.templatetags.classes_tags import signed_dollars
from core.forms import ReportPeriodForm
from core.reports import next_month, report_months

if TYPE_CHECKING:
    from collections.abc import Mapping

    from billing.reconciliation import AuditReport, ReconciliationResult

#: Rows on one page of Payments and Transactions.
PER_PAGE = 25


def _oldest_payment() -> Any:
    """When the first class signup or tab was paid, where the month picker ends."""
    from billing.models import TabCharge
    from classes.models import Registration

    signup = Registration.objects.filter(amount_paid_cents__gt=0).aggregate(at=Min("confirmed_at"))["at"]
    tab = TabCharge.objects.aggregate(at=Min("charged_at"))["at"]
    return min((at for at in (signup, tab) if at is not None), default=None)


def _last_day(month: date) -> date:
    return next_month(month) - timedelta(days=1)


@dataclass(frozen=True)
class DashboardPeriod:
    """The days a tab covers, read from ``month=2026-12`` or from ``start`` and ``end``.

    ``start`` and ``end`` that are exactly one of the picker's months read as that month, so an old link opens with the
    month chosen. With one of the two missing the other is filled in as it always was: the first of this month, or
    today. Picked by name, this month ends today, since nothing after today has happened yet.
    """

    form: ReportPeriodForm
    window: PanelWindow

    @classmethod
    def from_params(cls, params: Mapping[str, str]) -> DashboardPeriod:
        today = timezone.localdate()
        months = report_months(_oldest_payment(), today)
        start, end = params.get("start", ""), params.get("end", "")
        window = parse_window(start, end)
        data = {"month": params.get("month", "")}
        if start or end:
            data = {"start": start or window.start.isoformat(), "end": end or window.end.isoformat()}
            if data["start"] == window.start.isoformat() and data["end"] == window.end.isoformat():
                last = _last_day(window.start)
                if window.start in months and window.end in (last, min(last, today)):
                    data = {"month": f"{window.start:%Y-%m}"}
        form = ReportPeriodForm(data, months=months, today=today)
        if not (start or end) and form.is_valid():
            first = date.fromisoformat(f"{form.month_value}-01")
            window = PanelWindow(start=first, end=min(_last_day(first), today))
        return cls(form=form, window=window)

    @property
    def params(self) -> dict[str, str]:
        """The days as every link, export and refresh carries them."""
        return {"start": self.window.start.isoformat(), "end": self.window.end.isoformat()}


def period_bar(
    period: DashboardPeriod, *, key: str, tab: str, filters: dict[str, str], csv_url: str, print_url: str = ""
) -> dict[str, Any]:
    """What ``components/report/period_bar.html`` needs on one tab: the tab and its filters travel with the dates. A page
    of its own has no ``tab``."""
    carried = [*([("tab", tab)] if tab else []), *filters.items()]
    return {
        "report_key": key,
        "form": period.form,
        "previous_month": period.form.step(-1),
        "next_month": period.form.step(1),
        "carried_filters": carried,
        "filter_query": urlencode(carried),
        "query": urlencode({**period.params, **filters}),
        "csv_url": csv_url,
        "print_url": print_url,
        # The print sheet is always the whole period, whatever the tab is narrowed to.
        "print_query": urlencode(period.params),
        "page": not period.form.errors,
    }


@dataclass(frozen=True)
class MoneyTile:
    """One of a tab's figures: a report slot colour, what it is, the figure in words and a line under it."""

    key: str
    slot: str
    label: str
    value: str
    note: str = ""


def _payments(count: int) -> str:
    return f"{count:,} payment{'' if count == 1 else 's'}"


def kept_words(result: ReconciliationResult) -> str:
    """Why Past Lives covered what payees hold above their shares: a refund, or a split changed since they were paid."""
    refunded = all(line.refunded_cents for line in result.paid_over_lines)
    return "kept after refunds" if refunded else "kept above their shares"


def fee_gaps(audit: AuditReport) -> str:
    """The card fees a figure is without: "3 fees not read yet and 2 not known". "" when it has them all."""
    gaps = [(audit.fee_unread_count, "not read yet"), (audit.fee_never_count, "not known")]
    said = [(count, words) for count, words in gaps if count]
    if not said:
        return ""
    (count, words), *rest = said
    first = f"{count:,} fee{'' if count == 1 else 's'} {words}"
    return " and ".join([first, *(f"{count:,} {words}" for count, words in rest)])


def reconciliation_tiles(result: ReconciliationResult) -> list[MoneyTile]:
    """Reconciliation's four figures for a holder of Financials, each read from the engine and its audit report."""
    from billing.reconciliation import RecipientKind

    audit = result.audit_report()
    keeps = (
        f"{signed_dollars(result.pl_total_cents)} less {signed_dollars(audit.fee_from_past_lives_cents)} Stripe fees"
    )
    if result.paid_over_cents:
        keeps += f", less {signed_dollars(result.paid_over_cents)} {kept_words(result)}"
    if result.held_cents:
        keeps += f", less {signed_dollars(result.held_cents)} held for refunds"
    if gaps := fee_gaps(audit):
        keeps += f". {gaps}"
    voting = result.voting_total_cents
    on_credits = sum(row.owed_now_cents for row in result.groups[RecipientKind.TOUR_CREDIT])
    return [
        MoneyTile(
            "collected",
            "1",
            "Collected",
            signed_dollars(result.grand_total_cents),
            _payments(sum(1 for line in audit.counted if line.source_kind != "tour_credit")),
        ),
        MoneyTile(
            "disbursed",
            "2",
            "Goes to guilds and people",
            signed_dollars(result.producers_total_cents),
            f"Voting funds add {signed_dollars(voting)}" if voting else "",
        ),
        MoneyTile("keeps", "3", "Past Lives keeps", signed_dollars(audit.past_lives_keeps_cents), keeps),
        MoneyTile(
            "owed",
            "5",
            "Owed now, pay by hand",
            signed_dollars(result.owed_now_total_cents),
            f"{signed_dollars(on_credits)} of it is on the Credits tab" if on_credits else "",
        ),
    ]


def scoped_tiles(result: ReconciliationResult) -> list[MoneyTile]:
    """Reports' three figures for a guild lead, staffer or instructor (#1294): their payments and their share."""
    return [
        MoneyTile("collected", "1", "Collected (Net)", signed_dollars(result.grand_total_cents)),
        MoneyTile("share", "2", "Your Share", signed_dollars(result.viewer_share_total_cents)),
        MoneyTile("payments", "3", "Payments", f"{len(result.lines):,}"),
    ]


def payments_tiles(collected: int | None, refunded: int | None, net: int | None) -> list[MoneyTile]:
    """Payments' three figures for the rows its filters list; Hidden without Financials (#1892)."""
    from billing.payments_panel import HIDDEN

    figures = (
        ("collected", "1", "Collected", collected),
        ("refunded", "5", "Refunded", refunded),
        ("net", "3", "Net", net),
    )
    return [
        MoneyTile(key, slot, label, HIDDEN if cents is None else signed_dollars(cents))
        for key, slot, label, cents in figures
    ]
