"""The Discounts tab on the Orientations page (#1856): what orientation discounts were given in a period.

One queryset answers what counts, :meth:`membership.models.OrientationBookingQuerySet.discounted`,
narrowed to the bookings the viewer runs exactly as the Bookings tab lists them
(:func:`membership.permissions.manageable_orientation_bookings`, a preview honoured). The page, its
CSV and its print page all read :class:`DiscountReport`, so they never disagree. Every sum is the
database's, in a fixed number of queries. Drawn from the shared pieces of :mod:`core.reports`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from django.db.models import Count, F, Min, Sum
from django.db.models.functions import Coalesce, Lower, TruncMonth
from django.http import HttpRequest

from core.reports import (
    RankList,
    RankRow,
    ReportPeriod,
    SplitPart,
    Tile,
    bar_fill,
    compared_labels,
    delta,
    money,
    percent,
    previous_window,
    report_months,
)
from hub.forms import DiscountReportForm
from membership.models import OrientationBooking, OrientationType
from membership.orientation_pricing import DiscountKind
from membership.permissions import manageable_orientation_bookings, manageable_orientation_types

if TYPE_CHECKING:
    from django.db.models import QuerySet

    #: Bookings carrying what ``discounted`` adds, which the model's own fields do not name.
    Discounts = QuerySet[Any]

#: The columns a ``?sort=`` may name; anything else falls back to the date.
SORTABLE = frozenset(
    {
        "discounted_at",
        "member__full_legal_name",
        "orientation_type__name",
        "discount_kind",
        "regular_price_cents",
        "amount_paid_cents",
        "discount_cents",
    }
)

#: Each kind's colour, the same in the split bar and its legend: slots in the order the kinds are listed.
KIND_SLOTS = {kind: str(slot) for slot, kind in enumerate(DiscountKind, start=1)}


def _bookings(number: int) -> str:
    return f"{number:,} booking{'s' if number != 1 else ''}"


def _owner_key(guild_id: int | None, equipment_id: int | None) -> str:
    """An owner's value in the Guild filter: "7", or "equipment-7" for equipment with no guild."""
    return str(guild_id) if guild_id is not None else f"equipment-{equipment_id}"


def owner_choices(request: HttpRequest) -> list[tuple[str, str]]:
    """The Guild filter's options: every owner of an orientation the viewer runs, equipment under its guild."""
    owners = (
        manageable_orientation_types(request, OrientationType.objects.all(), honour_preview=True)
        .order_by()
        .values_list(
            Coalesce("guild_id", "equipment__guild_id"),
            "equipment_id",
            Coalesce("guild__name", "equipment__guild__name", "equipment__name"),
        )
        .distinct()
    )
    named = {_owner_key(guild_id, equipment_id): name for guild_id, equipment_id, name in owners}
    return sorted(named.items(), key=lambda owner: (owner[1].lower(), owner[0]))


def managed_discounts(request: HttpRequest) -> Discounts:
    """Every discount given on the orientations the viewer runs, whenever it was."""
    return manageable_orientation_bookings(request, OrientationBooking.objects.discounted(), honour_preview=True)


def report_form(request: HttpRequest, discounts: Discounts) -> DiscountReportForm:
    """The period and filters the request names; the month picker goes back to the viewer's first discount."""
    oldest: datetime | None = discounts.aggregate(oldest=Min("discounted_at"))["oldest"]
    return DiscountReportForm(request.GET, months=report_months(oldest), owners=owner_choices(request))


@dataclass(frozen=True)
class Totals:
    """What one group of discounts comes to."""

    bookings: int
    paid_cents: int
    discount_cents: int


@dataclass(frozen=True)
class MonthRow:
    """One line of the by month table."""

    label: str
    bookings: int
    paid: str
    discount: str


@dataclass(frozen=True)
class DiscountReport:
    """Everything the Discounts tab and its print page draw for one period and its filters."""

    period: ReportPeriod
    compared_with: str
    totals: Totals
    tiles: tuple[Tile, ...]
    split: tuple[SplitPart, ...]
    owners: RankList
    types: RankList
    months: tuple[MonthRow, ...]
    bookings: Discounts


def _sums() -> dict[str, Any]:
    return {
        "number": Count("pk"),
        "paid": Coalesce(Sum("amount_paid_cents"), 0),
        "discount": Coalesce(Sum("discount_cents"), 0),
    }


def _between(discounts: Discounts, start: datetime, end: datetime) -> Discounts:
    return discounts.filter(discounted_at__gte=start, discounted_at__lt=end)


def _totals(discounts: Discounts) -> Totals:
    sums = discounts.aggregate(**_sums())
    return Totals(bookings=sums["number"], paid_cents=sums["paid"], discount_cents=sums["discount"])


def _tiles(now: Totals, before: Totals, versus: str) -> tuple[Tile, ...]:
    def dollars_tile(key: str, icon: str, label: str, cents: int, cents_before: int) -> Tile:
        # The percent joins from $100, as it does from a count of 100.
        change = delta(cents, cents_before, versus, show=money, percent_from=100_00)
        return Tile(key, "accent", icon, label, money(cents), change)

    return (
        dollars_tile("discount", "tag", "Discounts given", now.discount_cents, before.discount_cents),
        Tile(
            "bookings",
            "accent",
            "seat",
            "Discounted bookings",
            f"{now.bookings:,}",
            delta(now.bookings, before.bookings, versus),
        ),
        dollars_tile("paid", "dollar", "Paid", now.paid_cents, before.paid_cents),
    )


def _split(discounts: Discounts, totals: Totals, only: str) -> tuple[SplitPart, ...]:
    """The bookings by discount type; with the type filter on, that type alone, since the others are filtered out."""
    by_kind = {row["discount_kind"]: row for row in discounts.order_by().values("discount_kind").annotate(**_sums())}
    parts = []
    for kind in DiscountKind:
        if only and kind != only:
            continue
        row = by_kind.get(kind.value, {"number": 0, "discount": 0})  # a type nobody used is in no group
        share = percent(row["number"], totals.bookings)
        parts.append(
            SplitPart(
                name=str(kind.label),
                slot=KIND_SLOTS[kind],
                value=row["number"],
                value_label=_bookings(row["number"]),
                share=share,
                tip_more=f"{money(row['discount'])} off · {share}% of {_bookings(totals.bookings)}",
            )
        )
    return tuple(parts)


def _rank(rows: Iterable[dict[str, Any]], totals: Totals, name: Callable[[dict[str, Any]], str]) -> dict[str, Any]:
    """A ranked list's rows, share column and total from grouped sums, largest discount first."""
    ordered = list(rows)
    top = ordered[0]["discount"] if ordered else 0
    ranked = []
    for index, row in enumerate(ordered, start=1):
        share = percent(row["discount"], totals.discount_cents)
        more = [_bookings(row["number"])]
        if totals.discount_cents:
            more.append(f"{share}% of all discounts")
        ranked.append(
            RankRow(
                rank=index,
                name=name(row),
                value_label=money(row["discount"]),
                fill=bar_fill(row["discount"], top),
                tip_value=money(row["discount"]),
                tip_more=" · ".join(more),
                meta=_bookings(row["number"]),
                share=share,
            )
        )
    return {
        "value_head": "Discount",
        "rows": tuple(ranked),
        # Every booking at or above the regular price leaves no discount to share out.
        "shows_share": bool(totals.discount_cents),
        "foot": ("Total", money(totals.discount_cents)) if len(ranked) > 1 else None,
    }


def _owners(discounts: Discounts, totals: Totals) -> RankList:
    rows = (
        discounts.order_by()
        .values("owner_guild_id", "owner_equipment_id", "owner_name")
        .annotate(**_sums())
        .order_by("-discount", "-number", Lower("owner_name"), "owner_guild_id", "owner_equipment_id")
    )
    return RankList(
        key="owners",
        slot="accent",
        title="By Guild",
        sub="A guild's equipment counts under it. Equipment with no guild is listed by name.",
        head="Guild",
        **_rank(rows, totals, lambda row: row["owner_name"]),
    )


def _types(discounts: Discounts, totals: Totals) -> RankList:
    rows = (
        discounts.order_by()
        .values(
            "orientation_type_id",
            type_name=F("orientation_type__name"),
            given_by=Coalesce("orientation_type__equipment__name", "orientation_type__guild__name"),
        )
        .annotate(**_sums())
        .order_by("-discount", "-number", Lower("type_name"), "orientation_type_id")
    )
    return RankList(
        key="types",
        slot="accent",
        title="By Orientation",
        sub="The regular price less what was paid.",
        head="Orientation",
        **_rank(rows, totals, lambda row: f"{row['type_name']}, {row['given_by']}"),
    )


def _months(discounts: Discounts) -> tuple[MonthRow, ...]:
    rows = discounts.order_by().values(month=TruncMonth("discounted_at")).annotate(**_sums()).order_by("month")
    return tuple(
        MonthRow(f"{row['month']:%B %Y}", row["number"], money(row["paid"]), money(row["discount"])) for row in rows
    )


def discount_report(discounts: Discounts, form: DiscountReportForm) -> DiscountReport:
    """The report a valid ``form`` asks for, over ``discounts``, the viewer's own (:func:`managed_discounts`)."""
    guild_id, equipment_id, kind = form.guild_id, form.equipment_id, form.cleaned_data["kind"]
    if guild_id is not None:
        discounts = discounts.filter(owner_guild_id=guild_id)
    if equipment_id is not None:
        discounts = discounts.filter(owner_equipment_id=equipment_id)
    if kind:
        discounts = discounts.filter(discount_kind=kind)
    period = ReportPeriod(*form.window)
    previous = ReportPeriod(*previous_window(period))
    versus, compared_with = compared_labels(period, previous)
    given = _between(discounts, period.month_start, period.month_end)
    totals = _totals(given)
    before = _totals(_between(discounts, previous.month_start, previous.month_end))
    return DiscountReport(
        period=period,
        compared_with=compared_with,
        totals=totals,
        tiles=_tiles(totals, before, versus),
        split=_split(given, totals, kind),
        owners=_owners(given, totals),
        types=_types(given, totals),
        months=_months(given) if period.spans_months else (),
        bookings=given.select_related("member", "orientation_type__equipment"),
    )


def link_context(form: DiscountReportForm) -> dict[str, Any]:
    """What carries the period and the filters through every link and form on the page."""
    return {
        "previous_month": form.step(-1),
        "next_month": form.step(1),
        "query": urlencode([*form.carried_period, *form.carried_filters]),
        "carried_filters": form.carried_filters,
        "filter_query": urlencode(form.carried_filters),
        "clear_query": urlencode(form.carried_period),
    }
