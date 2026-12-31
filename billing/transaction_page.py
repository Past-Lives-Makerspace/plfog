"""One transaction's own page (#1897): who paid, where the money goes, who pays Stripe, and what happened when.

Nothing here works out a share, a fee or a payout state. The figures are the reconciliation engine's line for the row
(:func:`billing.reconciliation.transaction_line`) and its Payments row (:func:`billing.payments_panel.payment_row`), and
the dates are the ones the database holds: an event with none says so. No Stripe call is made.

Who sees what is :class:`billing.scope.PaymentsScope`'s to say, in three ways (:class:`Sight`), settled before anything is
put in words. A viewer who sees part of it gets a line and a row with the rest already taken off, so the page, its
refresh and its print sheet have nothing more to hide.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from operator import itemgetter
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone

from billing.models import (
    PAYOUT_LOOKUP_UNREACHABLE,
    Credit,
    Fine,
    FineSplit,
    GiftCertificate,
    GiftCertificateResend,
    LateCancellationFee,
    PaymentRefund,
    Payout,
    StripeFeeRecord,
    TabCharge,
    TabEntry,
    TabEntrySplit,
    TourCredit,
    TransactionAdjustment,
)
from billing.payments_panel import (
    PURCHASE,
    GIFT_UP_LABEL,
    SOURCE_LABELS,
    STATUS_LABELS,
    STRIPE_DASHBOARD,
    PaymentRow,
    detail_url,
    payment_row,
)
from billing.payouts import _SOURCE_FIELDS, PAYOUT_DELAY, LineState, PayoutBadge, producer_accounts
from billing.reconciliation import (
    PL_LABEL,
    PieceFee,
    RecipientKind,
    piece_sales,
    statement_url,
    transaction_line,
    unpaid_hold_lines,
    unpaid_holds,
)
from billing.scope import PaymentsScope
from billing.stripe_fees import FEE_READING_STARTS, UnreadFee, unread_fee
from billing.transactions_panel import TransactionRow
from classes.templatetags.classes_tags import signed_dollars as dollars
from membership.names import user_name_or_email

if TYPE_CHECKING:
    from django.http import HttpRequest

    from billing.models import PayoutAccount
    from billing.payouts import LinePayout
    from billing.reconciliation import RecipientKey, TransactionLine

#: Every kind of transaction with a page: what Payments lists, a tour or referral credit, and a purchase on a tab.
KINDS = frozenset({*SOURCE_LABELS, "tour_credit", PURCHASE})

#: A payment's status badge, by ``PaymentRow.status``.
_STATUS_TONES = {
    "paid": "ok",
    "partial": "warn",
    "refunded": "muted",
    "refund_failed": "fail",
    "charge_failed": "fail",
    "refund_pending": "warn",
}

#: What each producer kind is called beside a name, and in "none is set".
_ROLES = {
    "instructor": ("instructor", "an instructor", "instructors"),
    "orientator": ("Orientor", "an Orientor", "Orientors"),
    "manager": ("equipment manager", "an equipment manager", "equipment managers"),
    "cubby_payee": ("cubby payee", "a cubby payee", "cubby payees"),
    "artist": ("artist", "an artist", "artists"),
    "guild": ("guild", "a guild", "guilds"),
}

#: The report palette has six colours, used in order and never again (FRONTEND.md, Colour).
_SLOTS = 6

_PAYOUTS_BILL = (
    "Stripe also bills Past Lives for sending automatic payouts to banks. That bill covers everyone together, so it is "
    "not recorded here."
)

#: Who pays Stripe, to someone who sees only their own share.
NOT_YOUR_FEE = "Past Lives pays any Stripe card fee. It never comes out of your share."


class Sight(Enum):
    """How much of a transaction a viewer may see."""

    EVERYTHING = "everything"  # a holder of Financials
    THEIRS = "theirs"  # their guild's, their class's or their own: what was paid and their share
    NO_AMOUNTS = "no_amounts"  # an admin or Billing Administrator without Financials (#1892): the row, no money


@dataclass(frozen=True)
class Amount:
    """One row of Where the Money Goes, or of a statement's cards (#1897). ``value`` is money or a word for what is not
    known; ``url`` links the label, and ``slot`` keys it to its part of the split bar."""

    key: str
    label: str
    value: str
    note: str = ""
    strong: bool = False
    url: str = ""
    slot: int | None = None


@dataclass(frozen=True)
class Segment:
    """One part of the split bar."""

    slot: int
    label: str
    cents: int


class WithSplit:
    """Anything drawn under a split bar."""

    split: list[Segment]

    @property
    def split_words(self) -> str:
        """The split bar for someone who cannot see it."""
        return ", ".join(f"{part.label} {dollars(part.cents)}" for part in self.split)


@dataclass(frozen=True)
class Link:
    """A value in Records or a payout row, linked when ``url`` is set; ``external`` opens a new tab."""

    text: str
    url: str = ""
    external: bool = False


@dataclass(frozen=True)
class Fact:
    """One entry of Records."""

    key: str
    label: str
    values: list[Link]


@dataclass(frozen=True)
class PersonPaid:
    """One person's share and how it reaches them."""

    pk: int
    name: str
    share: str
    how: str
    due: str
    badge: PayoutBadge
    state: str
    why: str = ""
    notes: list[str] = field(default_factory=list)
    transfers: list[Link] = field(default_factory=list)
    url: str = ""  # their statement for the month


@dataclass(frozen=True)
class Event:
    """One line of What Happened. ``day`` is "No date" for something the database keeps no date of, "Next" for what
    comes next; ``ahead`` mutes what has not happened."""

    text: str
    when: datetime | None = None
    ahead: bool = False
    day: str = ""


@dataclass(frozen=True)
class Purchase:
    """One item a tab charge paid for."""

    item: str
    amount: str
    goes_to: list[tuple[str, str]]


@dataclass(frozen=True)
class TransactionPage(WithSplit):
    """The whole page, in words, for one viewer. The pane, its refresh and the print sheet all draw this."""

    kind: str
    pk: int
    title: str
    label: str
    date: datetime
    badges: list[PayoutBadge]
    amounts: list[Amount]
    split: list[Segment]
    notices: list[str]
    people: list[PersonPaid]
    events: list[Event]
    facts: list[Fact]
    purchases: list[Purchase]
    parent_url: str
    transaction_row: TransactionRow | None
    payment_row: PaymentRow | None
    may_refund: bool

    @property
    def number(self) -> str:
        return f"{self.label} #{self.pk}"

    @property
    def payouts_title(self) -> str:
        return f"Payout to {self.people[0].name}" if len(self.people) == 1 else "Payouts"

    @property
    def has_menu(self) -> bool:
        """True when Actions holds anything that will work."""
        return self.transaction_row is not None or self.payment_row is not None


# ---------------------------------------------------------------------------
# Which transaction, and how much of it
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Found:
    """A transaction this viewer may open, already narrowed to what they may see of it."""

    request: HttpRequest
    kind: str
    pk: int
    sight: Sight
    scope: PaymentsScope  # their Reports scope, whose shares are theirs
    row: PaymentRow | None  # None for a tour or referral credit, which is no payment
    line: TransactionLine | None  # None for a kind with no split, or with the amounts hidden
    payees: int  # how many people split the producer share, the viewer's or not
    now: datetime

    @property
    def everything(self) -> bool:
        return self.sight is Sight.EVERYTHING

    @property
    def date(self) -> datetime:
        return self.row.date if self.row is not None else cast("TransactionLine", self.line).date

    @property
    def payer(self) -> str:
        return self.row.payer_name if self.row is not None else cast("TransactionLine", self.line).payer_name

    @property
    def people(self) -> list[RecipientKey]:
        """The people paid a share: every one for a holder of Financials, else the viewer alone. A cubby's share is its
        guild's on Reports, but how it is paid is its payee's."""
        if self.line is None:
            return []
        keys = [key for key in self.line.shares if RecipientKind(key[0]).is_producer]
        return keys if self.everything else [key for key in keys if key[1] == self.scope.member_id]


def _find(request: HttpRequest, kind: str, pk: int, now: datetime) -> _Found | None:
    """The transaction as this viewer may see it, or None: a missing one and one out of scope read the same."""
    payments = PaymentsScope.for_request(request)
    reports = PaymentsScope.for_request(request, reports=True)
    row: PaymentRow | None = None
    sight = Sight.EVERYTHING if reports.everything else Sight.THEIRS
    if kind == "tour_credit":
        if not reports.restrict(kind, TourCredit.objects.filter(pk=pk)).exists():
            return None
    elif kind == PURCHASE:
        # A holder's is the charge (``charge_of``); a purchase is what a tab payment is to anyone else.
        row = None if reports.everything else payment_row("tab", pk, scope=reports)
    elif kind != "tab" or payments.everything:
        view_as = request.view_as  # type: ignore[attr-defined]
        row = payment_row(kind, pk, scope=payments, viewer_is_admin=view_as.has_actual("admin"))
    if row is None and kind != "tour_credit":
        return None
    if row is not None and row.amount_hidden:
        sight = Sight.NO_AMOUNTS
    line = None if sight is Sight.NO_AMOUNTS else _line(reports, kind, pk, now)
    people = [] if line is None else [key for key in line.shares if RecipientKind(key[0]).is_producer]
    return _Found(
        request=request,
        kind=kind,
        pk=pk,
        sight=sight,
        scope=reports,
        row=row,
        line=line if line is None or kind == PURCHASE else reports.own_line(line),
        payees=len(people),
        now=now,
    )


def _line(scope: PaymentsScope, kind: str, pk: int, now: datetime) -> TransactionLine | None:
    """The engine's line for it, None for a kind it has none for."""
    if kind in ("late_fee", "certificate"):
        return None
    if kind != PURCHASE:
        return transaction_line(kind, pk, now=now)
    charge_line = transaction_line("tab", charge_of(pk) or 0, now=now)
    return None if charge_line is None else scope.purchase_line(pk, charge_line)


def charge_of(entry_pk: int) -> int | None:
    """The tab charge that carried a purchase, which is what a holder of Financials opens."""
    return TabEntry.objects.filter(pk=entry_pk).values_list("tab_charge_id", flat=True).first()


@dataclass(frozen=True)
class _Held:
    """What is on record beside the source, for a holder of Financials; for anyone else only the refunds of the row."""

    fees: dict[str, StripeFeeRecord]
    refunds: list[PaymentRefund]
    adjustment: TransactionAdjustment | None


def _held(found: _Found, payment_ids: list[str]) -> _Held:
    refunds = sorted(found.row.refund_rows if found.row is not None else (), key=lambda refund: refund.pk)
    if not found.everything:
        return _Held({}, refunds, None)
    listed = PaymentRefund.objects.filter(pk__in=[refund.pk for refund in refunds])
    adjustments = TransactionAdjustment.objects.filter(source_kind=found.kind, source_pk=found.pk)
    fees = StripeFeeRecord.objects.by_payment_intent(payment_ids)
    return _Held(
        {payment_id: fees[payment_id] for payment_id in payment_ids if payment_id in fees},
        list(listed.select_related("initiated_by__member").order_by("pk")),
        adjustments.select_related("created_by__member").first(),
    )


# ---------------------------------------------------------------------------
# What each kind of source adds
# ---------------------------------------------------------------------------


@dataclass
class _Source:
    """What a kind of source knows that no other does. Money in it is only filled in for a viewer who may see it."""

    paid_words: str = ""  # how it was paid when the parts do not say: "by card"
    happens_at: datetime | None = None
    after: str = ""  # what ``happens_at`` is, for a share that falls due two days after it: "the class"
    on_hold: str = ""  # why the send job sends no share of it yet, or ever: "approval" or "ended" (a reservation's)
    guild: str = ""
    payment_ids: list[tuple[str, str]] = field(default_factory=list)  # (PaymentIntent, what it paid)
    own_account: bool = False  # the guild's own Stripe account took it (#1533)
    refund_id: str = ""  # a cubby's refund, kept on the payment itself
    balance_cents: int = 0  # the part of a class signup a second card charge paid (#1583)
    credits: list[Credit] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    purchases: list[Purchase] = field(default_factory=list)
    seats: int = 1  # how many class signups the card charge paid for
    piece: Any = None
    certificate: GiftCertificate | None = None
    charge: TabCharge | None = None
    fine_lines: list[FineSplit] = field(default_factory=list)


def _class_source(found: _Found) -> _Source:
    from classes.access import class_access
    from classes.models import CmsActivity, Registration

    registration = Registration.objects.select_related("class_offering__category__guild").get(pk=found.pk)
    offering = registration.class_offering
    sessions = [session.starts_at for session in offering.sessions.order_by("starts_at")]
    guild = offering.category.guild
    source = _Source(
        paid_words="by card" if registration.stripe_payment_id else "outside Stripe",
        happens_at=sessions[0] if sessions else None,
        after="the class" if _went_ahead(registration) else "the day the class was set for",
        guild=guild.name if guild is not None else "",
        payment_ids=[
            (registration.stripe_payment_id, "the first payment" if registration.balance_payment_id else ""),
            (registration.balance_payment_id, "the balance"),
        ],
    )
    if registration.is_eventbrite:
        source.paid_words = "through Eventbrite"
    source.events += _class_events(found, registration, sessions)
    opens = class_access(found.request, offering)
    class_url = reverse("classes:teach_class_detail", args=[offering.pk]) if opens is not None else ""
    source.facts.append(Fact("class", "Class", [Link(offering.title, class_url)]))
    if not found.everything:
        return source
    if registration.balance_payment_id:
        source.balance_cents = registration.balance_paid_cents
        source.events.append(
            Event(f"{found.payer} paid the balance of {dollars(registration.balance_paid_cents)} by card")
        )
    marked = CmsActivity.objects.filter(
        registration=registration, kind=CmsActivity.Kind.REGISTRATION_MARKED_PAID
    ).select_related("actor__member")
    source.events += [Event(f"Marked paid{_by(row.actor)}", row.created_at) for row in marked]
    if registration.stripe_payment_id:
        others = (
            Registration.objects.filter(stripe_payment_id=registration.stripe_payment_id, amount_paid_cents__gt=0)
            .exclude(pk=registration.pk)
            .order_by("pk")
            .select_related("class_offering")
        )
        together = [
            Link(f"{seat.class_offering.title}, class #{seat.pk}", detail_url("class", seat.pk)) for seat in others
        ]
        source.seats += len(together)
        if together:
            source.facts.append(Fact("together", "Paid in the same card charge", together))
    source.credits = _spent_on("registration", found.pk)
    return source


def _went_ahead(registration: Any) -> bool:
    """Whether the signup held its seat in a class that was on: only then can the page say its class met."""
    offering = registration.class_offering
    on = offering.status in (offering.Status.PUBLISHED, offering.Status.ARCHIVED)
    return on and registration.status == registration.Status.CONFIRMED


def _class_events(found: _Found, registration: Any, sessions: list[datetime]) -> list[Event]:
    """The class's day for a signup that went ahead, else what was cancelled and when, if the database holds when."""
    offering, status = registration.class_offering, registration.status
    if _went_ahead(registration) and sessions:
        one = len(sessions) == 1
        past, ahead = ("The class met", "The class meets") if one else ("The class started", "The class starts")
        return [_on_the_day(found, sessions[0], past, ahead)]
    events: list[Event] = []
    if offering.status == offering.Status.CANCELLED:
        events.append(Event("The class was cancelled", offering.cancelled_at))
    if status == registration.Status.CANCELLED or (
        status == registration.Status.REFUNDED and registration.cancelled_at is not None
    ):
        events.append(Event("The signup was cancelled", registration.cancelled_at))
    return events


def _on_the_day(found: _Found, day: datetime, past: str, ahead: str) -> Event:
    return Event(ahead if day > found.now else past, day)


def _orientation_event(found: _Found, booking: Any) -> Event:
    """What is true of the booking's day. Nothing records that an orientation was held, only that it was booked."""
    status, day = booking.Status, booking.slot.starts_at
    if booking.status == status.DECLINED:
        return Event("The orientation was declined", booking.declined_at)
    if booking.status == status.CANCELLED:
        return Event("The orientation was cancelled", booking.cancelled_at)
    if booking.status == status.NO_SHOW:
        return Event("The orientation was booked for this day, and the member did not come", day)
    if booking.status == status.REQUESTED:
        return _on_the_day(
            found,
            day,
            "The orientation was asked for this day, and nobody confirmed it",
            "The orientation is asked for this day, and nobody has confirmed it",
        )
    return _on_the_day(found, day, "The orientation was booked for this day", "The orientation is booked for this day")


def _orientation_source(found: _Found) -> _Source:
    from membership.models import OrientationBooking

    booking = OrientationBooking.objects.select_related("slot", "guild").get(pk=found.pk)
    row = cast(PaymentRow, found.row)
    return _Source(
        paid_words="by card" if booking.stripe_payment_id else "outside Stripe",
        happens_at=booking.slot.starts_at,
        after="the orientation" if booking.status == booking.Status.CONFIRMED else "the day it was set for",
        events=[_orientation_event(found, booking)],
        guild=booking.guild.name if booking.guild is not None else "",
        payment_ids=[(booking.stripe_payment_id, "")],
        facts=[
            Fact("booking", "Booking", [Link("Open the booking", row.booking_url)]),
            Fact("item", "Orientation page", [Link(row.item.partition(" — ")[2] or row.item, row.item_url)]),
        ],
    )


def _reservation_events(found: _Found, reservation: Any) -> list[Event]:
    """The reservation's start, for one that was on, and how it ended for one that was not."""
    status = reservation.Status
    started = _on_the_day(found, reservation.starts_at, "The reservation started", "The reservation starts")
    if reservation.kept_payment:  # a season cancelled once it had started (#1095)
        return [started, Event("The reservation was cancelled, and its payment was kept", reservation.cancelled_at)]
    if reservation.status == status.CANCELLED:
        return [Event("The reservation was cancelled", reservation.cancelled_at)]
    if reservation.status == status.DECLINED:
        return [Event("The reservation was declined", reservation.cancelled_at)]
    if reservation.status == status.PENDING_APPROVAL:
        return [
            _on_the_day(
                found,
                reservation.starts_at,
                "The reservation was asked for this day, and nobody approved it",
                "The reservation is asked for this day, and nobody has approved it",
            )
        ]
    return [started]


def _reservation_hold(reservation: Any) -> str:
    """Why the send job sends no share of it (``billing.payouts._refresh_amount``); "" when it does."""
    if reservation.status == reservation.Status.PENDING_APPROVAL:
        return "approval"
    on = reservation.status == reservation.Status.CONFIRMED or reservation.kept_payment
    return "" if on else "ended"


def _reservation_source(found: _Found) -> _Source:
    from membership.models import EquipmentReservation

    reservation = EquipmentReservation.objects.select_related("equipment__guild").get(pk=found.pk)
    equipment = reservation.equipment
    row = cast(PaymentRow, found.row)
    return _Source(
        paid_words="by card" if reservation.stripe_payment_id else "outside Stripe",
        happens_at=reservation.starts_at,
        after="the day it was set for" if _reservation_hold(reservation) else "the reservation",
        on_hold=_reservation_hold(reservation),
        events=_reservation_events(found, reservation),
        guild=equipment.guild.name if equipment.guild is not None else "",
        payment_ids=[(reservation.stripe_payment_id, "")],
        facts=[Fact("item", "Equipment", [Link(equipment.name, row.item_url)])],
        credits=_spent_on("reservation", found.pk) if found.everything else [],
    )


def _cubby_source(found: _Found) -> _Source:
    from membership.models import CubbyPayment

    payment = CubbyPayment.objects.select_related("rental__cubby__unit__guild").get(pk=found.pk)
    guild = payment.rental.cubby.unit.guild
    row = cast(PaymentRow, found.row)
    source = _Source(
        paid_words="by card",
        guild=guild.name,
        payment_ids=[(payment.stripe_payment_intent_id, "")],
        own_account=payment.rental.stripe_account_id is not None,
        facts=[Fact("item", "Cubby", [Link(f"{payment.rental.cubby.label}, {guild.name}", row.item_url)])],
    )
    if payment.period_start is not None and payment.period_end is not None:
        paid_for = f"{_long_day(payment.period_start)} to {_long_day(payment.period_end)}"
        source.facts.append(Fact("period", "Rent for", [Link(paid_for)]))
    if payment.refunded_cents:
        amount = "" if found.sight is Sight.NO_AMOUNTS else f", {dollars(payment.refunded_cents)}"
        source.events.append(Event(f"The rent was refunded{amount}"))
        source.refund_id = payment.stripe_refund_id
    return source


def _piece_source(found: _Found) -> _Source:
    sale = piece_sales().get(pk=found.pk)
    row = cast(PaymentRow, found.row)
    return _Source(
        paid_words="by card",
        payment_ids=[(sale.stripe_payment_intent_id, "")],
        facts=[Fact("item", "Piece", [Link(sale.piece.title, row.item_url, external=True)])],
        credits=_spent_on("sale", found.pk) if found.everything else [],
        piece=sale,
    )


def _late_fee_source(found: _Found) -> _Source:
    fee = LateCancellationFee.objects.select_related(
        "reservation__equipment",
        "orientation_booking__slot",
        "orientation_booking__orientation_type__guild",
        "orientation_booking__orientation_type__equipment",
    ).get(pk=found.pk)
    row = cast(PaymentRow, found.row)
    source = _Source(
        paid_words="by card" if fee.stripe_payment_id else "outside Stripe",
        payment_ids=[(fee.stripe_payment_id, "")],
        facts=[Fact("item", "Cancelled", [Link(fee.item_label, row.item_url)])],
        events=[Event("The late cancel made this fee", fee.created_at)],
    )
    if fee.orientation_booking_id is not None:
        booking = reverse("hub_orientation_respond", args=[fee.orientation_booking_id])
        source.facts.append(Fact("booking", "Booking", [Link("Open the booking", booking)]))
    return source


def _fine_source(found: _Found) -> _Source:
    """A paid fine (#1676). What came before its payment is told only to someone who may open the fine itself."""
    fine = Fine.objects.select_related("decided_by").get(pk=found.pk)
    row = cast(PaymentRow, found.row)
    source = _Source(paid_words="by card", payment_ids=[(fine.stripe_payment_id, "")])
    if found.sight is not Sight.NO_AMOUNTS:
        source.fine_lines = list(fine.splits.all())
    if not row.item_url:
        return source
    source.facts.append(Fact("item", "Fine", [Link("Open the fine", row.item_url)]))
    source.events += [Event("The notice went out", fine.sent_at), Event("The invoice went out", fine.invoiced_at)]
    if fine.contested_at is not None:
        source.events.append(Event("The member contested it", fine.contested_at))
    if fine.decided_by is not None:
        by = f" by {fine.decided_by.finance_name}" if found.everything else ""
        source.events.append(Event(f"The fine was {fine.get_decision_display().lower()}{by}", fine.decided_at))
    return source


def _certificate_source(found: _Found) -> _Source:
    certificate = GiftCertificate.objects.get(pk=found.pk)
    source = _Source(
        paid_words=f"on {GIFT_UP_LABEL}" if certificate.is_imported else "by card",
        payment_ids=[(certificate.stripe_payment_id, "")],
        facts=[Fact("recipient", "For", [Link(certificate.recipient_name)])],
        certificate=certificate,
    )
    if certificate.frozen_at is not None:
        source.events.append(Event("The payment went back, so the certificate was frozen", when=certificate.frozen_at))
    source.events += [
        Event(_resend_words(resend), resend.created_at)
        for resend in certificate.resends.select_related("sent_by__member")
    ]
    if not found.everything:
        return source
    if certificate.reversed_cents and certificate.frozen_at is None:
        source.events.append(Event(f"{dollars(certificate.reversed_cents)} was refunded in Stripe"))
    source.credits = list(certificate.credits.select_related("member").order_by("created_at", "pk"))
    held = set(unpaid_hold_lines([certificate.pk]).values_list("pk", flat=True))
    spent: dict[str, Link] = {}
    for credit in source.credits:
        where = _spent_where(credit)
        if where is not None and credit.pk in held:
            words = f"{dollars(-credit.amount)} held for {where.text}, whose checkout is not paid yet"
            source.events.append(Event(words, credit.created_at))
            continue
        if where is not None:
            spent.setdefault(where.url, where)
        if credit.kind == Credit.Kind.REDEEMED and credit.member is not None:
            source.events.append(Event(f"{credit.member.finance_name} redeemed the code", credit.created_at))
        elif credit.kind == Credit.Kind.SPENT and where is not None:
            source.events.append(Event(f"{dollars(-credit.amount)} spent on {where.text}", credit.created_at))
        elif credit.kind == Credit.Kind.RESTORED and where is not None:
            source.events.append(Event(f"{dollars(credit.amount)} came back from {where.text}", credit.created_at))
    source.facts.append(Fact("spent", "Spent on", list(spent.values()) or [Link("Nothing yet")]))
    return source


def _resend_words(resend: GiftCertificateResend) -> str:
    """What became of one Resend Email (#1932): sent only when the email service took it."""
    outcomes = GiftCertificateResend.Outcome
    asked = f"Resend Email was pressed{_by(resend.sent_by)} for {resend.sent_to}"
    return {
        outcomes.SENT: f"The email was sent again to {resend.sent_to}{_by(resend.sent_by)}",
        outcomes.WAITING: f"{asked}. The email has not gone out yet",
        outcomes.REFUSED: f"{asked}. The email was not sent: the email service refused it",
        outcomes.NOTHING_LEFT: f"{asked}. The email was not sent: the code was used or stopped working first",
        outcomes.CORRECTED: f"{asked}. The email was not sent: the address was corrected first",
    }[outcomes(resend.outcome)]


def _tab_source(found: _Found) -> _Source:
    """A tab charge, or the one purchase on it a scoped viewer sees."""
    if found.kind == PURCHASE:
        return _Source(paid_words="on their tab")
    charge = TabCharge.objects.get(pk=found.pk)
    source = _Source(paid_words="by card", charge=charge)
    if found.sight is Sight.NO_AMOUNTS:
        return source
    failed = charge.status != TabCharge.Status.SUCCEEDED
    if failed and charge.gave_up_at is not None:
        source.events.append(Event("The portal stopped trying and locked the tab", charge.gave_up_at))
    elif failed and charge.next_retry_at is not None:
        ahead = charge.next_retry_at > found.now
        source.events.append(
            Event("The portal tries the card again", charge.next_retry_at if ahead else None, ahead=True, day="Next")
        )
    if not found.everything:
        return source
    source.payment_ids = [(charge.stripe_payment_intent_id, "")]
    entries = charge.entries.filter(voided_at__isnull=True).prefetch_related("splits__guild").order_by("pk")
    source.purchases = [_purchase(entry) for entry in entries]
    source.credits = _spent_on("tab_charge", found.pk)
    if failed:
        reason = charge.failure_reason or "Stripe gave no reason."
        source.facts.append(Fact("failure", "Why it failed", [Link(reason)]))
        tried = {0: "Not yet", 1: "Once"}.get(charge.retry_count, f"{charge.retry_count} times")
        source.facts.append(Fact("retries", "Tried again", [Link(tried)]))
    return source


def _purchase(entry: TabEntry) -> Purchase:
    goes_to = [
        (
            PL_LABEL if split.recipient_type == TabEntrySplit.RecipientType.ADMIN else cast(Any, split.guild).name,
            f"${split.amount:,.2f}",
        )
        for split in entry.splits.all()
    ]
    return Purchase(entry.description, f"${entry.amount:,.2f}", goes_to)


def _tour_credit_source(found: _Found) -> _Source:
    credit = TourCredit.objects.select_related("new_member", "tour").get(pk=found.pk)
    member = credit.new_member
    is_admin = found.request.view_as.has_actual("admin")  # type: ignore[attr-defined]
    named = Link(
        member.finance_name if found.everything else member.short_name,
        reverse("hub_admin_member_edit", args=[member.pk]) if found.everything and is_admin else "",
    )
    source = _Source(after="the credit was recorded", facts=[Fact("member", "New member", [named])])
    if credit.tour is not None:
        source.facts.append(Fact("tour", "Tour", [Link(f"Taken {_long_day(credit.tour.starts_at)}")]))
    if found.everything:
        source.facts.append(Fact("matched", "Matched by", [Link(credit.get_matched_by_display())]))
        if credit.origin != TourCredit.Origin.JOINED:
            source.facts.append(Fact("origin", "Recorded by", [Link(credit.get_origin_display())]))
    return source


_SOURCES: dict[str, Callable[[_Found], _Source]] = {
    "class": _class_source,
    "orientation": _orientation_source,
    "reservation": _reservation_source,
    "cubby": _cubby_source,
    "piece": _piece_source,
    "late_fee": _late_fee_source,
    "fine": _fine_source,
    "certificate": _certificate_source,
    "tab": _tab_source,
    PURCHASE: _tab_source,
    "tour_credit": _tour_credit_source,
}


def _spent_on(field_name: str, pk: int) -> list[Credit]:
    """The dollar credit lines of one payment: what it spent, and what refunds gave back."""
    lines = Credit.objects.filter(**{field_name: pk}, unit=Credit.Unit.DOLLARS)
    return list(lines.order_by("created_at", "pk"))


def _spent_where(credit: Credit) -> Link | None:
    """The payment a gift certificate's credit line went to, linked to its page."""
    for kind, pk in (
        ("class", credit.registration_id),
        ("reservation", credit.reservation_id),
        ("tab", credit.tab_charge_id),
        ("piece", credit.sale_id),
    ):
        if pk is not None:
            return Link(f"{SOURCE_LABELS[kind].lower()} #{pk}", detail_url(kind, pk))
    return None


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------


def _by(user: Any) -> str:
    """ " by Riley Moss", or "" when nobody is on record."""
    return "" if user is None else f" by {user_name_or_email(user)}"


def _sentence(words: str) -> str:
    """``words`` with its first letter a capital and the rest, names included, as they are."""
    return words[:1].upper() + words[1:]


def _long_day(when: datetime) -> str:
    local = timezone.localtime(when)
    return f"{local:%B} {local.day}, {local.year}"


def _percent(value: Decimal) -> str:
    return f"{value.normalize():f}%"


def _paid_parts(found: _Found, source: _Source) -> list[tuple[int, str]]:
    """How it was paid, as (cents, "by card"), one part or several."""
    row = cast(PaymentRow, found.row)
    gross, credit = cast(int, row.amount_cents), row.credit_cents or 0
    hand = 0 if found.line is None else found.line.hand_cents
    parts = [(gross - credit - hand, source.paid_words), (credit, "with credit"), (hand, "by hand")]
    return [(cents, words) for cents, words in parts if cents] or [(gross, source.paid_words)]


# ---------------------------------------------------------------------------
# Where the Money Goes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Fee:
    """Stripe's card fee on this payment: what it was, or why the page cannot say."""

    cents: int | None
    value: str
    note: str


def _stripe_fee(found: _Found, source: _Source, records: dict[str, StripeFeeRecord]) -> _Fee:
    """What Stripe kept, from the fee the engine attached to the line, else from the payment's own fee record."""
    ids = [payment_id for payment_id, _paid in source.payment_ids if payment_id]
    line = found.line
    if not ids:
        elsewhere = any(words == source.paid_words for _cents, words in _paid_parts(found, source))
        why = "Stripe did not take this payment" if elsewhere else "No card was charged"
        return _Fee(0, "None", f"{why}, so there is no Stripe fee")
    cents = records[ids[0]].fee_after_refunds_cents if line is None and ids[0] in records else None
    if line is not None:
        cents = line.stripe_fee_cents
    if cents is not None:
        return _Fee(cents, dollars(-cents), ". ".join(filter(None, _fee_notes(found, source, records))))
    unread = unread_fee(found.date, records.values())
    why = {
        UnreadFee.NOT_FOUND: "Neither of Past Lives' Stripe accounts has this payment",
        UnreadFee.TOO_OLD: f"Fees are read for payments from {_long_day(FEE_READING_STARTS)} on",
        UnreadFee.WAITING: "The portal reads Stripe's fees once a day",
    }[unread]
    if source.piece is not None:  # the fixed fee stands in for it
        estimate = "An estimate until Stripe's fee is read" if not unread.never else f"An estimate. {why}"
        return _Fee(None, unread.value, estimate)
    return _Fee(None, unread.value, f"Paid by Past Lives. {why}")


def _fee_notes(found: _Found, source: _Source, records: dict[str, StripeFeeRecord]) -> list[str]:
    line = found.line
    split = line is not None and not line.omitted and not line.pre_cms
    refunded = line.refunded_cents if line is not None else cast(PaymentRow, found.row).refunded_cents
    return [
        "" if source.piece is not None else "Paid by Past Lives" + (", out of its part" if split else ""),
        "It is this signup's part of the fee on one card charge" if source.seats > 1 else "",
        # Another signup's refund on the same card charge is that signup's to tell.
        _fee_after_refund(source, records) if refunded else "",
    ]


def _fee_after_refund(source: _Source, records: dict[str, StripeFeeRecord]) -> str:
    """What a refund did to the fee, from the refund fee Stripe reported; "" when nothing was refunded."""
    if not any(record.refunded_cents for record in records.values()):
        return ""
    change = sum(record.refund_fee_cents for record in records.values())
    whole = " on the whole card charge" if source.seats > 1 else ""
    if change < 0:
        return f"Stripe gave {dollars(-change)} of its fee back with the refund{whole}"
    if change > 0:
        return f"The refund cost {dollars(change)} more{whole}"
    return "Stripe kept its whole fee when the money went back"


def _paid_amounts(found: _Found, source: _Source) -> list[Amount]:
    """What was paid, and what went back."""
    row = cast(PaymentRow, found.row)
    parts = _paid_parts(found, source)
    label, note = f"{found.payer} paid {parts[0][1]}", ""
    if len(parts) > 1:
        label, note = f"{found.payer} paid", " and ".join(f"{dollars(cents)} {words}" for cents, words in parts)
    amounts = [Amount("paid", label, dollars(row.amount_cents), note)]
    refunded = found.line.refunded_cents if found.line is not None else row.refunded_cents
    if refunded:
        amounts.append(Amount("refunded", "Refunded", dollars(-refunded)))
    return amounts


def _share_notes(found: _Found, source: _Source) -> dict[RecipientKey, str]:
    """Why each share is what it is: its percent, and of what."""
    line = cast("TransactionLine", found.line)
    if found.kind in ("tab", PURCHASE):
        return {
            key: f"{_part_of(cents, line.net_cents)} of {dollars(line.net_cents)}" for key, cents in line.shares.items()
        }
    if found.kind == "fine":
        return _fine_notes(line, source)
    if line.gross_cents == line.refunded_cents:
        return dict.fromkeys(line.shares, "Nothing is left to share after the refund")
    base = "what is left after the card fee" if source.piece is not None else dollars(line.net_cents)
    if source.piece is None and line.refunded_cents:
        base += " left after the refund"
    notes: dict[RecipientKey, str] = {}
    weights = (
        {} if source.piece is None else {row.member_id: row.share_percent for row in source.piece.artist_shares.all()}
    )
    for key in line.shares:
        if key[0] == RecipientKind.PL.value:
            notes[key] = _past_lives_note(line, base)
        elif RecipientKind(key[0]).is_producer and found.payees > 1 and not found.everything:
            # The whole percent beside their own share would tell them everyone else's.
            notes[key] = f"Your part of the {_ROLES[key[0]][2]}' share"
        elif RecipientKind(key[0]).is_producer and found.payees > 1:
            everyone = f"the {_ROLES[key[0]][2]}' {_percent(line.percents[key[0]])} of {base}"
            notes[key] = f"{weights[key[1]]}% of {everyone}" if weights else f"An even part of {everyone}"
        else:
            notes[key] = f"{_percent(line.percents[key[0]])} of {base}"
    return notes


def _fine_notes(line: TransactionLine, source: _Source) -> dict[RecipientKey, str]:
    """What each share of a fine is for, as its own split lines name it, and how much of the fine that is, or that it was
    already paid and is kept."""
    named: dict[RecipientKey, list[str]] = {}
    for split in source.fine_lines:
        key: RecipientKey = (RecipientKind.PL.value, None)
        if split.member_id is not None:
            key = (RecipientKind.FINE_PAYEE.value, split.member_id)
        elif split.guild_id is not None:
            key = (RecipientKind.GUILD.value, split.guild_id)
        named.setdefault(key, []).append(split.label)
    whole = line.net_cents - line.held_cents
    gone = line.gross_cents == line.refunded_cents
    nothing = "Nothing is left to share after the refund" if gone else "Nothing of the fine stands"
    covered = sum(line.covered.values())
    notes: dict[RecipientKey, str] = {}
    for key, cents in line.shares.items():
        is_past_lives = key[0] == RecipientKind.PL.value
        mine = cents - line.held_cents + covered if is_past_lives else cents
        part = f"{_part_of(mine, whole)} of {dollars(whole)}" if whole else nothing
        if key in line.covered:
            part = "Already paid and kept"
        if line.held_cents and is_past_lives:
            part += f", and {dollars(line.held_cents)} held for {line.payer_name}"
        if covered and is_past_lives:
            part += f". Less {dollars(covered)} it covered, already paid out"
        notes[key] = ". ".join(filter(None, [", ".join(named.get(key, [])), part]))
    return notes


def _part_of(cents: int, whole: int) -> str:
    return _percent(Decimal(round(cents * 1000 / whole)) / 10) if whole else "0%"


def _past_lives_note(line: TransactionLine, base: str) -> str:
    percent, why = past_lives_percent(line)
    return ". ".join(filter(None, [f"{percent} of {base}", why]))


def past_lives_percent(line: TransactionLine) -> tuple[str, str]:
    """Past Lives' percent of a split line, and why when it took one because nobody is set to be paid it."""
    held = {key[0] for key in line.shares}
    unset = [role for role in line.percents if role not in held and role != "pl" and line.percents[role]]
    percent = _percent(line.percents["pl"] + sum(line.percents[role] for role in unset))
    if not unset:
        return percent, ""
    extra = " and ".join(f"{_percent(line.percents[role])} for {_ROLES[role][1]}" for role in unset)
    return percent, f"That is its own {_percent(line.percents['pl'])} and the {extra}, because none is set"


def _share_amount(found: _Found, source: _Source, key: RecipientKey, note: str) -> Amount:
    cents = cast("TransactionLine", found.line).shares[key]
    return Amount("share", _share_label(found, source, key), dollars(cents), note, url=_statement_url(found, key))


def _share_label(found: _Found, source: _Source, key: RecipientKey) -> str:
    """Whose share it is. A guild's cubby share is the guild's to a lead, whoever it is paid to."""
    line = cast("TransactionLine", found.line)
    kind = key[0]
    if kind in (RecipientKind.PL.value, RecipientKind.GUILD.value, RecipientKind.FINE_PAYEE.value):
        return line.labels[key]
    if kind == RecipientKind.CUBBY_PAYEE.value and key not in found.people:
        return source.guild
    return f"{line.labels[key]}, {_ROLES[kind][0]}"


def _statement_url(found: _Found, key: RecipientKey) -> str:
    """The statement of the recipient of a share for the transaction's month (#1897), "" for one not the viewer's."""
    if not found.scope.opens_statement(key):
        return ""
    return f"{statement_url(key)}?{urlencode({'month': _month(found)})}"


def _month(found: _Found) -> str:
    return f"{timezone.localtime(found.date):%Y-%m}"


def _ordered(shares: dict[RecipientKey, int]) -> list[RecipientKey]:
    """People, then guilds, then Past Lives."""
    order = {RecipientKind.GUILD.value: 1, RecipientKind.PL.value: 2}
    return sorted(shares, key=lambda key: order.get(key[0], 0))


@dataclass(frozen=True)
class _Money:
    amounts: list[Amount]
    split: list[Segment] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


def _money(found: _Found, source: _Source, records: dict[str, StripeFeeRecord]) -> _Money:
    """Where the Money Goes, for this viewer."""
    if found.sight is Sight.NO_AMOUNTS:
        return _Money([], notices=["Amounts are hidden. They need the Financials permission."])
    if found.kind == "tour_credit":
        return _credit_money(found)
    if cast(PaymentRow, found.row).status == "charge_failed":
        return _failed_money(found, source)
    if found.sight is Sight.THEIRS:
        return _their_money(found, source)
    if found.line is None:
        return _unsplit_money(found, source, records)
    return _whole_money(found, source, records)


def _credit_money(found: _Found) -> _Money:
    line = cast("TransactionLine", found.line)
    (key, cents), *_rest = line.shares.items()
    label = f"{line.labels[key]}, {line.item.partition(':')[0].lower()}"
    why = "Nobody made a payment for this. Past Lives pays it, so there is no Stripe card fee."
    state = line.payouts.get(key)
    if state is not None and state.paid_by_credit:
        why += " It was taken as credit on a membership, so no money left Past Lives."
    return _Money(
        [
            Amount(
                "share",
                label,
                dollars(cents),
                f"A fixed {dollars(cents)} for each new member",
                url=_statement_url(found, key),
            ),
            Amount("keeps", "Cost to Past Lives", dollars(cents), strong=True),
        ],
        notices=[why],
    )


def _failed_money(found: _Found, source: _Source) -> _Money:
    """A tab charge whose card did not go through."""
    row = cast(PaymentRow, found.row)
    amounts = [
        Amount("due", f"{found.payer} owes", dollars(row.amount_cents)),
        Amount("collected", "Collected", dollars(0), "The card did not go through", strong=True),
    ]
    notices = ["Nothing is split and Stripe takes no fee until the card goes through."]
    if row.credit_cents:
        notices.append(f"{dollars(row.credit_cents)} of credit is set aside for it, so the card pays the rest.")
    return _Money(amounts, notices=notices)


def _their_money(found: _Found, source: _Source) -> _Money:
    """What was paid, and the viewer's own share."""
    amounts = _paid_amounts(found, source)
    line = found.line
    if line is None:
        why = (
            "A late fee is not split, so there is no share of it. Past Lives keeps it."
            if found.kind == "late_fee"
            else "This went to the guild's own Stripe account, so Past Lives holds none of it."
        )
        return _Money(amounts, notices=[why])
    if line.omitted or line.pre_cms:
        why = "The old class site took it" if line.pre_cms else "It is left out of Reports"
        return _Money([*amounts, Amount("yours", "Your share", "None", f"{why}, so no share is worked out")])
    notes = _share_notes(found, source)
    amounts += [_share_amount(found, source, key, notes[key]) for key in _ordered(line.shares)]
    note = "" if line.shares else "None of this payment is yours"
    amounts.append(Amount("yours", "Your share", dollars(line.viewer_share_cents), note, strong=True))
    return _Money(amounts, notices=[NOT_YOUR_FEE])


def _unsplit_money(found: _Found, source: _Source, records: dict[str, StripeFeeRecord]) -> _Money:
    """A payment that is not split: a late fee, a gift certificate, or rent on a guild's own Stripe account."""
    amounts = _paid_amounts(found, source)
    if source.own_account:
        why = f"This went to {source.guild}'s own Stripe account. Past Lives holds none of it and pays no fee on it."
        return _Money(amounts, notices=[why])
    row = cast(PaymentRow, found.row)
    fee = _stripe_fee(found, source, records)
    if not row.imported:
        amounts.append(_fee_amount(fee))
    if source.certificate is not None:
        # What a checkout not yet paid holds is still to spend, as its Unredeemed badge says (#1932).
        held = unpaid_holds([source.certificate.pk])
        unspent = Credit.objects.certificate_balance(source.certificate, held=held)
        amounts.append(Amount("unspent", "Still to spend", dollars(unspent), strong=True))
        why = (
            "A gift certificate is not split when it is sold. Guilds and people are paid their shares from it when the "
            "code is spent, by whatever it is spent on."
        )
        if row.imported:
            bought = f"It was bought on {GIFT_UP_LABEL}, so it is not in Collected and has no Stripe payment here."
            return _Money(amounts, notices=[bought, why])
        return _Money(amounts, notices=[why, *_who_pays(found, fee)])
    amounts.append(_keeps(cast(int, row.amount_cents) - row.refunded_cents, fee))
    why = "A late fee is not split. Past Lives keeps it, and it is not in Reconciliation."
    return _Money(amounts, notices=[why, *_who_pays(found, fee)])


def _fee_amount(fee: _Fee) -> Amount:
    return Amount("fee", "Stripe's card fee", fee.value, fee.note)


def _keeps(cents: int, fee: _Fee) -> Amount:
    """What Past Lives is left with once it paid Stripe; short of the fee while that is not known."""
    if fee.cents is None:
        return Amount("keeps", "Past Lives keeps", dollars(cents), "Before Stripe's fee", strong=True)
    return Amount("keeps", "Past Lives keeps", dollars(cents - fee.cents), strong=True)


def _kept_amounts(line: TransactionLine) -> list[Amount]:
    """What each payee holds above their share, which Past Lives covered: paid before a refund or a new split."""
    why = " after the refund" if line.refunded_cents and not line.omitted else ""
    return [
        Amount("kept", f"Kept by {line.labels[key]}{why}, covered by Past Lives", dollars(-cents))
        for key, cents in line.paid_over.items()
    ]


def _whole_money(found: _Found, source: _Source, records: dict[str, StripeFeeRecord]) -> _Money:
    """Every share of a split payment, what Stripe took, and what Past Lives is left with."""
    line = cast("TransactionLine", found.line)
    amounts = _paid_amounts(found, source)
    fee = _stripe_fee(found, source, records)
    if line.omitted or line.pre_cms:
        why = (
            "The old class site took it, so it is in no total and nobody is owed a share"
            if line.pre_cms
            else "It is left out of Reconciliation, so nobody is owed a share"
        )
        not_split = Amount("not_split", "Not split", dollars(line.net_cents), why, strong=True)
        amounts += [not_split, _fee_amount(fee), *_kept_amounts(line)]
        if line.paid_over:
            amounts.append(_keeps(line.net_cents - sum(line.paid_over.values()), fee))
        return _Money(amounts, notices=_who_pays(found, fee))
    if source.piece is not None:
        return _piece_money(found, source, amounts, fee)
    notes = _share_notes(found, source)
    keys = _ordered(line.shares)
    amounts += [_share_amount(found, source, key, notes[key]) for key in keys]
    past_lives = next((line.shares[key] for key in keys if key[0] == RecipientKind.PL.value), 0)
    amounts += [_fee_amount(fee), *_kept_amounts(line)]
    if line.held_cents:
        why = "Past Lives holds it until its refund goes through"
        amounts.append(Amount("held", f"Goes back to {found.payer}", dollars(-line.held_cents), why))
    amounts.append(_keeps(past_lives - sum(line.paid_over.values()) - line.held_cents, fee))
    return _Money(amounts, _segments(line, keys), _who_pays(found, fee))


def _piece_money(found: _Found, source: _Source, amounts: list[Amount], fee: _Fee) -> _Money:
    """A piece sale (#1484): the one split that takes a card fee off first."""
    line = cast("TransactionLine", found.line)
    sale = source.piece
    taken = PieceFee.of(sale, sale.split(sale.refunded_cents).fee_cents)
    # What a refund added to or took off the fee since: Past Lives' alone, as in the month's Past Lives keeps.
    since = 0 if fee.cents is None else fee.cents - taken.taken_cents
    first = Amount(
        "fee",
        "Stripe's card fee",
        dollars(-taken.taken_cents - since),
        fee.note,
    )
    notes = _share_notes(found, source)
    keys = _ordered(line.shares)
    shares = [_share_amount(found, source, key, notes[key]) for key in keys if key[0] != RecipientKind.PL.value]
    (past_lives,) = (key for key in keys if key[0] == RecipientKind.PL.value)
    left = line.shares[past_lives] - sum(line.paid_over.values()) - since
    # Its percent is said only when that is what it kept: a fee above the fixed one or a kept share comes off it.
    note = notes[past_lives] if left == sale.split(sale.refunded_cents).past_lives_cents else ""
    keeps = Amount("keeps", "Past Lives keeps", dollars(left), note, strong=True)
    why = (
        f"A piece sale takes a fixed card fee off before the split: 2.9% plus 30 cents, {dollars(taken.fixed_cents)} "
        "here. So the artists and Past Lives each pay their part of it."
    )
    notices = [why]
    if taken.difference:
        notices.append(f"{_sentence(taken.difference)}.")
    return _Money(
        [*amounts, first, *shares, *_kept_amounts(line), keeps], _segments(line, keys), [*notices, _PAYOUTS_BILL]
    )


def _who_pays(found: _Found, fee: _Fee) -> list[str]:
    """Who pays Stripe, in words."""
    if fee.cents == 0 and fee.value == "None":
        return []
    line = found.line
    if line is None or line.omitted or line.pre_cms:
        return ["Past Lives pays Stripe's card fee."]
    said = "Past Lives pays Stripe's card fee out of its own part. Every other share is worked out before the fee."
    return [said, _PAYOUTS_BILL] if found.payees and found.kind in _SOURCE_FIELDS else [said]


def _segments(line: TransactionLine, keys: list[RecipientKey]) -> list[Segment]:
    """The split bar's parts, none when there is nothing to compare. The sixth colour stands for all the rest."""
    parts = [(line.labels[key], line.shares[key]) for key in keys if line.shares[key] > 0]
    if len(parts) < 2:
        return []
    if len(parts) > _SLOTS:
        parts = [*parts[: _SLOTS - 1], ("Everyone else", sum(cents for _label, cents in parts[_SLOTS - 1 :]))]
    return [Segment(slot, label, cents) for slot, (label, cents) in enumerate(parts, start=1)]


# ---------------------------------------------------------------------------
# Payouts
# ---------------------------------------------------------------------------


def _payouts(found: _Found) -> dict[int, Payout]:
    """The recorded payouts this viewer may read, by payee: all of them, or their own."""
    if found.kind not in _SOURCE_FIELDS or found.sight is Sight.NO_AMOUNTS:
        return {}
    rows = Payout.objects.filter(**{_SOURCE_FIELDS[found.kind]: found.pk})
    if not found.everything:
        rows = rows.filter(payee_id__in=[pk for _kind, pk in found.people if pk is not None])
    rows = rows.select_related("payee", "paid_by_hand_by__member", "stripe_chosen_by__member")
    return {row.payee_id: row for row in rows.prefetch_related("credit_transfers", "reversals").order_by("pk")}


_SENT = (Payout.Status.SENT, Payout.Status.TAKEN_BACK)

#: What a payee reads of a transfer that has not gone through: why is Past Lives' to sort out.
_ON_ITS_WAY = PayoutBadge("On its way through Stripe", "muted")


def _people(found: _Found, source: _Source, payouts: dict[int, Payout]) -> list[PersonPaid]:
    """One row for each person with a share. A line that counts nothing owes nobody, so it lists only what was paid."""
    line = found.line
    if line is None or line.pre_cms:
        return []
    people: list[PersonPaid] = []
    accounts = producer_accounts(payouts) if found.everything else {}
    for key in found.people:
        payout = payouts.get(cast(int, key[1]))
        paid = payout is not None and (payout.status in _SENT or payout.is_paid_by_hand)
        if line.omitted and not paid:
            continue
        people.append(_person(found, source, line, key, payout, accounts))
    return people


def _still_due(found: _Found, source: _Source) -> dict[RecipientKey, LinePayout]:
    """The states whose day, and what follows it, are worth telling: a share with nothing left in it is due nobody, and
    one the send job holds falls due only when that ends."""
    line = found.line
    if line is None or line.pre_cms or found.kind not in _SOURCE_FIELDS:
        return {}
    return {
        key: state
        for key in found.people
        if (state := line.payouts.get(key)) is not None and line.shares[key] > 0 and not _held_words(source, state)
    }


def _held_words(source: _Source, state: LinePayout) -> str:
    """What a reservation's share waits for, said in place of its day and its next step; "" when it waits for nothing."""
    if source.on_hold == "approval" and (state.owed or state.not_due or state.state == LineState.SENDING):
        return "The share waits until the reservation is approved"
    if source.on_hold == "ended" and state.state in (
        LineState.SENDING,
        LineState.STRIPE_NOT_DUE,
        LineState.RETRYING,
    ):
        return "Stripe sends nothing more for a reservation that did not go ahead"
    return ""


def _person(
    found: _Found,
    source: _Source,
    line: TransactionLine,
    key: RecipientKey,
    payout: Payout | None,
    accounts: dict[int, PayoutAccount],
) -> PersonPaid:
    state = line.payouts.get(key)
    badge = _badge(state, payout)
    reads = "" if state is None else state.state.value
    if not found.everything and state is not None and state.state in (LineState.RETRYING, LineState.UNCONFIRMED):
        badge, reads = _ON_ITS_WAY, LineState.SENDING.value
    notes: list[str] = []
    if payout is not None and (payout.status in _SENT or payout.is_paid_by_hand):
        if payout.amount_cents != line.shares[key]:
            notes.append(f"{dollars(payout.amount_cents)} was {'paid' if payout.is_paid_by_hand else 'sent'}")
    elif payout is not None and payout.landed_parts():
        known = line.paid_out.get(key)  # absent when a part that landed has no amount on record
        notes.append("Part of it was sent" if known is None else f"{dollars(known)} of it was sent")
    if key in line.covered:
        notes.append(f"Already paid and kept. Past Lives covered {dollars(line.covered[key])} of it")
    if payout is not None and payout.reversed_cents:
        notes.append(f"{dollars(payout.reversed_cents)} was taken back after a refund")
    if found.everything and payout is not None and payout.failure_reason and payout.status not in _SENT:
        lookup = payout.failure_reason == PAYOUT_LOOKUP_UNREACHABLE  # the portal's own words, not Stripe's
        notes.append(payout.failure_reason if lookup else f"Stripe said: {payout.failure_reason}")
    still_due = _still_due(found, source).get(key)
    waiting = source.on_hold == "approval" and state is not None and bool(_held_words(source, state))
    nothing = "Waiting for approval" if waiting else "Nothing due"
    due = None if still_due is None else still_due.due_at
    waits = still_due is not None and (still_due.owed or still_due.not_due)
    return PersonPaid(
        pk=cast(int, key[1]),
        name=line.labels[key],
        share=dollars(line.shares[key]),
        how=_how(found, state, payout),
        due=_short_day(due, found.now) if due is not None else "No date yet" if waits else nothing,
        badge=badge,
        state=reads,
        why=_why(found, line, payout, accounts),
        notes=notes,
        transfers=_transfers(payout) if found.everything and payout is not None else [],
        url=_statement_url(found, key),
    )


def _badge(state: LinePayout | None, payout: Payout | None) -> PayoutBadge:
    """The engine's badge; with no state on the line, what the recorded row says was done."""
    if state is not None:
        return state.badge
    if payout is not None and payout.status in _SENT:
        return PayoutBadge("Sent through Stripe", "muted")
    if payout is not None and payout.is_paid_by_hand:
        return PayoutBadge("Paid by hand", "muted")
    return PayoutBadge("Nothing to pay", "muted")


def _how(found: _Found, state: LinePayout | None, payout: Payout | None) -> str:
    """How the share is paid, or will be."""
    if payout is not None and payout.is_paid_by_credit:
        return "As credit on a membership"
    stripe = payout is not None and payout.status in _SENT
    if state is not None:
        stripe = state.through_stripe or state.retrying or state.state == LineState.STRIPE_NOT_DUE
    if stripe:
        return "Through Stripe" if found.kind == "tour_credit" else "Automatic, through Stripe"
    if found.kind == "tour_credit" and (payout is None or not payout.is_paid_by_hand):
        return "An admin chooses"
    return "By hand" if state is not None or payout is not None else "Nothing to pay"


def _why(found: _Found, line: TransactionLine, payout: Payout | None, accounts: dict[int, PayoutAccount]) -> str:
    """Why a share is paid by hand, once it is recorded; the treasurer's to read."""
    if not found.everything or payout is None or payout.status != Payout.Status.OWED_MANUALLY:
        return ""
    if payout.tour_credit_id is not None and payout.owed_reason != Payout.OwedReason.TRANSFER_FAILED:
        return ""  # nobody paid for it: "An admin chooses" says it all
    if payout.owed_reason != Payout.OwedReason.NOT_CONNECTED:
        return payout.get_owed_reason_display()
    account = accounts.get(payout.payee_id)
    if account is not None and account.active_since is not None and account.active_since <= line.date:
        return "Automatic payouts were off when this fell due"
    return "They had not set up payouts when this was paid for"


def _transfers(payout: Payout) -> list[Link]:
    """Each Stripe transfer that sent part of the share, linked to Stripe's dashboard."""
    parts = list(payout.credit_transfers.all())
    found = [(payout.stripe_transfer_id, "")] if payout.stripe_transfer_id else []
    found += [
        (
            part.stripe_transfer_id,
            f", {dollars(part.amount_cents)} from "
            + (
                f"gift certificate #{part.certificate_id}" if part.certificate_id is not None else "the balance payment"
            ),
        )
        for part in parts
    ]
    return [
        Link(f"{transfer_id}{words}", f"{STRIPE_DASHBOARD}connect/transfers/{transfer_id}", external=True)
        for transfer_id, words in found
    ]


# ---------------------------------------------------------------------------
# What Happened
# ---------------------------------------------------------------------------


def _paid_event(found: _Found, source: _Source) -> Event:
    if found.kind == "tour_credit":
        line = cast("TransactionLine", found.line)
        return Event(f"{_sentence(line.item.partition(': ')[2])}. Credit recorded", line.date)
    row = cast(PaymentRow, found.row)
    if row.imported:
        return Event(f"It was imported from {GIFT_UP_LABEL}", row.date)
    if row.status == "charge_failed":
        return Event("Stripe tried the card and it did not go through", row.date)
    if found.sight is Sight.NO_AMOUNTS:
        return Event(f"{found.payer} paid", row.date)
    # A balance paid by a second card charge is an event of its own, on no date the portal keeps.
    parts = [
        (cents - source.balance_cents if words == source.paid_words else cents, words)
        for cents, words in _paid_parts(found, source)
    ]
    paid = " and ".join(f"{dollars(cents)} {words}" for cents, words in parts)
    return Event(f"{found.payer} paid {paid}", row.date)


def _refund_events(found: _Found, refunds: Iterable[PaymentRefund]) -> list[Event]:
    """Each refund in the ledger, by when it settled, else when it was asked for."""
    return [Event(_refund_words(found, refund), refund.settled_at or refund.created_at) for refund in refunds]


def _refund_words(found: _Found, refund: PaymentRefund) -> str:
    if found.sight is Sight.NO_AMOUNTS:
        what = "A refund"
        done = "was made"
    else:
        what = f"A refund of {dollars(refund.amount_cents)}"
        done = "went back to the card"
        if refund.credit_cents:
            done = (
                f"went back, {dollars(refund.credit_cents)} of it as credit"
                if refund.card_cents
                else "went back as credit"
            )
    # On a fine, who sent it and why is what was decided on it, for whoever may open the fine (#1676).
    tells_why = refund.fine_id is None or bool(cast(PaymentRow, found.row).item_url)
    by = _by(refund.initiated_by) if found.everything and tells_why else ""
    if refund.status == PaymentRefund.Status.PENDING:
        return f"{what} was sent{by}. Stripe has not finished it"
    if refund.status == PaymentRefund.Status.FAILED:
        said = f": {refund.failure_reason}" if found.everything and refund.failure_reason else ""
        return f"{what} failed{said}"
    words = f"{what} {done}{by}"
    if not found.everything:
        return words
    if refund.source == PaymentRefund.Source.STRIPE_DASHBOARD:
        words += ", made in Stripe"
    if refund.reason and tells_why:
        words += f". Reason: {refund.reason}"
    if refund.share_reversal_error:
        words += f". Stripe refused to take the share back ({refund.share_reversal_error}), so Past Lives covered it"
    elif refund.fine_id is None and refund.share_decision in (  # a fine's every refund is Past Lives' to cover (#1676)
        PaymentRefund.ShareDecision.PL_COVERS,
        PaymentRefund.ShareDecision.NOT_ASKED,
    ):
        words += ". The share already sent was kept, so Past Lives covered it"
    return words


def _payout_events(found: _Found, payouts: dict[int, Payout]) -> list[Event]:
    """What was recorded against each share, from its row's own dates."""
    events: list[Event] = []
    named = found.everything
    for payout in payouts.values():
        name, amount = payout.payee.finance_name, dollars(payout.amount_cents)
        if payout.stripe_chosen_at is not None:
            by = _by(payout.stripe_chosen_by) if named else ""
            events.append(Event(f"Send through Stripe was chosen{by}", payout.stripe_chosen_at))
        if payout.status in _SENT:
            events.append(Event(f"Stripe sent {amount} to {name}", payout.sent_at))
        if named and payout.status == Payout.Status.FAILED:
            events.append(Event(f"Stripe refused to send {amount} to {name}", payout.attempted_at))
        if named and payout.owed_reason == Payout.OwedReason.TRANSFER_FAILED:
            events.append(Event(f"Stripe gave up on {name}'s share, so it is owed by hand", payout.owed_since))
        if payout.paid_by_hand_at is not None:
            how = "paid by credit" if payout.is_paid_by_credit else "paid by hand"
            by = _by(payout.paid_by_hand_by) if named else ""
            events.append(Event(f"{amount} to {name} was marked {how}{by}", payout.paid_by_hand_at))
        events += [
            Event(f"{dollars(reversal.amount_cents)} was taken back from {name}", reversal.created_at)
            for reversal in payout.reversals.all()
        ]
    return events


def _due_events(found: _Found, source: _Source) -> list[Event]:
    """When the shares fall due: one line, or one for each person when their dates differ."""
    line = found.line
    due = {key: state.due_at for key, state in _still_due(found, source).items() if state.due_at is not None}
    if line is None or not due:
        return []
    days = set(due.values())
    events: list[Event] = []
    for day in sorted(days):
        names = " and ".join(line.labels[key] for key, when in due.items() if when == day)
        several = len(due) > 1
        whose = ("The shares" if several else "The share") if len(days) == 1 else f"{names}'s share"
        verb = "fell" if day <= found.now else "fall" if several and len(days) == 1 else "falls"
        events.append(Event(f"{whose} {verb} due{_due_after(found, source, day)}", day))
    return events


def _due_after(found: _Found, source: _Source, day: datetime) -> str:
    """ ", 2 days after the class": said only when that is what the date is."""
    base = day - PAYOUT_DELAY
    if source.happens_at is not None and base == source.happens_at:
        return f", 2 days after {source.after}"
    if base == found.date:
        return f", 2 days after {source.after if found.kind == 'tour_credit' else 'the payment'}"
    return ""


def _bank_events(found: _Found, source: _Source, records: dict[str, StripeFeeRecord]) -> list[Event]:
    """When Stripe had each charge's money ready. When it reached the bank is not a date the portal keeps, so Records
    says that it did."""
    events: list[Event] = []
    for record in records.values():
        if record.status != StripeFeeRecord.Status.RECORDED or record.available_on is None:
            continue
        amount = f"{dollars(record.net_cents)}{_which_charge(source, record)}"
        verb = "has" if record.available_on > found.now else "had"
        events.append(Event(f"Stripe {verb} {amount} ready for Past Lives' bank", record.available_on))
    return events


def _which_charge(source: _Source, record: StripeFeeRecord) -> str:
    """Which charge a sum is of, when that is not plainly this payment's one: a first payment or a balance (#1583), or a
    charge that paid for several signups."""
    paid = dict(source.payment_ids).get(record.stripe_payment_intent_id, "")
    if paid:
        return f" from {paid}"
    if source.seats == 1:
        return ""
    return " for both signups" if source.seats == 2 else f" for all {source.seats} signups"


def _adjustment_events(adjustment: TransactionAdjustment | None) -> list[Event]:
    if adjustment is None:
        return []
    by = _by(adjustment.created_by)
    if adjustment.is_omitted:
        return [Event(f"Left out of Reconciliation{by}", adjustment.updated_at)]
    return [Event(f"The split was changed{by}", adjustment.updated_at)]


#: What comes next for a share in each state, to someone who acts on it and to its payee.
_NEXT: dict[str, tuple[str, str]] = {
    LineState.OWED: ("Pay it by hand, then mark it here", "Past Lives pays it by hand"),
    LineState.NOT_DUE: ("Pay it by hand once it falls due", "Past Lives pays it by hand once it falls due"),
    LineState.STRIPE_NOT_DUE: ("Stripe sends it by itself", "Stripe sends it by itself"),
    LineState.SENDING: ("Stripe sends it within 15 minutes", "Stripe sends it within 15 minutes"),
    LineState.RETRYING: ("The portal tries Stripe again every day. Do not pay it by hand", "Stripe sends it"),
    LineState.UNCONFIRMED: (
        "The portal asks Stripe again whether it was sent. Do not pay it by hand",
        "Stripe sends it",
    ),
}
_NEXT_CREDIT = (
    "Choose Send through Stripe, Paid by Hand or Paid by Credit",
    "An admin chooses how it is paid",
)


def _next_events(found: _Found, source: _Source) -> list[Event]:
    """What happens next, once for each different answer."""
    line = found.line
    if line is None:
        return []
    held = [
        _held_words(source, state) for key in found.people if (state := line.payouts.get(key)) and line.shares[key] > 0
    ]
    said: list[str] = list(dict.fromkeys(filter(None, held)))
    for key, state in _still_due(found, source).items():
        if state.state not in _NEXT:
            continue
        acts, waits = _NEXT[state.state]
        if found.kind == "tour_credit" and state.owed:
            acts, waits = _NEXT_CREDIT
        elif found.kind == "tour_credit" and state.state == LineState.NOT_DUE:
            acts = waits = "Once it falls due, an admin chooses how it is paid"
        text = acts if found.everything else waits
        if found.everything and len(found.people) > 1:
            text = f"{line.labels[key]}: {text}"
        if text not in said:
            said.append(text)
    return [Event(text, ahead=True, day="Next") for text in said]


def _log(found: _Found, source: _Source, events: list[Event]) -> list[Event]:
    """``events`` in order: what happened, what happened on no recorded date, what is still to come."""
    dated = sorted(((event.when, event) for event in events if event.when is not None), key=itemgetter(0))
    undated = [
        Event(event.text, ahead=event.ahead, day=event.day or "No date") for event in events if event.when is None
    ]
    days = [Event(e.text, when, ahead=when > found.now, day=_short_day(when, found.now)) for when, e in dated]
    past, ahead = [day for day in days if not day.ahead], [day for day in days if day.ahead]
    return [*past, *undated, *ahead, *_next_events(found, source)]


def _short_day(when: datetime, now: datetime) -> str:
    """ "Dec 14", with its year when that is not this one."""
    local = timezone.localtime(when)
    day = f"{local:%b} {local.day}"
    return day if local.year == timezone.localtime(now).year else f"{day}, {local.year}"


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def _records(found: _Found, source: _Source, held: _Held) -> list[Fact]:
    """The facts and ids behind it. Only a holder of Financials gets Stripe's, the credit used and the notes."""
    facts: list[Fact] = []
    row = found.row
    if row is not None:
        facts.append(Fact("payer", "Paid by", [Link(found.payer, row.payer_url or "")]))
    facts += source.facts
    if row is not None and row.pre_cms:
        facts.append(Fact("old_site", "Old class site", [Link("Paid on the old class site, before the portal")]))
    if found.sight is Sight.NO_AMOUNTS and row is not None and row.stripe_url:
        facts.append(Fact("stripe", "Stripe payment", [Link("Open in Stripe", row.stripe_url, external=True)]))
    return [*facts, *_holder_records(found, source, held)] if found.everything else facts


def _holder_records(found: _Found, source: _Source, held: _Held) -> list[Fact]:
    facts: list[Fact] = []
    row, line = found.row, found.line
    if row is not None and not row.imported:
        facts.append(Fact("stripe", "Stripe payment", _payment_links(source, held.fees)))
        facts.append(Fact("refunds", "Refunds", _refund_links(row, held.refunds, source)))
    if any(record.status == StripeFeeRecord.Status.RECORDED for record in held.fees.values()):
        facts.append(Fact("bank", "Reached the bank", _bank_links(source, held.fees)))
    if source.certificate is None and source.credits:
        facts.append(Fact("credit", "Credit used", _credit_links(source.credits)))
    if line is not None and (note := _note(line)):
        facts.append(Fact("note", "Note", [Link(note)]))
    if held.adjustment is not None:
        reason = held.adjustment.reason or "No reason was given"
        facts.append(Fact("reason", "Why it was adjusted", [Link(reason)]))
    return facts


def _payment_links(source: _Source, records: dict[str, StripeFeeRecord]) -> list[Link]:
    """Each card charge by its Stripe id, linked when Past Lives' dashboard has it."""
    links: list[Link] = []
    for payment_id, paid in source.payment_ids:
        if not payment_id:
            continue
        record = records.get(payment_id)
        words = f"{payment_id}, {paid}" if paid else payment_id
        if source.own_account:
            words += f", on {source.guild}'s own Stripe account"
        elif record is not None and record.account == StripeFeeRecord.Account.PREVIOUS:
            words += ", on the previous Stripe account"
        opens = payment_id.startswith("pi_") and not source.own_account
        links.append(Link(words, f"{STRIPE_DASHBOARD}payments/{payment_id}" if opens else "", external=opens))
    return links or [Link("None")]


def _bank_links(source: _Source, records: dict[str, StripeFeeRecord]) -> list[Link]:
    links: list[Link] = []
    for record in records.values():
        if record.status != StripeFeeRecord.Status.RECORDED:
            continue
        amount = f"{dollars(record.net_cents)}{_which_charge(source, record)}"
        if record.stripe_payout_id:
            url = f"{STRIPE_DASHBOARD}payouts/{record.stripe_payout_id}"
            links.append(Link(f"{amount} in {record.stripe_payout_id}", url, external=True))
        else:
            links.append(Link(f"Not matched to a Stripe payout yet. {amount} after Stripe's fee"))
    return links


def _refund_links(row: PaymentRow, refunds: list[PaymentRefund], source: _Source) -> list[Link]:
    if row.direct_refunded_cents:
        words = f"{dollars(row.direct_refunded_cents)}, made in Stripe"
        return [Link(f"{words}, {source.refund_id}" if source.refund_id else words)]
    return [
        Link(
            ", ".join(
                filter(None, [dollars(refund.amount_cents), str(refund.get_status_display()), refund.stripe_refund_id])
            )
        )
        for refund in refunds
    ] or [Link("None")]


def _credit_links(credits: list[Credit]) -> list[Link]:
    """The credit it kept, by the gift certificate behind it. A certificate is named by number: its code is money."""
    used: dict[int | None, int] = {}
    for credit in credits:
        used[credit.certificate_id] = used.get(credit.certificate_id, 0) - credit.amount
    links: list[Link] = []
    for pk, cents in used.items():
        if pk is None:
            links.append(Link(f"{dollars(cents)} with no gift certificate behind it" if cents else "All given back"))
        else:
            words = f"{dollars(cents)} from gift certificate" if cents else "All given back to gift certificate"
            links.append(Link(f"{words} #{pk}", detail_url("certificate", pk)))
    return links


def _note(line: TransactionLine) -> str:
    """What the engine noted that the split above does not already say in words."""
    ignored = "The adjusted split on file does not add up, so the standard one is used" if line.override_ignored else ""
    return ". ".join(filter(None, [ignored, line.kept_note]))


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------


def _badges(found: _Found, people: list[PersonPaid]) -> list[PayoutBadge]:
    """The state beside the heading: the one share's, with the payment's own when that is not simply paid."""
    row, line = found.row, found.line
    badges: list[PayoutBadge] = []
    if row is not None and (row.status != "paid" or len(people) != 1):
        words = STATUS_LABELS[row.status]
        badges.append(PayoutBadge(words, _STATUS_TONES[row.status]))
    if len(people) == 1:
        badges.append(people[0].badge)
    if row is not None and row.redeemed is not None:
        badges.append(PayoutBadge(row.redeemed_label, "muted" if row.redeemed else "gift"))
    if row is not None and row.imported:
        badges.append(PayoutBadge(GIFT_UP_LABEL, "muted"))
    if row is not None and row.pre_cms:
        badges.append(PayoutBadge("Drupal / pre-CMS", "muted"))
    if line is not None and line.overridden:
        badges.append(PayoutBadge("Adjusted", "warn"))
    if line is not None and line.omitted:
        badges.append(PayoutBadge("Omitted", "fail"))
    if line is not None and line.payee_kept_share:
        badges.append(PayoutBadge("Payee kept share", "warn"))
    return badges


def _parent_url(found: _Found) -> str:
    """The tab and month that list it, for Back with no page behind it."""
    tab = "payments" if found.line is None else "transactions"
    query = urlencode({"tab": tab, "month": _month(found)})
    return f"{reverse('billing_admin_dashboard')}?{query}"


def _menu_rows(found: _Found, *, may_refund: bool) -> tuple[TransactionRow | None, PaymentRow | None]:
    """What the row menus draw from (#1897), each None when that menu would be empty for this viewer. A scoped viewer has
    no money action, here as on the tabs."""
    transaction = None
    if found.everything and found.line is not None:
        transaction = TransactionRow(line=found.line, earlier=False, key=None, visible=None)
    row = found.row
    payment = None
    if row is not None and PaymentsScope.for_request(found.request).everything:
        payment = row if row.has_menu(may_refund=may_refund) else None
    return (transaction if transaction is not None and transaction.has_menu else None), payment


def build_transaction_page(
    request: HttpRequest, kind: str, pk: int, *, now: datetime | None = None
) -> TransactionPage | None:
    """The page of one transaction for this viewer; None when there is none, or none of theirs."""
    from hub.view_as import has_refund_authority

    found = _find(request, kind, pk, timezone.now() if now is None else now)
    if found is None:
        return None
    source = _SOURCES[kind](found)
    ids = [] if source.own_account else [payment_id for payment_id, _paid in source.payment_ids if payment_id]
    held = _held(found, ids)
    payouts = _payouts(found)
    money = _money(found, source, held.fees)
    people = _people(found, source, payouts)
    events = [
        _paid_event(found, source),
        *source.events,
        *_refund_events(found, held.refunds),
        *_due_events(found, source),
        *_payout_events(found, payouts),
        *_adjustment_events(held.adjustment),
        *_bank_events(found, source, held.fees),
    ]
    may_refund = has_refund_authority(request) and PaymentsScope.for_request(request).everything
    transaction, payment = _menu_rows(found, may_refund=may_refund)
    title = found.row.item if found.row is not None else cast("TransactionLine", found.line).item
    return TransactionPage(
        kind=kind,
        pk=pk,
        title=title.replace(" — ", ", "),
        label=found.row.source_label if found.row is not None else cast("TransactionLine", found.line).source_label,
        date=found.date,
        badges=_badges(found, people),
        amounts=money.amounts,
        split=money.split,
        notices=money.notices,
        people=people,
        events=_log(found, source, events),
        facts=_records(found, source, held),
        purchases=source.purchases,
        parent_url=_parent_url(found),
        transaction_row=transaction,
        payment_row=payment,
        may_refund=may_refund,
    )
