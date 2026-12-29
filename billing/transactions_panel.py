"""The Transactions tab (#1897): every line behind Reconciliation, filtered, searched and exported.

The rows are the reconciliation engine's own (:class:`billing.reconciliation.TransactionLine`), the lines paid in the
dates and the ones paid earlier that fell due in them. Nothing here works out a share, a fee or a payout state; it
decides which lines to list and which of their facts a row shows.

Which lines a recipient's rows are is the engine's rule, :func:`billing.reconciliation.counted_on`, so a Transactions
number on Reconciliation or Credits opens exactly as many rows as it says. What names them but is not counted (paid
earlier, omitted, refunded in full, the old class site) is a link away (``Filters.everything``), and a Payout filter
lists every share in that state in these dates, whenever it was paid, so its total is that column's.
"""

from __future__ import annotations

import csv
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cached_property
from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

from django.http import StreamingHttpResponse
from django.utils import timezone

from billing.ledger_search import LedgerSearch
from billing.payments_panel import PURCHASE, detail_url
from billing.payouts import LineState
from billing.reconciliation import (
    ADJUSTABLE_KINDS,
    GROUP_LABELS,
    GROUP_ORDER,
    PayoutPart,
    RecipientKind,
    counted_on,
    parse_recipient,
    recipient_param,
    share_key,
    statement_url,
)
from classes.templatetags.classes_tags import signed_dollars
from core.csv_cells import neutralise_formula

if TYPE_CHECKING:
    from collections.abc import Mapping

    from billing.payments_panel import PanelWindow
    from billing.payouts import LinePayout
    from billing.reconciliation import RecipientKey, ReconciliationResult, TransactionLine
    from billing.scope import PaymentsScope

#: The chips, in order: a line's ``source_kind`` and what its chip says.
SOURCES: dict[str, str] = {
    "class": "Classes",
    "orientation": "Orientations",
    "reservation": "Reservations",
    "tab": "Tabs",
    "cubby": "Cubbies",
    "piece": "Piece sales",
    "fine": "Fines",
    "tour_credit": "Tour credits",
}


def _in(test: Callable[[LinePayout, datetime, datetime], bool]) -> Callable[[LinePayout, PanelWindow], bool]:
    return lambda payout, window: test(payout, window.start_dt, window.end_dt)


def _later(payout: LinePayout, window: PanelWindow) -> bool:
    """Owed after these dates, settled since or not: a share no column of these dates counts (#1897). Most fall due after
    them. One that fell due inside them is here too when a snapshot of longer dates already counted it, or when Stripe
    gave it up later (``LinePayout.owed_at``)."""
    settled = payout.paid_by_hand or payout.paid_by_credit
    start, end = window.start_dt, window.end_dt
    return payout.state == LineState.DUE_LATER or (
        settled and not (payout.paid_in(start, end) or payout.credit_in(start, end))
    )


#: The Payout select: its label and the test the matching Reconciliation column counts a share by. Between them they hold
#: every share of a counted line once, which is how a statement adds up (``billing.statement_page``).
PAYOUTS: dict[str, tuple[str, Callable[[LinePayout, PanelWindow], bool]]] = {
    "owed": ("Owed now", _in(lambda payout, start, end: payout.owed_in(start, end))),
    "due": ("Not yet due", lambda payout, _window: payout.not_due),
    "sent": ("Sent through Stripe", lambda payout, _window: payout.through_stripe),
    "retrying": ("Stripe retrying", lambda payout, _window: payout.retrying),
    "hand": ("Paid by hand", _in(lambda payout, start, end: payout.paid_in(start, end))),
    "credit": ("Paid by credit", _in(lambda payout, start, end: payout.credit_in(start, end))),
    "later": (str(LineState.DUE_LATER.label), _later),
}

#: The states a share paid before the dates can be counted in: it is in them only because it fell due in them.
DUE_IN_DATES = ("owed", "hand", "credit")


@dataclass(frozen=True)
class Filters:
    """What the tab is narrowed to. An unknown source, payout or recipient reads as none chosen."""

    source: str = ""
    recipient: RecipientKey | None = None
    payout: str = ""
    search: str = ""
    everything: bool = False
    """With a recipient, list what names them and is not counted too."""

    @classmethod
    def from_params(cls, params: Mapping[str, str]) -> Filters:
        recipient = parse_recipient(params.get("recipient", ""))
        source, payout = params.get("source", ""), params.get("payout", "")
        # A guild's share and Past Lives' have no payout state, so the select is not offered for one.
        has_payouts = recipient is None or RecipientKind(recipient[0]).is_producer
        return cls(
            source=source if source in SOURCES else "",
            recipient=recipient,
            payout=payout if payout in PAYOUTS and has_payouts else "",
            search=" ".join(params.get("search", "").split()),
            everything=recipient is not None and params.get("show") == "all",
        )

    @property
    def params(self) -> dict[str, str]:
        """The filters in use, as a query string carries them."""
        found = {
            "source": self.source,
            "recipient": recipient_param(self.recipient) if self.recipient else "",
            "payout": self.payout,
            "search": self.search,
            "show": "all" if self.everything else "",
        }
        return {key: value for key, value in found.items() if value}

    @property
    def shows_payouts(self) -> bool:
        return self.recipient is None or RecipientKind(self.recipient[0]).is_producer


@dataclass(frozen=True)
class RecipientOption:
    """One name in the Recipient select."""

    value: str
    label: str


@dataclass(frozen=True)
class TransactionRow:
    """One line as the table, the search and the CSV show it to one viewer."""

    line: TransactionLine
    earlier: bool
    key: RecipientKey | None  # the chosen recipient's share of it
    visible: frozenset[RecipientKey] | None  # the shares a scoped viewer may see; None is every one

    @property
    def detail_url(self) -> str:
        """The transaction's own page (#1897). A scoped viewer's tab row is their guild's purchase, not the charge."""
        purchase = self.line.source_kind == "tab" and self.visible is not None
        return detail_url(PURCHASE if purchase else self.line.source_kind, self.line.source_pk)

    @property
    def shares(self) -> list[tuple[str, int]]:
        """Every share this viewer may see, as (name, cents), in the order the line credits them."""
        return [
            (self.line.labels.get(key, ""), cents)
            for key, cents in self.line.shares.items()
            if self.visible is None or key in self.visible
        ]

    @property
    def goes_to(self) -> list[tuple[str, int]]:
        """Who the Goes to column names: the people paid a share, else the guilds, else Past Lives."""
        keys = list(self.line.shares)
        people = [key for key in keys if RecipientKind(key[0]).is_producer]
        guilds = [key for key in keys if key[0] == RecipientKind.GUILD.value]
        return [(self.line.labels[key], self.line.shares[key]) for key in people or guilds or keys]

    @property
    def share_cents(self) -> int | None:
        """The chosen recipient's share, else a scoped viewer's own; None when the row shows several people's."""
        if self.key is not None:
            return self.line.shares[self.key]
        return self.line.viewer_share_cents

    @property
    def payout_parts(self) -> list[PayoutPart]:
        """The payout states to badge: the chosen recipient's alone, else one per person paid (#780); of those, only the
        ones this viewer may see."""
        return [
            part
            for key, part in zip(self.line.payouts, self.line.payout_parts, strict=True)
            if (self.key is None or key == self.key) and (self.visible is None or key in self.visible)
        ]

    @property
    def names_payees(self) -> bool:
        """True when the row badges several people's shares, so each badge says whose it is."""
        return len(self.payout_parts) > 1

    @property
    def payout_words(self) -> str:
        """What the Payout column says when there is no state to badge."""
        kinds = {self.key[0]} if self.key else {key[0] for key in self.line.shares}
        if kinds == {RecipientKind.GUILD.value}:
            return "Guild share"
        if self.line.omitted:
            return "Not counted"
        if any(RecipientKind(kind).is_producer for kind in kinds):
            return "Nothing to pay"
        return "Guild share" if RecipientKind.GUILD.value in kinds else "Stays with Past Lives"

    @property
    def can_adjust(self) -> bool:
        """An old class site signup (#1003) counts nothing, so there is no split of it to change."""
        line = self.line
        return line.source_kind in ADJUSTABLE_KINDS and not line.omitted and not line.pre_cms

    @property
    def can_undo_omit(self) -> bool:
        return self.line.source_kind in ADJUSTABLE_KINDS and self.line.omitted

    @property
    def has_menu(self) -> bool:
        """True when the row's "..." holds anything that will work."""
        return (
            self.can_adjust
            or self.can_undo_omit
            or any(
                part.payout.owed or part.payout.paid_by_hand or part.payout.paid_by_credit for part in self.payout_parts
            )
        )

    def matches(self, search: LedgerSearch) -> bool:
        """Whether the search finds it, by what this viewer's row shows and nothing else."""
        line, shares = self.line, self.shares
        return search.matches(
            texts=[line.payer_name, line.item, *(name for name, _cents in shares)],
            source_label=line.source_label,
            number=line.source_pk,
            amounts=[
                line.gross_cents,
                line.refunded_cents,
                line.net_cents,
                line.viewer_share_cents,
                *(cents for cents, _word in line.paid_parts),
                *(cents for _name, cents in shares),
            ],
        )


@dataclass(frozen=True)
class TransactionsLedger:
    """The Transactions tab for one viewer, dates and filters."""

    window: PanelWindow
    filters: Filters
    rows: list[TransactionRow]
    left_out: int  # rows naming the chosen recipient that their count leaves out and this list does not show
    recipient_label: str
    options: list[tuple[str, list[RecipientOption]]]
    sources: list[tuple[str, str]]
    scoped: bool
    in_dates: int  # every line in these dates, filters aside
    statement_url: str = ""  # the chosen recipient's statement (#1897), "" for one the viewer may not open
    params: dict[str, str] = field(default_factory=dict)  # the dates, as links carry them

    @cached_property
    def total_cents(self) -> int:
        """The chosen recipient's shares of the rows listed. An omitted or old class site line adds nothing."""
        return sum(row.share_cents or 0 for row in self.rows if not row.line.omitted and not row.line.pre_cms)

    @property
    def recipient_is_elsewhere(self) -> bool:
        """True when the chosen recipient has no row in these dates, so the select needs an option of its own."""
        values = {option.value for _heading, names in self.options for option in names}
        return self.filters.recipient is not None and recipient_param(self.filters.recipient) not in values

    @property
    def is_filtered(self) -> bool:
        return bool(self.filters.params)

    @property
    def total(self) -> str:
        return signed_dollars(self.total_cents)

    @property
    def shows_payouts(self) -> bool:
        """Payout states are the treasurer's (#1294), so a scoped viewer gets neither the column nor its select."""
        return not self.scoped

    @property
    def share_heading(self) -> str:
        if self.filters.recipient is not None:
            return "Their share"
        return "Your share" if self.scoped else "Goes to"

    def url_query(self, **changes: str) -> str:
        """This tab's query string with ``changes`` made to the filters; an empty value drops one."""
        merged = {"tab": "transactions", **self.params, **self.filters.params, **changes}
        return urlencode({key: value for key, value in merged.items() if value})

    @property
    def query(self) -> str:
        return self.url_query()

    @property
    def chips(self) -> list[tuple[str, str, str]]:
        """(source, label, query) for each chip; "" is All."""
        return [(source, label, self.url_query(source=source)) for source, label in [("", "All"), *self.sources]]

    @property
    def without_recipient(self) -> str:
        return self.url_query(recipient="", payout="", show="")

    @property
    def with_everything(self) -> str:
        return self.url_query(show="all")

    @property
    def counted_only(self) -> str:
        return self.url_query(show="")

    @property
    def cleared(self) -> str:
        return urlencode({"tab": "transactions", **self.params})


def _options(result: ReconciliationResult) -> list[tuple[str, list[RecipientOption]]]:
    """The Recipient select: every row of these dates by kind, then each member with a tour or referral credit.

    Read from the result, which for a scoped viewer holds their own rows only (#1294).
    """
    groups = [
        (GROUP_LABELS[kind], [RecipientOption(row.param, row.label) for row in result.groups[kind]])
        for kind in GROUP_ORDER
        if kind is not RecipientKind.TOUR_CREDIT and result.groups[kind]
    ]
    credits = [
        RecipientOption(recipient_param((RecipientKind.TOUR_CREDIT.value, row.member_pk)), row.label)
        for row in result.tour_credit_rows
    ]
    if credits:
        groups.append((GROUP_LABELS[RecipientKind.TOUR_CREDIT], credits))
    return groups


def recipient_name(key: RecipientKey, scope: PaymentsScope) -> str:
    """The name of a recipient whose statement the viewer may open (#1897), whether or not these dates hold anything of
    theirs, so stepping to another month keeps saying whose they are. "" for one who is not the viewer's to look up, as
    for one that does not exist; a member with no name on file does exist."""
    from membership.models import Guild, Member

    kind, pk = key
    if not scope.opens_statement(key):
        return ""
    if kind == RecipientKind.PL.value:
        return GROUP_LABELS[RecipientKind.PL]
    if kind == RecipientKind.GUILD.value:
        return Guild.objects.filter(pk=cast(int, pk)).values_list("name", flat=True).first() or ""
    member = Member.objects.filter(pk=cast(int, pk)).first()
    return "" if member is None else member.finance_name or "No name on file"


def listed(row: TransactionRow, filters: Filters, window: PanelWindow) -> bool:
    """Whether the chosen recipient and payout keep ``row``."""
    if filters.payout:
        if row.earlier and filters.payout not in DUE_IN_DATES:
            return False
        test = PAYOUTS[filters.payout][1]
        return any(test(part.payout, window) for part in row.payout_parts)
    if filters.recipient is None or filters.everything:
        return True
    return counted_on(row.line, filters.recipient, earlier=row.earlier)


def _names(row: TransactionRow, window: PanelWindow) -> bool:
    """Whether ``row`` is about its chosen recipient at all: a line paid earlier is, only for a share that fell due in
    these dates (``AuditLine.from_line`` reads it the same way)."""
    if row.key is None:
        return False
    if not row.earlier:
        return True
    return any(PAYOUTS[state][1](part.payout, window) for part in row.payout_parts for state in DUE_IN_DATES)


def build_transactions(
    result: ReconciliationResult, filters: Filters, *, scope: PaymentsScope, params: dict[str, str] | None = None
) -> TransactionsLedger:
    """The rows of ``result`` (already narrowed by ``scope``) that ``filters`` keep, newest first.

    A payout state is the treasurer's to read (#1294), so a scoped viewer's Payout filter is dropped here, before it can
    choose a row or be written into a link: what it left out would tell them another person's. Read the filters in use
    back from the ledger.
    """
    if scope.is_scoped:
        filters = replace(filters, payout="")
    options = _options(result)
    labels = {option.value: option.label for _heading, names in options for option in names}
    chosen = filters.recipient
    recipient_label, statement = "", ""
    known = False
    if chosen is not None:
        value = recipient_param(chosen)
        known = value in labels
        name = labels[value] if known else recipient_name(chosen, scope)
        recipient_label = name or "This recipient"
        statement = statement_url(chosen) if (known or name) and scope.opens_statement(chosen) else ""

    def their_share(line: TransactionLine) -> RecipientKey | None:
        """The chosen recipient's share of ``line``. One with no row here (their only payment was refunded, say) has it
        only while their statement opens, and to a scoped viewer only a share that is theirs to see."""
        key = share_key(line, chosen) if chosen is not None else None
        return key if key is None or known or (statement and scope.holds(line, key)) else None

    # What a scoped viewer's row may show or be found by: the shares of the rows Reports gives them, no one else's.
    visible = None
    if scope.is_scoped:
        visible = frozenset({(kind.value, row.recipient_id) for kind, rows in result.groups.items() for row in rows})
    search = LedgerSearch(filters.search)
    lines = [*((line, False) for line in result.lines), *((line, True) for line in result.due_earlier_lines)]
    lines.sort(key=lambda pair: pair[0].date, reverse=True)
    found = [
        row
        for row in (
            TransactionRow(
                line=line,
                earlier=earlier,
                key=their_share(line),
                visible=visible,
            )
            for line, earlier in lines
            if not filters.source or line.source_kind == filters.source
        )
        if row.matches(search)
    ]
    if chosen is not None:
        found = [row for row in found if _names(row, result.window)]
    rows = [row for row in found if listed(row, filters, result.window)]
    kinds = (
        SOURCES
        if scope.everything
        else {
            kind: label
            for kind, label in SOURCES.items()
            if kind != "piece"
            and (kind != "tour_credit" or scope.tour_credits)
            and (kind != "fine" or scope.sees_fines)
        }
    )
    return TransactionsLedger(
        window=result.window,
        filters=filters,
        rows=rows,
        left_out=0 if filters.payout else len(found) - len(rows),
        recipient_label=recipient_label,
        options=options,
        sources=list(kinds.items()),
        scoped=scope.is_scoped,
        in_dates=len(lines),
        statement_url=statement,
        params=params or {},
    )


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


class _Echo:
    """File-like object whose write() returns the value, for a streamed CSV."""

    def write(self, value: str) -> str:
        return value


def _cents(cents: int | None) -> str:
    """Plain dollars, blank for a figure not known (a Stripe fee not read yet), never 0.00."""
    return "" if cents is None else f"{cents / 100:.2f}"


def _marks(row: TransactionRow) -> str:
    """What the row's badges say, in words."""
    line = row.line
    marks = [
        (row.earlier, "Paid earlier, fell due in these dates"),
        (line.pre_cms, "Drupal / pre-CMS"),
        (line.overridden, "Adjusted"),
        (line.omitted, "Omitted"),
        (line.payee_kept_share and row.visible is None, "Payee kept share"),
    ]
    return "; ".join(words for on, words in marks if on)


def _csv_rows(ledger: TransactionsLedger) -> Iterable[list[str]]:
    share = "Your Share" if ledger.scoped and ledger.filters.recipient is None else "Share"
    everyone = not ledger.scoped
    yield [
        "Date",
        "Source",
        "Number",
        "Payer",
        "Item",
        "Paid",
        "Refunded",
        "Net",
        *(["Card", "Credit", "By hand", "Stripe fee", "Goes to", "Payout"] if everyone else []),
        *([share] if ledger.scoped or ledger.filters.recipient is not None else []),
        "Marks",
        *(["Note"] if everyone else []),
    ]
    for row in ledger.rows:
        line = row.line
        cells = [
            timezone.localtime(line.date).date().isoformat(),
            line.source_label,
            str(line.source_pk),
            neutralise_formula(line.payer_name),
            neutralise_formula(line.item),
            _cents(line.gross_cents),
            _cents(line.refunded_cents),
            _cents(line.net_cents),
        ]
        if everyone:
            parts = row.payout_parts
            cells += [
                _cents(line.card_cents),
                _cents(line.credit_cents),
                _cents(line.hand_cents),
                _cents(line.stripe_fee_cents),
                neutralise_formula("; ".join(f"{name} {_cents(cents)}" for name, cents in row.shares)),
                neutralise_formula("; ".join(f"{part.label}: {part.payout.export_label}" for part in parts))
                or row.payout_words,
            ]
        if ledger.scoped or ledger.filters.recipient is not None:
            cells.append(_cents(row.share_cents))
        cells.append(_marks(row))
        if everyone:
            cells.append(neutralise_formula(line.note))
        yield cells


def stream_transactions_csv(ledger: TransactionsLedger) -> StreamingHttpResponse:
    """The rows the tab lists, every page of them, one CSV row each."""
    writer = csv.writer(_Echo())

    def rows() -> Iterator[str]:
        for cells in _csv_rows(ledger):
            yield writer.writerow(cells)

    response = StreamingHttpResponse(rows(), content_type="text/csv")
    stamp = timezone.now().strftime("%Y%m%d")
    response["Content-Disposition"] = f'attachment; filename="plfog-transactions-{stamp}.csv"'
    return response
