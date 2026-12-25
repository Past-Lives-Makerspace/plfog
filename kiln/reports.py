"""What the Reports tab and its print page draw (#1234), in the house report standard (FRONTEND.md, Report Pages).

Every figure comes from :func:`kiln.services.kiln_use_period`, the same sum the monthly email
sends: the period's own report and, for the "vs" line on each tile, the period just before it
(:func:`core.reports.previous_window`). Nothing here adds anything up a second way; it only
arranges the two reports into the shared pieces of :mod:`core.reports`: tiles, a bisque and glaze
split and ranked lists.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TYPE_CHECKING

from core.reports import (
    RankList,
    RankRow,
    SplitPart,
    Tile,
    bar_fill,
    compared_labels,
    delta,
    percent,
    previous_window,
    whole,
)
from kiln.services import cubic_inches_label, kiln_use_period

if TYPE_CHECKING:
    from kiln.services import KilnUseReport, KilnUseRow


@dataclass(frozen=True)
class KilnReportPage:
    """Everything the Reports tab and its print page draw for one period."""

    report: KilnUseReport
    previous: KilnUseReport
    versus: str
    compared_with: str
    tiles: tuple[Tile, ...]
    split: tuple[SplitPart, ...]
    makers: RankList
    clays: RankList
    glazes: RankList


def _tile(key: str, slot: str, icon: str, label: str, now: int, before: int, versus: str) -> Tile:
    return Tile(key, slot, icon, label, f"{now:,}", delta(now, before, versus))


def _plural(number: int, noun: str) -> str:
    return f"{number} {noun}{'s' if number != 1 else ''}"


def _split_part(name: str, slot: str, runs: int, total: int) -> SplitPart:
    share = percent(runs, total)
    return SplitPart(name, slot, runs, _plural(runs, "run"), share, f"{share}% of {_plural(total, 'firing')}")


def _rank_rows(
    rows: tuple[KilnUseRow, ...], total: Decimal, *, shares: bool, pieces: bool, noun: str
) -> tuple[RankRow, ...]:
    top = rows[0].cubic_inches if rows else Decimal(0)
    ranked = []
    for index, row in enumerate(rows, start=1):
        share = percent(row.cubic_inches, total) if shares else None
        more = [f"{row.pieces} pieces"] if pieces else []
        more.append(f"{share}% of kiln use" if shares else f"#{index} of {len(rows)} {noun}")
        ranked.append(
            RankRow(
                rank=index,
                name=row.name,
                value_label=row.cubic_inches_label,
                fill=bar_fill(row.cubic_inches, top),
                tip_value=f"{row.cubic_inches_label} in³",
                tip_more=" · ".join(more),
                meta=_plural(row.pieces, "piece") if pieces else "",
                share=share,
            )
        )
    return tuple(ranked)


def kiln_report_page(report: KilnUseReport) -> KilnReportPage:
    """Arrange ``report`` and the period before it (one more :func:`kiln_use_period`) for the page."""
    previous = kiln_use_period(*previous_window(report))
    versus, compared_with = compared_labels(report, previous)
    unmeasured = report.unmeasured_tickets
    note = f"{_plural(unmeasured, 'ticket')} had no size" if unmeasured else ""
    use, use_before = whole(report.cubic_inches), whole(previous.cubic_inches)
    runs = report.bisque_runs + report.glaze_runs
    total = report.cubic_inches
    return KilnReportPage(
        report=report,
        previous=previous,
        versus=versus,
        compared_with=compared_with,
        tiles=(
            _tile("bisque", "1", "flame", "Bisque runs", report.bisque_runs, previous.bisque_runs, versus),
            _tile("glaze", "2", "drop", "Glaze runs", report.glaze_runs, previous.glaze_runs, versus),
            _tile("pieces", "3", "pot", "Pieces fired", report.pieces_fired, previous.pieces_fired, versus),
            replace(_tile("kiln_use", "4", "cube", "Kiln use", use, use_before, versus), unit="in³", note=note),
        ),
        split=(
            _split_part("Bisque", "1", report.bisque_runs, runs),
            _split_part("Glaze", "2", report.glaze_runs, runs),
        ),
        makers=RankList(
            key="makers",
            slot="accent",
            title="Per Member",
            sub="Who used the kiln, by cubic inches of their pieces.",
            head="Maker",
            value_head="Cubic inches",
            rows=_rank_rows(report.makers, total, shares=True, pieces=True, noun="makers"),
            shows_share=True,
            empty="No pieces came out of these firings.",
            foot=(f"All {_plural(len(report.makers), 'maker')}", cubic_inches_label(total)),
        ),
        clays=RankList(
            key="clays",
            slot="1",
            title="Clay Use",
            sub="Cubic inches fired, by clay body.",
            head="Clay",
            value_head="Cubic inches",
            rows=_rank_rows(report.clays, total, shares=True, pieces=False, noun="clays"),
            shows_share=True,
            empty="None fired in this period.",
        ),
        glazes=RankList(
            key="glazes",
            slot="2",
            title="Glaze Use",
            sub="A piece with several glazes counts under each one, so these add up to more than the total.",
            head="Glaze",
            value_head="Cubic inches",
            rows=_rank_rows(report.glazes, total, shares=False, pieces=False, noun="glazes"),
            shows_share=False,
            empty="None fired in this period.",
        ),
    )
