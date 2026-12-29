"""A guild's or person's statement (#1897): the page that explains every figure on their Reconciliation row.

Nothing here works out a share, a fee or a payout state. The rows are the Transactions tab's own
(:func:`billing.transactions_panel.build_transactions`), each state's are the ones its Payout filter lists, so a figure's
link opens exactly what it counts, and the fees are the audit report's. The totals are the row's; the specs hold the parts
to them.

The result handed in is already narrowed by :class:`billing.scope.PaymentsScope`, so a guild lead's or an instructor's
statement is their Reports row explained, and holds nothing of anyone else's to hide.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone

from billing.dashboard import fee_gaps, kept_words
from billing.payouts import (
    EARNINGS_LOOKBACK,
    LineState,
    PayoutBadge,
    payouts_on,
    producer_accounts,
)
from billing.reconciliation import (
    GROUP_LABELS,
    AuditReport,
    RecipientAllocation,
    RecipientKind,
    _badge_producers,
)
from billing.transaction_page import (
    _ON_ITS_WAY,
    _PAYOUTS_BILL,
    _ROLES,
    NOT_YOUR_FEE,
    Amount,
    Link,
    Segment,
    WithSplit,
    _percent,
    _sentence,
    past_lives_percent,
)
from billing.transactions_panel import PAYOUTS, SOURCES, Filters, build_transactions, listed
from classes.templatetags.classes_tags import signed_dollars as dollars
from core.reports import ReportPeriod

if TYPE_CHECKING:
    from billing.reconciliation import RecipientKey, ReconciliationResult, TourCreditRow, TransactionLine
    from billing.scope import PaymentsScope
    from billing.transactions_panel import TransactionRow, TransactionsLedger

#: What one and several of a source's payments are called.
_NOUNS = {
    "class": ("class payment", "class payments"),
    "orientation": ("orientation payment", "orientation payments"),
    "reservation": ("reservation payment", "reservation payments"),
    "cubby": ("rent payment", "rent payments"),
    "piece": ("piece sale", "piece sales"),
    "tab": ("tab payment", "tab payments"),
    "purchase": ("tab purchase", "tab purchases"),  # what a tab payment is to a guild's lead
    "fine": ("fine", "fines"),
}

#: The sources whose shares are sums, not one percent, and why.
_OWN_SPLITS = {"tab": "Each item on a tab has its own split", "fine": "Each fine has its own split"}

#: Each payout state's colour on the split bar, whoever's statement it is; 0 is the bar's grey.
_SLOTS = {"due": 1, "sent": 2, "hand": 3, "credit": 4, "owed": 5, "retrying": 6, "later": 0}


@dataclass(frozen=True)
class Card(WithSplit):
    """Amounts under a split bar, over a few words: what ``_transaction_money.html`` draws."""

    title: str
    amounts: list[Amount]
    split: list[Segment]
    notices: list[str]


@dataclass(frozen=True)
class StatementRow:
    """One line of Every Transaction: the Transactions tab's row, whose menu it draws, with its card fee in words."""

    row: TransactionRow
    item: str
    badge: PayoutBadge | None
    fee: str
    fee_paid_by: str


@dataclass(frozen=True)
class Covers:
    """What someone who sees only their own is told their statement can leave out, and where the rest is."""

    words: str
    links: list[Link]


@dataclass(frozen=True)
class Statement:
    """The whole statement for one viewer. The page, its refresh and the print sheet all draw this."""

    alloc: RecipientAllocation
    name: str
    role: str
    dates: str
    setup: str  # how they are set up to be paid, as their row says it
    others: list[Link]  # their statements in their other roles, for the same dates
    adds_up: Card
    where: Card
    who_pays: Card
    rows: list[StatementRow]
    left_out: int  # transactions that name them and are neither counted nor in any payout state
    left_out_url: str
    transactions_url: str
    parent_url: str
    credits: TourCreditRow | None  # the tour and referral credits this row holds, for a holder of Financials to settle

    @property
    def settles_credits_alone(self) -> bool:
        """True for a row that holds nothing but tour and referral credits, which the credits' own choices settle whole."""
        return self.alloc.kind is RecipientKind.TOUR_CREDIT

    @property
    def credits_named(self) -> str:
        """What tells the credits' choices from the whole row's All Paid by Hand in one menu."""
        return "" if self.settles_credits_alone else "Credits: "

    @property
    def is_empty(self) -> bool:
        return not self.rows and not self.alloc.voting_cents


def _count(number: int, one: str, many: str) -> str:
    return f"{number:,} {one if number == 1 else many}"


def _transactions(rows: list[TransactionRow]) -> str:
    return _count(len(rows), "transaction", "transactions")


def _cents(rows: list[TransactionRow]) -> int:
    return sum(row.share_cents or 0 for row in rows)


# ---------------------------------------------------------------------------
# How It Adds Up
# ---------------------------------------------------------------------------


def _part(line: TransactionLine, key: RecipientKey, *, scoped: bool) -> tuple[str, str]:
    """Which part of a payment is theirs, to read before "3 class payments", and what else needs saying about it."""
    kind = key[0]
    if line.source_kind in _OWN_SPLITS:
        return "Share of", _OWN_SPLITS[line.source_kind]
    if kind == RecipientKind.PL.value:
        if line.source_kind == "piece":
            return "Past Lives' part of", ""
        percent, why = past_lives_percent(line)
        return f"{percent} of", why
    if sum(other == kind for other, _pk in line.shares) == 1:
        return f"{_percent(line.percents[kind])} of", ""
    everyone = f"the {_ROLES[kind][2]}'"
    if scoped:
        return f"Your part of {everyone} share of", ""  # the whole percent would tell them everyone else's
    even = "A" if line.source_kind == "piece" else "An even"
    return f"{even} part of {everyone} {_percent(line.percents[kind])} of", ""


def _sources(counted: list[TransactionRow], key: RecipientKey, *, scoped: bool) -> list[Amount]:
    """The counted payments by kind of source and by the part of them that is theirs."""
    groups: dict[tuple[str, str, str], list[TransactionRow]] = {}
    for row in counted:
        line = row.line
        if line.source_kind == "tour_credit":
            part = (line.item.partition(":")[0].lower(), dollars(row.share_cents))
        else:
            part = _part(line, key, scoped=scoped)
        groups.setdefault((line.source_kind, *part), []).append(row)
    order = list(SOURCES)
    return [
        _source("purchase" if scoped and kind == "tab" else kind, part, extra, groups[kind, part, extra], key)
        for kind, part, extra in sorted(groups, key=lambda group: order.index(group[0]))
    ]


def _source(kind: str, part: str, extra: str, rows: list[TransactionRow], key: RecipientKey) -> Amount:
    if kind == "tour_credit":
        label = f"{_count(len(rows), part, f'{part}s')} at {extra}{' each' if len(rows) > 1 else ''}"
        return Amount("source", label, dollars(_cents(rows)), "Paid by Past Lives, not out of anyone's payment")
    paid = f"People paid {dollars(sum(row.line.gross_cents for row in rows))}"
    if refunded := sum(row.line.refunded_cents for row in rows):
        paid += f", {dollars(refunded)} refunded"
    adjusted = ", ".join(row.line.item for row in rows if row.line.overridden)
    ours = key[0] == RecipientKind.PL.value
    held = sum(row.line.held_cents for row in rows) if ours else 0
    # What Past Lives covered of a fine is in its payee's share and out of its own (``TransactionLine.covered``).
    covered = sum(cents for row in rows for payee, cents in row.line.covered.items() if ours or payee == key)
    kept = f"Less {dollars(covered)} it covered" if ours else f"Past Lives covered {dollars(covered)} of it"
    notes = [
        paid,
        "The card fee came off first" if kind == "piece" else "",
        extra,
        f"{dollars(held)} of it is held until a refund goes through" if held else "",
        f"{kept}, {'already paid out' if ours else 'already paid and kept'}" if covered else "",
        f"Adjusted by hand: {adjusted}" if adjusted else "",
    ]
    return Amount(
        "source", f"{part} {_count(len(rows), *_NOUNS[kind])}", dollars(_cents(rows)), ". ".join(filter(None, notes))
    )


def _borne(counted: list[TransactionRow], key: RecipientKey) -> int:
    """What the fixed card fee on piece sales took out of their part, or, for Past Lives, out of the artists'."""
    ours = key[0] == RecipientKind.PL.value
    return sum(cents for row in counted for payee, cents in row.line.fee_borne.items() if ours or payee == key)


def _adds_up(
    name: str, alloc: RecipientAllocation, counted: list[TransactionRow], result: ReconciliationResult, *, scoped: bool
) -> Card:
    key = (alloc.kind.value, alloc.recipient_id)
    amounts = _sources(counted, key, scoped=scoped)
    if alloc.kind is RecipientKind.GUILD:
        frozen = result.voting_snapshotted_on
        why = (
            "Projected from the votes as they are now"
            if frozen is None
            else f"As frozen in the snapshot taken {frozen:%B} {frozen.day}, {frozen.year}"
        )
        amounts += [
            Amount("total", "Share of these payments", dollars(alloc.total_cents), strong=True),
            Amount("voting", "Guild voting funds", dollars(alloc.voting_cents), why),
            Amount("combined", "Total", dollars(alloc.combined_cents), strong=True),
        ]
    else:
        amounts.append(Amount("total", "Total for these dates", dollars(alloc.total_cents), strong=True))
    if alloc.kind is not RecipientKind.PL:  # its own fees are a card of their own (``_keeps``)
        borne = _borne(counted, key)
        why = "Their part of the card fee on piece sales, already off the amounts above" if borne else ""
        amounts.append(Amount("fees", f"Stripe fees taken from {name}", dollars(borne), why))
    return Card(f"How {dollars(alloc.combined_cents)} Adds Up", amounts, [], [])


# ---------------------------------------------------------------------------
# Where It Is Now
# ---------------------------------------------------------------------------


def _where(
    alloc: RecipientAllocation, states: dict[str, list[TransactionRow]], ledger: TransactionsLedger, *, scoped: bool
) -> Card:
    """A person's shares by payout state. The ones from before these dates that fell due in them are in Owed now or Paid
    by hand and not in the total, so they come off again on a line of their own."""
    amounts: list[Amount] = []
    split: list[Segment] = []
    for state, rows in states.items():
        cents = _cents(rows)
        if not cents:
            continue
        # Why a transfer has not gone through is Past Lives' to sort out, on its row too (``_row``).
        waits = scoped and state == "retrying"
        key, label = ("on_its_way", _ON_ITS_WAY.label) if waits else (state, PAYOUTS[state][0])
        # A scoped viewer's Transactions tab has no Payout filter for a link to use (#1294).
        url = "" if scoped else f"{reverse('billing_admin_dashboard')}?{ledger.url_query(payout=state, show='')}"
        note = _transactions(rows) + _state_note(alloc, state, rows, scoped=scoped)
        amounts.append(Amount(key, label, dollars(cents), note, url=url, slot=_SLOTS[state]))
        split.append(Segment(_SLOTS[state], label, cents))
    if earlier := [row for row in ledger.rows if row.earlier]:
        note = f"{_transactions(earlier)}, counted above and not in the total"
        amounts.append(Amount("earlier", "From before, fell due in these dates", dollars(-_cents(earlier)), note))
    amounts.append(Amount("total", "Total for these dates", dollars(alloc.total_cents), strong=True))
    return Card("Where It Is Now", amounts, split if len(split) > 1 else [], [])


def _state_note(alloc: RecipientAllocation, state: str, rows: list[TransactionRow], *, scoped: bool) -> str:
    if state == "due" and alloc.next_due_at is not None:
        day = timezone.localtime(alloc.next_due_at)
        return f", next {day:%b} {day.day}"
    if state == "retrying" and not scoped:
        return ". Do not pay it by hand"
    if state == "later" and (paid := _cents([row for row in rows if not _is_owed_later(row)])):
        return f", {dollars(paid)} of it paid since"
    return ""


def _is_owed_later(row: TransactionRow) -> bool:
    return any(part.payout.state == LineState.DUE_LATER for part in row.payout_parts)


_GUILD_PAID = (
    "The portal does not send a guild's share through Stripe and keeps no record of one being paid, so there is no payout "
    "to show here."
)


def _keeps(result: ReconciliationResult, audit: AuditReport) -> Card:
    """What Past Lives is left with of its part: the Past Lives keeps tile, a line at a time."""
    taken = audit.fee_taken_cents
    fee_notes = [
        f"{dollars(taken)} more came off piece sales before the split" if taken else "",
        fee_gaps(audit),
    ]
    covered = sum(sum(line.covered.values()) for line in result.lines)
    amounts = [
        Amount(
            "part",
            "Past Lives' part",
            dollars(result.pl_total_cents),
            f"Less {dollars(covered)} it covered on fines, already paid out" if covered else "",
        ),
        Amount(
            "fee",
            "Stripe's card fees",
            dollars(-audit.fee_from_past_lives_cents),
            ". ".join(filter(None, fee_notes)),
        ),
    ]
    if result.paid_over_cents:
        items = ", ".join(line.item for line in result.paid_over_lines)
        words = f"{_sentence(kept_words(result))}, covered by Past Lives"
        amounts.append(Amount("kept", words, dollars(-result.paid_over_cents), items))
    if result.held_cents:
        items = ", ".join(line.item for line in result.lines if line.held_cents)
        amounts.append(Amount("held", "Held until a refund goes through", dollars(-result.held_cents), items))
    amounts.append(Amount("keeps", "Past Lives keeps", dollars(audit.past_lives_keeps_cents), strong=True))
    notices = []
    if credits := result.tour_credit_total_cents:
        notices.append(
            f"Tour and referral credits came to {dollars(credits)} in these dates. Past Lives pays them, and they are not "
            "in these figures."
        )
    return Card("What Past Lives Keeps", amounts, [], notices)


# ---------------------------------------------------------------------------
# Who Pays Stripe
# ---------------------------------------------------------------------------


def _fee_words(name: str, key: RecipientKey, counted: list[TransactionRow], audit: AuditReport) -> list[str]:
    kinds = {row.line.source_kind for row in counted} - {"tour_credit"}
    if not kinds:
        return ["Nobody made a payment for this, so there is no Stripe card fee."]
    ours = key[0] == RecipientKind.PL.value
    words: list[str] = []
    if kinds != {"piece"}:
        whose = "Every other share" if ours else f"{name}'s share"
        words.append(f"Past Lives pays Stripe's card fee out of its own part. {whose} is worked out before the fee.")
    if "piece" in kinds:
        words.append(
            "A piece sale takes a fixed card fee off before the split: 2.9% plus 30 cents. It took "
            f"{dollars(_borne(counted, key))} out of {"the artists' parts" if ours else f"{name}'s part"}."
        )
    fees = f"The card fees read on these payments came to {dollars(audit.fee_cents - audit.fee_estimated_cents)}."
    if gaps := fee_gaps(audit):
        fees += f" That leaves out {gaps}."
    words.append(fees)
    if RecipientKind(key[0]).is_producer:
        words.append(_PAYOUTS_BILL)
    return words


# ---------------------------------------------------------------------------
# Every Transaction
# ---------------------------------------------------------------------------


def _row(row: TransactionRow, *, scoped: bool) -> StatementRow:
    line = row.line
    badge = next((part.payout.badge for part in row.payout_parts), None)
    if scoped and any(part.payout.state in (LineState.RETRYING, LineState.UNCONFIRMED) for part in row.payout_parts):
        badge = _ON_ITS_WAY
    fee, paid_by = "None", ""
    if line.stripe_fee_cents or line.unread_fee is not None:
        fee = dollars(line.stripe_fee_cents) if line.unread_fee is None else line.unread_fee.value
        paid_by = "Off before the split" if line.source_kind == "piece" else "Paid by Past Lives"
    return StatementRow(row, line.item.replace(" — ", ", "), badge, fee, paid_by)


# ---------------------------------------------------------------------------
# The statement
# ---------------------------------------------------------------------------


def _nothing(key: RecipientKey, name: str) -> RecipientAllocation:
    """The row of someone with nothing in these dates, with how they are set up to be paid."""
    alloc = RecipientAllocation(RecipientKind(key[0]), key[1], name, 0, 0)
    if alloc.kind.is_producer:
        accounts = producer_accounts([cast(int, key[1])])
        _badge_producers(defaultdict(list, {alloc.kind: [alloc]}), accounts, payouts_switched_on=payouts_on())
    return alloc


#: What Reports leaves out of a person's row, by the kind of row (``PaymentsScope._filter``). A guild's leaves out only the
#: fines its viewer may not open (#1676), which their page never hints at.
_NOT_ON_REPORTS = {
    RecipientKind.INSTRUCTOR: "It leaves out payments for a class you no longer teach.",
    RecipientKind.ORIENTATOR: "It leaves out orientations you gave for a guild you do not lead or staff, or for no guild.",
    RecipientKind.MANAGER: "It leaves out reservations of equipment of a guild you do not lead or staff, or of equipment with no guild.",
    RecipientKind.CUBBY_PAYEE: "It leaves out cubby rent of a guild you do not lead or staff.",
    RecipientKind.ARTIST: "It leaves out every piece sale.",
    RecipientKind.FINE_PAYEE: "It leaves out labor and parts on a fine you may not open.",
    RecipientKind.TOUR_CREDIT: "It is about tour and referral credits alone.",
}


def not_on_reports(kind: RecipientKind, *, sell_url: str, payouts_url: str) -> Covers | None:
    """What to tell a person without Financials about their own ``kind`` of statement; None when it can leave nothing out.

    It says what Reports never holds, never whether there is any. A page they cannot open is not named: ``sell_url`` is
    Sell Your Work, and ``payouts_url`` the Payouts tab, whose earnings go back ``payouts.EARNINGS_LOOKBACK``.
    """
    if kind not in _NOT_ON_REPORTS:
        return None
    words, links = ["This covers what Reports shows you.", _NOT_ON_REPORTS[kind]], []
    if kind is RecipientKind.ARTIST and sell_url:
        words.append("Sell Your Work lists each sale with your share.")
        links.append(Link("Open Sell Your Work", sell_url))
    if payouts_url:
        words.append(
            f"The Payouts tab in Settings lists your payouts from the last {EARNINGS_LOOKBACK.days} days, in every role."
        )
        links.append(Link("Open Payouts", payouts_url))
    return Covers(" ".join(words), links)


def _role(kind: RecipientKind) -> str:
    if kind is RecipientKind.PL:
        return "The makerspace"
    # A kind that names no role reads as its table on Reconciliation does.
    return _sentence(_ROLES[kind.value][0]) if kind.value in _ROLES else GROUP_LABELS[kind].capitalize()


def _others(result: ReconciliationResult, key: RecipientKey, query: str) -> list[Link]:
    """The same person's statements in their other roles, for the same dates."""
    return [
        Link(f"{_role(kind)}, {dollars(alloc.total_cents)}", f"{alloc.statement_url}?{query}")
        for kind, rows in result.groups.items()
        if kind.is_producer and RecipientKind(key[0]).is_producer and kind.value != key[0]
        for alloc in rows
        if alloc.recipient_id == key[1] and alloc.opens
    ]


def build_statement(
    result: ReconciliationResult, recipient: RecipientKey, name: str, *, scope: PaymentsScope, params: dict[str, str]
) -> Statement:
    """``recipient``'s statement for the dates of ``result``, which ``scope`` has narrowed and must let the viewer open
    (:func:`billing.transactions_panel.recipient_name`). ``params`` are the dates as links carry them.

    A member's tour and referral credits are held in their first producer row, so asked for those it is that row's.
    """
    scoped = scope.is_scoped
    key = result.holding(recipient)
    kind = RecipientKind(key[0])
    alloc = next((row for row in result.groups[kind] if row.recipient_id == key[1]), None) or _nothing(key, name)
    ledger = build_transactions(result, Filters(recipient=key, everything=True), scope=scope, params=params)
    states = {
        state: [row for row in ledger.rows if listed(row, Filters(recipient=key, payout=state), result.window)]
        for state in (PAYOUTS if kind.is_producer else ())
    }
    counted = [row for row in ledger.rows if not row.earlier and row.line.counts_for(key)]
    kept = {id(row) for rows in (counted, *states.values()) for row in rows}
    shown = [row for row in ledger.rows if id(row) in kept]

    if scoped:
        fee_words = [NOT_YOUR_FEE]
    else:
        audit = result.audit_report()
        theirs = {(row.line.source_kind, row.line.source_pk) for row in counted}
        ours = AuditReport(result, [ln for ln in audit.lines if (ln.source_kind, ln.source_pk) in theirs])
        fee_words = _fee_words(name, key, counted, audit if kind is RecipientKind.PL else ours)
    if kind is RecipientKind.PL:
        where = _keeps(result, audit)
    elif kind is RecipientKind.GUILD:
        where = Card("How It Is Paid", [], [], [_GUILD_PAID])
    else:
        where = _where(alloc, states, ledger, scoped=scoped)

    credits = None
    if kind.is_producer and not scoped and key == result.holding((RecipientKind.TOUR_CREDIT.value, key[1])):
        credits = next((row for row in result.tour_credit_rows if row.member_pk == key[1]), None)
    dashboard, query = reverse("billing_admin_dashboard"), urlencode(params)
    tab = "credits" if kind is RecipientKind.TOUR_CREDIT else "reconciliation"
    return Statement(
        alloc=alloc,
        name=name,
        role=_role(kind),
        dates=ReportPeriod(result.window.start_dt, result.window.end_dt).dates_label,
        setup=alloc.payout_badge.label if alloc.payout_badge is not None else "",
        others=_others(result, key, query),
        adds_up=_adds_up(name, alloc, counted, result, scoped=scoped),
        where=where,
        who_pays=Card("Who Pays Stripe", [], [], fee_words),
        rows=[_row(row, scoped=scoped) for row in shown],
        left_out=len(ledger.rows) - len(shown),
        left_out_url=f"{dashboard}?{ledger.query}",
        transactions_url=f"{dashboard}?{ledger.url_query(show='')}",
        parent_url=f"{dashboard}?{urlencode({'tab': tab, **params})}",
        credits=credits,
    )
