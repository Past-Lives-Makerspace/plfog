"""Read-time reconciliation engine — who gets paid, and how much, for a window.

No fourth money table. This module walks the same streams as
``payments_panel`` (paid registrations, paid orientation bookings, paid equipment
reservations, succeeded tab charges) plus paid cubby invoices (#979) and paid fines (#1676), attributes each payment to its recipients under the makerspace's split
rules, and aggregates per recipient. All money is integer cents; the penny
rounding mirrors ``TabEntry.snapshot_splits`` (largest-percent recipient absorbs
the +/-1c drift so every allocation sums exactly to what was collected).

Split percentages come from ``BillingSettings`` (the editable config), falling
back to the module constants only when a value is unset.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import Enum
from functools import cached_property
from operator import attrgetter
from typing import TYPE_CHECKING, Any, Iterable, Iterator, Sequence, cast

from django.db import models
from django.db.models import Q
from django.http import StreamingHttpResponse
from django.utils import timezone

from billing.ledger_search import fold
from billing.payments_panel import between, rows_picked
from core.csv_cells import neutralise_formula

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from billing.models import (
        BillingSettings,
        Credit,
        PayoutAccount,
        ReconciliationSnapshot,
        TabCharge,
        TransactionAdjustment,
    )
    from billing.payments_panel import PanelWindow
    from billing.payouts import LinePayout, PayoutBadge
    from billing.stripe_fees import UnreadFee
    from membership.models import Guild, Member

_HUNDRED = Decimal("100")
_ONE = Decimal("1")

# Fallback split percentages, used only when the matching BillingSettings value is unset.
# Ordered producer-first, Past Lives last, so a genuine tie on the largest percent lands
# on a producer (mirroring snapshot_splits' "first row wins" spirit).
CLASS_SPLIT: dict[str, Decimal] = {
    "instructor": Decimal("70"),
    "guild": Decimal("10"),
    "pl": Decimal("20"),
}
ORIENTATION_SPLIT: dict[str, Decimal] = {
    "orientator": Decimal("70"),
    "guild": Decimal("15"),
    "pl": Decimal("15"),
}
RESERVATION_SPLIT: dict[str, Decimal] = {
    "manager": Decimal("70"),
    "guild": Decimal("15"),
    "pl": Decimal("15"),
}
# A cubby payment is a pair (#979): the guild's share goes to the payee the guild picked.
CUBBY_SPLIT: dict[str, Decimal] = {
    "cubby_payee": Decimal("85"),
    "pl": Decimal("15"),
}

PL_LABEL = "Past Lives"


class RecipientKind(str, Enum):
    """The kinds of reconciliation recipient. Values double as the JSON vocabulary."""

    GUILD = "guild"
    INSTRUCTOR = "instructor"
    ORIENTATOR = "orientator"
    MANAGER = "manager"  # an equipment item's picked manager, paid from its reservations (#749)
    CUBBY_PAYEE = "cubby_payee"  # a guild's cubby payee, paid the guild's share of its cubby rent (#979)
    ARTIST = "artist"  # an artist of a sold piece, paid their share of its net (#1484)
    FINE_PAYEE = "fine_payee"  # a member who did the work, or bought the parts, a fine charged for (#1676)
    # A member owed a $50 tour or referral credit (#1311) who has no other producer row in the window. A member who
    # has one carries the credit there instead (``_fold_tour_credits``); either way the money is held once.
    TOUR_CREDIT = "tour_credit"
    PL = "pl"

    @property
    def is_producer(self) -> bool:
        """True for the people paid a producer share, whose rows split Sent through Stripe / Owed now / Not yet due."""
        return self.value in _PRODUCER_KINDS


# Display / iteration order for the grouped table and CSV.
GROUP_ORDER: tuple[RecipientKind, ...] = (
    RecipientKind.GUILD,
    RecipientKind.INSTRUCTOR,
    RecipientKind.ORIENTATOR,
    RecipientKind.MANAGER,
    RecipientKind.CUBBY_PAYEE,
    RecipientKind.ARTIST,
    RecipientKind.FINE_PAYEE,
    RecipientKind.TOUR_CREDIT,
    RecipientKind.PL,
)

GROUP_LABELS: dict[RecipientKind, str] = {
    RecipientKind.GUILD: "Guilds",
    RecipientKind.INSTRUCTOR: "Instructors",
    RecipientKind.ORIENTATOR: "Orientors",
    RecipientKind.MANAGER: "Equipment Managers",
    RecipientKind.CUBBY_PAYEE: "Cubby Payees",
    RecipientKind.ARTIST: "Artists",
    RecipientKind.FINE_PAYEE: "Labor and Parts on Fines",
    RecipientKind.TOUR_CREDIT: "Tour and Referral Credits",
    RecipientKind.PL: "Past Lives",
}

# The sources Adjust Split can omit or split another way (``TransactionAdjustment``): a piece sale is final and split by
# rule (#1484), and a tour credit is a fixed $50 (#1311).
ADJUSTABLE_KINDS = frozenset({"tab", "class", "orientation", "reservation", "cubby"})

# The producer recipient kinds' values: each but "artist" has a percent key of the same name in its split; a piece
# sale's artists split what Past Lives leaves of its net by the shares frozen on the sale (#1484), and a fine's split
# lines name its payees (#1676).
_PRODUCER_KINDS = frozenset(
    {"instructor", "orientator", "manager", "cubby_payee", "artist", "fine_payee", "tour_credit"}
)

# Where a member's tour or referral credit (#1311) is held: their first producer row in this order, else their own
# Tour and Referral Credits row (Felix, 2026-12-14).
_TOUR_CREDIT_HOMES = ("instructor", "orientator", "manager", "cubby_payee", "artist")

# As long as a number in an address or a post may be: every id and amount fits, and nothing overflows the database.
MAX_DIGITS = 18

# A recipient key: (kind_value, recipient_id) — recipient_id is None only for PL.
RecipientKey = tuple[str, "int | None"]
# An adjustment lookup key: (source_kind, source_pk) — source_pk is always a real int.
AdjustmentKey = tuple[str, int]
# One producer share of one payment (#780): (source_kind, source_pk, payee member pk). A class with
# two instructors has two shares on one line.
ShareKey = tuple[str, int, int]


def split_cents(amount_cents: int, percents: dict[str, Decimal]) -> dict[str, int]:
    """Split ``amount_cents`` by ``percents`` (keys->percent), summing exactly to the input.

    Each share is ``round(amount_cents * pct / 100)`` half-up; the largest-percent key
    absorbs the +/-1c remainder. ``percents`` must be ordered producer-first (Past Lives
    last) so a tie on the largest percent lands on the first (producer) key. The percents
    must sum to exactly 100 (fail loud otherwise).
    """
    if sum(percents.values(), Decimal("0")) != _HUNDRED:
        raise ValueError(f"Split percentages must sum to 100, got {sum(percents.values(), Decimal('0'))}.")
    shares: dict[str, int] = {}
    raw_total = 0
    largest_key = next(iter(percents))
    largest_pct = Decimal("-1")
    for key, pct in percents.items():
        amt = int((Decimal(amount_cents) * pct / _HUNDRED).quantize(_ONE, rounding=ROUND_HALF_UP))
        shares[key] = amt
        raw_total += amt
        if pct > largest_pct:
            largest_pct = pct
            largest_key = key
    drift = amount_cents - raw_total
    if drift != 0:
        shares[largest_key] += drift
    return shares


def split_evenly(amount_cents: int, parts: int) -> list[int]:
    """``amount_cents`` in ``parts`` equal whole cent parts that sum exactly to it (#780).

    The first part takes the remainder: a class's first listed instructor gets the odd cent.
    """
    base, remainder = divmod(amount_cents, parts)
    return [base + remainder, *([base] * (parts - 1))]


@dataclass(frozen=True)
class PayoutPart:
    """One producer share of a Transaction Detail line and how it is paid, for the template (#780)."""

    payee_pk: int
    label: str
    payout: LinePayout
    cents: int

    @property
    def payee_param(self) -> str:
        """``payee_pk`` as a template joins it into an id or a post."""
        return str(self.payee_pk)

    @property
    def cents_param(self) -> str:
        """``cents`` as Paid by Hand posts back what its confirm named (#1897)."""
        return str(self.cents)


@dataclass(frozen=True)
class TransactionLine:
    """One contributing payment, with its per-recipient split resolved."""

    source_kind: str  # "tab" | "class" | "orientation" | "reservation" | "cubby" | "piece" | "tour_credit" | "fine"
    source_pk: int
    date: Any  # datetime
    payer_name: str
    item: str
    gross_cents: int
    refunded_cents: int
    net_cents: int
    shares: dict[RecipientKey, int]
    labels: dict[RecipientKey, str]
    omitted: bool = False
    overridden: bool = False
    unassigned: bool = False  # an unset producer or guild rolled its share to Past Lives
    note: str = ""
    payee_kept_share: bool = False  # refunded after its share was sent, and the payee kept it (#662)
    # Live tab only: how each producer share is paid (#905), by recipient key. One entry, except a
    # class whose instructors split its share (#780), which has one per instructor.
    payouts: dict[RecipientKey, LinePayout] = field(default_factory=dict)
    stripe_payment_intent_id: str = ""  # blank for money Stripe never saw (a staff Mark as Paid)
    # A class signup's second card charge, a Payment Link that paid the balance (#1583); its fee joins the line's (#1702).
    stripe_balance_payment_intent_id: str = ""
    # What Stripe kept and what reached the bank, refunds included (#984). None means unknown:
    # no fee record yet, Stripe not read yet, or not a Stripe payment. Never read None as zero.
    stripe_fee_cents: int | None = None
    stripe_net_cents: int | None = None
    # Why a card charge's fee is unknown: still to be read, or never going to be (#1897). None when there is no charge or
    # the fee is known.
    unread_fee: UnreadFee | None = None
    # Reports for a guild lead, staff or instructor (#1294): the cents of this line that are theirs. None
    # on the unscoped reconciliation, where every recipient's share is shown.
    viewer_share_cents: int | None = None
    # A class signup the old class site took (#1003): shown, badged Drupal / pre-CMS, under its own
    # subtotal, and counted in no total, split or payout column.
    pre_cms: bool = False
    # The part of ``gross_cents`` gift credit paid (#1490 part 5); the card paid the rest. The line
    # counts at full gross either way, and Stripe's fee is the card part's alone.
    credit_cents: int = 0
    # The part staff marked paid by hand (cash, a cheque): money Stripe never saw, so no fee on it.
    hand_cents: int = 0
    # The percents it was split by, producer first (a tab charge's purchases each have their own, so none; a tour credit
    # is no split, and a fine's lines are sums). A percent with nobody to go to stays with Past Lives. The transaction's
    # page names them (#1897).
    percents: dict[str, Decimal] = field(default_factory=dict)
    # The part of Past Lives' share that is a fined member's, held until its refund goes back (#1676).
    held_cents: int = 0
    # What each person a fine already paid holds above their part of what it comes to now, which is in their share here and
    # out of Past Lives' (#1676).
    covered: dict[RecipientKey, int] = field(default_factory=dict)
    # An adjustment is on file whose percents could not be used, so the standard split is.
    override_ignored: bool = False
    # Why its payee kept a share already sent, the last part of ``note`` (``kept_share_notes``, #662).
    kept_note: str = ""
    # What each payee was paid and still holds, which a refund or an adjustment since can leave above their share. Read
    # for a transaction's own page (``transaction_line``) and for what Past Lives keeps of a month (``paid_over_lines``);
    # a month's other lines have none, and no other total counts it.
    paid_out: dict[RecipientKey, int] = field(default_factory=dict)
    # A piece sale only: what the fixed card fee took out of each artist's part (#1484). Every other split is of the full
    # price, so a fee costs nobody in it but Past Lives (#1897).
    fee_borne: dict[RecipientKey, int] = field(default_factory=dict)

    @property
    def paid_over(self) -> dict[RecipientKey, int]:
        """What each payee holds above their share, which came out of Past Lives' part: nobody else pays for it."""
        due = {} if self.omitted else self.shares
        return {key: cents - due.get(key, 0) for key, cents in self.paid_out.items() if cents > due.get(key, 0)}

    @property
    def source_label(self) -> str:
        """The line's Source in words: "Class", "Piece", "Tour credit" (#1311)."""
        return self.source_kind.replace("_", " ").capitalize()

    def counts_for(self, key: RecipientKey) -> bool:
        """True when this line is one of the Transactions ``key``'s row counts: ``key`` has a share of it,
        even one below zero (a piece sale refunded in full leaves Past Lives short its fee), so the lines counted add up
        to the row's Amount; and it is neither omitted nor an old class site signup (#1003)."""
        return not self.omitted and not self.pre_cms and self.shares.get(key, 0) != 0

    @property
    def stripe_payment_intent_ids(self) -> list[str]:
        """Every Stripe charge behind this line: the payment's own and, on a class signup paid twice, the balance's."""
        return [pi for pi in (self.stripe_payment_intent_id, self.stripe_balance_payment_intent_id) if pi]

    @property
    def card_cents(self) -> int:
        """The part of the gross Stripe charged the card (#1490 part 5): not the credit, not what was paid by hand."""
        return self.gross_cents - self.credit_cents - self.hand_cents

    @property
    def paid_parts(self) -> list[tuple[int, str]]:
        """How a line paid with credit or by hand was paid, as (cents, "card" | "credit" | "by hand"); empty otherwise.

        The template names them under the gross: "$45.00 card · $40.00 credit", or "all credit".
        """
        if not (self.credit_cents or self.hand_cents):
            return []
        parts = [(self.card_cents, "card"), (self.credit_cents, "credit"), (self.hand_cents, "by hand")]
        return [(cents, word) for cents, word in parts if cents]

    @property
    def payout(self) -> LinePayout | None:
        """The state of the line's one producer share, or None when it has none (#905).

        Raises:
            ValueError: the line's share is split between several payees (#780); read ``payouts``.
        """
        if len(self.payouts) > 1:
            raise ValueError(f"{self.source_kind} line {self.source_pk} has {len(self.payouts)} producer shares.")
        return next(iter(self.payouts.values()), None)

    @property
    def payout_parts(self) -> list[PayoutPart]:
        """Each producer share with its payee and state, in the order the line credits them (#780)."""
        return [
            PayoutPart(cast(int, key[1]), self.labels[key], state, self.shares[key])
            for key, state in self.payouts.items()
        ]

    @property
    def is_split(self) -> bool:
        """True when several payees split the line's producer share (#780): each part shows its payee's name."""
        return len(self.payouts) > 1


@dataclass
class RecipientAllocation:
    """One output row: a distinct recipient's total for the window."""

    kind: RecipientKind
    recipient_id: int | None
    label: str
    total_cents: int
    transaction_count: int
    voting_cents: int = 0
    voting_projected: bool = False
    stripe_cents: int = 0  # producer rows: the part paid in the window sent (or scheduled) through Stripe (#662)
    # Producer rows (#985): what the treasurer pays by hand now, every unsent share that fell due
    # in the window whenever it was paid, and the part paid in the window whose class, slot or
    # reservation has not happened yet, with the earliest day one of those falls due.
    owed_now_cents: int = 0
    not_due_cents: int = 0
    next_due_at: datetime | None = None
    # Producer rows: transfers Stripe rejected and is still retrying. Never paid by hand (#985).
    retrying_cents: int = 0
    # Live producer rows: shares these dates counted in Owed now that the treasurer marked paid by hand (#1249).
    paid_by_hand_cents: int = 0
    # Live producer rows: the lines counted in owed_now_cents, which Mark all paid posts back (#1249).
    owed_keys: list[AdjustmentKey] = field(default_factory=list)
    payout_badge: PayoutBadge | None = None  # live producer rows: the payee's automatic payouts state (#905)
    # Live producer rows (#1311): what each tour or referral credit this row holds is for, so it reads as a credit and
    # not class money: "Tour credit: toured Olivia V., joined Nov 30".
    tour_credit_texts: list[str] = field(default_factory=list)
    # The part of ``total_cents`` that is tour and referral credits (#1311), no payment's money: kept out of Disbursed
    # To Producers, and frozen in a snapshot so its totals still balance.
    tour_credit_cents: int = 0
    # Live producer rows (#1896): the part of ``owed_now_cents`` that is credits waiting for a choice, which Mark all
    # paid settles as cash, so its confirm names it.
    owed_credit_cents: int = 0
    # A snapshot row that froze its Owed now, Not yet due and Sent through Stripe (#985 on), so the audit report can
    # check today's transactions against them (#986). Live rows and rows frozen before #985 are False.
    status_frozen: bool = False
    # Whether the viewer may open its statement (``PaymentsScope.opens_statement``, #1897).
    opens: bool = True

    @property
    def statement_url(self) -> str:
        """Its statement's address, "" for a viewer who may not open it (#1897)."""
        return statement_url((self.kind.value, self.recipient_id)) if self.opens else ""

    @property
    def param(self) -> str:
        """The row as the Transactions tab's ``recipient`` names it (``recipient_param``, #1897)."""
        return recipient_param((self.kind.value, self.recipient_id))

    @property
    def owed_keys_param(self) -> str:
        """``owed_keys`` as Mark all paid posts them: "class:12,orientation:3" (``parse_line_keys``)."""
        return ",".join(f"{kind}:{pk}" for kind, pk in self.owed_keys)

    @property
    def combined_cents(self) -> int:
        """Direct splits plus voting allocation (the guild "Total" column)."""
        return self.total_cents + self.voting_cents


@dataclass
class TourCreditRow:
    """One member's row on the Tour and Referral Credits card (#1311)."""

    member_pk: int
    label: str
    count: int = 0
    owed_cents: int = 0
    paid_cents: int = 0
    credit_cents: int = 0
    owed_keys: list[AdjustmentKey] = field(default_factory=list)
    can_send: bool = False  # Stripe can pay them now, so the owed credits offer Send through Stripe (#1896)

    @property
    def statement_url(self) -> str:
        """The member's statement (#1897), which opens the row that holds their credits (``holding``)."""
        return statement_url((RecipientKind.TOUR_CREDIT.value, self.member_pk))

    @property
    def owed_keys_param(self) -> str:
        """``owed_keys`` as Mark paid posts them: "tour_credit:3,tour_credit:5" (``parse_line_keys``)."""
        return ",".join(f"{kind}:{pk}" for kind, pk in self.owed_keys)


def tour_credit_rows(lines: Iterable[TransactionLine], window: PanelWindow) -> list[TourCreditRow]:
    """A row per member owed a tour or referral credit in ``lines`` (#1311), members with something owed first.

    Owed is what counts in ``window``'s Owed now; Paid is what Stripe sent or the treasurer marked paid by hand;
    Paid by credit is what an admin marked taken as membership credit (#1774), which is not cash, so it is kept apart.
    Each line has one share, whichever row holds it.
    """
    from billing.payouts import LineState

    rows: dict[int, TourCreditRow] = {}
    for line in lines:
        if line.source_kind != "tour_credit" or line.omitted:
            continue
        key, cents = next(iter(line.shares.items()))
        member_pk = cast(int, key[1])
        row = rows.setdefault(member_pk, TourCreditRow(member_pk, line.labels[key]))
        row.count += 1
        state = line.payouts[key]  # every credit is an earning, so every credit line has a state
        if state.owed_in(window.start_dt, window.end_dt):
            row.owed_cents += cents
            row.owed_keys.append((line.source_kind, line.source_pk))
            row.can_send = state.can_send
        elif state.state in (LineState.SENT, LineState.TAKEN_BACK) or state.paid_in(window.start_dt, window.end_dt):
            row.paid_cents += cents
        elif state.credit_in(window.start_dt, window.end_dt):
            row.credit_cents += cents
    return sorted(rows.values(), key=lambda row: (row.owed_cents == 0, row.label))


@dataclass(frozen=True)
class ReconciliationResult:
    """The built allocation for a window."""

    window: PanelWindow
    groups: dict[RecipientKind, list[RecipientAllocation]]
    lines: list[TransactionLine]
    grand_total_cents: int
    unassigned_note_count: int
    omitted_count: int
    class_percents: dict[str, Decimal]
    orientation_percents: dict[str, Decimal]
    reservation_percents: dict[str, Decimal]
    voting_projected: bool = True
    voting_snapshotted_on: date | None = None
    is_snapshot: bool = False
    cubby_percents: dict[str, Decimal] = field(default_factory=dict)
    # Producer lines paid before the window whose share fell due inside it and is still owed (#985),
    # or was owed until the treasurer marked it paid by hand (#1249).
    due_earlier_lines: list[TransactionLine] = field(default_factory=list)
    # Old class site signups (#1003): their net, outside ``grand_total_cents`` and every group.
    pre_cms_total_cents: int = 0
    pre_cms_count: int = 0
    # Gift certificates sold, spent and outstanding in these dates (#1490 part 5); None until the first
    # certificate is issued, for scoped Reports, and in a snapshot taken before part 5.
    gift_credit: GiftCreditSummary | None = None
    # A snapshot's Tour and Referral Credits card as it was frozen (#1311); None on a live result, which reads its lines.
    frozen_tour_credit_rows: list[TourCreditRow] | None = None
    # The vote behind the guilds' voting cents (#986); None when nobody voted, voting is off, or a snapshot taken
    # before #986, which froze each guild's cents only.
    voting_detail: VotingDetail | None = None
    # A snapshot's transactions as they were frozen (#986); None on a live result, which reads its lines, and on a
    # snapshot taken before #986, which froze totals only.
    frozen_audit_lines: list[AuditLine] | None = None
    # True when a snapshot taken before #986 is printed with today's transactions beneath its frozen totals.
    audit_lines_live: bool = False

    @property
    def audit_lines(self) -> list[AuditLine]:
        """Every transaction behind this result's totals (#986); a snapshot reads the ones it froze."""
        return self.read_audit_lines()

    def read_audit_lines(self, *, as_of_end: bool = False) -> list[AuditLine]:
        """Every transaction behind this result's totals (#986): the lines in these dates, then the ones paid earlier
        that fell due in them, each share read as it stands now or, with ``as_of_end``, as it stood when these dates
        ended. A snapshot reads the ones it froze."""
        from billing.models import TransactionAdjustment

        if self.frozen_audit_lines is not None:
            return self.frozen_audit_lines
        adjusted = any(line.omitted or line.overridden for line in [*self.lines, *self.due_earlier_lines])
        adjustments = TransactionAdjustment.objects.as_map() if adjusted else {}
        window = self.window
        return [
            *(AuditLine.from_line(line, window, adjustments, as_of_end=as_of_end) for line in self.lines),
            *(
                AuditLine.from_line(line, window, adjustments, earlier=True, as_of_end=as_of_end)
                for line in self.due_earlier_lines
            ),
        ]

    def audit_report(self) -> AuditReport:
        """The print page's audit report (#986): summary, voting, every recipient's transactions and the tie-out."""
        return AuditReport(self, self.audit_lines)

    def _producer_cents(self, attr: str) -> int:
        """One money column of every producer row, summed."""
        return sum(getattr(alloc, attr) for kind in GROUP_ORDER if kind.is_producer for alloc in self.groups[kind])

    @property
    def owed_now_total_cents(self) -> int:
        """Producer shares owed by hand now, across every producer row."""
        return self._producer_cents("owed_now_cents")

    @property
    def not_due_total_cents(self) -> int:
        """Producer shares paid in these dates that have not fallen due."""
        return self._producer_cents("not_due_cents")

    @property
    def stripe_total_cents(self) -> int:
        """Producer shares sent, or being sent, through Stripe."""
        return self._producer_cents("stripe_cents")

    @property
    def guild_total_cents(self) -> int:
        """The guilds' shares of the payments in these dates, voting funds left out."""
        return sum(alloc.total_cents for alloc in self.groups[RecipientKind.GUILD])

    @property
    def producer_shares_total_cents(self) -> int:
        """The instructors', orientors', managers', cubby payees', artists' and fine payees' shares of the payments in these dates:
        ``producers_total_cents`` without the guilds."""
        return self.producers_total_cents - self.guild_total_cents

    @property
    def credit_lines(self) -> list[TransactionLine]:
        """The lines gift credit paid some of, for the CSV and print page's Paid with Credit table (#1490 part 5)."""
        return [line for line in self.lines if line.credit_cents]

    @property
    def credit_lines_paid_by_hand(self) -> bool:
        """True when a line in ``credit_lines`` was also paid partly by hand: the print page then shows a By Hand column."""
        return any(line.hand_cents for line in self.credit_lines)

    @property
    def pre_cms_lines(self) -> list[TransactionLine]:
        """The old class site signups among ``lines``, for the CSV's Drupal / pre-CMS section (#1003)."""
        return [line for line in self.lines if line.pre_cms]

    @property
    def producers_total_cents(self) -> int:
        """Everything disbursed to guilds and producers (instructors, orientors, managers) from payments, not Past
        Lives. Tour and referral credits (#1311) come from no payment, so they are left out wherever a row holds them:
        the guild, producer and Past Lives rows still sum to Collected."""
        rows = sum(
            alloc.total_cents for kind in GROUP_ORDER if kind is not RecipientKind.PL for alloc in self.groups[kind]
        )
        return rows - self.tour_credit_total_cents

    @property
    def tour_credit_total_cents(self) -> int:
        """The tour and referral credits (#1311) recorded in these dates, in whichever rows hold them. Read from the rows,
        so a snapshot, which keeps no lines, reads it too."""
        return sum(alloc.tour_credit_cents for kind in GROUP_ORDER for alloc in self.groups[kind])

    @property
    def tour_credit_rows(self) -> list[TourCreditRow]:
        """The Tour and Referral Credits card (#1311): a row per member, owed first.

        Read from the credit lines in these dates and the ones paid earlier that fell due in them, so
        it shows what the rows hold and holds nothing itself. A snapshot keeps no lines, so it reads the rows it froze.
        """
        if self.frozen_tour_credit_rows is not None:
            return self.frozen_tour_credit_rows
        return tour_credit_rows([*self.lines, *self.due_earlier_lines], self.window)

    @property
    def viewer_share_total_cents(self) -> int:
        """Scoped Reports (#1294): the viewer's share of every line shown, omitted lines counting nothing."""
        return sum(line.viewer_share_cents or 0 for line in self.lines)

    @property
    def pl_total_cents(self) -> int:
        return sum(alloc.total_cents for alloc in self.groups[RecipientKind.PL])

    @cached_property
    def paid_over_lines(self) -> list[TransactionLine]:
        """The payments in these dates one of whose payees holds more than their share (``TransactionLine.paid_over``),
        which Past Lives covered, in two queries (#1897). Only what Past Lives keeps is less for it."""
        counted = [line for line in self.lines if not line.omitted and not line.pre_cms]
        return [line for line in _with_paid_out(counted) if line.paid_over]

    @property
    def paid_over_cents(self) -> int:
        return sum(sum(line.paid_over.values()) for line in self.paid_over_lines)

    @property
    def held_cents(self) -> int:
        """The part of Past Lives' shares in these dates that waits to be refunded (``TransactionLine.held_cents``)."""
        return sum(line.held_cents for line in self.lines)

    def holding(self, recipient: RecipientKey) -> RecipientKey:
        """The recipient whose row holds ``recipient``'s money: itself, or for a member's tour and referral credits the
        producer row they are held in while there is one (``_fold_tour_credits``, #1897)."""
        if recipient[0] != RecipientKind.TOUR_CREDIT.value:
            return recipient
        credits = (line for line in [*self.lines, *self.due_earlier_lines] if line.source_kind == "tour_credit")
        return next((key for line in credits for key in line.shares if key[1] == recipient[1]), recipient)

    @property
    def voting_total_cents(self) -> int:
        return sum(alloc.voting_cents for alloc in self.groups[RecipientKind.GUILD])

    @property
    def retrying_total_cents(self) -> int:
        """Producer shares whose transfer failed and Stripe is retrying; the tables show their column only then."""
        return sum(alloc.retrying_cents for kind in GROUP_ORDER for alloc in self.groups[kind])

    @property
    def paid_by_hand_total_cents(self) -> int:
        """Producer shares marked paid by hand (#1249); a snapshot page shows the column only then."""
        return sum(alloc.paid_by_hand_cents for kind in GROUP_ORDER for alloc in self.groups[kind])

    @property
    def kept_share_count(self) -> int:
        """Refunded payments whose producer kept a share already sent through Stripe (#662)."""
        return sum(1 for line in self.lines if line.payee_kept_share)

    @property
    def has_any(self) -> bool:
        """True when there is anything to show: a recipient row, or an old class site signup (#1003)."""
        return any(self.groups[kind] for kind in GROUP_ORDER) or self.pre_cms_count > 0

    def recipients_named(self, search: str) -> ReconciliationResult:
        """This result with only the recipient rows whose name contains ``search`` (#1897). The lines stay whole."""
        wanted = fold(search)
        return replace(
            self,
            groups={kind: [row for row in rows if wanted in fold(row.label)] for kind, rows in self.groups.items()},
        )

    def ordered_groups(self) -> list[tuple[RecipientKind, str, list[RecipientAllocation]]]:
        """(kind, heading, rows) in display order — for the template to iterate. The Tour and Referral Credits rows are
        the card's (#1311), so they are not a group here."""
        return [
            (kind, GROUP_LABELS[kind], self.groups[kind])
            for kind in GROUP_ORDER
            if kind is not RecipientKind.TOUR_CREDIT
        ]

    def to_snapshot_dict(self) -> dict[str, Any]:
        """Serialize to the frozen ``results`` JSON stored on a ReconciliationSnapshot."""
        return {
            "period_start": self.window.start.isoformat(),
            "period_end": self.window.end.isoformat(),
            "grand_total_cents": self.grand_total_cents,
            "unassigned_note_count": self.unassigned_note_count,
            "omitted_count": self.omitted_count,
            "pre_cms_total_cents": self.pre_cms_total_cents,
            "pre_cms_count": self.pre_cms_count,
            "voting_total_cents": self.voting_total_cents,
            "class_percents": {k: str(v) for k, v in self.class_percents.items()},
            "orientation_percents": {k: str(v) for k, v in self.orientation_percents.items()},
            "reservation_percents": {k: str(v) for k, v in self.reservation_percents.items()},
            "cubby_percents": {k: str(v) for k, v in self.cubby_percents.items()},
            SPLIT_BY_DUE_KEY: True,
            "gift_credit": None if self.gift_credit is None else self.gift_credit.to_dict(),
            # #986: the transactions and the vote behind the totals, so the month prints as it was.
            "audit_lines": [line.to_dict() for line in self.audit_lines],
            "voting": None if self.voting_detail is None else self.voting_detail.to_dict(),
            "tour_credit_rows": [
                {
                    "member_pk": row.member_pk,
                    "label": row.label,
                    "count": row.count,
                    "owed_cents": row.owed_cents,
                    "paid_cents": row.paid_cents,
                    "credit_cents": row.credit_cents,
                }
                for row in self.tour_credit_rows
            ],
            "groups": [
                {
                    "kind": kind.value,
                    "rows": [
                        {
                            "recipient_id": alloc.recipient_id,
                            "label": alloc.label,
                            "total_cents": alloc.total_cents,
                            "transaction_count": alloc.transaction_count,
                            "voting_cents": alloc.voting_cents,
                            "stripe_cents": alloc.stripe_cents,
                            "owed_now_cents": alloc.owed_now_cents,
                            "not_due_cents": alloc.not_due_cents,
                            "retrying_cents": alloc.retrying_cents,
                            "paid_by_hand_cents": alloc.paid_by_hand_cents,
                            "next_due_at": None if alloc.next_due_at is None else alloc.next_due_at.isoformat(),
                            "tour_credit_cents": alloc.tour_credit_cents,
                        }
                        for alloc in self.groups[kind]
                    ],
                }
                for kind in GROUP_ORDER
            ],
        }


SPLIT_BY_DUE_KEY = "owed_by_due"
"""Marks a snapshot taken since #985, whose Owed now counts shares by the window they fell due in.

A snapshot without it counted every unsent share paid in its window as owed manually, due or not.
"""

FIRST_TAKEN_KEY = "first_taken_at"
"""When a retaken snapshot's dates were first frozen (#1916); a snapshot nobody retook has only its ``taken_at``."""


# ---------------------------------------------------------------------------
# Percent resolution
# ---------------------------------------------------------------------------


def _class_percents(settings_obj: BillingSettings) -> dict[str, Decimal]:
    """Class split from BillingSettings, ordered producer-first, constant fallback if unset."""
    return {
        "instructor": _percent_or(settings_obj, "class_instructor_percent", CLASS_SPLIT["instructor"]),
        "guild": _percent_or(settings_obj, "class_guild_percent", CLASS_SPLIT["guild"]),
        "pl": _percent_or(settings_obj, "class_pl_percent", CLASS_SPLIT["pl"]),
    }


def _orientation_percents(settings_obj: BillingSettings) -> dict[str, Decimal]:
    """Orientation split from BillingSettings, ordered producer-first, constant fallback if unset."""
    return {
        "orientator": _percent_or(settings_obj, "orientation_orientator_percent", ORIENTATION_SPLIT["orientator"]),
        "guild": _percent_or(settings_obj, "orientation_guild_percent", ORIENTATION_SPLIT["guild"]),
        "pl": _percent_or(settings_obj, "orientation_pl_percent", ORIENTATION_SPLIT["pl"]),
    }


def _reservation_percents(settings_obj: BillingSettings) -> dict[str, Decimal]:
    """Equipment reservation split (#749) from BillingSettings, ordered producer-first, constant fallback if unset."""
    return {
        "manager": _percent_or(settings_obj, "reservation_manager_percent", RESERVATION_SPLIT["manager"]),
        "guild": _percent_or(settings_obj, "reservation_guild_percent", RESERVATION_SPLIT["guild"]),
        "pl": _percent_or(settings_obj, "reservation_pl_percent", RESERVATION_SPLIT["pl"]),
    }


def _cubby_percents(settings_obj: BillingSettings) -> dict[str, Decimal]:
    """Cubby split (#979) from BillingSettings, payee first, constant fallback if unset."""
    return {
        "cubby_payee": _percent_or(settings_obj, "cubby_guild_percent", CUBBY_SPLIT["cubby_payee"]),
        "pl": _percent_or(settings_obj, "cubby_pl_percent", CUBBY_SPLIT["pl"]),
    }


def _percent_or(settings_obj: BillingSettings, attr: str, fallback: Decimal) -> Decimal:
    value = getattr(settings_obj, attr, None)
    return value if value is not None else fallback


def _override_percents(raw: dict[str, Any], order: tuple[str, ...]) -> dict[str, Decimal]:
    """Reorder a stored override map into producer-first Decimal percents."""
    return {key: Decimal(str(raw[key])) for key in order}


# ---------------------------------------------------------------------------
# Streams
# ---------------------------------------------------------------------------


def _effective_percents(
    percents: dict[str, Decimal], adjustment: TransactionAdjustment | None, order: tuple[str, ...]
) -> tuple[dict[str, Decimal], bool, list[str]]:
    """The split one line uses: an adjustment's override when it is sound, else ``percents``.

    Returns the percents, whether they are an override, and the notes the line carries.
    """
    if adjustment is None or adjustment.override_percents is None:
        return percents, False, []
    # The adjustment form guarantees a valid override, but the model is editable in
    # Django admin too. Defend the read path: a malformed override (missing key or a
    # split that does not sum to 100) falls back to the standard split with a note,
    # rather than raising and 500ing the whole Reconciliation tab.
    try:
        candidate = _override_percents(adjustment.override_percents, order)
        if sum(candidate.values(), Decimal("0")) != Decimal("100"):
            raise ValueError("override does not sum to 100")
    except (KeyError, ValueError, TypeError, InvalidOperation):
        return percents, False, ["override ignored (malformed)"]
    return candidate, True, []


def _member_share_line(
    *,
    source_kind: str,
    source_pk: int,
    when: Any,
    payer_name: str,
    item: str,
    gross_cents: int,
    refunded_cents: int,
    producers: Sequence[tuple[RecipientKey, str]],
    producer_role: str,
    guild_key: RecipientKey | None,
    guild_label: str | None,
    percents: dict[str, Decimal],
    adjustment: TransactionAdjustment | None,
    stripe_payment_intent_id: str,
) -> TransactionLine:
    """Build one class, orientation or reservation line, rolling any unset recipient's share to Past Lives.

    ``producers`` are the (key, label) pairs that split the producer share evenly, the first
    taking the odd cent (``split_evenly``, #780): one, or a class's instructors. ``producer_role``
    is "instructor", "orientator" or "manager" (its percent key); ``guild_key`` is the guild
    recipient or None. No producer, or an unset guild, rolls that share to PL with a note.
    """
    net_cents = gross_cents - refunded_cents
    effective, overridden, notes = _effective_percents(percents, adjustment, (producer_role, "guild", "pl"))
    override_ignored = bool(notes)
    shares_by_role = split_cents(net_cents, effective)

    shares: dict[RecipientKey, int] = {}
    labels: dict[RecipientKey, str] = {}
    pl_key: RecipientKey = ("pl", None)

    def _credit(key: RecipientKey, label: str, cents: int) -> None:
        shares[key] = shares.get(key, 0) + cents
        labels[key] = label

    unassigned = False
    if producers:
        parts = split_evenly(shares_by_role[producer_role], len(producers))
        for (key, label), cents in zip(producers, parts, strict=True):
            _credit(key, label, cents)
    else:
        _credit(pl_key, PL_LABEL, shares_by_role[producer_role])
        notes.append(f"{producer_role} unset -> Past Lives")
        unassigned = True

    if guild_key is not None and guild_label is not None:
        _credit(guild_key, guild_label, shares_by_role["guild"])
    else:
        _credit(pl_key, PL_LABEL, shares_by_role["guild"])
        notes.append("guild unset -> Past Lives")
        unassigned = True

    _credit(pl_key, PL_LABEL, shares_by_role["pl"])

    return TransactionLine(
        source_kind=source_kind,
        source_pk=source_pk,
        date=when,
        payer_name=payer_name,
        item=item,
        gross_cents=gross_cents,
        refunded_cents=refunded_cents,
        net_cents=net_cents,
        shares=shares,
        labels=labels,
        omitted=bool(adjustment is not None and adjustment.is_omitted),
        overridden=overridden,
        unassigned=unassigned,
        note="; ".join(notes),
        stripe_payment_intent_id=stripe_payment_intent_id,
        percents=effective,
        override_ignored=override_ignored,
    )


def _class_lines(
    which: PanelWindow | Q,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
) -> list[TransactionLine]:
    from classes.models import Registration

    registrations = (
        rows_picked(
            Registration.objects.without_demo_money()
            .with_pre_cms()
            .filter(amount_paid_cents__gt=0, confirmed_at__isnull=False),
            which,
            between("confirmed_at"),
        )
        .select_related("class_offering__category__guild", "member")
        .prefetch_related("refunds", *class_line_prefetches())
    )
    return [_class_line(reg, percents, adjustments, pre_cms=reg.is_pre_cms) for reg in registrations]


def credits_prefetch() -> Any:
    """The credit lines ``credit_spend.paid_parts`` reads, each with its certificate, for ``prefetch_related``."""
    from django.db.models import Prefetch

    from billing.models import Credit

    return Prefetch("credits", queryset=Credit.objects.select_related("certificate"))


def class_line_prefetches() -> tuple[Any, ...]:
    """What ``class_payees`` (#780) and ``credit_spend.paid_parts`` (#1490 part 5) read, for a registration
    queryset's ``prefetch_related``."""
    from django.db.models import Prefetch

    from billing.models import Payout

    return (
        Prefetch(
            "payouts",
            queryset=Payout.objects.select_related("payee", "counted_owed_in").prefetch_related("credit_transfers"),
        ),
        "class_offering__instructor_rows",
        credits_prefetch(),
    )


def class_payees(reg: Any) -> list[Member]:
    """Who splits ``reg``'s instructor share (#780), first listed first.

    Once its share is recorded, the payees of its ``Payout`` rows in the order they were made,
    so editing the class's instructors afterwards never moves money already recorded. Before
    that, the class's instructors as listed now. Load ``class_line_prefetches`` first.
    """
    rows = sorted(reg.payouts.all(), key=attrgetter("pk"))
    if rows:
        return [row.payee for row in rows]
    return reg.class_offering.instructor_list


def _class_line(
    reg: Any,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
    refunded_cents: int | None = None,
    *,
    pre_cms: bool = False,
) -> TransactionLine:
    """One paid registration's line. ``reg`` needs its offering, guild, member and refunds loaded, and
    ``class_line_prefetches``.

    The instructor share splits evenly among ``class_payees`` (#780). ``pre_cms`` marks an old
    class site signup (#1003, ``RegistrationQuerySet.with_pre_cms``); it changes no share, only
    whether the line counts.
    """
    offering = reg.class_offering
    guild = offering.category.guild
    guest_name = f"{reg.first_name} {reg.last_name}".strip()
    payer_name = reg.member.finance_name if reg.member is not None else (guest_name or reg.email)
    line = _member_share_line(
        source_kind="class",
        source_pk=reg.pk,
        when=reg.confirmed_at,
        payer_name=payer_name,
        item=offering.title,
        gross_cents=reg.amount_paid_cents,
        refunded_cents=reg.amount_refunded_cents if refunded_cents is None else refunded_cents,
        producers=[(("instructor", member.pk), member.finance_name) for member in class_payees(reg)],
        producer_role="instructor",
        guild_key=("guild", guild.id) if guild is not None else None,
        guild_label=guild.name if guild is not None else None,
        percents=percents,
        adjustment=adjustments.get(("class", reg.pk)),
        stripe_payment_intent_id=reg.stripe_payment_id,
    )
    line = replace(
        line,
        credit_cents=reg.credit_cents,
        hand_cents=reg.hand_paid_cents,
        stripe_balance_payment_intent_id=reg.balance_payment_id,
    )
    return replace(line, pre_cms=True) if pre_cms else line


def _orientation_lines(
    which: PanelWindow | Q,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
) -> list[TransactionLine]:
    from membership.models import OrientationBooking

    bookings = (
        rows_picked(
            OrientationBooking.objects.filter(amount_paid_cents__gt=0).exclude(
                status=OrientationBooking.Status.PENDING_PAYMENT
            ),
            which,
            OrientationBooking.money_between_q,
        )
        .select_related("guild", "member", "oriented_by", "orientation_type__guild", "orientation_type__equipment")
        .prefetch_related("refunds")
    )
    return [_orientation_line(booking, percents, adjustments) for booking in bookings]


def _orientation_line(
    booking: Any,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
    refunded_cents: int | None = None,
) -> TransactionLine:
    """One paid orientation booking's line. ``booking`` needs its guild, member, orientor, type and refunds loaded."""
    orientator = booking.oriented_by
    return _member_share_line(
        source_kind="orientation",
        source_pk=booking.pk,
        when=booking.money_at,
        payer_name=booking.member.finance_name,
        item=f"Orientation — {booking.orientation_type.owner_name}",
        gross_cents=booking.amount_paid_cents,
        refunded_cents=booking.amount_refunded_cents if refunded_cents is None else refunded_cents,
        producers=[(("orientator", orientator.id), orientator.finance_name)] if orientator is not None else [],
        producer_role="orientator",
        guild_key=("guild", booking.guild.id) if booking.guild is not None else None,
        guild_label=booking.guild.name if booking.guild is not None else None,
        percents=percents,
        adjustment=adjustments.get(("orientation", booking.pk)),
        stripe_payment_intent_id=booking.stripe_payment_id,
    )


def _reservation_lines(
    which: PanelWindow | Q,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
) -> list[TransactionLine]:
    """Paid equipment reservations (#749) made in the window; the hold's creation stands in for paid at.

    An unpaid hold (``PENDING_PAYMENT``) has moved no money. A declined or cancelled one did,
    and shows with its refund netted, like a cancelled orientation booking.
    """
    from membership.models import EquipmentReservation

    reservations = (
        rows_picked(
            EquipmentReservation.objects.filter(amount_paid_cents__gt=0).exclude(
                status=EquipmentReservation.Status.PENDING_PAYMENT
            ),
            which,
            between("created_at"),
        )
        .select_related("equipment__payee", "equipment__guild", "member", "payout__payee")
        .prefetch_related("refunds", credits_prefetch())
    )
    return [_reservation_line(reservation, percents, adjustments) for reservation in reservations]


def _reservation_line(
    reservation: Any,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
    refunded_cents: int | None = None,
) -> TransactionLine:
    """One paid reservation's line. ``reservation`` needs its equipment (payee, guild), payout, member and refunds loaded.

    The producer is :attr:`EquipmentReservation.share_payee`: the payee its ``Payout`` recorded,
    else the item's current pick. Nobody picked rolls the share to Past Lives with the
    "manager unset" note.
    """
    equipment = reservation.equipment
    payee = reservation.share_payee
    guild = equipment.guild
    line = _member_share_line(
        source_kind="reservation",
        source_pk=reservation.pk,
        when=reservation.created_at,
        payer_name=reservation.member.finance_name,
        item=f"Reservation, {equipment.name}",
        gross_cents=reservation.amount_paid_cents,
        refunded_cents=reservation.amount_refunded_cents if refunded_cents is None else refunded_cents,
        producers=[(("manager", payee.id), payee.finance_name)] if payee is not None else [],
        producer_role="manager",
        guild_key=("guild", guild.id) if guild is not None else None,
        guild_label=guild.name if guild is not None else None,
        percents=percents,
        adjustment=adjustments.get(("reservation", reservation.pk)),
        stripe_payment_intent_id=reservation.stripe_payment_id,
    )
    # The part dollar credit paid (#1490 part 7); hours credit is never money, so it is not in the gross at all.
    return replace(line, credit_cents=reservation.credit_cents)


def _cubby_lines(
    which: PanelWindow | Q,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
) -> list[TransactionLine]:
    """Paid cubby invoices (#979) in the window, one line per payment, filed under when Stripe took it.

    Only Past Lives' own: a payment on a guild's own Stripe account (#1533) never touched its books.
    """
    from membership.models import CubbyPayment

    payments = rows_picked(CubbyPayment.objects.on_past_lives_account(), which, between("paid_at")).select_related(
        "rental__cubby__unit__guild", "rental__member", "payee"
    )
    return [_cubby_line(payment, percents, adjustments) for payment in payments]


def _cubby_line(
    payment: Any,
    percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
    refunded_cents: int | None = None,
) -> TransactionLine:
    """One paid cubby invoice's line: the guild's share to its frozen payee, the rest to Past Lives.

    ``payment`` needs its rental (cubby, unit, guild, member) and payee loaded. With no payee the
    whole payment stays with Past Lives, noted like an unset producer. A refunded payment (a cubby
    the member never got) nets to nothing and owes nobody.
    """
    cubby = payment.rental.cubby
    payee = payment.payee
    gross_cents = payment.amount_cents
    refunded = payment.refunded_cents if refunded_cents is None else refunded_cents
    net_cents = gross_cents - refunded
    adjustment = adjustments.get(("cubby", payment.pk))
    effective, overridden, notes = _effective_percents(percents, adjustment, ("cubby_payee", "pl"))
    override_ignored = bool(notes)
    shares_by_role = split_cents(net_cents, effective)
    pl_key: RecipientKey = ("pl", None)
    shares: dict[RecipientKey, int] = {pl_key: shares_by_role["pl"]}
    labels: dict[RecipientKey, str] = {pl_key: PL_LABEL}
    unassigned = False
    if payee is not None:
        shares[("cubby_payee", payee.id)] = shares_by_role["cubby_payee"]
        labels[("cubby_payee", payee.id)] = payee.finance_name
    else:
        shares[pl_key] += shares_by_role["cubby_payee"]
        if net_cents:
            notes.append("cubby payee unset -> Past Lives")
            unassigned = True
    return TransactionLine(
        source_kind="cubby",
        source_pk=payment.pk,
        date=payment.paid_at,
        payer_name=payment.rental.member.finance_name,
        item=f"Cubby {cubby.label}, {cubby.unit.guild.name}",
        gross_cents=gross_cents,
        refunded_cents=refunded,
        net_cents=net_cents,
        shares=shares,
        labels=labels,
        omitted=bool(adjustment is not None and adjustment.is_omitted),
        overridden=overridden,
        unassigned=unassigned,
        note="; ".join(notes),
        stripe_payment_intent_id=payment.stripe_payment_intent_id,
        percents=effective,
        override_ignored=override_ignored,
    )


def piece_sales() -> Any:
    """Piece sales with what their lines read: the piece, each artist in listed order, and the recorded fee (#1484)."""
    from django.db.models import Prefetch

    from sell.models import Sale, SaleArtist

    return (
        Sale.objects.with_fee()
        .select_related("piece")
        .prefetch_related(
            Prefetch("artist_shares", queryset=SaleArtist.objects.select_related("member").order_by("pk")),
            "refunds",
        )
    )


def _piece_lines(which: PanelWindow | Q) -> list[TransactionLine]:
    """Piece sales (#1484) in the window, one line per sale, filed under when the card was charged."""
    return [_piece_line(sale) for sale in rows_picked(piece_sales(), which, between("sold_at"))]


@dataclass(frozen=True)
class PieceFee:
    """A piece sale's card fee: what the split takes off first, and what Stripe took (#1484).

    The artists split what is left after the fixed fee, so any difference is Past Lives' to cover or keep.
    """

    fixed_cents: int
    taken_cents: int
    credit_cents: int  # the gift code's part of the price, which pays no card fee (#1490 part 8)

    @classmethod
    def of(cls, sale: Any, fixed_cents: int) -> PieceFee:
        return cls(fixed_cents, _piece_fee_cents(sale, fixed_cents), sale.credit_cents)

    @property
    def difference(self) -> str:
        """Who covers or keeps the difference, in words; "" when Stripe took exactly the fixed fee."""
        if self.credit_cents and self.taken_cents < self.fixed_cents:
            # A gift code's part pays no card fee (#1490 part 8); the artists' split still takes the fixed one.
            return (
                f"a gift code paid {_dollars(self.credit_cents)} with no card fee, so Past Lives keeps "
                f"{_dollars(self.fixed_cents - self.taken_cents)}"
            )
        if self.taken_cents == self.fixed_cents:
            return ""
        covered = "covers" if self.taken_cents > self.fixed_cents else "keeps"
        return (
            f"Stripe charged {_dollars(self.taken_cents)}, so Past Lives {covered} "
            f"{_dollars(abs(self.taken_cents - self.fixed_cents))}"
        )


def _piece_line(sale: Any) -> TransactionLine:
    """One piece sale's line: each artist's part of ``sell.Sale.split`` (the fixed card fee), Past Lives the rest.

    ``sale`` comes from :func:`piece_sales`. The artists' parts are fixed at the sale (#1586). Net is
    the price less the fee Stripe charged once the fee sync reads it, the fixed fee until then, and Past
    Lives gets the net less the artists' parts, so it covers a fee above the fixed one (a foreign card)
    and the lines always sum to Net. A refund (#1744, made in the Stripe dashboard) comes off what the sale
    splits; Stripe keeps its fee, so a sale refunded in full leaves Past Lives that fee short. Nothing is
    adjusted or omitted.
    """
    refunded = sale.refunded_cents
    split = sale.split(refunded)
    fee = PieceFee.of(sale, split.fee_cents)
    net = split.price_cents - refunded - fee.taken_cents
    past_lives = net - sum(cents for _row, cents in split.artists)
    pl_key: RecipientKey = ("pl", None)
    shares: dict[RecipientKey, int] = {pl_key: past_lives}
    labels: dict[RecipientKey, str] = {pl_key: PL_LABEL}
    parts = [f"{PL_LABEL} {_dollars(past_lives)}"]
    before_fee = {row.pk: cents for row, cents in sale.split(refunded, fee_cents=0).artists}
    fee_borne: dict[RecipientKey, int] = {}
    for row, cents in split.artists:
        key: RecipientKey = ("artist", row.member_id)
        shares[key] = cents
        labels[key] = row.member.finance_name
        parts.append(f"{row.member.finance_name} {_dollars(cents)}")
        fee_borne[key] = before_fee[row.pk] - cents
    note = f"Card fee {_dollars(split.fee_cents)} (2.9% + 30c), Past Lives {sale.past_lives_percent}% of the rest"
    if fee.difference:
        note += f"; {fee.difference}"
    return TransactionLine(
        source_kind="piece",
        source_pk=sale.pk,
        date=sale.sold_at,
        payer_name="Shopper",
        item=sale.piece.title,
        gross_cents=split.price_cents,
        refunded_cents=refunded,
        net_cents=net,
        shares=shares,
        labels=labels,
        note=f"{note}: {', '.join(parts)}",
        stripe_payment_intent_id=sale.stripe_payment_intent_id,
        credit_cents=sale.credit_cents,
        percents={"artist": _HUNDRED - sale.past_lives_percent, "pl": Decimal(sale.past_lives_percent)},
        fee_borne=fee_borne,
    )


def _piece_fee_cents(sale: Any, fixed_cents: int) -> int:
    """What Stripe took on a piece sale: its fee once the fee sync read it, else the fixed fee on the card's part.

    A gift code's part pays no fee of its own (#1490 part 8: the certificate's sale paid it), so a sale a code
    paid in full has none, and Past Lives keeps the fixed fee the artists' split still takes.
    """
    if not sale.card_cents:
        return 0
    if sale.stripe_fee_cents is not None:
        return int(sale.stripe_fee_cents)
    from sell.sales import card_fee_cents

    return fixed_cents if not sale.credit_cents else card_fee_cents(sale.card_cents)


def _dollars(cents: int) -> str:
    """``cents`` as "$12.34", for a line's note."""
    return f"${cents / 100:.2f}"


def paid_fines() -> Any:
    """Paid fines (#1676) with what their lines read."""
    from billing.models import Fine

    return (
        Fine.objects.filter(paid_at__isnull=False)
        .select_related("member", "guild")
        .prefetch_related("refunds", "payouts", "recompenses", "splits__guild", "splits__member")
    )


def _fine_lines(which: PanelWindow | Q) -> list[TransactionLine]:
    """Paid fines (#1676) in the window, one line each, filed under when they were paid."""
    return [_fine_line(fine) for fine in rows_picked(paid_fines(), which, between("paid_at"))]


def _fine_parts(fine: Any) -> list[tuple[Any, int]]:
    """A paid fine's split lines with the cents each gets, of what the fine comes to now and never more than is left."""
    kept = min(fine.paid_cents - fine.amount_refunded_cents, fine.owed_cents)
    splits = list(fine.splits.all())
    return list(zip(splits, split_by_weight(kept, [_dollars_to_cents(split.amount) for split in splits]), strict=True))


def _fine_line(fine: Any) -> TransactionLine:
    """One paid fine's line: its own split lines, admin's part to Past Lives, a member's labor and parts to them.

    Whoever was already paid for labor or parts keeps it, whatever the fine comes to now: their share is what they were
    paid. Everyone else's follows the fine, and Past Lives has the rest of what is collected: less than nothing when it
    covers more than it kept, and more than its part while a refund is still on its way or refused. The note says both.
    Never adjusted or omitted.
    """
    pl_key: RecipientKey = ("pl", None)
    refunded = fine.amount_refunded_cents
    net = fine.paid_cents - refunded
    held = max(0, net - fine.owed_cents)
    shares: dict[RecipientKey, int] = {}
    labels: dict[RecipientKey, str] = {pl_key: PL_LABEL}
    words: dict[RecipientKey, list[str]] = {}
    for split, part in _fine_parts(fine):
        if split.member is None and split.guild is None:
            continue
        key: RecipientKey = ("guild", split.guild_id) if split.member is None else ("fine_payee", split.member_id)
        shares[key] = shares.get(key, 0) + part
        labels[key] = split.recipient_name
        if split.member is not None and part:
            words.setdefault(key, []).append(f"{split.label}: {split.member.finance_name} {_dollars(part)}")
    covered: dict[RecipientKey, int] = {}
    paid_out = _fine_paid_out(fine)
    for key, share in shares.items():
        paid = paid_out.get(cast(int, key[1]), share) if key[0] == "fine_payee" else share
        if paid != share:
            words[key] = [f"{labels[key]} was already paid {_dollars(paid)} and keeps it"]
        if paid > share:
            covered[key] = paid - share
        shares[key] = paid
    shares[pl_key] = net - sum(shares.values())
    parts = [word for said in words.values() for word in said]
    if covered:
        parts.append(f"{PL_LABEL} covered {_dollars(sum(covered.values()))} of it")
    if held:
        parts.append(f"{PL_LABEL} holds {_dollars(held)} until its refund goes back")
    return TransactionLine(
        source_kind="fine",
        source_pk=fine.pk,
        date=fine.paid_at,
        payer_name=fine.member.finance_name,
        item=fine.item_label,
        gross_cents=fine.paid_cents,
        refunded_cents=refunded,
        net_cents=net,
        shares=shares,
        labels=labels,
        payee_kept_share=bool(covered),
        covered=covered,
        note="; ".join(parts),
        stripe_payment_intent_id=fine.stripe_payment_id,
        held_cents=held,
    )


def _fine_paid_out(fine: Any) -> dict[int, int]:
    """What each payee of a fine was paid for its labor and parts, sent through Stripe or marked paid by hand, by member
    pk: theirs for good (#1676)."""
    return {
        row.payee_id: row.amount_cents
        for row in fine.payouts.all()
        if row.status == row.Status.SENT or row.is_paid_by_hand
    }


def tour_credits() -> Any:
    """Tour and referral credits (#1311) with what their lines read."""
    from billing.models import TourCredit

    return TourCredit.objects.select_related("earner", "new_member")


def _tour_credit_lines(which: PanelWindow | Q) -> list[TransactionLine]:
    """Tour and referral credits (#1311) recorded in the window, one line each."""
    return [_tour_credit_line(credit) for credit in rows_picked(tour_credits(), which, between("created_at"))]


def _tour_credit_line(credit: Any) -> TransactionLine:
    """One credit's line: no payment, so nothing collected, and its earner's fixed $50 (#1311).

    The share is keyed to the earner's own Tour and Referral Credits row here; ``_fold_tour_credits`` moves it to
    their first producer row when they have one. It counts in no revenue, guild or Past Lives figure, and is never
    adjusted or omitted.
    """
    from billing.payouts import PL_PAYER

    key: RecipientKey = (RecipientKind.TOUR_CREDIT.value, credit.earner_id)
    earner = credit.earner.finance_name
    return TransactionLine(
        source_kind="tour_credit",
        source_pk=credit.pk,
        date=credit.created_at,
        payer_name=PL_PAYER,
        item=credit.line_text,
        gross_cents=0,
        refunded_cents=0,
        net_cents=0,
        shares={key: credit.amount_cents},
        labels={key: earner},
        note=f"Owed to {earner} {_dollars(credit.amount_cents)}, no payment behind it",
        stripe_fee_cents=0,
        stripe_net_cents=0,
    )


def _fold_tour_credits(lines: list[TransactionLine], due_earlier: list[TransactionLine]) -> list[TransactionLine]:
    """``lines`` with each tour credit's share moved to its earner's first producer row in these dates (#1311).

    The row is the first of ``_TOUR_CREDIT_HOMES`` the earner has a share in among the other lines shown; a member with
    none keeps their own Tour and Referral Credits row. So a member who teaches sees one total, and Owed now, Mark
    all paid and the CSV hold each credit once. Call it on the lines in these dates and on the ones paid earlier that
    fell due in them alike, with both lists.
    """
    present = {
        key
        for line in [*lines, *due_earlier]
        if line.source_kind != "tour_credit" and not line.omitted
        for key, cents in line.shares.items()
        if key[0] in _TOUR_CREDIT_HOMES and cents
    }
    return [_fold_tour_credit(line, present) if line.source_kind == "tour_credit" else line for line in lines]


def _fold_tour_credit(line: TransactionLine, present: set[RecipientKey]) -> TransactionLine:
    """One credit line with its share under ``present``'s first row for its earner, if any."""
    old, cents = next(iter(line.shares.items()))
    home = next(((kind, old[1]) for kind in _TOUR_CREDIT_HOMES if (kind, old[1]) in present), None)
    if home is None:
        return line
    payouts = {home: line.payouts[old]} if old in line.payouts else {}
    return replace(line, shares={home: cents}, labels={home: line.labels[old]}, payouts=payouts)


def note_tour_credits(
    groups: dict[RecipientKind, list[RecipientAllocation]],
    lines: list[TransactionLine],
    due_earlier: list[TransactionLine],
) -> None:
    """Give each row the tour and referral credits it holds (#1311): their cents in its Amount, from the lines in these
    dates as the totals count them, and on a producer row what each credit is for, in date order, and how much of its Owed now they are (#1896)."""
    rows = {(alloc.kind.value, alloc.recipient_id): alloc for allocs in groups.values() for alloc in allocs}
    for line in lines:
        alloc = rows.get(next(iter(line.shares))) if line.source_kind == "tour_credit" and not line.omitted else None
        if alloc is not None:
            alloc.tour_credit_cents += sum(line.shares.values())
    credits = sorted(
        (line for line in [*lines, *due_earlier] if line.source_kind == "tour_credit"), key=attrgetter("date")
    )
    for line in credits:
        alloc = rows.get(next(iter(line.shares)))
        if alloc is not None and alloc.kind is not RecipientKind.TOUR_CREDIT:
            alloc.tour_credit_texts.append(line.item)
            alloc.owed_credit_cents += sum(line.shares[key] for key, state in line.payouts.items() if state.owed)


class ShareSource:
    """Producer shares for single payments: the one share calculation the payouts code uses (#662).

    Loads the split percents and the adjustments once, then answers per registration,
    booking or reservation with the same ``_member_share_line`` the Reconciliation tab sums.
    An omitted payment, or one whose producer is unset, earns its producer nothing.
    """

    def __init__(self) -> None:
        from billing.models import BillingSettings, TransactionAdjustment

        settings_obj = BillingSettings.load()
        self._class_percents = _class_percents(settings_obj)
        self._orientation_percents = _orientation_percents(settings_obj)
        self._reservation_percents = _reservation_percents(settings_obj)
        self._cubby_percents = _cubby_percents(settings_obj)
        self._adjustments = TransactionAdjustment.objects.as_map()

    def for_registration(self, reg: Any, payee: Member, refunded_cents: int | None = None) -> int:
        """``payee``'s part of ``reg``'s instructor share in cents (#780), collected less refunds so far (or less
        ``refunded_cents``). ``payee`` is one of ``class_payees(reg)``.

        Raises:
            KeyError: ``payee`` does not split this registration's share.
        """
        line = _class_line(reg, self._class_percents, self._adjustments, refunded_cents)
        if line.omitted:
            return 0
        return line.shares[("instructor", payee.pk)]

    def for_booking(self, booking: Any, refunded_cents: int | None = None) -> int:
        """The orientor's share of ``booking`` in cents, collected less refunds so far (or less ``refunded_cents``)."""
        line = _orientation_line(booking, self._orientation_percents, self._adjustments, refunded_cents)
        if line.omitted or booking.oriented_by is None:
            return 0
        return line.shares[("orientator", booking.oriented_by.id)]

    def for_reservation(self, reservation: Any, refunded_cents: int | None = None) -> int:
        """The share of ``reservation`` (#749) for its ``share_payee``, in cents, collected less refunds so far."""
        line = _reservation_line(reservation, self._reservation_percents, self._adjustments, refunded_cents)
        payee = reservation.share_payee
        if line.omitted or payee is None:
            return 0
        return line.shares[("manager", payee.id)]

    def for_cubby_payment(self, payment: Any, refunded_cents: int | None = None) -> int:
        """The guild's share of a paid cubby invoice (#979) for its frozen payee, in cents; 0 with no payee."""
        line = _cubby_line(payment, self._cubby_percents, self._adjustments, refunded_cents)
        payee = payment.payee
        if line.omitted or payee is None:
            return 0
        return line.shares[("cubby_payee", payee.id)]

    @staticmethod
    def for_sale(sale: Any, payee_pk: int, refunded_cents: int | None = None) -> int:
        """``payee_pk``'s part of a piece sale (#1484), of what it kept after refunds so far (or less
        ``refunded_cents``, #1744); 0 for someone who is not one of its artists."""
        split = sale.split(sale.refunded_cents if refunded_cents is None else refunded_cents)
        return next((cents for row, cents in split.artists if row.member_id == payee_pk), 0)

    @staticmethod
    def for_fine(fine: Any, payee_pk: int) -> int:
        """``payee_pk``'s labor and parts on a paid fine (#1676): what they were paid, else their part of what the fine
        comes to now; 0 for someone it does not pay."""
        paid = _fine_paid_out(fine).get(payee_pk)
        if paid is not None:
            return paid
        return sum(cents for split, cents in _fine_parts(fine) if split.member_id == payee_pk)

    def for_payout(self, payout: Any, refunded_cents: int | None = None) -> int:
        """The share ``payout`` records, as the split reads it now: a class's part for its payee (#780), a piece
        sale's for its artist. Never asked about a fine's, whose payee keeps what they were paid (#1676)."""
        if payout.registration_id is not None:
            return self.for_registration(payout.registration, payout.payee, refunded_cents)
        if payout.sale_id is not None:
            return self.for_sale(payout.sale, payout.payee_id, refunded_cents)
        share = {
            "orientation": self.for_booking,
            "reservation": self.for_reservation,
            "cubby": self.for_cubby_payment,
        }[payout.source_kind]
        return share(payout.source, refunded_cents)


def _tab_lines(
    which: PanelWindow | Q,
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
) -> list[TransactionLine]:
    """One line per succeeded tab charge, re-using the frozen TabEntrySplit shares.

    Admin splits -> Past Lives; guild splits -> that guild. No re-splitting, no netting
    (tab refunds do not exist product-wide yet). Tab adjustments are omit-only.
    """
    from django.db.models.functions import Coalesce

    from billing.models import TabCharge, TabEntrySplit

    splits = (
        rows_picked(
            TabEntrySplit.objects.filter(
                entry__tab_charge__status=TabCharge.Status.SUCCEEDED,
                entry__voided_at__isnull=True,
            ).annotate(eff=Coalesce("entry__tab_charge__charged_at", "entry__tab_charge__created_at")),
            which,
            between("eff"),
        )
        .select_related("entry__tab_charge__tab__member", "guild")
        .order_by("-eff", "entry__tab_charge_id")
    )
    charges: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for split in splits:
        # The SUCCEEDED-status filter guarantees a non-null charge and (for GUILD rows) a guild.
        charge = cast("TabCharge", split.entry.tab_charge)
        bucket = charges.get(charge.pk)
        if bucket is None:
            bucket = {
                "when": split.eff,
                "payer_name": charge.tab.member.finance_name,
                "shares": {},
                "labels": {},
                "gross": 0,
                "payment_intent": charge.stripe_payment_intent_id,
                "credit": charge.credit_cents,
            }
            charges[charge.pk] = bucket
            order.append(charge.pk)
        cents = int((split.amount * 100).quantize(_ONE, rounding=ROUND_HALF_UP))
        if split.recipient_type == TabEntrySplit.RecipientType.ADMIN:
            key: RecipientKey = ("pl", None)
            label = PL_LABEL
        else:
            key = ("guild", split.guild_id)
            label = cast("Guild", split.guild).name
        bucket["shares"][key] = bucket["shares"].get(key, 0) + cents
        bucket["labels"][key] = label
        bucket["gross"] += cents

    lines: list[TransactionLine] = []
    for charge_pk in order:
        bucket = charges[charge_pk]
        adjustment = adjustments.get(("tab", charge_pk))
        lines.append(
            TransactionLine(
                source_kind="tab",
                source_pk=charge_pk,
                date=bucket["when"],
                payer_name=bucket["payer_name"],
                item="Tab charge",
                gross_cents=bucket["gross"],
                refunded_cents=0,
                net_cents=bucket["gross"],
                shares=bucket["shares"],
                labels=bucket["labels"],
                omitted=bool(adjustment is not None and adjustment.is_omitted),
                stripe_payment_intent_id=bucket["payment_intent"],
                # The part dollar credit paid (#1490 part 7); the card paid the rest.
                credit_cents=bucket["credit"],
            )
        )
    return lines


# ---------------------------------------------------------------------------
# Voting allocation (rolling monthly)
# ---------------------------------------------------------------------------


def _dollars_to_cents(dollars: Any) -> int:
    """A Decimal or string dollar amount from the vote calculator, as whole cents."""
    return int((Decimal(str(dollars)) * 100).quantize(_ONE, rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class VotingGuild:
    """One guild's line of the Guild Voting section (#986): its ranked votes, points, share and funding.

    ``guild_id`` is None for a guild the votes name that no longer exists: it is listed, never dropped, and its
    funding goes to no guild row.
    """

    guild_id: int | None
    name: str
    votes_1st: int
    votes_2nd: int
    votes_3rd: int
    points: int
    share_pct: float
    cents: int


@dataclass(frozen=True)
class VotingDetail:
    """What a month's guild voting funds came from (#986): the pool, who voted, and each guild's votes.

    Frozen into a snapshot from #986 on; a snapshot taken before it holds each guild's cents only.
    """

    pool_cents: int
    contributed_cents: int
    minimum_cents: int
    paying_voters: int
    votes_cast: int
    total_points: int
    guilds: list[VotingGuild]

    @property
    def cents_by_guild(self) -> dict[int, int]:
        """Each existing guild's funding in cents, keyed by guild id."""
        return {guild.guild_id: guild.cents for guild in self.guilds if guild.guild_id is not None}

    @property
    def funding_cents(self) -> int:
        """Every guild's funding added up. Each is its share of the pool rounded to the cent on its own
        (``membership.vote_calculator``), so the sum can miss the pool by a cent or two."""
        return sum(guild.cents for guild in self.guilds)

    @property
    def rounding_cents(self) -> int:
        """The pool less the funding sum: what rounding each guild's share on its own left over (negative: added)."""
        return self.pool_cents - self.funding_cents

    @property
    def rounding_words(self) -> str:
        """The funding sum against the pool in words: "$0.01 less than the pool", or "equal to the pool"."""
        if self.rounding_cents == 0:
            return "equal to the pool"
        side = "less" if self.rounding_cents > 0 else "more"
        return f"{_dollars(abs(self.rounding_cents))} {side} than the pool"

    @property
    def gone_guilds(self) -> list[VotingGuild]:
        """Guilds the votes name that no longer exist: their funding reaches no guild."""
        return [guild for guild in self.guilds if guild.guild_id is None]

    def to_dict(self) -> dict[str, Any]:
        """The ``voting`` entry of a snapshot's ``results`` JSON."""
        return {
            "pool_cents": self.pool_cents,
            "contributed_cents": self.contributed_cents,
            "minimum_cents": self.minimum_cents,
            "paying_voters": self.paying_voters,
            "votes_cast": self.votes_cast,
            "total_points": self.total_points,
            "guilds": [
                {
                    "guild_id": guild.guild_id,
                    "name": guild.name,
                    "votes_1st": guild.votes_1st,
                    "votes_2nd": guild.votes_2nd,
                    "votes_3rd": guild.votes_3rd,
                    "points": guild.points,
                    "share_pct": guild.share_pct,
                    "cents": guild.cents,
                }
                for guild in self.guilds
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VotingDetail:
        """Read back what :meth:`to_dict` wrote."""
        return cls(
            pool_cents=int(data["pool_cents"]),
            contributed_cents=int(data["contributed_cents"]),
            minimum_cents=int(data["minimum_cents"]),
            paying_voters=int(data["paying_voters"]),
            votes_cast=int(data["votes_cast"]),
            total_points=int(data["total_points"]),
            guilds=[
                VotingGuild(
                    guild_id=None if row["guild_id"] is None else int(row["guild_id"]),
                    name=row["name"],
                    votes_1st=int(row["votes_1st"]),
                    votes_2nd=int(row["votes_2nd"]),
                    votes_3rd=int(row["votes_3rd"]),
                    points=int(row["points"]),
                    share_pct=float(row["share_pct"]),
                    cents=int(row["cents"]),
                )
                for row in data["guilds"]
            ],
        )


def _project_voting() -> VotingDetail | None:
    """The live guild vote (#986): the pool, the votes and each guild's funding; None when nobody has voted.

    A guild the calculator names that no longer exists is kept with no id, so the report names it.
    """
    from membership.models import Guild, VotingSettings
    from membership.vote_analyzer import serialize_live_votes
    from membership.vote_calculator import calculate_results

    raw = serialize_live_votes()
    if not raw:
        return None
    votes = [
        {"guild_1st": v["guild_1st_name"], "guild_2nd": v["guild_2nd_name"], "guild_3rd": v["guild_3rd_name"]}
        for v in raw
    ]
    paying = sum(1 for v in raw if v["is_paying"])
    calc = calculate_results(votes, paying_voter_count=paying, minimum_pool=VotingSettings.load().minimum_pool_floor)
    ids_by_name = {
        guild.name: guild.id for guild in Guild.objects.filter(name__in=[row["guild_name"] for row in calc["results"]])
    }
    return VotingDetail(
        pool_cents=_dollars_to_cents(calc["total_pool"]),
        contributed_cents=_dollars_to_cents(calc["contributed_pool"]),
        minimum_cents=_dollars_to_cents(calc["minimum_pool"]),
        paying_voters=paying,
        votes_cast=calc["votes_cast"],
        total_points=calc["total_points"],
        guilds=[
            VotingGuild(
                guild_id=ids_by_name[row["guild_name"]] if row["guild_name"] in ids_by_name else None,
                name=row["guild_name"],
                votes_1st=row["votes_1st"],
                votes_2nd=row["votes_2nd"],
                votes_3rd=row["votes_3rd"],
                points=row["total_points"],
                share_pct=row["share_pct"],
                cents=_dollars_to_cents(row["funding"]),
            )
            for row in calc["results"]
        ],
    )


def _project_voting_cents() -> dict[int, int]:
    """Live per-guild voting allocation in cents, keyed by guild id (empty if no votes)."""
    detail = _project_voting()
    return {} if detail is None else detail.cents_by_guild


def resolve_voting(window: PanelWindow) -> tuple[dict[int, int], bool, date | None, VotingDetail | None]:
    """Voting for the window: frozen if a snapshot exists, else projected, with the vote behind it (#986).

    Returns ``(cents_by_guild_id, projected, snapshotted_on, detail)``. ``detail`` is None when nobody
    has voted, or for a snapshot taken before #986, which froze each guild's cents only.
    """
    from billing.models import ReconciliationSnapshot

    # A snapshot still being taken has no groups yet (``ReconciliationSnapshot.take`` freezes the
    # ledger before it reads the results), so it must not stand in for the projection.
    snapshot = (
        ReconciliationSnapshot.objects.filter(
            period_start=window.start, period_end=window.end, results__has_key="groups"
        )
        .order_by("-taken_at")
        .first()
    )
    if snapshot is not None:
        frozen: dict[int, int] = {}
        for group in snapshot.results.get("groups", []):
            if group.get("kind") != RecipientKind.GUILD.value:
                continue
            for row in group.get("rows", []):
                if row.get("recipient_id") is not None:
                    frozen[int(row["recipient_id"])] = int(row.get("voting_cents", 0))
        # Taken before #986: no vote detail was frozen.
        voting = snapshot.results.get("voting")
        detail = None if voting is None else VotingDetail.from_dict(voting)
        return frozen, False, timezone.localtime(snapshot.taken_at).date(), detail
    detail = _project_voting()
    return ({} if detail is None else detail.cents_by_guild), True, None, detail


def resolve_voting_allocation(window: PanelWindow) -> tuple[dict[int, int], bool, date | None]:
    """Voting cents per guild id for the window: frozen if a snapshot exists, else projected.

    Returns ``(cents_by_guild_id, projected, snapshotted_on)``.
    """
    cents, projected, snapshotted_on, _detail = resolve_voting(window)
    return cents, projected, snapshotted_on


# ---------------------------------------------------------------------------
# build_reconciliation
# ---------------------------------------------------------------------------


def build_reconciliation(
    *,
    window: PanelWindow,
    adjustments: dict[AdjustmentKey, TransactionAdjustment] | None = None,
    include_voting: bool = True,
    now: datetime | None = None,
) -> ReconciliationResult:
    """Attribute every payment in ``window`` to its recipients and aggregate.

    ``adjustments`` defaults to the full ``TransactionAdjustment.objects.as_map()`` —
    pass ``{}`` to force the standard splits. Voting allocation (guild rows) is projected
    live unless a snapshot already froze the window. ``now`` (default: the current time)
    decides which shares have fallen due (#985).
    """
    from billing.models import BillingSettings, TransactionAdjustment

    if adjustments is None:
        adjustments = TransactionAdjustment.objects.as_map()
    now = timezone.now() if now is None else now

    settings_obj = BillingSettings.load()
    class_percents = _class_percents(settings_obj)
    orientation_percents = _orientation_percents(settings_obj)
    reservation_percents = _reservation_percents(settings_obj)
    cubby_percents = _cubby_percents(settings_obj)

    lines: list[TransactionLine] = []
    lines.extend(_tab_lines(window, adjustments))
    lines.extend(_class_lines(window, class_percents, adjustments))
    lines.extend(_orientation_lines(window, orientation_percents, adjustments))
    lines.extend(_reservation_lines(window, reservation_percents, adjustments))
    lines.extend(_cubby_lines(window, cubby_percents, adjustments))
    lines.extend(_piece_lines(window))
    lines.extend(_fine_lines(window))
    lines.extend(_tour_credit_lines(window))
    lines.sort(key=lambda line: line.date, reverse=True)
    lines = _with_kept_shares(attach_stripe_fees(lines))
    earlier = _due_earlier_lines(
        window, now, class_percents, orientation_percents, reservation_percents, cubby_percents, adjustments
    )
    attached, accounts = _attach_payouts(lines + earlier, now)
    lines = [_in_window(line, window) for line in attached[: len(lines)]]
    due_earlier = [line for line in attached[len(lines) :] if _owed_for(line, window) or _paid_for(line, window)]
    lines, due_earlier = _fold_tour_credits(lines, due_earlier), _fold_tour_credits(due_earlier, lines)
    aggregate = _aggregate_lines(lines, due_earlier, window)

    voting_by_guild: dict[int, int] = {}
    voting_projected = True
    voting_on: date | None = None
    voting_detail: VotingDetail | None = None
    if include_voting:
        voting_by_guild, voting_projected, voting_on, voting_detail = resolve_voting(window)

    groups = _build_groups(aggregate, voting_by_guild, voting_projected, include_voting=include_voting)
    _badge_producers(groups, accounts, payouts_switched_on=settings_obj.connect_enabled)
    note_tour_credits(groups, lines, due_earlier)

    return ReconciliationResult(
        window=window,
        groups=groups,
        lines=lines,
        grand_total_cents=aggregate.grand_total_cents,
        unassigned_note_count=aggregate.unassigned_note_count,
        omitted_count=aggregate.omitted_count,
        class_percents=class_percents,
        orientation_percents=orientation_percents,
        reservation_percents=reservation_percents,
        voting_projected=voting_projected,
        voting_snapshotted_on=voting_on,
        cubby_percents=cubby_percents,
        due_earlier_lines=due_earlier,
        pre_cms_total_cents=aggregate.pre_cms_total_cents,
        pre_cms_count=aggregate.pre_cms_count,
        gift_credit=gift_credit_summary(window),
        voting_detail=voting_detail,
    )


def _with_kept_shares(lines: list[TransactionLine]) -> list[TransactionLine]:
    """``lines``, the refunded ones whose payee kept a share already sent marked and noted (#662)."""
    from billing.payouts import kept_share_notes

    kept = kept_share_notes(lines)
    return [
        replace(
            line,
            payee_kept_share=True,
            kept_note=kept[(line.source_kind, line.source_pk)],
            note="; ".join(filter(None, [line.note, kept[(line.source_kind, line.source_pk)]])),
        )
        if (line.source_kind, line.source_pk) in kept
        else line
        for line in lines
    ]


def transaction_line(source_kind: str, source_pk: int, *, now: datetime | None = None) -> TransactionLine | None:
    """One transaction's line, whatever its date, omitted or not, for its own page (#1897).

    The window builders make it, and the same steps attach its Stripe fee, its kept share note and its payouts, so it
    is the line Reconciliation shows. Its payouts are read as they stand at ``now``, in no window: an owed share is Owed
    now whichever month counts it. None for a source with no line: an unpaid or demo one, a failed tab charge, rent paid
    on a guild's own Stripe account.

    A class signup's line is built beside the other seats its card charge paid for, since they share its Stripe fee.

    Raises:
        KeyError: ``source_kind`` is not one Reconciliation has lines for.
    """
    from billing.models import BillingSettings, TransactionAdjustment
    from classes.models import Registration

    settings_obj = BillingSettings.load()
    adjustments = TransactionAdjustment.objects.filter(source_kind=source_kind, source_pk=source_pk).as_map()
    only = Q(pk=source_pk)
    charge = Registration.objects.filter(only).exclude(stripe_payment_id="").values("stripe_payment_id")
    lines = {
        "tab": lambda: _tab_lines(Q(entry__tab_charge_id=source_pk), adjustments),
        "class": lambda: _class_lines(
            only | Q(stripe_payment_id__in=charge), _class_percents(settings_obj), adjustments
        ),
        "orientation": lambda: _orientation_lines(only, _orientation_percents(settings_obj), adjustments),
        "reservation": lambda: _reservation_lines(only, _reservation_percents(settings_obj), adjustments),
        "cubby": lambda: _cubby_lines(only, _cubby_percents(settings_obj), adjustments),
        "piece": lambda: _piece_lines(only),
        "fine": lambda: _fine_lines(only),
        "tour_credit": lambda: _tour_credit_lines(only),
    }[source_kind]()
    mine = [line for line in attach_stripe_fees(lines) if line.source_pk == source_pk]
    attached, _accounts = _attach_payouts(_with_kept_shares(mine), timezone.now() if now is None else now)
    return _with_paid_out(attached)[0] if attached else None


def _with_paid_out(lines: list[TransactionLine]) -> list[TransactionLine]:
    """``lines`` with what their payees were paid and still hold (``billing.payouts.paid_out``).

    An orientation moved after its share was recorded names another Orientor; the engine reads that one share as paid,
    so it stands against the one the line names now.
    """
    from billing.payouts import _SOURCE_FIELDS, paid_out

    # Not a kind no payout comes from, which has none to read.
    paid = [
        line
        for line in lines
        if line.source_kind in _SOURCE_FIELDS
        and not line.pre_cms
        and any(key[0] in _PRODUCER_KINDS for key in line.shares)
    ]
    held: dict[AdjustmentKey, dict[int, int]] = {}
    for (kind, pk, payee_pk), cents in paid_out((line.source_kind, line.source_pk) for line in paid).items():
        held.setdefault((kind, pk), {})[payee_pk] = cents
    return [_holding(line, held.get((line.source_kind, line.source_pk), {})) for line in lines]


def _holding(line: TransactionLine, held: dict[int, int]) -> TransactionLine:
    """``line`` with ``held``, cents by payee pk, against the shares it names."""
    producers = {key[1]: key for key in line.shares if key[0] in _PRODUCER_KINDS}
    only = next(iter(producers.values())) if len(producers) == 1 else None
    keyed = {producers.get(payee_pk, only): cents for payee_pk, cents in held.items()}
    return replace(line, paid_out={key: cents for key, cents in keyed.items() if key is not None})


def _due_earlier_lines(
    window: PanelWindow,
    now: datetime,
    class_percents: dict[str, Decimal],
    orientation_percents: dict[str, Decimal],
    reservation_percents: dict[str, Decimal],
    cubby_percents: dict[str, Decimal],
    adjustments: dict[AdjustmentKey, TransactionAdjustment],
) -> list[TransactionLine]:
    """Class, orientation, reservation, cubby, piece, tour credit and fine lines paid before ``window`` whose share may
    fall due inside it (#985).

    The queries narrow by the recorded ``Payout.due_at``, else the base ``run_payouts`` uses
    (``fell_due_between``), or by a give up or a snapshot that placed the share in this window;
    the test that counts is the line's own ``LinePayout.owed_at`` once its state attaches
    (``_owed_for``). A payment inside a period a
    snapshot froze before #985 is left out: that snapshot already counted its share as owed. An
    old class site signup (#1003) is never owed, so it is left out too.
    A fixed number of queries for any number of lines.
    """
    from datetime import timedelta

    from django.db.models import F, Min, Q
    from django.db.models.functions import Greatest

    from billing.models import ReconciliationSnapshot
    from billing.payouts import fell_due_between, in_snapshot, owed_after_snapshot, snapshotted_by_due, unique_rows
    from classes.models import Registration
    from membership.models import CubbyPayment, EquipmentReservation, OrientationBooking

    periods = snapshotted_by_due()

    # Fell due in the window, became owed by hand in it after a give up, or counted by its snapshot; or fell
    # due on a day a snapshot had already frozen, so it is owed from the first day after it (#993).
    def due(relation: str) -> Q:
        return (
            fell_due_between(window.start_dt, min(window.end_dt, now + timedelta(microseconds=1)), relation)
            | owed_after_snapshot(window.start_dt, periods, relation)
            | Q(**{f"{relation}__owed_since__gte": window.start_dt, f"{relation}__owed_since__lt": window.end_dt})
            | Q(
                **{
                    f"{relation}__counted_owed_in__period_end__gte": window.start,
                    f"{relation}__counted_owed_in__period_end__lte": window.end,
                }
            )
        )

    # A registration has a row per instructor (#780), so the join can list it once per row.
    registrations = unique_rows(
        Registration.objects.without_pre_cms()
        .filter(amount_paid_cents__gt=0, confirmed_at__lt=window.start_dt)
        .annotate(due_base=Greatest(Min("class_offering__sessions__starts_at"), "confirmed_at"))
        .filter(due("payouts"))
        .select_related("class_offering__category__guild", "member")
        .prefetch_related("refunds", *class_line_prefetches())
    )
    bookings = (
        OrientationBooking.objects.filter(amount_paid_cents__gt=0)
        .filter(OrientationBooking.money_before_q(window.start_dt))
        .exclude(status=OrientationBooking.Status.PENDING_PAYMENT)
        .annotate(due_base=Greatest("slot__starts_at", OrientationBooking.money_at_expression()))
        .filter(due("payout"))
        .select_related("guild", "member", "oriented_by", "orientation_type__guild", "orientation_type__equipment")
        .prefetch_related("refunds")
    )
    reservations = (
        EquipmentReservation.objects.filter(amount_paid_cents__gt=0, created_at__lt=window.start_dt)
        .exclude(status=EquipmentReservation.Status.PENDING_PAYMENT)
        .annotate(due_base=Greatest("starts_at", "created_at"))
        .filter(due("payout"))
        .select_related("equipment__payee", "equipment__guild", "member", "payout__payee")
        .prefetch_related("refunds", credits_prefetch())
    )
    # Nothing is taught: a cubby share falls due 48 hours after payment (#979).
    cubby_payments = (
        CubbyPayment.objects.on_past_lives_account()
        .filter(paid_at__lt=window.start_dt)
        .annotate(due_base=F("paid_at"))
        .filter(due("payout"))
        .select_related("rental__cubby__unit__guild", "rental__member", "payee")
    )
    # A piece sale falls due 48 hours after it sold, too (#1484), and has a row per artist.
    sales = unique_rows(
        piece_sales().filter(sold_at__lt=window.start_dt).annotate(due_base=F("sold_at")).filter(due("payouts"))
    )
    # A tour credit falls due 48 hours after it was recorded (#1311).
    credits = (
        tour_credits().filter(created_at__lt=window.start_dt).annotate(due_base=F("created_at")).filter(due("payout"))
    )
    # So does a fine's labor or parts, 48 hours after it is paid, with a row per payee (#1676).
    fines = unique_rows(
        paid_fines().filter(paid_at__lt=window.start_dt).annotate(due_base=F("paid_at")).filter(due("payouts"))
    )
    lines = [
        *(_class_line(reg, class_percents, adjustments) for reg in registrations),
        *(_orientation_line(booking, orientation_percents, adjustments) for booking in bookings),
        *(_reservation_line(reservation, reservation_percents, adjustments) for reservation in reservations),
        *(_cubby_line(payment, cubby_percents, adjustments) for payment in cubby_payments),
        *(_piece_line(sale) for sale in sales),
        *(_tour_credit_line(credit) for credit in credits),
        *(_fine_line(fine) for fine in fines),
    ]
    if not lines:
        return []
    counted_before = list(
        ReconciliationSnapshot.objects.exclude(results__has_key=SPLIT_BY_DUE_KEY).values_list(
            "period_start", "period_end"
        )
    )
    return [line for line in lines if not in_snapshot(line.date, counted_before)]


def _in_window(line: TransactionLine, window: PanelWindow) -> TransactionLine:
    """``line`` with each producer share's state as ``window`` shows it (``LinePayout.for_window``)."""
    if not line.payouts:
        return line
    return replace(
        line, payouts={key: state.for_window(window.start_dt, window.end_dt) for key, state in line.payouts.items()}
    )


def _owed_for(line: TransactionLine, window: PanelWindow) -> bool:
    """True when a producer share of ``line`` counts in ``window``'s Owed now (``LinePayout.owed_in``)."""
    return any(state.owed_in(window.start_dt, window.end_dt) for state in line.payouts.values())


def _paid_for(line: TransactionLine, window: PanelWindow) -> bool:
    """True when a producer share of ``line`` counts in ``window``'s Paid by hand (``LinePayout.paid_in``, #1249) or
    Paid by credit (``LinePayout.credit_in``, #1774)."""
    return any(
        state.paid_in(window.start_dt, window.end_dt) or state.credit_in(window.start_dt, window.end_dt)
        for state in line.payouts.values()
    )


def owed_shares(result: ReconciliationResult) -> list[tuple[TransactionLine, RecipientKey]]:
    """Every producer share ``result`` counts in Owed now, paid in its window or earlier, with its line (#780)."""
    window = result.window
    return [
        (line, key)
        for line in [*result.lines, *result.due_earlier_lines]
        for key, state in line.payouts.items()
        if state.owed_in(window.start_dt, window.end_dt)
    ]


def settled_shares(result: ReconciliationResult) -> list[tuple[TransactionLine, RecipientKey]]:
    """Every producer share ``result`` counts in Paid by hand or Paid by credit, with its line (#1916)."""
    start, end = result.window.start_dt, result.window.end_dt
    return [
        (line, key)
        for line in [*result.lines, *result.due_earlier_lines]
        for key, state in line.payouts.items()
        if state.paid_in(start, end) or state.credit_in(start, end)
    ]


def parse_line_keys(raw: str) -> set[AdjustmentKey]:
    """The lines Mark all paid posts ("class:12,orientation:3", ``RecipientAllocation.owed_keys_param``).

    Raises:
        ValueError: a key is not ``kind:pk``.
    """
    keys: set[AdjustmentKey] = set()
    for item in filter(None, raw.split(",")):
        kind, _sep, pk = item.partition(":")
        keys.add((kind, int(pk)))
    return keys


def mark_row_paid_by_hand(
    window: PanelWindow,
    recipient: RecipientKey,
    confirmed: set[AdjustmentKey],
    *,
    by: Any,
    paid_as: str | None = None,
    confirmed_cents: int | None = None,
) -> int:
    """Mark paid by hand every share the producer row ``recipient`` counts in ``window``'s Owed now (#1249), as
    ``paid_as`` (``Payout.PaidAs``, cash when None): the Tour and Referral Credits card can mark them paid by credit
    (#1774).

    The lines are read again now and must be exactly ``confirmed``, the ones the confirm named
    with its total: a share that fell due, or was marked, since the page loaded refuses the whole
    row, and so does a total that is no longer ``confirmed_cents`` (#1897). Returns how many shares were marked.

    Raises:
        billing.payouts.ShareNotOwedError: the row counts nothing in Owed now, or not what was confirmed.
        ValueError: ``paid_as`` is credit and the row is not a Tour and Referral Credits row.
    """
    from billing.models import Payout
    from billing.payouts import ShareNotOwedError, mark_paid_by_hand

    paid_as = Payout.PaidAs.CASH if paid_as is None else paid_as
    if paid_as == Payout.PaidAs.CREDIT and recipient[0] != RecipientKind.TOUR_CREDIT.value:
        raise ValueError("Only a Tour and Referral Credits row can be paid by credit.")

    keys = {
        (line.source_kind, line.source_pk)
        for line, key in owed_shares(build_reconciliation(window=window))
        if on_row(line, key, recipient)
    }
    if not keys:
        raise ShareNotOwedError("Nothing on this row is in Owed now, so nothing was marked.")
    if keys != confirmed:
        raise ShareNotOwedError("Owed now changed since the page loaded, so nothing was marked. Check the new total.")
    payee_pk = cast(int, recipient[1])
    return mark_paid_by_hand(
        {(kind, pk, payee_pk) for kind, pk in keys}, by=by, paid_as=paid_as, confirmed_cents=confirmed_cents
    )


def on_row(line: TransactionLine, key: RecipientKey, recipient: RecipientKey) -> bool:
    """True when ``line``'s share ``key`` is one the row ``recipient`` holds, so one Mark all paid on it pays.

    A producer row pays every share it holds. The Tour and Referral Credits card (#1311) posts ``("tour_credit", pk)``
    and pays that member's credits, whichever row holds them.
    """
    if recipient[0] == RecipientKind.TOUR_CREDIT.value:
        return line.source_kind == "tour_credit" and key[1] == recipient[1]
    return key == recipient


def share_key(line: TransactionLine, recipient: RecipientKey) -> RecipientKey | None:
    """The share of ``line`` the row ``recipient`` holds, or None when it holds none (``on_row``)."""
    return next((key for key in line.shares if on_row(line, key, recipient)), None)


def counted_on(line: TransactionLine, recipient: RecipientKey, *, earlier: bool) -> bool:
    """True when ``line`` is one of the transactions the row ``recipient`` counts (#1897), which its number links to.

    ``earlier`` is a line paid before the dates that fell due in them: a recipient table counts only what was paid in
    the dates, while the Tour and Referral Credits card (``tour_credit_rows``) counts the credits due in them too.
    """
    if recipient[0] == RecipientKind.TOUR_CREDIT.value:
        return not line.omitted and share_key(line, recipient) is not None
    return not earlier and line.counts_for(recipient)


def recipient_param(key: RecipientKey) -> str:
    """A recipient as a query string names it: "instructor:12", or "pl" for Past Lives."""
    kind, pk = key
    return kind if pk is None else f"{kind}:{pk}"


def statement_url(key: RecipientKey) -> str:
    """The page that explains a recipient's row (``billing.statement_page``, #1897)."""
    from django.urls import reverse

    return reverse("billing_statement", args=[recipient_param(key)])


def parse_recipient(raw: str) -> RecipientKey | None:
    """The recipient ``recipient_param`` wrote, or None for anything else, a number longer than any id included."""
    kind, _sep, pk = raw.partition(":")
    if raw == RecipientKind.PL.value:
        return (kind, None)
    if kind not in {member.value for member in RecipientKind} - {RecipientKind.PL.value}:
        return None
    return (kind, int(pk)) if pk.isdecimal() and len(pk) <= MAX_DIGITS else None


def split_by_weight(total: int, weights: list[int]) -> list[int]:
    """``total`` split across ``weights`` in proportion; the last part takes the rounding so the parts sum exactly."""
    whole = sum(weights)
    parts = [total * weight // whole for weight in weights[:-1]]
    return [*parts, total - sum(parts)]


def attach_stripe_fees(lines: list[TransactionLine]) -> list[TransactionLine]:
    """``lines`` with Stripe's fee and net from each payment's :class:`StripeFeeRecord` (#984), in one query.

    A line with no PaymentIntent, no record or an unread record keeps None (unknown). Lines
    that share one PaymentIntent split its fee and net by their gross, so no fee is counted twice.
    A line with no card part (#1490 part 5: paid all with credit, by hand, or both) has no card
    charge, so its fee is a known $0.00; one paid partly with credit or by hand takes the card
    charge's fee, which is the card part's alone. A class signup paid with two card charges (#1702)
    takes both charges' fees and nets added, and stays unknown until both are read.
    """
    from billing.models import StripeFeeRecord
    from billing.stripe_fees import unread_fee

    indexes_by_pi: dict[str, list[int]] = {}
    for index, line in enumerate(lines):
        for payment_intent_id in line.stripe_payment_intent_ids:
            indexes_by_pi.setdefault(payment_intent_id, []).append(index)
    records = StripeFeeRecord.objects.by_payment_intent(list(indexes_by_pi))
    attached = [
        replace(line, stripe_fee_cents=0, stripe_net_cents=0)
        if line.paid_parts and not line.card_cents and not line.stripe_payment_intent_id
        else line
        for line in lines
    ]
    read: dict[int, list[tuple[int, int]]] = {}
    for payment_intent_id, indexes in indexes_by_pi.items():
        if payment_intent_id not in records:
            continue
        record = records[payment_intent_id]
        fee = record.fee_after_refunds_cents
        net = record.net_after_refunds_cents
        if fee is None or net is None:
            continue
        weights = [max(lines[index].gross_cents, 1) for index in indexes]
        for index, fee_part, net_part in zip(
            indexes, split_by_weight(fee, weights), split_by_weight(net, weights), strict=True
        ):
            read.setdefault(index, []).append((fee_part, net_part))
    for index, parts in read.items():
        if len(parts) == len(lines[index].stripe_payment_intent_ids):
            attached[index] = replace(
                attached[index],
                stripe_fee_cents=sum(fee for fee, _ in parts),
                stripe_net_cents=sum(net for _, net in parts),
            )
    return [
        replace(line, unread_fee=unread_fee(line.date, [records[pi] for pi in intents if pi in records]))
        if line.stripe_fee_cents is None and (intents := line.stripe_payment_intent_ids)
        else line
        for line in attached
    ]


def _attach_payouts(
    lines: list[TransactionLine], now: datetime
) -> tuple[list[TransactionLine], dict[int, PayoutAccount]]:
    """``lines`` with their payout states at ``now`` (#905, #985), and the producers' accounts.

    The one path from lines to what Transaction Detail shows, shared by ``build_reconciliation``
    and ``registration_payouts``. One query for every producer's account: producer keys always
    carry a Member pk.
    """
    from billing.payouts import line_payouts, producer_accounts

    accounts = producer_accounts(
        cast(int, key[1]) for line in lines for key in line.shares if key[0] in _PRODUCER_KINDS
    )
    states = line_payouts(lines, accounts, now)
    return [_with_payout(line, states) for line in lines], accounts


def registration_payouts(registration_pks: Iterable[int]) -> dict[int, list[PayoutPart]]:
    """What Transaction Detail shows for each registration's instructor shares, by registration pk (#910, #780).

    Each paid, confirmed registration gets the same line Reconciliation builds for it (split,
    refunds, adjustments) and goes through the same ``_attach_payouts``, so the two always agree.
    A registration with no state (unpaid, free, not confirmed, omitted, or no instructor share)
    is left out. A fixed number of queries for any number of registrations.
    """
    from billing.models import BillingSettings, TransactionAdjustment
    from classes.models import Registration

    pks = list(registration_pks)
    registrations = (
        Registration.objects.with_pre_cms()
        .filter(pk__in=pks, amount_paid_cents__gt=0)
        .filter(confirmed_at__isnull=False)
        .select_related("class_offering__category__guild", "member")
        .prefetch_related("refunds", *class_line_prefetches())
    )
    percents = _class_percents(BillingSettings.load())
    adjustments = TransactionAdjustment.objects.filter(source_kind="class", source_pk__in=pks).as_map()
    lines, _accounts = _attach_payouts(
        [_class_line(reg, percents, adjustments, pre_cms=reg.is_pre_cms) for reg in registrations], timezone.now()
    )
    return {line.source_pk: line.payout_parts for line in lines if line.payouts}


def _with_payout(line: TransactionLine, states: dict[ShareKey, LinePayout]) -> TransactionLine:
    """``line`` with each producer share's payout state (#905, #780), the same states that split it into the columns.

    A share with no earning but cents still to pay (a class with no sessions, say) has not
    happened, so it is Not yet due with no date (#985), or Not owed for an old class site signup
    (#1003); an omitted line, or a share with nothing left, gets no state.
    """
    from billing.payouts import NOT_DUE_UNDATED, NOT_OWED_PRE_CMS

    payouts: dict[RecipientKey, LinePayout] = {}
    for key, cents in _producer_shares(line):
        # Absent when the share has no earning (no sessions yet, nothing left to pay, or omitted).
        state = states.get((line.source_kind, line.source_pk, cast(int, key[1])))
        if state is None and not line.omitted and cents:
            state = NOT_OWED_PRE_CMS if line.pre_cms else NOT_DUE_UNDATED
        if state is not None:
            payouts[key] = state
    return replace(line, payouts=payouts) if payouts else line


def _badge_producers(
    groups: dict[RecipientKind, list[RecipientAllocation]],
    accounts: dict[int, PayoutAccount],
    *,
    payouts_switched_on: bool,
) -> None:
    """Give every producer row its payee's automatic payouts badge (#905) from the accounts already loaded.

    While payouts are switched off site wide (``BillingSettings.connect_enabled``, the switch
    ``payouts.payouts_on`` reads) Stripe starts nothing new, so the account's status no longer
    says who Stripe pays. A row with nothing in Sent through Stripe reads Paid by hand, as its
    lines and Owed now do. A row that still has shares recorded through Stripe (sent,
    pending or taken back before the switch went off) reads Payouts switched off instead, since
    part of it is not the treasurer's to pay.
    """
    from billing.payouts import PayoutBadge, account_badge

    switched_off = PayoutBadge("Payouts switched off", "warn")
    for kind in GROUP_ORDER:
        if not kind.is_producer:
            continue
        for alloc in groups[kind]:
            if payouts_switched_on:
                alloc.payout_badge = account_badge(accounts.get(cast(int, alloc.recipient_id)))
            elif alloc.stripe_cents > 0:
                alloc.payout_badge = switched_off
            else:
                alloc.payout_badge = account_badge(None)


@dataclass
class _ProducerSplit:
    """Producer shares by how they are paid (#662, #985), keyed by recipient."""

    stripe: dict[RecipientKey, int] = field(default_factory=dict)
    owed_now: dict[RecipientKey, int] = field(default_factory=dict)
    not_due: dict[RecipientKey, int] = field(default_factory=dict)
    next_due: dict[RecipientKey, datetime] = field(default_factory=dict)
    retrying: dict[RecipientKey, int] = field(default_factory=dict)
    paid_by_hand: dict[RecipientKey, int] = field(default_factory=dict)
    owed_keys: dict[RecipientKey, list[AdjustmentKey]] = field(default_factory=dict)

    def add_paid(self, line: TransactionLine, window: PanelWindow) -> None:
        """Count each producer share of a line paid in ``window`` by its own payout state (#780); Owed now
        only if it also fell due in ``window``."""
        for key, payout in line.payouts.items():  # a share with no state (nothing left to pay) counts nowhere
            cents = line.shares[key]
            if payout.through_stripe:
                self.stripe[key] = self.stripe.get(key, 0) + cents
            elif payout.not_due:
                self.not_due[key] = self.not_due.get(key, 0) + cents
                if payout.due_at is not None and (key not in self.next_due or payout.due_at < self.next_due[key]):
                    self.next_due[key] = payout.due_at
            elif payout.retrying:
                self.retrying[key] = self.retrying.get(key, 0) + cents
            elif payout.paid_in(window.start_dt, window.end_dt):
                self.paid_by_hand[key] = self.paid_by_hand.get(key, 0) + cents
            elif payout.owed_in(window.start_dt, window.end_dt):
                self.owed_now[key] = self.owed_now.get(key, 0) + cents
                self.owed_keys.setdefault(key, []).append((line.source_kind, line.source_pk))

    def add_due_earlier(self, line: TransactionLine, window: PanelWindow) -> None:
        """Count each share of a line paid before ``window`` that fell due in it, to Owed now, or Paid by hand once
        marked (#1249). A share of the same line owed or paid in other dates counts nothing here (#780)."""
        for key, payout in line.payouts.items():
            cents = line.shares[key]
            if payout.paid_in(window.start_dt, window.end_dt):
                self.paid_by_hand[key] = self.paid_by_hand.get(key, 0) + cents
            elif payout.owed_in(window.start_dt, window.end_dt):
                self.owed_now[key] = self.owed_now.get(key, 0) + cents
                self.owed_keys.setdefault(key, []).append((line.source_kind, line.source_pk))


@dataclass(frozen=True)
class _Aggregate:
    totals: dict[RecipientKey, int]
    counts: dict[RecipientKey, int]
    labels: dict[RecipientKey, str]
    grand_total_cents: int
    unassigned_note_count: int
    omitted_count: int
    split: _ProducerSplit
    pre_cms_total_cents: int = 0
    pre_cms_count: int = 0


def _aggregate_lines(
    lines: list[TransactionLine], due_earlier: list[TransactionLine], window: PanelWindow
) -> _Aggregate:
    """Sum non-omitted lines' shares per recipient; tally grand total, notes, and omissions.

    Each line's producer share also goes by its own payout state: Sent through Stripe (#662),
    Not yet due, Stripe retrying, or Owed now when it fell due inside ``window`` (#985). ``due_earlier`` are
    lines paid before the window that fell due in it: they add to Owed now only, never to the
    totals, which group by payment date. Guild and Past Lives rows ignore all of it. An old class
    site signup (#1003) counts in none of it, only in its own Drupal / pre-CMS subtotal.
    """
    split = _ProducerSplit()
    totals: dict[RecipientKey, int] = {}
    counts: dict[RecipientKey, int] = {}
    labels: dict[RecipientKey, str] = {}
    grand_total = 0
    unassigned_note_count = 0
    omitted_count = 0
    pre_cms_total = 0
    pre_cms_count = 0
    for line in lines:
        if line.pre_cms:
            pre_cms_total += line.net_cents
            pre_cms_count += 1
            continue
        if line.omitted:
            omitted_count += 1
            continue
        if line.unassigned:
            unassigned_note_count += 1
        grand_total += line.net_cents
        for key, cents in line.shares.items():
            totals[key] = totals.get(key, 0) + cents
            labels[key] = line.labels[key]
            if line.counts_for(key):
                counts[key] = counts.get(key, 0) + 1
        split.add_paid(line, window)
    for line in due_earlier:
        split.add_due_earlier(line, window)
        labels.update(line.labels)
    return _Aggregate(
        totals, counts, labels, grand_total, unassigned_note_count, omitted_count, split, pre_cms_total, pre_cms_count
    )


def _producer_shares(line: TransactionLine) -> list[tuple[RecipientKey, int]]:
    """``line``'s producer shares as (key, cents): one orientor, manager or cubby payee, or each instructor (#780) or
    artist (#1484)."""
    return [(key, cents) for key, cents in line.shares.items() if key[0] in _PRODUCER_KINDS]


def _build_groups(
    aggregate: _Aggregate,
    voting_by_guild: dict[int, int],
    voting_projected: bool,
    *,
    include_voting: bool,
) -> dict[RecipientKind, list[RecipientAllocation]]:
    """Turn aggregated totals into sorted per-kind allocation rows, folding in voting."""
    groups: dict[RecipientKind, list[RecipientAllocation]] = {kind: [] for kind in GROUP_ORDER}
    seen_guild_ids: set[int] = set()
    split = aggregate.split
    for key in aggregate.totals.keys() | split.owed_now.keys() | split.paid_by_hand.keys():
        total = aggregate.totals.get(key, 0)
        owed_now = split.owed_now.get(key, 0)
        paid_by_hand = split.paid_by_hand.get(key, 0)
        # Drop only exact-zero recipients. A negative total (an over refund past the
        # payment) must still show so the per recipient rows keep summing to the grand
        # total; hiding it would silently break conservation of money. A producer paid
        # nothing in the window still shows when a share paid earlier fell due in it (#985),
        # owed or since paid by hand (#1249).
        if total == 0 and owed_now == 0 and paid_by_hand == 0:
            continue
        kind = RecipientKind(key[0])
        recipient_id = key[1]
        alloc = RecipientAllocation(
            kind=kind,
            recipient_id=recipient_id,
            label=aggregate.labels[key],
            total_cents=total,
            transaction_count=aggregate.counts.get(key, 0),
            stripe_cents=split.stripe.get(key, 0),
            owed_now_cents=owed_now,
            not_due_cents=split.not_due.get(key, 0),
            next_due_at=split.next_due.get(key),
            retrying_cents=split.retrying.get(key, 0),
            paid_by_hand_cents=paid_by_hand,
            owed_keys=split.owed_keys.get(key, []),
        )
        if kind is RecipientKind.GUILD and recipient_id is not None:
            alloc.voting_cents = voting_by_guild.get(recipient_id, 0)
            alloc.voting_projected = voting_projected
            seen_guild_ids.add(recipient_id)
        groups[kind].append(alloc)

    if include_voting:
        missing = {gid: cents for gid, cents in voting_by_guild.items() if cents > 0 and gid not in seen_guild_ids}
        if missing:
            _append_voting_only_guilds(groups, missing, voting_projected)

    for kind in GROUP_ORDER:
        groups[kind].sort(key=lambda alloc: (-alloc.combined_cents, alloc.label))
    return groups


def _append_voting_only_guilds(
    groups: dict[RecipientKind, list[RecipientAllocation]],
    missing: dict[int, int],
    voting_projected: bool,
) -> None:
    from membership.models import Guild

    names = {g.id: g.name for g in Guild.objects.filter(id__in=list(missing.keys()))}
    for guild_id, cents in missing.items():
        groups[RecipientKind.GUILD].append(
            RecipientAllocation(
                kind=RecipientKind.GUILD,
                recipient_id=guild_id,
                label=names.get(guild_id, f"Guild #{guild_id}"),
                total_cents=0,
                transaction_count=0,
                voting_cents=cents,
                voting_projected=voting_projected,
            )
        )


def result_from_snapshot(snapshot: ReconciliationSnapshot) -> ReconciliationResult:
    """Rebuild a read-only ReconciliationResult from a snapshot's frozen ``results`` JSON."""
    from billing.payments_panel import PanelWindow

    data = snapshot.results
    window = PanelWindow(start=snapshot.period_start, end=snapshot.period_end)
    groups: dict[RecipientKind, list[RecipientAllocation]] = {kind: [] for kind in GROUP_ORDER}
    for group in data.get("groups", []):
        kind = RecipientKind(group["kind"])
        for row in group.get("rows", []):
            # Snapshots taken before #662 carry no split: all of it was owed by hand.
            stripe_cents = int(row.get("stripe_cents", 0))
            alloc = RecipientAllocation(
                kind=kind,
                recipient_id=row.get("recipient_id"),
                label=row["label"],
                total_cents=int(row["total_cents"]),
                transaction_count=int(row["transaction_count"]),
                voting_cents=int(row.get("voting_cents", 0)),
                voting_projected=False,
                stripe_cents=stripe_cents,
                # Taken before #1311: no credit was in any row.
                tour_credit_cents=int(row.get("tour_credit_cents", 0)),
            )
            if "owed_now_cents" in row:
                alloc.status_frozen = True
                alloc.owed_now_cents = int(row["owed_now_cents"])
                alloc.not_due_cents = int(row["not_due_cents"])
                alloc.retrying_cents = int(row["retrying_cents"])
                # Taken before #1249, when nothing could be marked paid by hand: none was.
                alloc.paid_by_hand_cents = int(row.get("paid_by_hand_cents", 0))
                next_due = row["next_due_at"]
                alloc.next_due_at = None if next_due is None else datetime.fromisoformat(next_due)
            elif kind.is_producer:
                # Taken before #985: everything not sent through Stripe was counted as owed.
                alloc.owed_now_cents = alloc.total_cents - stripe_cents
            groups[kind].append(alloc)
    class_percents = {k: Decimal(v) for k, v in data.get("class_percents", {}).items()}
    orientation_percents = {k: Decimal(v) for k, v in data.get("orientation_percents", {}).items()}
    # Snapshots taken before #749 carry no reservation split: there were no paid reservations.
    reservation_percents = {k: Decimal(v) for k, v in data.get("reservation_percents", {}).items()}
    # Snapshots taken before #979 carry no cubby split: no cubby was paid for before it.
    cubby_percents = {k: Decimal(v) for k, v in data.get("cubby_percents", {}).items()}
    return ReconciliationResult(
        window=window,
        groups=groups,
        lines=[],
        grand_total_cents=int(data.get("grand_total_cents", snapshot.grand_total_cents)),
        unassigned_note_count=int(data.get("unassigned_note_count", 0)),
        omitted_count=int(data.get("omitted_count", 0)),
        # Taken before #1003, when old class site signups were counted like plfog's: none stood apart.
        pre_cms_total_cents=int(data.get("pre_cms_total_cents", 0)),
        pre_cms_count=int(data.get("pre_cms_count", 0)),
        class_percents=class_percents,
        orientation_percents=orientation_percents,
        reservation_percents=reservation_percents,
        voting_projected=False,
        voting_snapshotted_on=timezone.localtime(snapshot.taken_at).date(),
        is_snapshot=True,
        cubby_percents=cubby_percents,
        # Taken before #1490 part 5, or before any certificate was issued: no Gift Credit card.
        gift_credit=GiftCreditSummary.from_dict(data["gift_credit"]) if data.get("gift_credit") else None,
        # Taken before #1311: no credits, so no card.
        frozen_tour_credit_rows=[
            TourCreditRow(
                member_pk=int(row["member_pk"]),
                label=row["label"],
                count=int(row["count"]),
                owed_cents=int(row["owed_cents"]),
                paid_cents=int(row["paid_cents"]),
                # Taken before #1774: nothing could be paid by credit yet.
                credit_cents=int(row["credit_cents"]) if "credit_cents" in row else 0,
            )
            for row in data.get("tour_credit_rows", [])
        ],
        # Taken before #986: totals only, no transactions and no vote behind the voting cents.
        voting_detail=VotingDetail.from_dict(data["voting"]) if data.get("voting") else None,
        frozen_audit_lines=(
            [AuditLine.from_dict(line) for line in data["audit_lines"]] if "audit_lines" in data else None
        ),
    )


def snapshot_audit_result(snapshot: ReconciliationSnapshot) -> ReconciliationResult:
    """A snapshot as its audit report prints it (#986).

    A snapshot taken since #986 froze its transactions, so it prints from them alone. One taken before
    froze totals only: those stay, and its transactions are read live today beneath them, so the tie-out
    can name every recipient whose transactions no longer add up to what was frozen.
    """
    result = result_from_snapshot(snapshot)
    if result.frozen_audit_lines is not None:
        return result
    live = build_reconciliation(window=result.window)
    # Read as each share stood when the month ended, as it was frozen: settling one since is no drift.
    return replace(result, frozen_audit_lines=live.read_audit_lines(as_of_end=True), audit_lines_live=True)


# ---------------------------------------------------------------------------
# Audit report (#986): every transaction behind every total, frozen with a snapshot
# ---------------------------------------------------------------------------


class AuditStatus(models.TextChoices):
    """Which money column of its producer row a share counts in, for the audit report's subtotals (#986)."""

    OWED_NOW = "owed_now", "Owed now"
    NOT_DUE = "not_due", "Not yet due"
    DUE_LATER = "due_later", "Owed after these dates"
    FAILED = "failed", "Transfer failed, Stripe retrying"
    SENT = "sent", "Sent through Stripe"
    PAID_BY_HAND = "paid_by_hand", "Paid by hand"
    PAID_BY_CREDIT = "paid_by_credit", "Paid by credit"
    NOT_OWED = "not_owed", "Not owed"

    @property
    def tone(self) -> str:
        """The badge tone its subtotal wears, the same as its lines' (``billing.payouts._LINE_TONES``)."""
        return _STATUS_TONES[self]


# Each ``billing.payouts.LineState`` value to the column its share counts in, as ``_ProducerSplit`` counts it. Keyed by
# value so this module need not import ``billing.payouts`` at load.
_AUDIT_STATUS: dict[str, AuditStatus] = {
    "sent": AuditStatus.SENT,
    "taken_back": AuditStatus.SENT,
    "sending": AuditStatus.SENT,
    "unconfirmed": AuditStatus.SENT,
    "retrying": AuditStatus.FAILED,
    "by_hand": AuditStatus.OWED_NOW,
    "paid_by_hand": AuditStatus.PAID_BY_HAND,
    "paid_by_credit": AuditStatus.PAID_BY_CREDIT,
    "not_due": AuditStatus.NOT_DUE,
    "stripe_not_due": AuditStatus.NOT_DUE,
    "due_later": AuditStatus.DUE_LATER,
    "pre_cms": AuditStatus.NOT_OWED,
}


_STATUS_TONES: dict[AuditStatus, str] = {
    AuditStatus.OWED_NOW: "ok",
    AuditStatus.NOT_DUE: "warn",
    AuditStatus.DUE_LATER: "warn",
    AuditStatus.FAILED: "fail",
    AuditStatus.SENT: "muted",
    AuditStatus.PAID_BY_HAND: "muted",
    AuditStatus.PAID_BY_CREDIT: "muted",
    AuditStatus.NOT_OWED: "muted",
}


def _as_of_window_end(payout: LinePayout, window: PanelWindow) -> LinePayout:
    """``payout`` as it stood when ``window`` ended (#986), for reading today's lines under a snapshot's frozen figures.

    A share marked paid by hand (or paid by credit, #1774) after ``window`` ended reads as it stood then: Not yet due while ``due_at`` was still
    ahead, Owed now if it was owed in ``window``, else owed in other dates. So settling a share after its month was
    frozen never reads as drift. Any other share is unchanged.
    """
    from billing.payouts import LineState

    if (
        payout.state not in (LineState.PAID_BY_HAND, LineState.PAID_BY_CREDIT)
        or payout.paid_by_hand_at is None
        or payout.paid_by_hand_at < window.end_dt
    ):
        return payout
    if payout.due_at is not None and payout.due_at >= window.end_dt:
        return replace(payout, state=LineState.NOT_DUE, paid_by_hand_at=None)
    if payout.owed_at is not None and window.start_dt <= payout.owed_at < window.end_dt:
        return replace(payout, state=LineState.OWED, paid_by_hand_at=None)
    return replace(payout, state=LineState.DUE_LATER, paid_by_hand_at=None)


@dataclass(frozen=True)
class AuditShare:
    """One recipient's share of one audit line, with how it is paid when it is a producer's (#986)."""

    key: RecipientKey
    label: str
    cents: int
    status: AuditStatus | None = None  # None for a guild or Past Lives share, which no one pays out
    badge: PayoutBadge | None = None


@dataclass(frozen=True)
class AuditLine:
    """One transaction as the audit report prints it and a snapshot freezes it (#986).

    ``stripe_fee_cents`` and ``stripe_net_cents`` stay None while Stripe's figures are not read; never
    read None as zero. ``earlier`` marks a line paid before these dates whose producer share fell due in
    them: it holds only those shares and counts in Owed now, Paid by hand or Paid by credit (#1774), never in a row's Amount.
    """

    source_kind: str
    source_pk: int
    date: datetime
    payer_name: str
    item: str
    payment_ids: list[str]
    gross_cents: int
    refunded_cents: int
    net_cents: int
    stripe_fee_cents: int | None
    stripe_net_cents: int | None
    off_stripe_cents: int  # paid with gift credit or by hand: money Stripe never saw
    omitted: bool
    overridden: bool
    unassigned: bool
    pre_cms: bool
    note: str
    earlier: bool
    shares: list[AuditShare]
    reason: str = ""  # why the treasurer omitted or re-split it (``TransactionAdjustment.reason``)
    fee_estimated: bool = False  # a piece sale's card fee taken out of its net, with no recorded Stripe fee behind it
    fee_never_read: bool = False  # live lines only, never frozen: its fee will not be read (``UnreadFee.never``, #1897)

    @property
    def fee_taken_cents(self) -> int:
        """Card fee already taken out of the net before the split: a piece sale's (#1484), nothing on any other line."""
        return self.gross_cents - self.refunded_cents - self.net_cents

    @property
    def counts(self) -> bool:
        """True when the line counts in the totals of these dates: paid in them, not omitted, not pre-CMS."""
        return not (self.omitted or self.pre_cms or self.earlier)

    @classmethod
    def from_line(
        cls,
        line: TransactionLine,
        window: PanelWindow,
        adjustments: dict[AdjustmentKey, TransactionAdjustment],
        *,
        earlier: bool = False,
        as_of_end: bool = False,
    ) -> AuditLine:
        """``line`` as the audit report prints it, each producer share with its payout state's column and badge.

        ``adjustments`` must hold the adjustment of an omitted or re-split line, whose reason it carries. ``as_of_end``
        reads each share as it stood when ``window`` ended (``_as_of_window_end``).
        """
        shares: list[AuditShare] = []
        for key, cents in line.shares.items():
            payout = line.payouts[key] if key in line.payouts else None  # a guild or Past Lives share has no state
            if payout is not None and as_of_end:
                payout = _as_of_window_end(payout, window)
            if earlier and not (
                payout is not None
                and (
                    payout.owed_in(window.start_dt, window.end_dt)
                    or payout.paid_in(window.start_dt, window.end_dt)
                    or payout.credit_in(window.start_dt, window.end_dt)
                )
            ):
                continue  # of a line paid earlier, only the shares owed, paid or paid by credit (#1774) here count
            shares.append(
                AuditShare(
                    key=key,
                    label=line.labels[key],
                    cents=cents,
                    status=None if payout is None else _AUDIT_STATUS[payout.state],
                    badge=None if payout is None else payout.badge,
                )
            )
        return cls(
            source_kind=line.source_kind,
            source_pk=line.source_pk,
            date=line.date,
            payer_name=line.payer_name,
            item=line.item,
            payment_ids=line.stripe_payment_intent_ids,
            gross_cents=line.gross_cents,
            refunded_cents=line.refunded_cents,
            net_cents=line.net_cents,
            stripe_fee_cents=line.stripe_fee_cents,
            stripe_net_cents=line.stripe_net_cents,
            off_stripe_cents=line.credit_cents + line.hand_cents,
            omitted=line.omitted,
            overridden=line.overridden,
            unassigned=line.unassigned,
            pre_cms=line.pre_cms,
            note=line.note,
            earlier=earlier,
            shares=shares,
            # The fee taken out of the net with no recorded Stripe fee behind it (a pending record's or the fixed one).
            fee_estimated=line.gross_cents - line.refunded_cents - line.net_cents > 0 and line.stripe_fee_cents is None,
            fee_never_read=line.unread_fee is not None and line.unread_fee.never,
            reason=(adjustments[(line.source_kind, line.source_pk)].reason if line.omitted or line.overridden else ""),
        )

    def to_dict(self) -> dict[str, Any]:
        """The line as a snapshot's ``audit_lines`` JSON holds it; the badge is frozen in words as it read that day."""
        return {
            "source_kind": self.source_kind,
            "source_pk": self.source_pk,
            "date": self.date.isoformat(),
            "payer_name": self.payer_name,
            "item": self.item,
            "payment_ids": self.payment_ids,
            "gross_cents": self.gross_cents,
            "refunded_cents": self.refunded_cents,
            "net_cents": self.net_cents,
            "stripe_fee_cents": self.stripe_fee_cents,
            "stripe_net_cents": self.stripe_net_cents,
            "off_stripe_cents": self.off_stripe_cents,
            "omitted": self.omitted,
            "overridden": self.overridden,
            "unassigned": self.unassigned,
            "pre_cms": self.pre_cms,
            "note": self.note,
            "earlier": self.earlier,
            "reason": self.reason,
            "fee_estimated": self.fee_estimated,
            "shares": [
                {
                    "kind": share.key[0],
                    "recipient_id": share.key[1],
                    "label": share.label,
                    "cents": share.cents,
                    "status": None if share.status is None else share.status.value,
                    "badge_label": None if share.badge is None else share.badge.label,
                    "badge_tone": None if share.badge is None else share.badge.tone,
                }
                for share in self.shares
            ],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuditLine:
        """Read back what :meth:`to_dict` wrote."""
        from billing.payouts import PayoutBadge

        return cls(
            source_kind=data["source_kind"],
            source_pk=int(data["source_pk"]),
            date=datetime.fromisoformat(data["date"]),
            payer_name=data["payer_name"],
            item=data["item"],
            payment_ids=list(data["payment_ids"]),
            gross_cents=int(data["gross_cents"]),
            refunded_cents=int(data["refunded_cents"]),
            net_cents=int(data["net_cents"]),
            stripe_fee_cents=data["stripe_fee_cents"],
            stripe_net_cents=data["stripe_net_cents"],
            off_stripe_cents=int(data["off_stripe_cents"]),
            omitted=data["omitted"],
            overridden=data["overridden"],
            unassigned=data["unassigned"],
            pre_cms=data["pre_cms"],
            note=data["note"],
            earlier=data["earlier"],
            reason=data["reason"],
            fee_estimated=data["fee_estimated"],
            shares=[
                AuditShare(
                    key=(share["kind"], share["recipient_id"]),
                    label=share["label"],
                    cents=int(share["cents"]),
                    status=None if share["status"] is None else AuditStatus(share["status"]),
                    badge=None
                    if share["badge_label"] is None
                    else PayoutBadge(share["badge_label"], share["badge_tone"]),
                )
                for share in data["shares"]
            ],
        )


@dataclass(frozen=True)
class AuditEntry:
    """One transaction under one recipient's section: the line and that recipient's share of it."""

    line: AuditLine
    share: AuditShare


@dataclass(frozen=True)
class AuditSection:
    """One recipient's row and every transaction behind it (#986)."""

    alloc: RecipientAllocation
    entries: list[AuditEntry]

    @property
    def lines_cents(self) -> int:
        """The shares of the transactions paid in these dates: what the row's Amount adds up from."""
        return sum(entry.share.cents for entry in self.entries if not entry.line.earlier)

    @property
    def ties(self) -> bool:
        """True when the transactions listed add up to the row's Amount."""
        return self.lines_cents == self.alloc.total_cents

    @property
    def status_subtotals(self) -> list[tuple[AuditStatus, int]]:
        """A producer's shares by the column they count in, in a fixed order, columns with nothing left out."""
        totals: dict[AuditStatus, int] = {}
        for entry in self.entries:
            if entry.share.status is not None:
                totals[entry.share.status] = totals.get(entry.share.status, 0) + entry.share.cents
        return [(status, totals[status]) for status in AuditStatus if status in totals]

    @property
    def status_drift(self) -> list[tuple[AuditStatus, int, int]]:
        """(column, frozen, read today) for each money column of the row its transactions no longer add up to."""
        live = dict(self.status_subtotals)
        return [
            (status, getattr(self.alloc, attr), live.get(status, 0))  # a column none of its lines count in is $0
            for status, attr in _FROZEN_COLUMNS.items()
            if getattr(self.alloc, attr) != live.get(status, 0)
        ]


# Each status subtotal to the producer row column it adds up to, as ``_ProducerSplit`` counts it.
_FROZEN_COLUMNS: dict[AuditStatus, str] = {
    AuditStatus.OWED_NOW: "owed_now_cents",
    AuditStatus.NOT_DUE: "not_due_cents",
    AuditStatus.SENT: "stripe_cents",
    AuditStatus.FAILED: "retrying_cents",
    AuditStatus.PAID_BY_HAND: "paid_by_hand_cents",
}


def _unread_gaps(lines: Iterable[AuditLine], noun: str = "") -> str:
    """``lines`` with no fee read, in words (``stripe_fees.unread_words``). A snapshot froze no reason, so its are all
    not read yet."""
    from billing.stripe_fees import unread_words

    never = [line.fee_never_read for line in lines]
    return unread_words(never.count(False), never.count(True), noun)


@dataclass(frozen=True)
class AuditReport:
    """The Reconciliation print page as an audit report (#986): summary, voting, sections and the tie-out.

    ``lines`` are ``result``'s transactions: frozen with a snapshot, else read live. The summary adds up the lines
    that count in these dates; the split and the status totals are the rows'.
    """

    result: ReconciliationResult
    lines: list[AuditLine]

    @cached_property
    def counted(self) -> list[AuditLine]:
        """The lines that count in these dates' totals."""
        return [line for line in self.lines if line.counts]

    @property
    def gross_cents(self) -> int:
        return sum(line.gross_cents for line in self.counted)

    @property
    def refunded_cents(self) -> int:
        return sum(line.refunded_cents for line in self.counted)

    @property
    def net_cents(self) -> int:
        return sum(line.net_cents for line in self.counted)

    @property
    def fee_taken_cents(self) -> int:
        """Card fees already taken out of piece sales' net (#1484), so Gross less Refunds less these is Net collected."""
        return sum(line.fee_taken_cents for line in self.counted)

    @property
    def fee_estimated_cents(self) -> int:
        """The part of ``fee_taken_cents`` that is the fixed estimate, Stripe's own fee not read yet."""
        return sum(line.fee_taken_cents for line in self.counted if line.fee_estimated)

    @property
    def fee_estimated_count(self) -> int:
        return sum(1 for line in self.counted if line.fee_estimated)

    @property
    def fee_estimated_words(self) -> str:
        return _unread_gaps((line for line in self.counted if line.fee_estimated), "fee")

    @property
    def fee_cents(self) -> int:
        """Stripe's fees: the ones it reported, plus a piece sale's estimate taken out of its net while unread. The other
        charges not read yet are counted apart, never as $0."""
        reported = sum(line.stripe_fee_cents for line in self.counted if line.stripe_fee_cents is not None)
        return reported + sum(
            line.fee_taken_cents for line in self.counted if line.fee_estimated and line.stripe_fee_cents is None
        )

    @property
    def fee_from_past_lives_cents(self) -> int:
        """Stripe's fees still to come out of Past Lives' part (#1897). A piece sale's came out of its net before the
        split, so it is not taken twice."""
        return self.fee_cents - self.fee_taken_cents

    @property
    def past_lives_keeps_cents(self) -> int:
        """Past Lives' part less the Stripe fees it pays, what payees kept above their shares, which it covered, and what
        it holds for a refund still to go through (#1676); a fee not known is not in it (``fee_unread_count``,
        ``fee_never_count``). It is what those transactions' own pages add up to, but for one case: seats of one card
        charge confirmed in different windows. A window splits the charge's fee among the seats it lists, and a page
        among all of them."""
        result = self.result
        return result.pl_total_cents - self.fee_from_past_lives_cents - result.paid_over_cents - result.held_cents

    @property
    def fee_unread_count(self) -> int:
        """Stripe charges whose fee is still to be read, a piece sale standing on its fixed estimate included."""
        return self.fee_unknown_count + self.fee_estimated_count - self.fee_never_count

    @property
    def fee_never_count(self) -> int:
        """Stripe charges whose fee will never be read: older than the reading, or on neither Stripe account (#1897)."""
        return sum(1 for line in self.counted if line.fee_never_read)

    @property
    def deposited_cents(self) -> int:
        """What reached the bank, on the lines Stripe has reported."""
        return sum(line.stripe_net_cents for line in self.counted if line.stripe_net_cents is not None)

    @property
    def deposited_unknown_count(self) -> int:
        """Stripe charges whose deposit is not read yet, a piece sale with an estimated fee included."""
        return len(self._undeposited)

    @property
    def deposited_unknown_words(self) -> str:
        return _unread_gaps(self._undeposited, "charge")

    @property
    def _undeposited(self) -> list[AuditLine]:
        return [line for line in self.counted if line.stripe_net_cents is None and line.payment_ids]

    @property
    def fee_unknown_count(self) -> int:
        """Stripe charges whose fee is not known and is in no figure, not even as an estimate."""
        return len(self._fee_unknown)

    @property
    def fee_unknown_words(self) -> str:
        return _unread_gaps(self._fee_unknown)

    @property
    def _fee_unknown(self) -> list[AuditLine]:
        return [
            line
            for line in self.counted
            if line.stripe_fee_cents is None and line.payment_ids and not line.fee_estimated
        ]

    @property
    def no_stripe_count(self) -> int:
        """Lines Stripe never charged (marked paid by staff), so with no fee to read."""
        return sum(1 for line in self.counted if line.stripe_fee_cents is None and not line.payment_ids)

    @property
    def off_stripe_cents(self) -> int:
        """The part paid with gift credit or by hand, which never went through Stripe."""
        return sum(line.off_stripe_cents for line in self.counted)

    @property
    def split_cents(self) -> int:
        """Guilds, producers and Past Lives added up: equal to what was collected when the split balances."""
        result = self.result
        return result.guild_total_cents + result.producer_shares_total_cents + result.pl_total_cents

    @property
    def lines_tie(self) -> bool:
        """True when the transactions add up to the frozen or live Net collected."""
        return self.net_cents == self.result.grand_total_cents

    @property
    def split_ties(self) -> bool:
        return self.split_cents == self.result.grand_total_cents

    @cached_property
    def _entries(self) -> dict[RecipientKey, list[AuditEntry]]:
        """Each recipient's transactions in date order; omitted and pre-CMS lines go to no one."""
        entries: dict[RecipientKey, list[AuditEntry]] = {}
        for line in sorted(self.lines, key=attrgetter("date")):
            if line.omitted or line.pre_cms:
                continue
            for share in line.shares:
                entries.setdefault(share.key, []).append(AuditEntry(line, share))
        return entries

    def _sections(self, kind: RecipientKind) -> list[AuditSection]:
        return [
            AuditSection(alloc, self._entries.get((kind.value, alloc.recipient_id), []))  # a voting-only guild has none
            for alloc in self.result.groups[kind]
        ]

    @property
    def voting_rows(self) -> list[RecipientAllocation]:
        """The guild rows holding voting funds, for a month whose votes were not frozen with it."""
        return [alloc for alloc in self.result.groups[RecipientKind.GUILD] if alloc.voting_cents]

    @property
    def parts(self) -> list[tuple[RecipientKind, str, list[AuditSection]]]:
        """(kind, heading, sections) in print order: guilds, each producer kind with a row, then Past Lives."""
        return [
            (kind, GROUP_LABELS[kind], self._sections(kind))
            for kind in GROUP_ORDER
            if not kind.is_producer or self.result.groups[kind]
        ]

    @property
    def drifted(self) -> list[AuditSection]:
        """Every row whose transactions no longer add up to it: on a snapshot taken before #986, money that moved
        after the month was frozen."""
        return [section for kind in GROUP_ORDER for section in self._sections(kind) if not section.ties]

    @property
    def unplaced(self) -> list[tuple[str, int]]:
        """(label, cents) for a recipient with transactions in these dates and no row: on a snapshot taken before
        #986, someone paid only after it was frozen."""
        rows = {(alloc.kind.value, alloc.recipient_id) for allocs in self.result.groups.values() for alloc in allocs}
        found: list[tuple[str, int]] = []
        for key, entries in self._entries.items():
            cents = sum(entry.share.cents for entry in entries if not entry.line.earlier)
            if key not in rows and cents:
                found.append((entries[0].share.label, cents))
        return sorted(found)

    @property
    def flagged_lines(self) -> list[AuditLine]:
        """The lines in these dates that were omitted, re-split by hand, or had a recipient unset, with their notes."""
        return [
            line
            for line in self.lines
            if not line.earlier and not line.pre_cms and (line.omitted or line.overridden or line.unassigned)
        ]

    @property
    def status_drifted(self) -> list[AuditSection]:
        """A snapshot taken before #986 that froze its status figures: every producer whose transactions read today
        no longer add up to its frozen Owed now, Not yet due, Sent through Stripe, Stripe retrying or Paid by hand."""
        if not self.result.audit_lines_live:
            return []
        return [
            section
            for kind in GROUP_ORDER
            if kind.is_producer
            for section in self._sections(kind)
            if section.alloc.status_frozen and section.status_drift
        ]

    @property
    def status_unfrozen(self) -> bool:
        """True for a snapshot taken before #985, which froze no status figures: its badges are as read today."""
        return self.result.is_snapshot and any(
            not alloc.status_frozen for kind in GROUP_ORDER if kind.is_producer for alloc in self.result.groups[kind]
        )

    @property
    def ties(self) -> bool:
        """True when every total adds up from its transactions. Status drift is a warning only: it moves money between
        columns of a row, never its total."""
        return self.lines_tie and self.split_ties and not self.drifted and not self.unplaced


# ---------------------------------------------------------------------------
# Gift credit (#1490 part 5): certificates sold, spent and outstanding
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GiftDelta:
    """One Gift Credit tile's change against the period before, in the report standard's words."""

    direction: str  # "up" | "down" | "same" | "none" (nothing before to compare)
    cents: int
    label: str  # "November", "the previous 10 days", or a day such as "Nov 30"

    @property
    def arrow(self) -> str:
        """▲ or ▼; the arrow carries the direction, never colour alone."""
        return "▲" if self.direction == "up" else "▼"


def _delta(now_cents: int, before_cents: int, label: str, *, level: bool = False) -> GiftDelta:
    """The change from ``before_cents`` to ``now_cents``. A flow with nothing before has nothing to compare;
    a level (the outstanding total) always does."""
    if now_cents == before_cents:
        return GiftDelta("same", 0, label)
    if before_cents == 0 and not level:
        return GiftDelta("none", now_cents, label)
    return GiftDelta("up" if now_cents > before_cents else "down", abs(now_cents - before_cents), label)


@dataclass(frozen=True)
class GiftCreditSummary:
    """Gift certificates in one set of dates (#1490 part 5): money Past Lives owes until it is spent.

    Certificates sold are not revenue, so they count in no total, guild or Past Lives column; a
    spend counts in the line it pays for at full gross. The card rolls the owed total forward:
    outstanding at the start, plus sold, plus imported from Gift Up (#1931), plus credit given back
    by refunds, less spent, is the outstanding at the end. A spend counts when its signup confirmed, so a checkout's hold is
    still outstanding. ``fee_cents`` is Stripe's fee on the certificates sold, None while any of
    them is not read yet.
    """

    start_day: date
    end_day: date
    period_label: str
    previous_label: str
    start_cents: int
    sold_cents: int
    sold_count: int
    fee_cents: int | None
    returned_cents: int
    returned_count: int
    spent_cents: int
    spent_count: int
    end_members_cents: int
    end_codes_cents: int
    previous_sold_cents: int
    previous_spent_cents: int
    fee_never_read: bool = (
        False  # live only, never frozen: no fee missing from ``fee_cents`` is still to be read (#1897)
    )
    # Gift Up codes imported in these dates (#1931): owed, never sold. A snapshot taken before it froze neither.
    imported_cents: int = 0
    imported_count: int = 0

    @property
    def end_cents(self) -> int:
        """What Past Lives owes in unspent credit at the end of the dates: members' balances and unredeemed codes."""
        return self.end_members_cents + self.end_codes_cents

    @property
    def is_quiet(self) -> bool:
        """True when nothing was sold, imported, spent or given back in these dates: the card shows the total unchanged."""
        return not (self.sold_cents or self.imported_cents or self.spent_cents or self.returned_cents)

    @property
    def day_before(self) -> date:
        """The last day before these dates, whose outstanding total the end is compared with."""
        return date.fromordinal(self.start_day.toordinal() - 1)

    @property
    def sold_delta(self) -> GiftDelta:
        return _delta(self.sold_cents, self.previous_sold_cents, self.previous_label)

    @property
    def spent_delta(self) -> GiftDelta:
        return _delta(self.spent_cents, self.previous_spent_cents, self.previous_label)

    @property
    def outstanding_delta(self) -> GiftDelta:
        label = f"{self.day_before:%b} {self.day_before.day}"
        return _delta(self.end_cents, self.start_cents, label, level=True)

    def to_dict(self) -> dict[str, Any]:
        """The summary as a snapshot freezes it (``ReconciliationSnapshot.results["gift_credit"]``)."""
        data = {name: getattr(self, name) for name in self.__dataclass_fields__ if name != "fee_never_read"}
        data["start_day"] = self.start_day.isoformat()
        data["end_day"] = self.end_day.isoformat()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GiftCreditSummary:
        """A summary a snapshot froze, read back."""
        values = dict(data)
        values["start_day"] = date.fromisoformat(data["start_day"])
        values["end_day"] = date.fromisoformat(data["end_day"])
        return cls(**values)


def _previous_window(window: PanelWindow) -> tuple[PanelWindow, str, str]:
    """The dates just before ``window``, with how to name ``window`` and them.

    A whole calendar month compares with the month before it ("December 2026", "November");
    other dates with the same number of days just before them ("these dates", "the previous 10 days").
    """
    from datetime import timedelta

    from billing.payments_panel import PanelWindow

    next_day = window.end + timedelta(days=1)
    if window.start.day == 1 and next_day.day == 1 and next_day.month != window.start.month:
        last = window.start - timedelta(days=1)
        previous = PanelWindow(start=last.replace(day=1), end=last)
        return previous, f"{window.start:%B %Y}", f"{last:%B}"
    days = (window.end - window.start).days + 1
    previous = PanelWindow(start=window.start - timedelta(days=days), end=window.start - timedelta(days=1))
    return previous, "these dates", f"the previous {days} days"


def _spent_q(start: datetime | None, end: datetime) -> Q:
    """SPENT dollar lines whose payment landed in ``[start, end)``, or before ``end`` when ``start`` is None.

    A class signup's spend counts from its confirmation, a reservation's from its creation once its
    card hold is paid (as its line is dated), and a tab charge's once the charge succeeded (#1490
    parts 5 and 7). A tab charge whose retries ran out and locked the tab counts from then
    (``TabCharge.gave_up_at``, Felix 2026-12-12): its credit stays with the charge, so it is no
    longer owed, and a later success never counts it again. A hold not yet paid is still owed.
    """
    from billing.models import Credit, TabCharge
    from membership.models import EquipmentReservation

    def within(field: str) -> Q:
        q = Q(**{f"{field}__lt": end})
        return q & Q(**{f"{field}__gte": start}) if start is not None else q

    paid = (
        within("registration__confirmed_at")
        | (within("reservation__created_at") & ~Q(reservation__status=EquipmentReservation.Status.PENDING_PAYMENT))
        | (
            within("tab_charge__charged_at")
            & Q(tab_charge__status=TabCharge.Status.SUCCEEDED, tab_charge__gave_up_at__isnull=True)
        )
        | within("tab_charge__gave_up_at")
        # A piece sale (#1490 part 8) exists only once paid, so its code's spend counts from the sale.
        | within("sale__sold_at")
    )
    return Q(kind=Credit.Kind.SPENT) & paid


def _payments_counted(q: Q) -> dict[str, Any]:
    """Count the distinct payments ``q``'s lines belong to: signups, reservations, tab charges and piece sales."""
    from django.db.models import Count

    return {
        f"n_{field}": Count(field, filter=q, distinct=True)
        for field in ("registration", "reservation", "tab_charge", "sale")
    }


def _outstanding_at(moment: datetime) -> tuple[int, int]:
    """Unspent dollar credit at ``moment``, as (on members' balances, on codes not yet redeemed). One query.

    A SPENT line counts from its payment (:func:`_spent_q`), so a hold not yet paid is still owed.
    """
    from django.db.models import Sum
    from django.db.models.functions import Coalesce

    from billing.models import Credit

    counted = Credit.objects.dollars().filter(
        (Q(created_at__lt=moment) & ~Q(kind=Credit.Kind.SPENT)) | _spent_q(None, moment)
    )
    totals = counted.aggregate(
        members=Coalesce(Sum("amount", filter=Q(member__isnull=False)), 0),
        codes=Coalesce(Sum("amount", filter=Q(member__isnull=True)), 0),
    )
    return int(totals["members"]), int(totals["codes"])


def unpaid_hold_lines(certificate_ids: Iterable[int]) -> QuerySet[Credit]:
    """The SPENT lines on these certificates that a checkout not yet paid holds today: nothing is spent yet.

    By the card's own rule (:func:`_spent_q`), so a code the card still counts as not redeemed is never called
    redeemed on Payments (#1931).
    """
    from billing.models import Credit
    from billing.payments_panel import PanelWindow

    today = timezone.localdate()
    spent = Credit.objects.dollars().filter(certificate_id__in=list(certificate_ids), kind=Credit.Kind.SPENT)
    paid = spent.filter(_spent_q(None, PanelWindow(start=today, end=today).end_dt))
    return spent.exclude(pk__in=paid.values("pk"))


def unpaid_holds(certificate_ids: Iterable[int]) -> dict[tuple[int, int | None], int]:
    """Cents :func:`unpaid_hold_lines` hold, by certificate and the member whose credit it is (None: the code's own).

    Pass it to ``CreditQuerySet.code_balances`` or ``certificate_balance`` for what is not spent yet. One query.
    """
    from django.db.models import Sum

    rows = (
        unpaid_hold_lines(certificate_ids)
        .order_by()
        .values("certificate_id", "member_id")
        .annotate(cents=Sum("amount"))
    )
    return {(row["certificate_id"], row["member_id"]): -int(row["cents"]) for row in rows}


def code_holdings(certificate_ids: Iterable[int]) -> dict[int, int]:
    """What each certificate's code still holds, by pk, with what a checkout not yet paid holds still counted (#1931).

    Above zero is Unredeemed. One that holds nothing may be left out. Two queries for any number of certificates.
    """
    from billing.models import Credit

    pks = list(certificate_ids)
    return Credit.objects.code_balances(pks, held=unpaid_holds(pks)) if pks else {}


def _gift_flows(window: PanelWindow) -> dict[str, int]:
    """Certificates sold and imported, credit given back and credit spent in ``window``, with counts. Three queries.

    A count is of payments: signups, reservations, tab charges (#1490 part 7) and piece sales (part 8).
    """
    from django.db.models import Count, Sum
    from django.db.models.functions import Coalesce

    from billing.models import Credit

    made = Q(created_at__gte=window.start_dt, created_at__lt=window.end_dt)
    # A certificate whose payment went back (a dispute or a refund) is unsold by what its freeze took, so
    # the card still rolls forward: start, plus sold, plus given back, less spent, is the end.
    sold = made & Q(kind__in=[Credit.Kind.BOUGHT, Credit.Kind.FROZEN])
    bought = made & Q(kind=Credit.Kind.BOUGHT)
    imported = made & Q(kind=Credit.Kind.IMPORTED)
    returned = made & Q(kind__in=[Credit.Kind.RESTORED, Credit.Kind.REFUNDED])
    spent = _spent_q(window.start_dt, window.end_dt)
    lines = Credit.objects.dollars()
    flows = lines.aggregate(
        sold=Coalesce(Sum("amount", filter=sold), 0),
        sold_count=Count("pk", filter=bought),
        imported=Coalesce(Sum("amount", filter=imported), 0),
        imported_count=Count("pk", filter=imported),
        returned=Coalesce(Sum("amount", filter=returned), 0),
        spent=Coalesce(Sum("amount", filter=spent), 0),
    )
    flows["returned_count"] = sum(lines.aggregate(**_payments_counted(returned)).values())
    flows["spent_count"] = sum(lines.aggregate(**_payments_counted(spent)).values())
    flows["spent"] = -flows["spent"]
    return {key: int(value) for key, value in flows.items()}


def _certificate_fee_cents(window: PanelWindow) -> tuple[int | None, bool]:
    """Stripe's fee on the certificates sold in ``window`` (#984 records), None while any is not known, and whether
    every one missing never will be (``stripe_fees.unread_fee``). A Gift Up certificate was not sold here."""
    from billing.models import GiftCertificate, StripeFeeRecord
    from billing.stripe_fees import unread_fee

    sold = list(
        GiftCertificate.objects.filter(
            source=GiftCertificate.Source.PORTAL, issued_at__gte=window.start_dt, issued_at__lt=window.end_dt
        ).values_list("issued_at", "stripe_payment_id")
    )
    records = StripeFeeRecord.objects.by_payment_intent([pi for _issued_at, pi in sold])
    fees = [records[pi].fee_after_refunds_cents if pi in records else None for _issued_at, pi in sold]
    missing = [
        unread_fee(cast(datetime, issued_at), [records[pi]] if pi in records else [])
        for (issued_at, pi), fee in zip(sold, fees, strict=True)
        if fee is None
    ]
    if missing:
        return None, all(unread.never for unread in missing)
    return sum(cast("list[int]", fees)), False


def gift_credit_summary(window: PanelWindow) -> GiftCreditSummary | None:
    """The Gift Credit card for ``window``, or None until the first certificate is issued (#1490 part 5)."""
    from billing.models import GiftCertificate

    if not GiftCertificate.objects.filter(issued_at__isnull=False).exists():
        return None
    previous, period_label, previous_label = _previous_window(window)
    start_members, start_codes = _outstanding_at(window.start_dt)
    end_members, end_codes = _outstanding_at(window.end_dt)
    flows = _gift_flows(window)
    fee_cents, fee_never_read = _certificate_fee_cents(window)
    before = _gift_flows(previous)
    return GiftCreditSummary(
        start_day=window.start,
        end_day=window.end,
        period_label=period_label,
        previous_label=previous_label,
        start_cents=start_members + start_codes,
        sold_cents=flows["sold"],
        sold_count=flows["sold_count"],
        fee_cents=fee_cents,
        fee_never_read=fee_never_read,
        returned_cents=flows["returned"],
        returned_count=flows["returned_count"],
        spent_cents=flows["spent"],
        spent_count=flows["spent_count"],
        end_members_cents=end_members,
        end_codes_cents=end_codes,
        previous_sold_cents=before["sold"],
        previous_spent_cents=before["spent"],
        imported_cents=flows["imported"],
        imported_count=flows["imported_count"],
    )


# ---------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------


class _Echo:
    """File-like object whose write() returns the value — the streaming CSV trick."""

    def write(self, value: str) -> str:
        return value


CSV_HEADERS = [
    "Group",
    "Recipient",
    "Transactions",
    "Amount",
    "Voting",
    "Total",
    "Sent through Stripe",
    "Owed now",
    "Not yet due",
    "Next due",
    "Stripe retrying",
    "Paid by hand",
]


def _recipient_rows(result: ReconciliationResult, writer: Any) -> Iterator[str]:
    yield writer.writerow(CSV_HEADERS)
    # Every group, the Tour and Referral Credits rows too (#1311): the page shows those as its card.
    for kind, heading, rows in ((kind, GROUP_LABELS[kind], result.groups[kind]) for kind in GROUP_ORDER):
        for alloc in rows:
            voting = f"{alloc.voting_cents / 100:.2f}" if kind is RecipientKind.GUILD else ""
            producer = kind.is_producer
            yield writer.writerow(
                [
                    heading,
                    neutralise_formula(alloc.label),
                    str(alloc.transaction_count),
                    f"{alloc.total_cents / 100:.2f}",
                    voting,
                    f"{alloc.combined_cents / 100:.2f}",
                    f"{alloc.stripe_cents / 100:.2f}" if producer else "",
                    f"{alloc.owed_now_cents / 100:.2f}" if producer else "",
                    f"{alloc.not_due_cents / 100:.2f}" if producer else "",
                    _iso_day(alloc.next_due_at),
                    f"{alloc.retrying_cents / 100:.2f}" if producer else "",
                    f"{alloc.paid_by_hand_cents / 100:.2f}" if producer else "",
                ]
            )


def _csv_lines(result: ReconciliationResult, writer: Any) -> Iterator[str]:
    yield from _recipient_rows(result, writer)
    if result.tour_credit_rows:
        yield from _tour_credit_card_rows(result, writer)
    if result.pre_cms_count:
        yield from _pre_cms_rows(result, writer)
    if result.credit_lines:
        yield from _credit_line_rows(result, writer)
    if result.gift_credit is not None:
        yield from _gift_credit_rows(result.gift_credit, writer)


TOUR_CREDIT_LABEL = "Tour and Referral Credits"
TOUR_CREDIT_HEADERS = ["Member", "Credits", "Owed", "Paid", "Paid by credit"]


def _tour_credit_card_rows(result: ReconciliationResult, writer: Any) -> Iterator[str]:
    """The Tour and Referral Credits card (#1311) after a blank row. Each credit is already in its member's row above,
    so this section is a view of those rows and adds to no total."""
    yield writer.writerow([])
    yield writer.writerow([TOUR_CREDIT_LABEL, "By member; each credit is in one row above"])
    yield writer.writerow(TOUR_CREDIT_HEADERS)
    for row in result.tour_credit_rows:
        yield writer.writerow(
            [
                neutralise_formula(row.label),
                str(row.count),
                _cents(row.owed_cents),
                _cents(row.paid_cents),
                _cents(row.credit_cents),
            ]
        )


CREDIT_LINE_LABEL = "Paid with credit"
CREDIT_LINE_HEADERS = ["Date", "Payer", "Item", "Gross", "Card", "Credit", "By hand", "Stripe fee"]
GIFT_CREDIT_LABEL = "Gift credit"


def _fee(cents: int | None) -> str:
    """A Stripe fee for the CSV: blank while it is not read yet, never 0.00."""
    return "" if cents is None else _cents(cents)


def _credit_line_rows(result: ReconciliationResult, writer: Any) -> Iterator[str]:
    """The lines gift credit paid some of (#1490 part 5), each with its card and credit part and the card's fee.

    They are in the totals above at full gross; this shows how each was paid.
    """
    lines = result.credit_lines
    yield writer.writerow([])
    yield writer.writerow([CREDIT_LINE_LABEL, "In the total above"])
    yield writer.writerow(CREDIT_LINE_HEADERS)
    for line in lines:
        yield writer.writerow(
            [
                _iso_day(line.date),
                neutralise_formula(line.payer_name),
                neutralise_formula(line.item),
                _cents(line.gross_cents),
                _cents(line.card_cents),
                _cents(line.credit_cents),
                _cents(line.hand_cents),
                _fee(line.stripe_fee_cents),
            ]
        )
    fees = [line.stripe_fee_cents for line in lines]
    yield writer.writerow(
        [
            f"{CREDIT_LINE_LABEL} ({len(lines)})",
            "",
            "",
            _cents(sum(line.gross_cents for line in lines)),
            _cents(sum(line.card_cents for line in lines)),
            _cents(sum(line.credit_cents for line in lines)),
            _cents(sum(line.hand_cents for line in lines)),
            "" if None in fees else _cents(sum(cast("list[int]", fees))),
        ]
    )


def _gift_credit_rows(gift: GiftCreditSummary, writer: Any) -> Iterator[str]:
    """The Gift Credit card (#1490 part 5) in the recipient rows' columns: Group, Recipient, Transactions, Amount."""
    yield writer.writerow([])
    yield writer.writerow([GIFT_CREDIT_LABEL, "Not in any total above"])
    rows = [
        (f"Outstanding on {gift.start_day.isoformat()}", "", gift.start_cents),
        ("Certificates sold", str(gift.sold_count), gift.sold_cents),
        *([("Imported from Gift Up", str(gift.imported_count), gift.imported_cents)] if gift.imported_count else []),
        ("Returned as credit by refunds", str(gift.returned_count), gift.returned_cents),
        ("Spent on payments", str(gift.spent_count), -gift.spent_cents),
        (f"Outstanding on {gift.end_day.isoformat()}", "", gift.end_cents),
        ("On members' balances", "", gift.end_members_cents),
        ("On codes not yet redeemed", "", gift.end_codes_cents),
    ]
    for label, count, cents in rows:
        yield writer.writerow([GIFT_CREDIT_LABEL, label, count, _cents(cents)])
    yield writer.writerow([GIFT_CREDIT_LABEL, "Stripe fee on certificates sold", "", _fee(gift.fee_cents)])


PRE_CMS_LABEL = "Drupal / pre-CMS"
PRE_CMS_LINE_HEADERS = ["Date", "Source", "Payer", "Item", "Gross", "Refunded", "Net"]


def _pre_cms_rows(result: ReconciliationResult, writer: Any) -> Iterator[str]:
    """The old class site signups (#1003) after a blank row: their lines when the result has them
    (a snapshot keeps only the subtotal), then their subtotal, which no row above includes."""
    yield writer.writerow([])
    yield writer.writerow([PRE_CMS_LABEL, "Paid on the old class site; not in any total above"])
    lines = result.pre_cms_lines
    if lines:
        yield writer.writerow(PRE_CMS_LINE_HEADERS)
        for line in lines:
            yield writer.writerow(
                [
                    _iso_day(line.date),
                    PRE_CMS_LABEL,
                    neutralise_formula(line.payer_name),
                    neutralise_formula(line.item),
                    _cents(line.gross_cents),
                    _cents(line.refunded_cents),
                    _cents(line.net_cents),
                ]
            )
    # In the recipient rows' columns: Group, Recipient, Transactions, Amount.
    yield writer.writerow(
        [f"{PRE_CMS_LABEL} subtotal", "", str(result.pre_cms_count), _cents(result.pre_cms_total_cents)]
    )


SCOPED_LINE_HEADERS = ["Date", "Source", "Payer", "Item", "Gross", "Refunded", "Net", "Your Share"]


def _cents(cents: int) -> str:
    return f"{cents / 100:.2f}"


def _scoped_line_rows(result: ReconciliationResult, writer: Any) -> Iterator[str]:
    """Scoped Reports (#1294): the Transaction Detail lines the page shows, then the viewer's share total.

    Written under the recipient rows after a blank row, so the CSV carries everything the page does:
    the lines, the lines paid earlier that fell due in these dates under their own heading, and Your
    Share, which sums the lines as the page's tile does. An old class site signup (#1003) is left out
    here: ``_pre_cms_rows`` lists it once, labelled, under its own section.
    """
    sections = [("Transactions", [line for line in result.lines if not line.pre_cms])]
    if result.due_earlier_lines:
        sections.append(("Paid Earlier, Fell Due in These Dates", result.due_earlier_lines))
    for title, lines in sections:
        yield writer.writerow([])
        yield writer.writerow([title])
        yield writer.writerow(SCOPED_LINE_HEADERS)
        for line in lines:
            yield writer.writerow(
                [
                    _iso_day(line.date),
                    line.source_label,
                    neutralise_formula(line.payer_name),
                    neutralise_formula(line.item),
                    _cents(line.gross_cents),
                    _cents(line.refunded_cents),
                    _cents(line.net_cents),
                    _cents(line.viewer_share_cents or 0),
                ]
            )
    yield writer.writerow([])
    yield writer.writerow(["Your Share", "", "", "", "", "", "", _cents(result.viewer_share_total_cents)])


def _iso_day(when: datetime | None) -> str:
    """``when`` as its Pacific day, "2026-11-05", or an empty cell."""
    return "" if when is None else timezone.localtime(when).date().isoformat()


def reconciliation_csv_text(result: ReconciliationResult) -> str:
    """The Reconciliation CSV of ``result`` as one string, for an email attachment (#1830): the export's rows."""
    return "".join(_csv_lines(result, csv.writer(_Echo())))


def stream_reconciliation_csv(
    result: ReconciliationResult, *, scoped: bool = False, search: str = ""
) -> StreamingHttpResponse:
    """Streaming CSV of the per-recipient allocation, one row per recipient.

    ``scoped`` (#1294) adds the viewer's lines and their share total (:func:`_scoped_line_rows`). With a ``search``
    (#1897) it is the recipient rows the page shows for it and nothing else, since the sections under them are
    everyone's.
    """
    from itertools import chain

    writer = csv.writer(_Echo())
    rows = _recipient_rows(result.recipients_named(search), writer) if search else _csv_lines(result, writer)
    if scoped and not search:
        rows = chain(rows, _scoped_line_rows(result, writer))
    response = StreamingHttpResponse(rows, content_type="text/csv")
    stamp = timezone.now().strftime("%Y%m%d")
    response["Content-Disposition"] = f'attachment; filename="plfog-reconciliation-{stamp}.csv"'
    return response
