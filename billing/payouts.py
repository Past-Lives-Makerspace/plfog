"""Instructor, orientor, equipment manager, cubby payee, artist and fine payee payouts through Stripe Connect Express
(#662, #749, #979, #1484, #1676).

Setup (part 1): who is a payee, which state their Payouts tab shows, and whether a nudge
points them at it. Sending (part 2): every paid registration, orientation booking,
confirmed equipment reservation or paid cubby invoice is an ``Earning`` for its producer (the
instructor, the orientor, the item's picked manager, ``Equipment.payee``, or the payee frozen on
the cubby payment, ``CubbyPayment.payee``); ``run_payouts`` turns each one into a ``Payout`` row
when it falls due and sends it through Stripe or records it as owed at month end. A cubby
payment with no payee, or a refunded one, earns nobody anything.

A piece sale (#1484, part 6) earns each of its artists their part of the sale's net, the price less
the fixed card fee of 2.9% plus 30 cents (``sell.Sale.split``, #1586), so it is an ``Earning`` from
the moment it sells and never waits on Stripe's fee. Its due date is 48 hours after payment and
never moves.

A tour or referral credit (#1311) earns its earner a fixed $50 with no payment behind it: an ``Earning``
of kind ``tour_credit``, due 48 hours after it is recorded. Stripe never sends one on its own (#1896): it waits in
Owed now until an admin marks it paid by hand or by credit, or chooses Send through Stripe
(``send_credits_through_stripe``). Its transfer names no charge, so it is paid from the platform's Stripe balance
(``Payout.send``).

A paid fine (#1676) earns each member who did its work or bought its parts what its split lines give them, one
``Earning`` of kind ``fine`` per payee, due 48 hours after it is paid. The share follows what the fine comes to as it
stands (``ShareSource.for_fine``), so a reduction or a void counts before its refund does. What a payee reads about it
names the work and the guild, never the fine or who was fined. Once paid, through Stripe or by hand, they keep it: a
fine reduced or voided later takes nothing back, and Past Lives covers the difference.

``BillingSettings.connect_enabled`` is the one switch; while it is off nothing here shows and
nothing is sent. No charge path reads that switch.

Whether a share goes through Stripe is decided once, from facts fixed when it was paid for
(``goes_through_stripe``), and the send job, the Payouts tab and the Reconciliation split all
read that same rule. That is what keeps a month-end snapshot from listing as owed by hand a
share Stripe later sends.
"""

from __future__ import annotations

import contextlib
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from operator import attrgetter
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import stripe
from django.core.exceptions import ImproperlyConfigured
from django.db import IntegrityError, models, transaction
from django.db.models import F, Min, Q, QuerySet
from django.db.models.functions import Greatest
from django.utils import timezone

from billing.models import (
    PAYOUT_LOOKUP_UNREACHABLE,
    PAYOUT_SEND_WINDOW,
    BillingSettings,
    Payout,
    PayoutAccount,
    ReconciliationSnapshot,
    ReversiblePart,
)

if TYPE_CHECKING:
    from django.http import HttpRequest

    from billing.models import PayoutQuerySet
    from billing.reconciliation import ReconciliationResult, ShareKey, TransactionLine
    from membership.models import Member

_UNANSWERED = (stripe.APIConnectionError, stripe.APIError, stripe.RateLimitError)

PAYOUT_DELAY = timedelta(hours=48)
"""A share falls due this long after its class's first session, slot or reservation starts, or after payment if later."""

EARNINGS_LOOKBACK = timedelta(days=60)
"""How far back the Payouts tab lists earnings, by when they were taught."""


def payouts_on() -> bool:
    """True when an admin has turned payouts on in Payments, Stripe tab."""
    return BillingSettings.load().connect_enabled


def has_earning(member: Member) -> bool:
    """True when anyone has paid for a class ``member`` teaches, an orientation they ran, a reservation they're paid for,
    or a cubby whose guild share is theirs (#979), or a piece they are an artist on has sold (#1484), or they earned a
    tour or referral credit (#1311), or did the work or bought the parts on a paid fine (#1676)."""
    from billing.models import Fine

    return _has_other_earning(member) or Fine.objects.filter(paid_at__isnull=False, splits__member=member).exists()


def _has_other_earning(member: Member) -> bool:
    """:func:`has_earning` for anything but a fine's labor or parts."""
    from billing.models import TourCredit
    from classes.models import Registration
    from membership.models import OrientationBooking
    from sell.models import Sale

    return (
        Registration.objects.without_demo_money().filter(_class_payee_is(member), amount_paid_cents__gt=0).exists()
        or OrientationBooking.objects.filter(oriented_by=member, amount_paid_cents__gt=0).exists()
        or _reservations().filter(_reservation_payee_is(member)).exists()
        or _cubby_payments().filter(payee=member).exists()
        or Sale.objects.filter(artist_shares__member=member).exists()
        or TourCredit.objects.filter(earner=member).exists()
    )


def is_payee(request: HttpRequest, member: Member) -> bool:
    """Whether ``member`` gets a Payouts tab: they can teach classes, can run orientations, or have an earning.

    An equipment manager counts as running orientations (``manages_orientations``), so the picked
    manager of a priced item (#749) always has the tab its nudge and status line point to.
    """
    from membership.permissions import manages_orientations

    return member.can_create_classes or manages_orientations(request) or has_earning(member)


@dataclass(frozen=True)
class PayoutsTab:
    """What the Settings, Payouts tab renders: the payee's account in the current mode, and their earnings."""

    account: PayoutAccount | None
    earnings: EarningsList
    only_labor_or_parts: bool = False
    """True for someone who teaches and runs nothing and has only been paid for work or parts (#1676)."""

    @property
    def state(self) -> str:
        """``not_set_up`` or one of ``PayoutAccount.Status``'s values, the key the template branches on."""
        return "not_set_up" if self.account is None else self.account.status


def settings_tab(request: HttpRequest, member: Member | None) -> PayoutsTab | None:
    """The Payouts tab for this request, or None when it should not show at all."""
    from membership.permissions import manages_orientations

    if member is None or not payouts_on() or not is_payee(request, member):
        return None
    return PayoutsTab(
        account=PayoutAccount.for_member(member),
        earnings=payee_earnings(member),
        only_labor_or_parts=not (
            member.can_create_classes or manages_orientations(request) or _has_other_earning(member)
        ),
    )


def needs_nudge(member: Member) -> bool:
    """True while payouts are on and ``member`` has not finished Stripe signup.

    The caller decides the audience (the teaching portal is for teachers, the orientations
    nudge for members who run orientations); this only answers "connected yet?".
    """
    if not payouts_on():
        return False
    account = PayoutAccount.for_member(member)
    return account is None or not account.is_connected


@dataclass(frozen=True)
class PayeeStatus:
    """The Pricing card's line under Who gets paid (#749): the picked manager's payouts, as this viewer reads it."""

    payee_pk: int
    state: str  # "on" | "self_not_set_up" | "not_set_up"
    first_name: str


def payee_status(equipment: Any, viewer: Member | None) -> PayeeStatus | None:
    """The status line for ``equipment``'s picked manager, or None while payouts are off or nobody is picked.

    "on" once their Stripe signup is done (connected); otherwise "self_not_set_up" when the
    viewer is that person, else "not_set_up".
    """
    payee = equipment.payee
    if payee is None or not payouts_on():
        return None
    account = PayoutAccount.for_member(payee)
    if account is not None and account.is_connected:
        state = "on"
    elif viewer is not None and viewer.pk == payee.pk:
        state = "self_not_set_up"
    else:
        state = "not_set_up"
    return PayeeStatus(payee_pk=payee.pk, state=state, first_name=payee.greeting_name.split()[0])


def reservation_nudge_items(member: Member) -> list[str]:
    """The priced items ``member`` is the picked payee of, by name, while they still need the nudge (#749).

    Empty unless payouts are on and their Stripe signup is unfinished: the Reservations page
    shows the nudge only to this audience, naming the item when there is one.
    """
    from membership.models import Equipment

    if not needs_nudge(member):
        return []
    return list(Equipment.objects.priced().filter(payee=member).order_by("name").values_list("name", flat=True))


# ---------------------------------------------------------------------------
# Earnings: one producer share of one paid registration, orientation booking or reservation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Earning:
    """One producer's share of one payment, with the facts that decide when and how it is paid."""

    kind: str  # "class" | "orientation" | "reservation" | "cubby" | "piece" | "tour_credit" | "fine": the source_kind
    source: (
        Any  # the Registration, OrientationBooking, EquipmentReservation, CubbyPayment, sell.Sale, TourCredit or Fine
    )
    payee: Member
    item: str
    payer: str
    taught_at: datetime
    paid_at: datetime
    share_cents: int
    detail: str = ""  # a reservation's or cubby's sub line on the Payouts tab: "2 hours, Jane D."
    by_hand_before: datetime | None = None  # a fine's (#1676): a share due before this is never sent

    @property
    def due_at(self) -> datetime:
        """48 hours after the class, slot or reservation starts, or after payment if that came later.

        Once the share is settled, the date recorded on its ``Payout`` (#985): sent through Stripe,
        counted in a snapshot's Owed now, or owed by hand after a give up. A session moved or split
        afterwards must not re-date a share already paid or counted. Before that, a moved class,
        slot or reservation moves the date with it, so nobody is paid for something not yet held.
        """
        payout = self.payout
        if payout is not None and payout.is_settled:
            return payout.due_at
        return max(self.taught_at, self.paid_at) + PAYOUT_DELAY

    @property
    def payout(self) -> Payout | None:
        """The ledger row once the share fell due and the send job saw it.

        A registration has one row per instructor (#780), a piece sale one per artist (#1484) and a fine one per
        payee (#1676): this payee's, from the rows ``class_line_prefetches``, ``_sales`` or ``_fines`` loaded.
        """
        if self.kind in _MANY_PAYEE_KINDS:
            return next((row for row in self.source.payouts.all() if row.payee_id == self.payee.pk), None)
        try:
            return self.source.payout
        except Payout.DoesNotExist:
            return None

    @property
    def paid_through_stripe(self) -> bool:
        """True when plfog's Stripe took the payment; legacy imports and comps have no PaymentIntent.

        A class signup (#1490 part 5), a reservation (part 7) or a piece sale (part 8) paid partly or
        wholly with credit went through Stripe when its card part did (or it has none) and every credit
        part names the gift certificate whose Stripe charge it came from; credit with no certificate behind it, or one
        imported from Gift Up (#1931), leaves the whole share owed by hand.
        So does a part paid by hand: that money never reached Stripe, and one share has one state, so
        none of it is sent from a certificate's charge.
        """
        if self.kind in ("class", "reservation", "piece"):
            from billing.credit_spend import paid_parts

            paid = paid_parts(self.source)
            if paid.has_credit:
                card_ok = paid.card_cents == 0 or self.source.stripe_payment_id.startswith("pi_")
                return card_ok and not paid.credit_without_certificate and not paid.hand_cents
        return self.source.stripe_payment_id.startswith("pi_")

    @property
    def refunded_sale(self) -> bool:
        """True for a piece sale refunded in full (#1744): it earns nobody anything."""
        return self.kind == "piece" and self.source.refunded_at is not None and self.share_cents == 0

    @property
    def pre_cms(self) -> bool:
        """True for a class signup the old class site took (#1003): its money is in the old Stripe account,
        so plfog owes nobody a share of it. ``source`` comes from ``_registrations``, which annotates it."""
        return self.kind == "class" and self.source.is_pre_cms


#: The earning kinds whose payment pays several payees, each with their own ``Payout`` row.
_MANY_PAYEE_KINDS = ("class", "piece", "fine")


def goes_through_stripe(earning: Earning, account: PayoutAccount | None, payouts_since: datetime | None) -> bool:
    """The one rule for whether a share is sent through Stripe rather than owed at month end.

    Payouts must be on (``payouts_since`` set) and on before the share fell due, the payment
    must have gone through plfog's Stripe, and the payee's account must have been on before the
    payment: a share paid for before they connected stays owed by hand.

    A tour or referral credit (#1311) never is, whatever its earner's account: it is owed until an admin
    chooses (#1896). One they chose to send has a PENDING ``Payout``, and a recorded row's status is read
    before this rule everywhere.

    A fine's share (#1676) that fell due before payouts covered fines never is either: the portal said then that it
    paid none of them, so someone may have paid it by hand already.
    """
    return (
        earning.kind != "tour_credit"
        and payouts_since is not None
        and earning.due_at >= max(payouts_since, earning.by_hand_before or payouts_since)
        and earning.paid_through_stripe
        and account is not None
        and account.active_since is not None
        and account.active_since <= earning.paid_at
    )


def unique_rows(rows: Iterable[Any]) -> list[Any]:
    """``rows`` with each one once, in order: a filter through a registration's ``Payout`` rows lists a
    registration once per instructor (#780)."""
    return list({row.pk: row for row in rows}.values())


def _registrations() -> QuerySet[Any]:
    """Paid, confirmed registrations with a class date and somebody to pay: recorded rows, or instructors (#780)."""
    from django.db.models import Exists, OuterRef

    from billing.reconciliation import class_line_prefetches
    from classes.models import ClassInstructor, Registration

    has_payee = Q(Exists(Payout.objects.filter(registration=OuterRef("pk")))) | Q(
        Exists(ClassInstructor.objects.filter(class_offering=OuterRef("class_offering")))
    )
    return (
        Registration.objects.without_demo_money()
        .with_pre_cms()
        .filter(has_payee, amount_paid_cents__gt=0, confirmed_at__isnull=False)
        .annotate(first_session_at=Min("class_offering__sessions__starts_at"))
        .filter(first_session_at__isnull=False)
        .select_related("class_offering__category__guild", "member")
        .prefetch_related("refunds", *class_line_prefetches())
    )


def _class_payee_is(member: Member) -> Q:
    """A registration ``member`` is paid a part of (#780): a recorded row of theirs, else they teach the class."""
    return Q(payouts__payee=member) | Q(payouts__isnull=True, class_offering__instructor_rows__member=member)


def _not_pre_cms(payouts: QuerySet[Payout]) -> QuerySet[Payout]:
    """``payouts`` less the rows on old class site signups (#1003): never sent, given up or re-dated."""
    from classes.models import Registration

    return payouts.exclude(registration__in=Registration.objects.pre_cms())


def _bookings() -> QuerySet[Any]:
    from membership.models import OrientationBooking

    return (
        OrientationBooking.objects.filter(amount_paid_cents__gt=0, oriented_by__isnull=False)
        .exclude(status=OrientationBooking.Status.PENDING_PAYMENT)
        .select_related(
            "slot",
            "guild",
            "member",
            "oriented_by",
            "orientation_type__guild",
            "orientation_type__equipment",
            "payout__counted_owed_in",
        )
        .prefetch_related("refunds")
    )


def _reservations() -> QuerySet[Any]:
    """Paid reservations (#749): every row reconciliation lists, so the two never disagree.

    Only an unpaid hold is left out, like ``_bookings()``. A declined or cancelled row is
    refunded in full, so its share is 0 and it earns nothing; a request awaiting approval keeps
    its share, so a snapshot classifies it like reconciliation does. Recording and sending wait
    for CONFIRMED, or a paid season that kept its payment on a cancel after it started (#1095,
    ``share_due``; ``run_payouts``, ``_refresh_amount``). ``created_at`` stands in for paid at.
    """
    from billing.reconciliation import credits_prefetch
    from membership.models import EquipmentReservation

    return (
        EquipmentReservation.objects.filter(amount_paid_cents__gt=0)
        .exclude(status=EquipmentReservation.Status.PENDING_PAYMENT)
        .select_related("equipment__payee", "equipment__guild", "member", "payout__payee", "payout__counted_owed_in")
        # credits: credit_spend.paid_parts reads how a booking was paid (#1490 part 7).
        .prefetch_related("refunds", credits_prefetch(), "payout__credit_transfers")
    )


def _cubby_payments() -> QuerySet[Any]:
    """Paid cubby invoices (#979) that owe their frozen payee the guild's share.

    No payee keeps the whole payment with Past Lives, and a refunded payment (a cubby the member
    never got: ``stripe_refund_id`` set, payee cleared) owes nobody, so neither is listed.
    """
    from membership.models import CubbyPayment

    return CubbyPayment.objects.filter(payee__isnull=False, stripe_refund_id="").select_related(
        "rental__cubby__unit__guild", "rental__member", "payee", "payout__counted_owed_in"
    )


def _sales() -> QuerySet[Any]:
    """Piece sales (#1484, part 6) with what their split and payouts read. Every sale: its split takes the
    fixed card fee, so no sale waits on Stripe's (#1586)."""
    from django.db.models import Prefetch

    from billing.reconciliation import credits_prefetch
    from sell.models import Sale, SaleArtist

    return Sale.objects.select_related("piece").prefetch_related(
        Prefetch("artist_shares", queryset=SaleArtist.objects.select_related("member").order_by("pk")),
        Prefetch("payouts", queryset=Payout.objects.select_related("counted_owed_in")),
        # credits: credit_spend.paid_parts reads how a sale was paid (#1490 part 8).
        credits_prefetch(),
        # refunds: a refund lowers what the sale splits (#1744).
        "refunds",
    )


def _tour_credits() -> QuerySet[Any]:
    """Tour and referral credits (#1311) with what their earnings and payouts read."""
    from billing.models import TourCredit

    return TourCredit.objects.select_related("earner", "new_member", "payout__counted_owed_in")


def _fines() -> QuerySet[Any]:
    """Paid fines (#1676) that name a member for labor or parts, with what their split and payouts read."""
    from django.db.models import Exists, OuterRef, Prefetch

    from billing.models import Fine, FineSplit

    pays_somebody = Exists(FineSplit.objects.filter(fine=OuterRef("pk"), member__isnull=False))
    return (
        Fine.objects.filter(pays_somebody, paid_at__isnull=False)
        .select_related("guild")
        .prefetch_related(
            "refunds",
            "recompenses",
            "splits__member",
            Prefetch("payouts", queryset=Payout.objects.select_related("counted_owed_in")),
        )
    )


def fine_share_words(fine: Any, payee_pk: int) -> str:
    """What ``payee_pk``'s share of a fine is for, as they read it (#1676): "Labor", "Parts" or "Labor and parts".

    Never the word fine, who paid it or why: that is between the makerspace and the member it was for.
    """
    from billing.models import FineSplit

    reasons = {split.reason for split in fine.splits.all() if split.member_id == payee_pk}
    if len(reasons) > 1:
        return "Labor and parts"
    return "Labor" if FineSplit.Reason.LABOR in reasons else "Parts"


def _reservation_payee_is(member: Member) -> Any:
    """``share_payee`` as a query: the payee a ``Payout`` fixed, else the item's current pick."""
    from django.db.models import Q

    return Q(payout__payee=member) | Q(payout__isnull=True, equipment__payee=member)


def length_words(minutes: int) -> str:
    """A reservation's length in words for the Payouts tab: "2 hours", "1 hour 30 minutes", "30 minutes"."""
    hours, rest = divmod(minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'' if hours == 1 else 's'}")
    if rest or not hours:
        parts.append(f"{rest} minute{'' if rest == 1 else 's'}")
    return " ".join(parts)


def _fine_earnings(fines: list[Any]) -> list[Earning]:
    """An earning per member each of ``fines`` (#1676, from ``_fines``) pays, their labor and parts together."""
    from billing.reconciliation import ShareSource

    by_hand_before = BillingSettings.load().fine_payouts_since if fines else None
    return [
        Earning(
            kind="fine",
            source=fine,
            payee=payee,
            item=fine_share_words(fine, payee.pk),
            payer="",  # the payee's own page is built from this, and is never told who was fined
            # Nothing is taught: the share falls due 48 hours after the fine is paid.
            taught_at=fine.paid_at,
            paid_at=fine.paid_at,
            share_cents=ShareSource.for_fine(fine, payee.pk),
            detail=fine.guild_label,
            by_hand_before=by_hand_before,
        )
        for fine in fines
        for payee in {split.member_id: split.member for split in fine.splits.all()}.values()
        if payee is not None
    ]


def _earnings(
    registrations: Iterable[Any],
    bookings: Iterable[Any],
    reservations: Iterable[Any] = (),
    cubby_payments: Iterable[Any] = (),
    sales: Iterable[Any] = (),
    tour_credits: Iterable[Any] = (),
    fines: Iterable[Any] = (),
    *,
    keep_refunded_sales: bool = False,
) -> list[Earning]:
    """Earnings with a positive share, built in a fixed number of queries. A class pays each of its instructors
    an even part (#780), so a registration is an earning per instructor; a piece sale is one per artist (#1484),
    and ``sales`` come from ``_sales``, which carries each one's fee and refunds. A tour credit (#1311), from
    ``_tour_credits``, is its earner's fixed $50. A fine (#1676), from ``_fines``, is one per member it pays, their
    labor and parts together.

    ``keep_refunded_sales`` keeps a piece sale refunded in full at $0 (#1744), so the artist's own lists show it as
    Refunded; nothing that records or sends a share passes it."""
    from billing.reconciliation import ShareSource, class_payees

    shares = ShareSource()
    earnings: list[Earning] = []
    for reg in registrations:
        guest = f"{reg.first_name} {reg.last_name}".strip()
        # One earning per instructor (#780), first listed first, so their rows are made in that order.
        for payee in class_payees(reg):
            earnings.append(
                Earning(
                    kind="class",
                    source=reg,
                    payee=payee,
                    item=reg.class_offering.title,
                    payer=reg.member.finance_name if reg.member is not None else (guest or reg.email),
                    taught_at=reg.first_session_at,
                    paid_at=reg.confirmed_at,
                    share_cents=shares.for_registration(reg, payee),
                )
            )
    for booking in bookings:
        earnings.append(
            Earning(
                kind="orientation",
                source=booking,
                payee=booking.oriented_by,
                item=f"{booking.orientation_type.owner_name} orientation",
                payer=booking.member.finance_name,
                taught_at=booking.slot.starts_at,
                paid_at=booking.money_at,
                share_cents=shares.for_booking(booking),
            )
        )
    for reservation in reservations:
        payee = reservation.share_payee
        if payee is None:  # nobody picked and no share recorded: the whole payment stays with Past Lives
            continue
        earnings.append(
            Earning(
                kind="reservation",
                source=reservation,
                payee=payee,
                item=reservation.equipment.name,
                payer=reservation.member.finance_name,
                taught_at=reservation.starts_at,
                paid_at=reservation.created_at,
                share_cents=shares.for_reservation(reservation),
                detail=f"{length_words(reservation.duration_minutes)}, {reservation.member.short_name}",
            )
        )
    for payment in cubby_payments:
        cubby = payment.rental.cubby
        earnings.append(
            Earning(
                kind="cubby",
                source=payment,
                payee=payment.payee,
                item=f"Cubby {cubby.label}",
                payer=payment.rental.member.finance_name,
                # Nothing is taught: the share falls due 48 hours after Stripe took the payment.
                taught_at=payment.paid_at,
                paid_at=payment.paid_at,
                share_cents=shares.for_cubby_payment(payment),
                detail=f"{cubby.unit.guild.name}, {payment.rental.member.short_name}",
            )
        )
    for sale in sales:
        split = sale.split(sale.refunded_cents)
        several = len(split.artists) > 1
        for row, cents in split.artists:
            earnings.append(
                Earning(
                    kind="piece",
                    source=sale,
                    payee=row.member,
                    item=sale.piece.title,
                    payer="Shopper",
                    # Nothing is taught: the share falls due 48 hours after the Shopper paid.
                    taught_at=sale.sold_at,
                    paid_at=sale.sold_at,
                    share_cents=cents,
                    detail=f"Piece sale, your {row.share_percent}% share" if several else "Piece sale",
                )
            )
    for credit in tour_credits:
        earnings.append(
            Earning(
                kind="tour_credit",
                source=credit,
                payee=credit.earner,
                item=credit.line_text,  # "Tour credit: toured Olivia V., joined Nov 30", the Payouts tab's What
                payer=PL_PAYER,
                # Nothing is taught or paid for: the credit falls due 48 hours after it was recorded.
                taught_at=credit.created_at,
                paid_at=credit.created_at,
                share_cents=credit.amount_cents,
            )
        )
    earnings.extend(_fine_earnings(list(fines)))
    # A share already sent stays listed by what was sent, even once a refund (taken back or
    # covered by Past Lives) brings its current share to zero.
    return [
        earning
        for earning in earnings
        if earning.share_cents > 0
        or (earning.payout is not None and earning.payout.status in (Payout.Status.SENT, Payout.Status.TAKEN_BACK))
        or (keep_refunded_sales and earning.refunded_sale)
    ]


#: Who a tour credit's line names as paying it: no member paid anything (#1311).
PL_PAYER = "Past Lives"


def _accounts(earnings: Iterable[Earning]) -> dict[int, PayoutAccount]:
    return producer_accounts(earning.payee.pk for earning in earnings)


def _payouts_since() -> datetime | None:
    settings_obj = BillingSettings.load()
    return settings_obj.payouts_on_since if settings_obj.connect_enabled else None


# ---------------------------------------------------------------------------
# The send run (``send_payouts``, every 15 minutes)
# ---------------------------------------------------------------------------


@dataclass
class PayoutRun:
    """What one run did, for the command's output."""

    created: int = 0
    sent: int = 0
    failed: int = 0
    gave_up: int = 0


def run_payouts(now: datetime | None = None) -> PayoutRun:
    """Record every share that fell due since payouts went on, then send what Stripe should send.

    Records and sends nothing while payouts are off. A share is recorded once (a ``Payout``
    row per booking, or per instructor of a registration, #780), so a rerun or an overlapping run
    cannot send it twice.
    Even while off, a PENDING share more than ``PAYOUT_SEND_WINDOW`` past due is given up and
    owed by hand, so nothing waits unsent with nobody told. So is a credit an admin chose to send
    (#1896) that Stripe rejected, that long after the choice: with payouts off nothing retries it.
    """
    from classes.models import Registration
    from membership.models import EquipmentReservation, OrientationBooking

    now = now or timezone.now()
    run = PayoutRun()
    refresh_unsent_due_dates(now)
    for refund_pk in list(_pending_take_backs().values_list("pk", flat=True)):
        take_back(refund_pk, now)
    for pk in list(_not_pre_cms(Payout.objects.stale(now).in_current_mode()).values_list("pk", flat=True)):
        _give_up_stale(pk, now, run)
    _tell_admins_of_credits_now_due(now)
    since = _payouts_since()
    if since is None:
        for pk in list(_rejected_choices(now).values_list("pk", flat=True)):
            _give_up_rejected_choice(pk, now, run)
        return run
    window = {"due_base__lte": now - PAYOUT_DELAY, "due_base__gte": since - PAYOUT_DELAY}
    due = _earnings(
        _registrations()
        .filter(payouts__isnull=True, is_pre_cms=False)
        .annotate(due_base=Greatest("first_session_at", "confirmed_at"))
        .filter(**window),
        _bookings()
        .filter(payout__isnull=True)
        .annotate(due_base=Greatest("slot__starts_at", OrientationBooking.money_at_expression()))
        .filter(**window),
        _reservations()
        # Confirmed, or a paid season cancelled after it started, which kept its payment (#1095).
        .filter(EquipmentReservation.share_due_q(), payout__isnull=True)
        .annotate(due_base=Greatest("starts_at", "created_at"))
        .filter(**window),
        _cubby_payments().filter(payout__isnull=True).annotate(due_base=F("paid_at")).filter(**window),
        _sales().filter(payouts__isnull=True).annotate(due_base=F("sold_at")).filter(**window),
        _tour_credits().filter(payout__isnull=True).annotate(due_base=F("created_at")).filter(**window),
        _fines().filter(payouts__isnull=True).annotate(due_base=F("paid_at")).filter(**window),
    )
    snapshots = list(ReconciliationSnapshot.objects.values_list("period_start", "period_end"))
    accounts = _accounts(due)
    for parts in by_payment(due):
        if parts[0].kind == "reservation" and in_snapshot(parts[0].paid_at, snapshots):
            # A month-end snapshot already closed this payment out with no share recorded (nobody
            # was picked then, so it went to Past Lives); a pick made since must not pay it again.
            continue
        run.created += record_together(parts, accounts, since)
    # A demo class's share is never sent (#983); real money on a demo- slug still is. Nor is an
    # old class site signup's (#1003): plfog never took that money.
    demo_money = Registration.objects.demo_money()
    sendable = _not_pre_cms(Payout.objects.to_send(now).in_current_mode().exclude(registration__in=demo_money))
    for pk in list(sendable.values_list("pk", flat=True)):
        _send_one(pk, now, snapshots, run)
    return run


def refresh_unsent_due_dates(now: datetime) -> int:
    """Re-date every PENDING share not yet due from its class, slot or reservation as they stand (#985).

    A snapshot records a Stripe share as PENDING long before its class, and ``to_send`` and
    ``stale`` read the recorded ``due_at``. A class moved later must move the send with it, or
    Stripe pays before the class happens (and a failed send is given up and owed by hand for
    a class not yet held). The rule is ``Earning.due_at``'s. Only a row whose recorded date is
    still ahead of ``now`` and that Stripe never tried moves: once due, an attempt a crash rolled
    back may have landed, and the send looks that up first.
    Returns how many rows moved. A fixed number of queries. A piece sale's or a fine's share falls due 48
    hours after payment, which never moves, so its rows are not read here.
    """

    def waiting(relation: str) -> dict[str, Any]:
        return {
            f"{relation}__status": Payout.Status.PENDING,
            f"{relation}__attempted_at__isnull": True,
            f"{relation}__due_at__gt": now,
        }

    def still_waiting(payout: Payout | None) -> bool:
        # Read again per row: a registration's other instructors' rows (#780) come back with it.
        return (
            payout is not None
            and payout.status == Payout.Status.PENDING
            and payout.attempted_at is None
            and payout.due_at > now
            and not payout.is_settled
        )

    moved = [
        earning
        for earning in _earnings(
            unique_rows(_registrations().filter(**waiting("payouts"), is_pre_cms=False)),
            _bookings().filter(**waiting("payout")),
            _reservations().filter(**waiting("payout")),
            _cubby_payments().filter(**waiting("payout")),
        )
        if still_waiting(earning.payout) and cast(Payout, earning.payout).due_at != earning.due_at
    ]
    payouts = []
    for earning in moved:
        payout = cast(Payout, earning.payout)
        payout.due_at = earning.due_at
        payouts.append(payout)
    Payout.objects.bulk_update(payouts, ["due_at"])
    return len(payouts)


def in_snapshot(when: datetime, snapshots: list[tuple[Any, Any]]) -> bool:
    """True when ``when``'s local date falls in a snapshotted period: the test ``_send_one`` uses too."""
    day = timezone.localdate(when)
    return any(start <= day <= end for start, end in snapshots)


#: The ``Payout`` field each earning kind's source row goes in.
_SOURCE_FIELDS = {
    "class": "registration",
    "orientation": "orientation_booking",
    "reservation": "reservation",
    "cubby": "cubby_payment",
    "piece": "sale",
    "tour_credit": "tour_credit",
    "fine": "fine",
}


def by_payment(earnings: Iterable[Earning]) -> list[list[Earning]]:
    """``earnings`` grouped by the payment they share, in order: a class's instructors are one group (#780)."""
    groups: dict[tuple[str, int], list[Earning]] = {}
    for earning in earnings:
        groups.setdefault((earning.kind, earning.source.pk), []).append(earning)
    return list(groups.values())


def record_together(
    parts: list[Earning],
    accounts: dict[int, PayoutAccount],
    since: datetime | None,
    counted_in: ReconciliationSnapshot | None = None,
) -> int:
    """Record every share of one payment in one transaction, in order (#780), and return how many rows were made.

    A registration's rows are its frozen instructor list, so they are made all at once or not at
    all: a crash between two instructors' rows would otherwise freeze the list with one missing.
    """
    with transaction.atomic():
        return sum(_record(earning, accounts.get(earning.payee.pk), since, counted_in) for earning in parts)


def _record(
    earning: Earning,
    account: PayoutAccount | None,
    since: datetime | None,
    counted_in: ReconciliationSnapshot | None = None,
) -> bool:
    """Make the earning's ledger row: PENDING to send, or OWED_MANUALLY with the reason.

    ``counted_in`` is the snapshot freezing it (``freeze_split``); a share it puts on the
    Stripe side carries it, so a later rejection is flagged against that snapshot.
    """
    lookup: dict[str, Any] = {_SOURCE_FIELDS[earning.kind]: earning.source}
    if earning.kind in _MANY_PAYEE_KINDS:
        lookup["payee"] = earning.payee  # a row per instructor (#780), artist (#1484) or fine payee (#1676)
    payout, created = Payout.objects.get_or_create(**lookup, defaults=_row_fields(earning, account, since, counted_in))
    if created:
        _invite_if_unconnected(payout, account)
        _tell_admins_if_credit_owed(payout)
    return created


def _row_fields(
    earning: Earning,
    account: PayoutAccount | None,
    since: datetime | None,
    counted_in: ReconciliationSnapshot | None = None,
) -> dict[str, Any]:
    """A new row's fields for ``earning``: PENDING through Stripe, else OWED_MANUALLY with the reason."""
    through = goes_through_stripe(earning, account, since)
    return {
        "payee": earning.payee,
        "amount_cents": earning.share_cents,
        "due_at": earning.due_at,
        "status": Payout.Status.PENDING if through else Payout.Status.OWED_MANUALLY,
        "owed_reason": Payout.OwedReason.NOT_APPLICABLE if through else _owed_reason(earning, account),
        "counted_as_stripe_in": counted_in if through else None,
    }


def _invite_if_unconnected(payout: Payout, account: PayoutAccount | None) -> None:
    """Invite a new row's payee to set up payouts when they have not connected Stripe yet."""
    from billing.notifications import send_payouts_invite

    if payout.owed_reason == Payout.OwedReason.NOT_CONNECTED and (account is None or not account.is_connected):
        send_payouts_invite(payout)


def _tell_admins_if_credit_owed(payout: Payout) -> None:
    """A recorded tour credit goes in the Billing Administrators' 8 AM digest until they choose (#1311, #1896).

    One a snapshot records before it falls due waits for ``_tell_admins_of_credits_now_due``.
    """
    from billing.notifications import notify_admins_tour_credit_owed

    if payout.tour_credit_id is None or payout.status != Payout.Status.OWED_MANUALLY:
        return
    if payout.due_at <= timezone.now():
        notify_admins_tour_credit_owed(payout)


def _tell_admins_of_credits_now_due(now: datetime) -> None:
    """Put in the digest each credit a snapshot recorded before it fell due (#1896), once it has: nothing can be
    chosen before then, and the digest drops a line that is not open yet for good."""
    from billing.notifications import notify_admins_tour_credit_owed, tour_credit_told

    waiting = Payout.objects.filter(
        tour_credit__isnull=False,
        status=Payout.Status.OWED_MANUALLY,
        paid_by_hand_at__isnull=True,
        due_at__lte=now,
        created_at__lt=F("due_at"),
    ).select_related("payee", "tour_credit__new_member")
    for payout in waiting:
        if not tour_credit_told(payout):
            notify_admins_tour_credit_owed(payout)


def _owed_reason(earning: Earning, account: PayoutAccount | None) -> Payout.OwedReason:
    """Why a share Stripe does not send is owed by hand: the payment never went through Stripe, or the payee was not on.

    A tour credit (#1311) has no payment. It waits for an admin's choice (#1896), unless its earner has not finished
    Stripe signup: then it says so, which is what sends them the invite.
    """
    if earning.kind == "tour_credit":
        connected = account is not None and account.is_connected
        return Payout.OwedReason.AWAITING_CHOICE if connected else Payout.OwedReason.NOT_CONNECTED
    if not earning.paid_through_stripe:
        return Payout.OwedReason.NOT_THROUGH_STRIPE
    return Payout.OwedReason.NOT_CONNECTED


def _send_one(pk: int, now: datetime, snapshots: list[tuple[Any, Any]], run: PayoutRun) -> None:
    """Send, retry or give up on one row, holding its lock so an overlapping run skips it."""
    with transaction.atomic():
        if not _hold_source(pk):
            return  # being refunded, reduced or voided right now: the next run reads what is left
        payout = (
            Payout.objects.to_send(now)
            .in_current_mode()
            .select_for_update(skip_locked=True, of=("self",))
            .select_related(
                "registration__class_offering",
                "orientation_booking__orientation_type",
                "reservation__equipment",
                "cubby_payment",
                "sale",
                "tour_credit",
                "fine",
                "payee",
            )
            .filter(pk=pk)
            .first()
        )
        if payout is None:
            return
        if payout.status == Payout.Status.FAILED:
            if not _retry_failed(payout, snapshots, run):
                return
        else:
            earnings = _current_earnings(payout)
            due_at = _moved_later(payout, earnings, now)
            if due_at is not None:
                _hold(payout, due_at, run)  # without a definite answer it waits; the stale path decides
                return
            if not _refresh_amount(payout, earnings, run):
                return
            payout.send()
        if payout.status == Payout.Status.SENT:
            run.sent += 1
        else:
            run.failed += 1


def _hold_source(payout_pk: int) -> bool:
    """Lock the payment behind a share before it is sent; False when somebody else holds it.

    A refund or a decision on a fine locks the payment, then its shares, but cannot lock a share recorded since. So a
    send takes the payment too: it never reads an amount that is being changed. The payment first, the order they take.
    """
    source = Payout.objects.get(pk=payout_pk).source
    rows = type(source)._default_manager.select_for_update(no_key=True, skip_locked=True).filter(pk=source.pk)
    return bool(rows.values_list("pk", flat=True))


def _retry_failed(payout: Payout, snapshots: list[tuple[Any, Any]], run: PayoutRun) -> bool:
    """Retry a rejected transfer under the caller's lock; False when it is not retried this run.

    A share paid in snapshotted dates is given up instead, unless part of it was sent; a credit an admin chose to
    send (#1896) is retried until a snapshot covers the day they chose, since it may have waited past its own
    month's. One with nothing left to pay (a refund, or a class with no session left, #993) is never owed by hand:
    ``_hold`` records it NOTHING_DUE.
    """
    earnings = _current_earnings(payout)
    if not earnings:
        _hold(payout, None, run)
        return False
    if in_snapshot(payout.stripe_chosen_at or payout.paid_on, snapshots):
        try:
            gave_up = payout.give_up()
        except stripe.StripeError:  # Stripe can't be asked: try again next run
            return False
        if gave_up or payout.status == Payout.Status.SENT:
            run.gave_up += gave_up
            return False
        # Part of it was sent, so the rest is still Stripe's to send.
    if not _refresh_amount(payout, earnings, run):  # a retry uses a new key, so it may carry a new amount
        return False
    payout.retry()
    return True


def _give_up_stale(pk: int, now: datetime, run: PayoutRun) -> None:
    """Owe by hand a share still PENDING ``PAYOUT_SEND_WINDOW`` after it fell due, under its payment's lock and its own.

    When Stripe can't be asked whether it was sent, it is neither owed nor written off: the admins are alerted once.
    """
    with transaction.atomic():
        if not _hold_source(pk):
            return
        payout = (
            Payout.objects.stale(now)
            .in_current_mode()
            .select_for_update(skip_locked=True, of=("self",))
            .filter(pk=pk)
            .first()
        )
        if payout is None:
            return
        earnings = _current_earnings(payout)
        due_at = _moved_later(payout, earnings, now)
        if due_at is not None or not earnings:
            # Its class moved later or has no session left (#993): never owed by hand for a class not held.
            if not _hold(payout, due_at, run):
                payout.alert_unsendable()
            return
        since = "falling due" if payout.stripe_chosen_at is None else "being chosen"
        if payout.failure_reason and payout.failure_reason != PAYOUT_LOOKUP_UNREACHABLE:
            reason = f"Not sent within 3 days of {since}. Stripe's last answer: {payout.failure_reason}"
        else:
            reason = f"Not sent within 3 days of {since}: payouts were off."
        try:
            if payout.give_up(reason):
                run.gave_up += 1
        except stripe.StripeError:
            payout.alert_unsendable()


def _rejected_choices(now: datetime) -> PayoutQuerySet:
    """Credits an admin chose to send (#1896) that Stripe rejected, ``PAYOUT_SEND_WINDOW`` past the choice."""
    return Payout.objects.filter(
        status=Payout.Status.FAILED, stripe_chosen_at__lt=now - PAYOUT_SEND_WINDOW
    ).in_current_mode()


def _give_up_rejected_choice(pk: int, now: datetime, run: PayoutRun) -> None:
    """Put a rejected credit back in Owed now, under its row lock, unless an earlier transfer landed (#1896)."""
    with transaction.atomic():
        if not _hold_source(pk):
            return
        payout = _rejected_choices(now).select_for_update(skip_locked=True, of=("self",)).filter(pk=pk).first()
        if payout is None:
            return
        with contextlib.suppress(stripe.StripeError):  # Stripe can't be asked: try again next run
            if payout.give_up():
                run.gave_up += 1


def _moved_later(payout: Payout, earnings: list[Earning], now: datetime) -> datetime | None:
    """The new due date of a share Stripe never tried whose class moved past ``now`` (#993), else None.

    ``refresh_unsent_due_dates`` re-dates only a row still ahead of ``now``; one whose old date passed
    while the job was down is caught here, under the row lock, before it is sent or given up. A
    settled share's ``Earning.due_at`` is its recorded date, so it never moves here.
    """
    if payout.attempted_at is not None or not earnings:
        return None
    due_at = earnings[0].due_at
    return due_at if due_at > now else None


def _hold(payout: Payout, due_at: datetime | None, run: PayoutRun) -> bool:
    """``Payout.hold_unsent`` under the caller's lock: re-dated to ``due_at``, NOTHING_DUE when None, or SENT when an
    earlier attempt landed. False when Stripe can't be asked, and then nothing changed."""
    try:
        payout.hold_unsent(due_at)
    except _UNANSWERED:
        return False
    except stripe.StripeError:
        payout.alert_unsendable()  # a refused lookup will not fix itself
        return False
    if payout.status == Payout.Status.SENT:
        run.sent += 1
    return True


def _current_earnings(payout: Payout) -> list[Earning]:
    """``payout``'s share as the split reads it now: its earning, or none when nothing is left to pay."""
    if payout.registration_id is not None:
        # This instructor's part only (#780): the registration is an earning per instructor.
        return [
            earning
            for earning in _earnings(_registrations().filter(pk=payout.registration_id), [])
            if earning.payee.pk == payout.payee_id
        ]
    if payout.reservation_id is not None:
        return _earnings([], [], _reservations().filter(pk=payout.reservation_id))
    if payout.cubby_payment_id is not None:
        # A refund since it was recorded leaves no earning: nothing is due (#979).
        return _earnings([], [], (), _cubby_payments().filter(pk=payout.cubby_payment_id))
    if payout.sale_id is not None:
        sales = _sales().filter(pk=payout.sale_id)
        return [earning for earning in _earnings([], [], (), (), sales) if earning.payee.pk == payout.payee_id]
    if payout.tour_credit_id is not None:
        return _earnings([], [], tour_credits=_tour_credits().filter(pk=payout.tour_credit_id))
    if payout.fine_id is not None:
        fines = _earnings([], [], fines=_fines().filter(pk=payout.fine_id))
        return [earning for earning in fines if earning.payee.pk == payout.payee_id]
    return _earnings([], _bookings().filter(pk=payout.orientation_booking_id))


def _refresh_amount(payout: Payout, earnings: list[Earning] | None = None, run: PayoutRun | None = None) -> bool:
    """Before every attempt, re-read the share: a refund since it was recorded lowers it.

    ``earnings`` is ``_current_earnings(payout)`` when the caller already read it under the row lock.

    A row frozen by a snapshot can wait weeks for its class, and a retry can follow a refund. Returns
    False, after ``_hold`` recorded NOTHING_DUE (or found it sent), when nothing is left to send.

    A reservation's share (#749) is sent only once it is CONFIRMED: a request still awaiting
    approval is held (False, nothing recorded, tried again next run), and a declined or
    cancelled one is NOTHING_DUE, since nobody used the time. A paid season cancelled after it
    started kept its payment (#1095, ``kept_payment``), so its share is sent like a confirmed one.
    """
    from membership.models import EquipmentReservation

    run = run or PayoutRun()
    if payout.reservation_id is not None:
        status = cast("Any", payout.reservation).status
        if status == EquipmentReservation.Status.PENDING_APPROVAL:
            return False
        if status != EquipmentReservation.Status.CONFIRMED and not cast("Any", payout.reservation).kept_payment:
            _hold(payout, None, run)
            return False
    if earnings is None:
        earnings = _current_earnings(payout)
    share = earnings[0].share_cents if earnings else 0
    if share <= 0:
        _hold(payout, None, run)
        return False
    if share != payout.amount_cents:
        payout.amount_cents = share
        payout.save(update_fields=["amount_cents"])
    return True


def freeze_split(snapshot: ReconciliationSnapshot, window: Any) -> None:
    """Bind a month-end snapshot's split into the ledger (#662, #985), before its results are read.

    Every instructor, orientor and manager share paid in ``window`` gets its ``Payout`` row now,
    even if its class or reservation is weeks away: on the Stripe side a PENDING row tied to
    ``snapshot`` (sent once due, whenever payouts are on), otherwise an OWED_MANUALLY row (never
    sent). So does every share paid earlier that fell due in ``window`` (#985), which this
    snapshot's Owed now pulls in. A transfer of either still FAILED at this moment is given up
    and owed by hand in this snapshot's dates, so it stops retrying and nobody is left to pay it.
    So is one of a tour credit an admin chose to send in ``window`` (#1896), whichever month it is owed in.
    The snapshot's results are then read from these rows, so nothing can contradict them later.
    """
    from membership.models import OrientationBooking

    paid_in = _earnings(
        _registrations().filter(confirmed_at__gte=window.start_dt, confirmed_at__lt=window.end_dt, is_pre_cms=False),
        _bookings().filter(OrientationBooking.money_between_q(window.start_dt, window.end_dt)),
        _reservations().filter(created_at__gte=window.start_dt, created_at__lt=window.end_dt),
        _cubby_payments().filter(paid_at__gte=window.start_dt, paid_at__lt=window.end_dt),
        _sales().filter(sold_at__gte=window.start_dt, sold_at__lt=window.end_dt),
        _tour_credits().filter(created_at__gte=window.start_dt, created_at__lt=window.end_dt),
        _fines().filter(paid_at__gte=window.start_dt, paid_at__lt=window.end_dt),
    )
    periods = snapshotted_by_due()
    earlier = [
        earning
        for earning in _fell_due_in(window)
        if window.start_dt <= owed_from(earning.due_at, periods) < window.end_dt
    ]
    accounts = _accounts([*paid_in, *earlier])
    since = _payouts_since()
    recorded = [earning for earning in paid_in if earning.payout is not None]
    for parts in by_payment(paid_in):
        record_together([earning for earning in parts if earning.payout is None], accounts, since, snapshot)
    paid_rows = Q(pk__in=[cast(Payout, earning.payout).pk for earning in recorded])
    _give_up_rejected(paid_rows)
    for payout in _locked(paid_rows & Q(status=Payout.Status.PENDING)):
        payout.counted_as_stripe_in = snapshot
        payout.save(update_fields=["counted_as_stripe_in"])
    for parts in by_payment(earlier):
        record_together([earning for earning in parts if earning.payout is None], accounts, since)
    fell_due = Q(pk__in=[earning.payout.pk for earning in earlier if earning.payout is not None])
    chosen = Q(stripe_chosen_at__gte=window.start_dt, stripe_chosen_at__lt=window.end_dt)
    _give_up_rejected(fell_due | chosen)


def _give_up_rejected(rows: Q) -> None:
    """Give up, for a snapshot, each of ``rows`` whose transfer is still FAILED, unless Stripe sent it after all (#1920).

    One whose payment somebody holds, or that Stripe can't be asked about, keeps retrying: the send job gives it up.
    """
    rejected = Q(status=Payout.Status.FAILED)
    for pk in list(Payout.objects.filter(rows & rejected).order_by("pk").values_list("pk", flat=True)):
        if not _hold_source(pk):
            continue
        for payout in _locked(Q(pk=pk) & rejected):
            with contextlib.suppress(stripe.StripeError, ImproperlyConfigured):  # no key is no answer either
                payout.give_up(by_snapshot=True)


def _locked(rows: Q) -> QuerySet[Payout]:
    """The payouts matching ``rows``, locked. The send job may be retrying one as a snapshot is taken: this waits for it
    and matches the row again, so one just sent is left alone and never owed by hand as well."""
    return Payout.objects.select_for_update(of=("self",)).filter(rows).order_by("pk")


def _fell_due_in(window: Any) -> list[Earning]:
    """Earnings paid before ``window`` that may fall due inside it: by the recorded ``Payout.due_at``
    once there is a row, else by the base ``run_payouts`` uses; or owed in it after a snapshot froze
    the day they fell due (``owed_after_snapshot``, #993). The caller tests ``owed_from``."""
    from membership.models import OrientationBooking

    periods = snapshotted_by_due()

    def fell_due(relation: str = "payout") -> Q:
        return fell_due_between(window.start_dt, window.end_dt, relation) | owed_after_snapshot(
            window.start_dt, periods, relation
        )

    due = fell_due()
    return _earnings(
        unique_rows(
            _registrations()
            .filter(confirmed_at__lt=window.start_dt, is_pre_cms=False)
            .annotate(due_base=Greatest("first_session_at", "confirmed_at"))
            .filter(fell_due("payouts"))
        ),
        _bookings()
        .filter(OrientationBooking.money_before_q(window.start_dt))
        .annotate(due_base=Greatest("slot__starts_at", OrientationBooking.money_at_expression()))
        .filter(due),
        _reservations()
        .filter(created_at__lt=window.start_dt)
        .annotate(due_base=Greatest("starts_at", "created_at"))
        .filter(due),
        # Nothing is taught: a cubby share falls due 48 hours after payment (#979).
        _cubby_payments().filter(paid_at__lt=window.start_dt).annotate(due_base=F("paid_at")).filter(due),
        # Nor is a piece sold (#1484); a sale has a row per artist, like a registration.
        unique_rows(
            _sales().filter(sold_at__lt=window.start_dt).annotate(due_base=F("sold_at")).filter(fell_due("payouts"))
        ),
        # Nor is a tour credit (#1311): it falls due 48 hours after it was recorded.
        _tour_credits().filter(created_at__lt=window.start_dt).annotate(due_base=F("created_at")).filter(due),
        # Nor is a fine (#1676); it has a row per payee, like a sale.
        unique_rows(
            _fines().filter(paid_at__lt=window.start_dt).annotate(due_base=F("paid_at")).filter(fell_due("payouts"))
        ),
    )


def fell_due_between(start: datetime, end: datetime, relation: str = "payout") -> Q:
    """A filter on a source annotated with ``due_base``: its share falls due in ``[start, end)`` (#985).

    The recorded ``Payout.due_at`` once the share is settled (``Payout.is_settled``), else
    ``due_base`` plus ``PAYOUT_DELAY``, as ``Earning.due_at`` reads it. ``relation`` is the
    source's path to its rows: ``"payouts"`` for a registration, whose instructors each have one
    (#780); the filter then matches when any of them does, and may list it once per row
    (``unique_rows``).
    """
    settled = _settled(relation)
    moving = Q(due_base__gte=start - PAYOUT_DELAY, due_base__lt=end - PAYOUT_DELAY) & ~settled
    return moving | (settled & Q(**{f"{relation}__due_at__gte": start, f"{relation}__due_at__lt": end}))


def _settled(relation: str) -> Q:
    """A filter on a source: its share's ``Payout`` row is settled (``Payout.is_settled``)."""
    return (
        Q(**{f"{relation}__counted_owed_in__isnull": False})
        | Q(**{f"{relation}__owed_since__isnull": False})
        | Q(**{f"{relation}__status__in": Payout.SETTLED_STATUSES})
        | Q(**{f"{relation}__paid_by_hand_at__isnull": False})
    )


class FrozenDates(NamedTuple):
    """The dates a snapshot covers, and when they were first frozen."""

    start: date
    end: date
    frozen_at: datetime


def snapshotted_by_due() -> list[FrozenDates]:
    """The dates of every snapshot taken since #985, which counted Owed now by the window a share fell due in.

    A retaken one was first frozen when the snapshot it replaced was (``FIRST_TAKEN_KEY``, #1916).
    """
    from billing.reconciliation import FIRST_TAKEN_KEY, SPLIT_BY_DUE_KEY

    rows = ReconciliationSnapshot.objects.filter(results__has_key=SPLIT_BY_DUE_KEY).values_list(
        "period_start", "period_end", "taken_at", f"results__{FIRST_TAKEN_KEY}"
    )
    return [
        FrozenDates(start, end, datetime.fromisoformat(first) if first else taken_at)
        for start, end, taken_at, first in rows
    ]


def owed_from(due_at: datetime, periods: list[FrozenDates]) -> datetime:
    """When a share due at ``due_at`` and counted by no snapshot becomes owed (#993).

    ``due_at`` itself, unless a snapshot in ``periods`` (``snapshotted_by_due``) already froze that
    day: a class date corrected into those dates after the snapshot was taken would then never be
    counted, so the share is owed from the first day after the run of snapshotted dates holding it.
    """
    from billing.payments_panel import PanelWindow

    day = timezone.localdate(due_at)
    covering = [frozen.end for frozen in periods if frozen.start <= day <= frozen.end]
    if not covering:
        return due_at
    while covering:
        day = max(covering) + timedelta(days=1)
        covering = [frozen.end for frozen in periods if frozen.start <= day <= frozen.end]
    return PanelWindow(start=day, end=day).start_dt


def owed_after_snapshot(start: datetime, periods: list[FrozenDates], relation: str = "payout") -> Q:
    """A filter on a source annotated with ``due_base``: its share, owed by hand and not settled, or marked paid
    since (#1916), fell due before ``start`` on or after the first day a snapshot in ``periods`` covers (#993).

    Such a share may be owed in a window starting at ``start`` (``owed_from``); the caller tests that.
    A share on the Stripe side is left to the send job. Matches nothing when no snapshot was taken
    since #985.
    """
    from billing.payments_panel import PanelWindow

    if not periods:
        return Q(pk__in=[])
    first = min(frozen.start for frozen in periods)
    since = PanelWindow(start=first, end=first).start_dt
    by_hand = Q(**{f"{relation}__isnull": True}) | Q(**{f"{relation}__status": Payout.Status.OWED_MANUALLY})
    owed = Q(due_base__gte=since - PAYOUT_DELAY, due_base__lt=start - PAYOUT_DELAY) & by_hand & ~_settled(relation)
    paid = Q(
        **{
            # It moved past a snapshot, so it was paid once those dates were over: never before ``start``.
            f"{relation}__paid_by_hand_at__gte": start,
            f"{relation}__due_at__gte": since,
            f"{relation}__due_at__lt": start,
        }
    )
    return owed | paid


def mark_counted_owed(
    snapshot: ReconciliationSnapshot, result: ReconciliationResult, *, replacing: ReconciliationSnapshot | None = None
) -> None:
    """Tie every share ``snapshot`` counts in Owed now to it, so no later report counts it again (#985).

    ``result`` is the snapshot's own reconciliation, read after ``freeze_split`` gave every such
    share its ``Payout`` row. Each share by its payee too, since a class's instructors each have a
    row that may be owed in different dates (#780). One update per source kind.

    A share ``replacing`` counted, the snapshot a retake is about to delete, moves to ``snapshot`` when it is still
    owed in these dates or was paid from them (#1916). One ``snapshot`` leaves out does not, so it can be owed later.
    """
    from billing.reconciliation import owed_shares, settled_shares

    _tie_to(snapshot, owed_shares(result), Q(counted_owed_in__isnull=True))
    if replacing is not None:
        _tie_to(snapshot, [*owed_shares(result), *settled_shares(result)], Q(counted_owed_in=replacing))


def _tie_to(snapshot: ReconciliationSnapshot, counted: Iterable[tuple[TransactionLine, Any]], rows: Q) -> None:
    """Pin to ``snapshot`` the payouts of the ``counted`` shares that also match ``rows``."""
    shares: dict[str, Q] = {}
    for line, key in counted:
        field_name = _SOURCE_FIELDS[line.source_kind]
        share = Q(**{field_name: line.source_pk, "payee_id": key[1]})
        shares[field_name] = shares[field_name] | share if field_name in shares else share
    for share in shares.values():
        Payout.objects.filter(share, rows).update(counted_owed_in=snapshot)


# ---------------------------------------------------------------------------
# Reading: the Payouts tab's earnings list and the Reconciliation split
# ---------------------------------------------------------------------------


#: Earning kinds the Payouts tab shows one row per payment for, under the earning's own sub line.
_OWN_ROW_KINDS = ("reservation", "cubby", "piece", "tour_credit", "fine")


@dataclass
class EarningRow:
    """One line of the Payouts tab: earnings for the same thing, taught the same day, in the same state."""

    item: str
    taught_on: Any
    state: str  # "upcoming" | "sent" | "owed" | "waiting" | "paid" | "taken_back" | "not_owed"
    label: str
    badge: str  # the pl-status-badge modifier
    amount_cents: int = 0
    count: int = 0
    payers: list[str] = field(default_factory=list)
    kind: str = "class"
    note: str = ""  # a reservation's own sub line (#749)

    @property
    def detail(self) -> str:
        """ "3 students" for a class; the member's name for a single orientation; "2 hours, Jane D." for a
        reservation; "Ceramics Guild, Jane D." for a cubby payment; "Piece sale" for a piece sale; "Tour credit:
        toured Olivia V., joined Nov 30" for a tour credit (#1311); the guild's name for a fine's labor or parts."""
        if self.kind in _OWN_ROW_KINDS:
            return self.note
        if self.kind == "orientation" and self.count == 1:
            return self.payers[0]
        noun = "student" if self.kind == "class" else "person"
        return f"{self.count} {noun}{'' if self.count == 1 else 's'}"


@dataclass
class EarningsList:
    """The Payouts tab's earnings card: rows, newest taught first, and the totals. ``waiting_cents`` is tour and
    referral credits nobody has chosen how to pay yet (#1896)."""

    rows: list[EarningRow]
    upcoming_cents: int
    sent_this_month_cents: int
    owed_cents: int
    waiting_cents: int = 0


def _held_credit_state(payout: Payout | None) -> tuple[str, str, str]:
    """(state, label, badge) for a tour or referral credit Stripe does not have (#1896): waiting, or how it was settled.

    It names no day and no bank: an admin has not chosen yet.
    """
    if payout is None or payout.paid_by_hand_at is None:
        return "waiting", "Not paid yet", "muted"
    how = "Paid by credit" if payout.is_paid_by_credit else "Paid by hand"
    return "paid", f"{how} {_short_day(payout.paid_by_hand_at)}", "ok"


def _state(earning: Earning, account: PayoutAccount | None, since: datetime | None) -> tuple[str, str, str]:
    """(state, label, badge) for one earning as its payee sees it."""
    payout = earning.payout
    if earning.kind == "tour_credit" and (payout is None or payout.status == Payout.Status.OWED_MANUALLY):
        return _held_credit_state(payout)
    if payout is None:
        if goes_through_stripe(earning, account, since):
            return (
                "upcoming",
                f"Sends {timezone.localtime(earning.due_at):%a %b} {timezone.localtime(earning.due_at).day}",
                "warn",
            )
        return "owed", "Paid at month end", "muted"
    if payout.status == Payout.Status.SENT:
        sent = timezone.localtime(payout.sent_at)
        return "sent", f"Sent {sent:%b} {sent.day}", "ok"
    if payout.status == Payout.Status.TAKEN_BACK:
        return "taken_back", "Taken back", "fail"
    if payout.status == Payout.Status.OWED_MANUALLY:
        return "owed", "Paid at month end", "muted"
    if payout.status == Payout.Status.NOTHING_DUE:
        return "nothing_due", "Nothing due", "muted"
    return "upcoming", "Sending", "warn"


_SENT_STATUSES = frozenset({Payout.Status.SENT, Payout.Status.TAKEN_BACK})


def _earning_lines(
    earning: Earning, payout: Payout | None, account: PayoutAccount | None, since: datetime | None
) -> list[tuple[str, str, str, int]]:
    """(state, label, badge, cents) lines for one earning on the Payouts tab.

    A share refunds took back shows twice: Sent for what went out, Taken back for the part
    reversed, so a partial take back still shows the part the payee keeps. An old class site
    signup's share (#1003) is Not owed, recorded or not, and counts in no total. A piece sale refunded
    in full before its share was sent (#1744) is Refunded at $0 and counts in no total either.
    """
    if earning.pre_cms:
        return [("not_owed", "Not owed", "muted", earning.share_cents)]
    if payout is not None and payout.status in _SENT_STATUSES and payout.sent_at is not None:
        sent = timezone.localtime(payout.sent_at)
        lines = [("sent", f"Sent {sent:%b} {sent.day}", "ok", payout.amount_cents)]
        if payout.reversed_cents:
            lines.append(("taken_back", "Taken back", "fail", -payout.reversed_cents))
        return lines
    if earning.refunded_sale:
        return [("refunded", "Refunded", "muted", 0)]
    state, label, badge = _state(earning, account, since)
    return [(state, label, badge, earning.share_cents)]


def payee_earnings(member: Member, now: datetime | None = None) -> EarningsList:
    """What ``member`` earned: taught in the last 60 days or still to come, each earning in one row.

    A class's registrations taught the same day share a row; each reservation, cubby payment,
    piece sale (#1484), tour or referral credit (#1311) and share of a fine (#1676) is its own row.
    """
    now = now or timezone.now()
    floor = now - EARNINGS_LOOKBACK
    from classes.models import Registration

    mine = Registration.objects.filter(_class_payee_is(member)).values("pk")
    earnings = _earnings(
        _registrations().filter(pk__in=mine, first_session_at__gte=floor),
        _bookings().filter(oriented_by=member, slot__starts_at__gte=floor),
        _reservations().filter(_reservation_payee_is(member), starts_at__gte=floor),
        _cubby_payments().filter(payee=member, paid_at__gte=floor),
        _sales().filter(artist_shares__member=member, sold_at__gte=floor),
        _tour_credits().filter(earner=member, created_at__gte=floor),
        unique_rows(_fines().filter(splits__member=member, paid_at__gte=floor)),
        keep_refunded_sales=True,
    )
    account = PayoutAccount.for_member(member)
    since = _payouts_since()
    rows: dict[tuple[Any, ...], EarningRow] = {}
    upcoming = sent_this_month = owed = waiting = 0
    this_month = timezone.localtime(now).strftime("%Y-%m")
    for earning in earnings:
        if earning.payee.pk != member.pk:
            continue  # a co-instructor's part of the same registration (#780), a co-artist's of a sale, or a fine's other payee's
        payout = earning.payout
        taught_on = timezone.localtime(earning.taught_at).date()
        for state, label, badge, amount in _earning_lines(earning, payout, account, since):
            own = earning.source.pk if earning.kind in _OWN_ROW_KINDS else None
            key = (earning.kind, earning.item, taught_on, state, label, own)
            row = rows.setdefault(
                key,
                EarningRow(earning.item, taught_on, state, label, badge, kind=earning.kind, note=earning.detail),
            )
            row.amount_cents += amount
            row.count += 1
            row.payers.append(earning.payer)
            if state == "upcoming":
                upcoming += amount
            elif state == "owed":
                owed += amount
            elif state == "waiting":
                waiting += amount
        if (
            not earning.pre_cms
            and payout is not None
            and payout.sent_at is not None
            and payout.status in _SENT_STATUSES
        ):
            if timezone.localtime(payout.sent_at).strftime("%Y-%m") == this_month:
                sent_this_month += payout.amount_cents - payout.reversed_cents  # what the payee keeps
    ordered = sorted(rows.values(), key=lambda row: (row.taught_on, row.item), reverse=True)
    return EarningsList(ordered, upcoming, sent_this_month, owed, waiting)


@dataclass(frozen=True)
class ArtistSale:
    """One sale of a piece as one of its artists sees it on Sell Your Work (#1484, part 7)."""

    piece_pk: int
    sold_at: datetime
    price_cents: int
    share_cents: int
    label: str
    badge: str  # the pl-status-badge modifier


def artist_sales(member: Member) -> defaultdict[int, list[ArtistSale]]:
    """``member``'s share of each sale of their pieces, newest first, by piece pk (#1484, part 7); a piece with no
    sale reads an empty list.

    The share is the sale's exact split (#1586) and its payout status the Payouts tab's own
    (``_earning_lines``): Sends <day>, Sending, Sent <day>, Paid at month end, or Refunded at $0 (#1744). A fixed
    number of queries for any number of sales.
    """
    account = PayoutAccount.for_member(member)
    since = _payouts_since()
    rows: list[ArtistSale] = []
    for earning in _earnings((), (), (), (), _sales().filter(artist_shares__member=member), keep_refunded_sales=True):
        if earning.payee.pk != member.pk:
            continue  # a co-artist's part of the same sale
        _state, label, badge, cents = _earning_lines(earning, earning.payout, account, since)[0]
        sale = earning.source
        rows.append(ArtistSale(sale.piece_id, sale.sold_at, sale.price_cents, cents, label, badge))
    by_piece: defaultdict[int, list[ArtistSale]] = defaultdict(list)
    for row in sorted(rows, key=attrgetter("sold_at"), reverse=True):
        by_piece[row.piece_pk].append(row)
    return by_piece


@dataclass(frozen=True)
class PayoutBadge:
    """A payout state's words and its ``pl-status-badge`` modifier, for the Reconciliation tab (#905)."""

    label: str
    tone: str  # "ok" | "warn" | "fail" | "muted"


def account_badge(account: PayoutAccount | None) -> PayoutBadge:
    """What a producer row on Reconciliation says about its payee's automatic payouts.

    ``account`` is the payee's account in the current Stripe mode, or None when they never
    started signup.
    """
    if account is None:
        return PayoutBadge("Paid by hand", "muted")
    if account.status == PayoutAccount.Status.ACTIVE:
        if account.active_since is None:
            return PayoutBadge("Automatic payouts on", "ok")
        since = timezone.localtime(account.active_since)
        return PayoutBadge(f"Automatic payouts on since {since:%b} {since.day}, {since.year}", "ok")
    if account.status == PayoutAccount.Status.PAUSED:
        return PayoutBadge("Paused by Stripe", "fail")
    return PayoutBadge("Stripe signup not finished", "warn")


class LineState(models.TextChoices):
    """How one Reconciliation line's producer share is paid (#905, #985)."""

    SENT = "sent", "Sent through Stripe"
    TAKEN_BACK = "taken_back", "Sent through Stripe, refund taken back"
    SENDING = "sending", "Sending through Stripe"
    UNCONFIRMED = "unconfirmed", "Not sent, Stripe unreachable"
    RETRYING = "retrying", "Transfer failed, Stripe retrying, do not pay by hand"
    OWED = "by_hand", "Owed now"
    PAID_BY_HAND = "paid_by_hand", "Paid by hand"
    PAID_BY_CREDIT = "paid_by_credit", "Paid by credit"
    NOT_DUE = "not_due", "Not yet due"
    STRIPE_NOT_DUE = "stripe_not_due", "Not yet due, Stripe sends it"
    DUE_LATER = "due_later", "Owed after these dates"
    PRE_CMS = "pre_cms", "Not owed"


@dataclass(frozen=True)
class LinePayout:
    """How one class, orientation or reservation line's producer share is paid (#905, #985).

    ``state`` is one of :class:`LineState`:

    - SENT: Stripe accepted the transfer (``sent_at`` set when it did).
    - TAKEN_BACK: sent, then a refund took some or all of it back.
    - SENDING: going through Stripe and due: recorded PENDING (the send job's next run sends it),
      or due and not recorded yet (the job records it within its 15 minute tick). The transfer is
      in flight, so it counts in Sent through Stripe.
    - UNCONFIRMED: pending, but Stripe could not be reached to check whether it was sent.
    - STRIPE_NOT_DUE: going through Stripe once ``due_at`` passes, nothing sent yet: Not yet due,
      never Sent through Stripe (#985: a scheduled share read as money sent).
    - RETRYING: Stripe rejected the transfer and the send job retries it daily until it gives
      up (``PayoutQuerySet.to_send``). Paying it by hand would pay it twice, so it counts in its
      own Stripe retrying figure, never in Owed now; a month-end snapshot gives it up and owes it
      by hand first (``ReconciliationSnapshot.take``).
    - OWED: paid by hand, and ``due_at`` has passed.
    - PAID_BY_HAND: an OWED share the treasurer marked paid by hand (#1249, ``paid_by_hand_at``).
      It counts in Paid by hand, in the window whose Owed now it left (``paid_in``).
    - PAID_BY_CREDIT: an OWED tour or referral credit an admin marked paid by credit (#1774): taken as
      credit on a membership, so no money left Past Lives. It is closed, and counts in no money column.
    - NOT_DUE: paid by hand, and ``due_at`` is still ahead, or None for a class with no sessions.
    - PRE_CMS: a share of an old class site signup (#1003). That money is in the old Stripe
      account, so it counts in no column, is never sent and is never marked paid by hand.
    - DUE_LATER: an OWED share seen in a Reconciliation window ``owed_at`` is not in. It counts
      in the Owed now of the window ``owed_at`` falls in, so here it counts in no column and is
      not to be paid from this window (``for_window``).

    ``due_at`` is the share's ``Earning.due_at``, the one rule the Stripe payouts follow too.
    ``owed_at`` places an OWED share in the one window whose Owed now counts it (#985): the end
    of the snapshot that already counted it, else when Stripe gave it up (``Payout.owed_since``),
    else ``due_at``, moved past any snapshot that froze that day before its date was corrected into
    it (``owed_from``, #993).
    """

    state: LineState
    sent_at: datetime | None = None
    due_at: datetime | None = None
    owed_at: datetime | None = None
    paid_by_hand_at: datetime | None = None
    can_send: bool = False
    """An unsettled tour or referral credit whose earner Stripe can pay now, so an OWED line offers Send through
    Stripe (#1896, ``credit_can_be_sent``)."""

    @property
    def through_stripe(self) -> bool:
        """True when the share counts in Sent through Stripe."""
        return self.state in _THROUGH_STRIPE_LINE_STATES

    @property
    def owed(self) -> bool:
        """True when the share counts in Owed now, for the window its ``due_at`` falls in."""
        return self.state == LineState.OWED

    @property
    def not_due(self) -> bool:
        """True when the share counts in Not yet due, whoever pays it once due."""
        return self.state in (LineState.NOT_DUE, LineState.STRIPE_NOT_DUE)

    @property
    def retrying(self) -> bool:
        """True when the share counts in Stripe retrying: not to be paid by hand."""
        return self.state == LineState.RETRYING

    @property
    def paid_by_hand(self) -> bool:
        """True when the treasurer marked the share paid by hand (#1249)."""
        return self.state == LineState.PAID_BY_HAND

    @property
    def paid_by_credit(self) -> bool:
        """True when an admin marked the tour or referral credit paid by credit (#1774)."""
        return self.state == LineState.PAID_BY_CREDIT

    def credit_in(self, start: datetime, end: datetime) -> bool:
        """True when this credit was marked paid by credit and counts in the Paid by credit of ``[start, end)`` (#1774):
        the window whose Owed now counted it before it was marked, as ``paid_in``."""
        return self.state == LineState.PAID_BY_CREDIT and self.owed_at is not None and start <= self.owed_at < end

    def for_window(self, start: datetime, end: datetime) -> LinePayout:
        """This state as a Reconciliation window ``[start, end)`` shows it: Owed now only if ``owed_at`` is inside."""
        if self.state == LineState.OWED and not self.owed_in(start, end):
            return replace(self, state=LineState.DUE_LATER)
        return self

    def owed_in(self, start: datetime, end: datetime) -> bool:
        """True when this share counts in the Owed now of the window ``[start, end)``."""
        return self.state == LineState.OWED and self.owed_at is not None and start <= self.owed_at < end

    def paid_in(self, start: datetime, end: datetime) -> bool:
        """True when this share was marked paid by hand and counts in the Paid by hand of ``[start, end)`` (#1249):
        the window whose Owed now counted it before it was paid."""
        return self.state == LineState.PAID_BY_HAND and self.owed_at is not None and start <= self.owed_at < end

    @property
    def badge(self) -> PayoutBadge:
        """The line's Transaction Detail badge, days written as "Oct 14"."""
        return PayoutBadge(self._words(_short_day), _LINE_TONES[self.state])

    @property
    def export_label(self) -> str:
        """The same words for a spreadsheet (#910), days in Pacific time as "2026-10-14"."""
        return self._words(_iso_day)

    def _words(self, day: Callable[[datetime], str]) -> str:
        """The state in words; ``day`` writes a date the way the surface does."""
        if self.state in (LineState.SENT, LineState.TAKEN_BACK):
            words = "Sent through Stripe" if self.sent_at is None else f"Sent through Stripe {day(self.sent_at)}"
            return f"{words}, refund taken back" if self.state == LineState.TAKEN_BACK else words
        if self.state == LineState.OWED and self.due_at is not None:
            return f"Owed now, fell due {day(self.due_at)}"
        if self.state == LineState.PAID_BY_HAND and self.paid_by_hand_at is not None:
            return f"Paid by hand {day(self.paid_by_hand_at)}"
        if self.state == LineState.PAID_BY_CREDIT and self.paid_by_hand_at is not None:
            return f"Paid by credit {day(self.paid_by_hand_at)}"
        if self.state == LineState.DUE_LATER and self.owed_at is not None:
            return f"Owed from {day(self.owed_at)}, after these dates"
        if self.state == LineState.NOT_DUE:
            if self.due_at is None:
                return "Not yet due, no class date yet"
            return f"Not yet due, falls due {day(self.due_at)}"
        if self.state == LineState.STRIPE_NOT_DUE and self.due_at is not None:
            return f"Not yet due, Stripe sends it {day(self.due_at)}"
        return str(self.state.label)


def _short_day(when: datetime) -> str:
    local = timezone.localtime(when)
    return f"{local:%b} {local.day}"


def _iso_day(when: datetime) -> str:
    return timezone.localtime(when).date().isoformat()


_LINE_TONES = {
    LineState.SENT: "muted",
    LineState.TAKEN_BACK: "muted",
    LineState.SENDING: "muted",
    LineState.UNCONFIRMED: "fail",
    LineState.RETRYING: "fail",
    LineState.OWED: "ok",
    LineState.PAID_BY_HAND: "muted",
    LineState.PAID_BY_CREDIT: "muted",
    LineState.NOT_DUE: "warn",
    LineState.STRIPE_NOT_DUE: "warn",
    LineState.DUE_LATER: "warn",
    LineState.PRE_CMS: "muted",
}
_THROUGH_STRIPE_LINE_STATES = frozenset(
    {LineState.SENT, LineState.TAKEN_BACK, LineState.SENDING, LineState.UNCONFIRMED}
)


NOT_DUE_UNDATED = LinePayout(LineState.NOT_DUE)
"""A line with a producer share but no ``Earning`` (a class with no sessions): it has not happened."""

NOT_OWED_PRE_CMS = LinePayout(LineState.PRE_CMS)
"""An old class site signup's line with a producer share but no ``Earning`` (#1003): owed by nobody."""


def producer_accounts(member_ids: Iterable[int]) -> dict[int, PayoutAccount]:
    """The current Stripe mode's payout accounts for ``member_ids``, by member pk, in one query."""
    return {a.member_id: a for a in PayoutAccount.objects.in_active_mode().filter(member_id__in=set(member_ids))}


def line_payouts(
    lines: Iterable[TransactionLine], accounts: dict[int, PayoutAccount], now: datetime
) -> dict[ShareKey, LinePayout]:
    """How each class, orientation, reservation, cubby, piece and fine line's producer shares are paid, for the
    Reconciliation split, by (source kind, source pk, payee pk): a class pays each instructor a part (#780), a
    piece sale each artist (#1484), and a fine each member who did its work or bought its parts (#1676).

    A recorded share counts as Stripe while pending, sent or taken back (a failed one is owed
    until it succeeds or is given up); one not yet recorded follows ``goes_through_stripe``. A
    share paid by hand is Owed now once its ``Earning.due_at`` has passed at ``now``, and Not yet
    due before that (#985). A line with no earning
    (omitted, no producer, nothing left to pay) is absent. ``accounts`` must hold every payee's
    current mode account (``producer_accounts``);
    a payee missing from it has none.
    """
    lines = [line for line in lines if not line.omitted]
    class_pks = [line.source_pk for line in lines if line.source_kind == "class"]
    booking_pks = [line.source_pk for line in lines if line.source_kind == "orientation"]
    reservation_pks = [line.source_pk for line in lines if line.source_kind == "reservation"]
    cubby_pks = [line.source_pk for line in lines if line.source_kind == "cubby"]
    piece_pks = [line.source_pk for line in lines if line.source_kind == "piece"]
    credit_pks = [line.source_pk for line in lines if line.source_kind == "tour_credit"]
    fine_pks = [line.source_pk for line in lines if line.source_kind == "fine"]
    if not (class_pks or booking_pks or reservation_pks or cubby_pks or piece_pks or credit_pks or fine_pks):
        return {}
    earnings = _earnings(
        _registrations().filter(pk__in=class_pks),
        _bookings().filter(pk__in=booking_pks),
        _reservations().filter(pk__in=reservation_pks),
        _cubby_payments().filter(pk__in=cubby_pks),
        _sales().filter(pk__in=piece_pks),
        _tour_credits().filter(pk__in=credit_pks),
        _fines().filter(pk__in=fine_pks),
    )
    since = _payouts_since()
    periods = snapshotted_by_due()
    states: dict[ShareKey, LinePayout] = {}
    for earning in earnings:
        account = accounts.get(earning.payee.pk)
        state = _line_state(earning, account, since, now)
        payout = earning.payout
        states[(earning.kind, earning.source.pk, earning.payee.pk)] = LinePayout(
            state,
            _sent_at(earning),
            earning.due_at,
            _owed_at(earning, periods),
            None if payout is None else payout.paid_by_hand_at,
            can_send=earning.kind == "tour_credit" and state == LineState.OWED and credit_can_be_sent(account, since),
        )
    return states


def _owed_at(earning: Earning, periods: list[FrozenDates]) -> datetime:
    """Where an owed share counts in Owed now (``LinePayout.owed_at``); ``periods`` is ``snapshotted_by_due()``.

    A share marked paid stays in the window it was paid from: a snapshot frozen since saw it as paid, so it never
    moves the share on (#1916).
    """
    from billing.payments_panel import PanelWindow

    payout = earning.payout
    if payout is not None and payout.counted_owed_in is not None:
        counted = payout.counted_owed_in
        return PanelWindow(start=counted.period_start, end=counted.period_end).end_dt - timedelta(microseconds=1)
    if payout is not None and payout.owed_since is not None:
        return payout.owed_since
    if payout is not None and payout.paid_by_hand_at is not None:
        periods = [frozen for frozen in periods if frozen.frozen_at < payout.paid_by_hand_at]
    return owed_from(earning.due_at, periods)


def credit_month(credit_pk: int, now: datetime | None = None) -> tuple[date, date]:
    """The calendar month whose Reconciliation lists a tour or referral credit (#1896), up to today when it is this one.

    While it is owed, and once marked paid, that is the month its Owed now counts it in (``_owed_at``). One not due
    yet, or that Stripe has, is listed with the credits recorded the same month.
    """
    now = timezone.now() if now is None else now
    (earning,) = _earnings([], [], tour_credits=_tour_credits().filter(pk=credit_pk))
    owed = _line_state(earning, None, None, now) in (LineState.OWED, LineState.PAID_BY_HAND, LineState.PAID_BY_CREDIT)
    day = timezone.localdate(_owed_at(earning, snapshotted_by_due()) if owed else earning.paid_at)
    start = day.replace(day=1)
    last = (start + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    return start, min(last, timezone.localdate(now))


def _line_state(earning: Earning, account: PayoutAccount | None, since: datetime | None, now: datetime) -> LineState:
    """One earning's :class:`LineState` at ``now``."""
    if earning.pre_cms:
        return LineState.PRE_CMS
    payout = earning.payout
    if payout is not None and payout.status == Payout.Status.SENT:
        return LineState.SENT
    if payout is not None and payout.status == Payout.Status.TAKEN_BACK:
        return LineState.TAKEN_BACK
    if payout is not None and payout.status == Payout.Status.FAILED:
        return LineState.RETRYING
    due = earning.due_at <= now
    if payout is not None and payout.status == Payout.Status.PENDING:
        if payout.failure_reason == PAYOUT_LOOKUP_UNREACHABLE:
            return LineState.UNCONFIRMED
        return LineState.SENDING if due else LineState.STRIPE_NOT_DUE
    if payout is None and goes_through_stripe(earning, account, since):
        return LineState.SENDING if due else LineState.STRIPE_NOT_DUE
    if payout is not None and payout.is_paid_by_credit:
        return LineState.PAID_BY_CREDIT
    if payout is not None and payout.is_paid_by_hand:
        return LineState.PAID_BY_HAND
    return LineState.OWED if due else LineState.NOT_DUE


def _sent_at(earning: Earning) -> datetime | None:
    payout = earning.payout
    return None if payout is None else payout.sent_at


# ---------------------------------------------------------------------------
# Paid by hand (#1249): the treasurer records a share paid outside the portal
# ---------------------------------------------------------------------------


class ShareNotOwedError(ValueError):
    """A share asked to be marked paid by hand is not in Owed now (not yet due, Stripe's, or already paid)."""


class ShareChangedError(ShareNotOwedError):
    """A share is owed, but not the amount the confirm named (#1897)."""

    def __init__(self) -> None:
        super().__init__("The amount changed since the page loaded, so nothing was marked. Check the new one.")


def mark_paid_by_hand(
    keys: Iterable[ShareKey],
    *,
    by: Any,
    now: datetime | None = None,
    paid_as: str = Payout.PaidAs.CASH,
    confirmed_cents: int | None = None,
) -> int:
    """Mark the producer shares ``keys`` (``(source_kind, source_pk, payee_pk)``, #780) paid by hand, all or none
    (#1249), as ``paid_as``: cash, or credit on a membership for tour and referral credits only (#1774).

    Each share is read again at ``now`` and must be in Owed now (``LineState.OWED``): a share
    Not yet due, going through Stripe, Stripe retrying or already paid is refused, and then
    nothing is marked. A share owed with no ``Payout`` row yet (payouts were off when it fell
    due) gets its OWED_MANUALLY row now, with no payouts invite: marking tells nobody. A
    registration's rows are made together (#780), so its other instructors' rows are made then
    too, as the send job would make them. The existing rows are locked first, so a concurrent
    change cannot slip in between. Returns how many shares were marked. A fixed number of
    queries for any number of shares.

    ``confirmed_cents`` is what the confirm said the shares come to: the row records the amount handed over, so one that
    a refund or a new split changed since is refused (#1897).

    Raises:
        ShareNotOwedError: a share in ``keys`` is not in Owed now; nothing changed.
        ShareChangedError: they are, and no longer come to ``confirmed_cents``; nothing changed.
        KeyError: a ``source_kind`` is not a producer line kind.
        ValueError: ``paid_as`` is credit and a share in ``keys`` is not a tour or referral credit.
    """
    now = timezone.now() if now is None else now
    wanted = set(keys)
    if paid_as == Payout.PaidAs.CREDIT and any(kind != "tour_credit" for kind, _pk, _payee_pk in wanted):
        raise ValueError("Only a tour or referral credit can be paid by credit.")
    pks: dict[str, list[int]] = {kind: [] for kind in _SOURCE_FIELDS}
    for kind, pk, _payee_pk in wanted:
        pks[kind].append(pk)
    with transaction.atomic():
        earnings = _earnings(
            _registrations().filter(pk__in=pks["class"]),
            _bookings().filter(pk__in=pks["orientation"]),
            _reservations().filter(pk__in=pks["reservation"]),
            _cubby_payments().filter(pk__in=pks["cubby"]),
            _sales().filter(pk__in=pks["piece"]),
            _tour_credits().filter(pk__in=pks["tour_credit"]),
            _fines().filter(pk__in=pks["fine"]),
        )
        accounts = _accounts(earnings)
        since = _payouts_since()
        owed = [
            earning
            for earning in earnings
            if (earning.kind, earning.source.pk, earning.payee.pk) in wanted
            and _line_state(earning, accounts.get(earning.payee.pk), since, now) == LineState.OWED
        ]
        if {(earning.kind, earning.source.pk, earning.payee.pk) for earning in owed} != wanted:
            raise ShareNotOwedError("Only a share in Owed now can be marked paid by hand.")
        if confirmed_cents is not None and sum(earning.share_cents for earning in owed) != confirmed_cents:
            raise ShareChangedError
        recorded = {earning.payout.pk: earning for earning in owed if earning.payout is not None}
        locked = list(Payout.objects.select_for_update(of=("self",)).filter(pk__in=recorded))
        for payout in locked:
            # Read again under the lock: a second click or a second admin may have marked it
            # first, and a row Stripe found nothing left to send on is not owed by hand.
            if payout.status != Payout.Status.OWED_MANUALLY or payout.is_paid_by_hand:
                raise ShareNotOwedError("Only a share in Owed now can be marked paid by hand.")
            earning = recorded[payout.pk]
            payout.mark_paid_by_hand(
                by=by, at=now, due_at=earning.due_at, amount_cents=earning.share_cents, paid_as=paid_as
            )
        Payout.objects.bulk_update(locked, ["paid_by_hand_at", "paid_by_hand_by", "paid_as", "due_at", "amount_cents"])
        new_rows, siblings = _rows_to_make(earnings, owed, accounts, since, by=by, now=now, paid_as=paid_as)
        try:
            Payout.objects.bulk_create(new_rows)
        except IntegrityError:
            # Another request recorded one of these shares since it was read: nothing is marked.
            raise ShareNotOwedError("Only a share in Owed now can be marked paid by hand.") from None
        for payout in siblings:
            _invite_if_unconnected(payout, accounts.get(payout.payee_id))
    return len(owed)


def _rows_to_make(
    earnings: list[Earning],
    owed: list[Earning],
    accounts: dict[int, PayoutAccount],
    since: datetime | None,
    *,
    by: Any,
    now: datetime,
    paid_as: str,
) -> tuple[list[Payout], list[Payout]]:
    """The unsaved rows marking ``owed`` paid by hand makes, and which of them are siblings (#780).

    A payment with no rows yet gets every share's row at once, in order, so a registration's
    rows keep its instructors' order: a share being marked is OWED_MANUALLY and paid by hand,
    and another instructor's is made as the send job would make it (``_row_fields``).
    """
    marking = {id(earning) for earning in owed}
    rows: list[Payout] = []
    siblings: list[Payout] = []
    for parts in by_payment(earnings):
        if not any(id(earning) in marking for earning in parts) or any(e.payout is not None for e in parts):
            continue
        for earning in parts:
            source = {_SOURCE_FIELDS[earning.kind]: earning.source}
            if id(earning) in marking:
                payout = Payout(
                    **source,
                    payee=earning.payee,
                    amount_cents=earning.share_cents,
                    due_at=earning.due_at,
                    status=Payout.Status.OWED_MANUALLY,
                    owed_reason=_owed_reason(earning, accounts.get(earning.payee.pk)),
                )
                payout.mark_paid_by_hand(
                    by=by, at=now, due_at=earning.due_at, amount_cents=earning.share_cents, paid_as=paid_as
                )
            else:
                payout = Payout(**source, **_row_fields(earning, accounts.get(earning.payee.pk), since))
                siblings.append(payout)
            rows.append(payout)
    return rows, siblings


def credit_can_be_sent(account: PayoutAccount | None, payouts_since: datetime | None) -> bool:
    """True when an admin may choose Send through Stripe for a credit (#1896): payouts are on and its earner's
    account is active now, whenever it was connected."""
    return payouts_since is not None and account is not None and account.status == PayoutAccount.Status.ACTIVE


class CreditNotSendableError(ValueError):
    """A tour or referral credit asked to be sent through Stripe whose earner Stripe cannot pay now (#1896)."""


def send_credits_through_stripe(
    credit_pks: Iterable[int], *, payee_pk: int, by: Any, now: datetime | None = None
) -> int:
    """Hand ``payee_pk``'s tour and referral credits ``credit_pks`` to the send job, all or none (#1896).

    Nothing calls Stripe here: each row turns PENDING and the next ``run_payouts`` sends it. Each credit is read again
    at ``now`` and must be in Owed now, then its row is locked and checked again, so one just sent, or marked paid by
    hand or by credit, is refused. A credit with no row yet gets it now. Returns how many were chosen.

    Raises:
        CreditNotSendableError: payouts are off, or the earner has no active account; nothing changed.
        ShareNotOwedError: ``credit_pks`` is empty, or one is not theirs or not in Owed now; nothing changed.
    """
    now = timezone.now() if now is None else now
    wanted = set(credit_pks)
    changed = "Owed now changed since the page loaded, so nothing was sent."
    with transaction.atomic():
        account = producer_accounts([payee_pk]).get(payee_pk)
        since = _payouts_since()
        if not credit_can_be_sent(account, since):
            raise CreditNotSendableError("Automatic payouts are not on for this person, so nothing was sent.")
        owed = {
            earning.source.pk: earning
            for earning in _earnings([], [], tour_credits=_tour_credits().filter(pk__in=wanted, earner_id=payee_pk))
            if _line_state(earning, account, since, now) == LineState.OWED
        }
        if not wanted or set(owed) != wanted:
            raise ShareNotOwedError(changed)
        recorded = [earning.payout.pk for earning in owed.values() if earning.payout is not None]
        rows = list(Payout.objects.select_for_update(of=("self",)).filter(pk__in=recorded).order_by("pk"))
        rows += [
            Payout(tour_credit=earning.source, **_row_fields(earning, account, since))
            for earning in owed.values()
            if earning.payout is None
        ]
        for payout in rows:
            try:
                payout.choose_stripe(by=by, at=now)
                payout.save()
            except (ValueError, IntegrityError):
                # Settled or chosen, or recorded by the send job, since it was read: nothing is sent.
                raise ShareNotOwedError(changed) from None
    return len(rows)


def undo_paid_by_hand(source_kind: str, source_pk: int, payee_pk: int) -> None:
    """Put one share marked paid by hand, or paid by credit (#1774), back in Owed now (#1249), under its row lock: ``payee_pk``'s share of the
    line, since a class's instructors each have one (#780).

    Raises:
        Payout.DoesNotExist: the line has no recorded share for ``payee_pk``.
        ShareNotOwedError: the line is an old class site signup (#1003), whose share is Not owed,
            so it is never put in Owed now, as it is never marked paid by hand.
        ValueError: its share is not marked paid by hand.
        KeyError: ``source_kind`` is not a producer line kind.
    """
    from classes.models import Registration

    with transaction.atomic():
        payout = Payout.objects.select_for_update(of=("self",)).get(
            **{_SOURCE_FIELDS[source_kind]: source_pk}, payee_id=payee_pk
        )
        if (
            payout.registration_id is not None
            and Registration.objects.pre_cms().filter(pk=payout.registration_id).exists()
        ):
            raise ShareNotOwedError(
                "A share of a signup paid on the old class site is not owed, so nothing was changed."
            )
        payout.undo_paid_by_hand()


# ---------------------------------------------------------------------------
# Refunds after a share was sent (part 3)
# ---------------------------------------------------------------------------

NOTHING_TO_REVERSE = "none"
"""``stripe_transfer_reversal_id`` for a take back whose refunded portion of the share rounds to nothing."""


def _source_rows(source: Any) -> QuerySet[Payout]:
    """``source``'s rows, in the order they were made: one, or one per instructor of a registration (#780).

    ``source`` is a registration, an orientation booking, a reservation, a cubby payment, a piece sale or a
    tour credit (#1311).
    """
    from classes.models import Registration
    from membership.models import CubbyPayment, EquipmentReservation, OrientationBooking
    from billing.models import TourCredit
    from sell.models import Sale

    field_name = {
        Registration: "registration",
        OrientationBooking: "orientation_booking",
        EquipmentReservation: "reservation",
        CubbyPayment: "cubby_payment",
        Sale: "sale",
        TourCredit: "tour_credit",
    }[type(source)]
    return Payout.objects.filter(**{field_name: source}).select_related("payee").order_by("pk")


def sent_payouts_for(source: Any) -> list[Payout]:
    """The shares of ``source`` already sent through Stripe and not all taken back yet (#780: one per instructor).

    ``source`` is a registration, an orientation booking or a reservation; a late fee earns no share, so its refunds
    never ask, and nor do a fine's, whose payee keeps it (#1676).
    """
    return [
        payout
        for payout in _source_rows(source)
        if payout.status in _SENT_STATUSES and payout.amount_cents > payout.reversed_cents
    ]


def registration_ids_with_sent_share(offering: Any) -> frozenset[int]:
    """Ids of ``offering``'s registrations with a share :func:`sent_payouts_for` would find, in one query (#1613).

    The roster's Remove confirms read it to know which rows ask the share choice.
    """
    rows = Payout.objects.filter(
        registration__class_offering=offering,
        status__in=_SENT_STATUSES,
        amount_cents__gt=models.F("reversed_cents"),
    )
    return frozenset(rows.values_list("registration_id", flat=True))


def settle_refund_share(refund: Any) -> None:
    """On a refund's success: take the sent share back if the admin chose to, else record Past Lives covering it.

    A refund nobody was asked about (a Stripe dashboard refund, the only kind a piece sale gets, or the
    automatic orientation or reservation refund) records Not asked: Past Lives covers it and Reconciliation flags the line. The
    reversal runs after the refund's transaction commits, outside its row lock.
    """
    from billing.models import PaymentRefund

    if refund.registration_id is not None:
        rows = Payout.objects.filter(registration_id=refund.registration_id)
    elif refund.orientation_booking_id is not None:
        rows = Payout.objects.filter(orientation_booking_id=refund.orientation_booking_id)
    elif refund.reservation_id is not None:
        rows = Payout.objects.filter(reservation_id=refund.reservation_id)
    elif refund.sale_id is not None:
        # A piece sale (#1744): one row per artist, like a class's instructors.
        rows = Payout.objects.filter(sale_id=refund.sale_id)
    else:
        return  # a late fee earns no share, and whoever a fine paid keeps it (#1676)
    with transaction.atomic():
        # Blocks on each share's row while a send holds it through ``mark_sent``, so a refund
        # and a send never both miss each other: whichever runs second sees the other's write.
        # A class has a row per instructor (#780); any one sent and not all taken back counts.
        locked = rows.select_for_update(of=("self",)).order_by("pk")
        if not any(row.status in _SENT_STATUSES and row.amount_cents > row.reversed_cents for row in locked):
            return
        if refund.share_decision == PaymentRefund.ShareDecision.TAKE_BACK:
            transaction.on_commit(lambda: take_back(refund.pk))
        elif refund.share_decision == PaymentRefund.ShareDecision.NOT_APPLICABLE:
            refund.share_decision = PaymentRefund.ShareDecision.NOT_ASKED
            refund.save(update_fields=["share_decision"])


def _pending_take_backs() -> QuerySet[Any]:
    """Succeeded refunds whose chosen take back has not reached Stripe yet: the send job retries them."""
    from billing.models import PaymentRefund

    return PaymentRefund.objects.filter(
        status=PaymentRefund.Status.SUCCEEDED,
        share_decision=PaymentRefund.ShareDecision.TAKE_BACK,
        stripe_transfer_reversal_id="",
        share_reversal_error="",
    )


def _refunded_portion(refund: Any, payout: Payout, already: int = 0) -> int:
    """The part of the sent share ``payout`` this refund refunds: its split before the refund less its split after.

    Counts only the succeeded refunds before this one, so a retry days later, after more
    refunds, still takes back exactly this refund's part. Capped at what is left to take. A
    class's instructors each lose their own part in the same proportion (#780). ``already`` is what
    this refund already took back from the share's other transfers (#1490 part 5).
    """
    from billing.models import PaymentRefund
    from billing.reconciliation import ShareSource

    source = refund.source_object
    before = sum(
        r.amount_cents for r in source.refunds.all() if r.status == PaymentRefund.Status.SUCCEEDED and r.pk < refund.pk
    )
    shares = ShareSource()
    portion = shares.for_payout(payout, refunded_cents=before) - shares.for_payout(
        payout, refunded_cents=before + refund.amount_cents
    )
    return max(0, min(portion - already, payout.amount_cents - payout.reversed_cents))


def take_back(refund_pk: int, now: datetime | None = None) -> None:
    """Reverse this refund's portion of each sent share from its payee's Stripe account (#662, part 3).

    A class's instructors were each sent their own part (#780), so one refund may reverse several
    transfers. Each lands as a ``ShareReversal`` as soon as Stripe answers, so a retry after one
    landed reverses only the rest. Before each, looks for a reversal an earlier try already made
    on that transfer (the idempotency key ``payout-reversal-<refund pk>-<payout pk>`` expires
    after a day). A reversal Stripe refuses falls back to Past Lives covering what is left: the
    refund records why, Reconciliation flags the line and the billing admins are alerted once. No
    answer leaves the rest for the next send run; after three days of that the admins are alerted
    once too. Once every sent share is done, ``stripe_transfer_reversal_id`` closes the refund.
    """
    from billing.models import ShareReversal

    now = now or timezone.now()
    with transaction.atomic():
        refund = _pending_take_backs().select_for_update(of=("self",)).filter(pk=refund_pk).first()
        if refund is None:
            return
        # What this refund already took back from each share, so a retry after one part landed takes only the rest.
        already: dict[int, int] = {}
        done: set[tuple[int, int | None]] = set()
        for row in refund.share_reversals.all():
            already[row.payout_id] = already.get(row.payout_id, 0) + row.amount_cents
            done.add((row.payout_id, row.transfer_id))
        # Take the same row locks a send holds, then read their committed state.
        candidates = [payout.pk for payout in sent_payouts_for(refund.source_object)]
        for payout in Payout.objects.select_for_update(of=("self",)).filter(pk__in=candidates).order_by("pk"):
            if payout.status not in _SENT_STATUSES or payout.amount_cents <= payout.reversed_cents:
                continue
            left = _refunded_portion(refund, payout, already.get(payout.pk, 0))
            # A share sent in parts (#1490 part 5) is taken back from the parts the refund returned.
            parts = [
                part
                for part in payout.reversible_parts()
                if (payout.pk, None if part.transfer is None else part.transfer.pk) not in done
            ]
            for part, take in _reversal_plan(refund, parts, left):
                reversal_id = _reverse_part(refund, payout, part, take, now)
                if reversal_id is None:
                    return
                ShareReversal.objects.create(
                    refund=refund,
                    payout=payout,
                    transfer=part.transfer,
                    stripe_transfer_reversal_id=reversal_id,
                    amount_cents=take,
                )
                if part.transfer is not None:
                    part.transfer.reversed_cents += take
                    part.transfer.save(update_fields=["reversed_cents"])
                refund.share_reversed_cents += take
                refund.save(update_fields=["share_reversed_cents"])
                payout.reversed_cents += take
                payout.status = Payout.Status.TAKEN_BACK
                payout.save(update_fields=["reversed_cents", "status"])
        first = refund.share_reversals.order_by("pk").first()
        refund.stripe_transfer_reversal_id = NOTHING_TO_REVERSE if first is None else first.stripe_transfer_reversal_id
        refund.save(update_fields=["stripe_transfer_reversal_id"])


def _reversal_plan(refund: Any, parts: list[ReversiblePart], cents: int) -> list[tuple[ReversiblePart, int]]:
    """How much to take back from each sent part of a share, so the payee loses the parts the refund returned.

    A refund's card part comes off the card transfers (both charges' on a signup paid twice, #1702)
    and its credit part off the credit parts (#1490 part 5), split by the refund's own card and credit amounts; what one side has too little
    left to give passes to the other. A share sent in one transfer takes it all from that one.
    """
    from billing.reconciliation import split_by_weight

    plan: dict[int, int] = {}
    card = [part for part in parts if part.is_card]
    credit = [part for part in parts if not part.is_card]
    card_target, credit_target = split_by_weight(cents, [refund.card_cents, refund.credit_cents])
    spill = _fill(plan, card, card_target) + _fill(plan, credit, credit_target)
    _fill(plan, credit, _fill(plan, card, spill))
    return [(part, plan[id(part)]) for part in parts if id(part) in plan]


def _fill(plan: dict[int, int], parts: list[ReversiblePart], cents: int) -> int:
    """Plan up to ``cents`` off ``parts`` in order, each up to what it has left; returns what none could take."""
    for part in parts:
        take = min(cents, part.room_cents - plan.get(id(part), 0))
        if take > 0:
            plan[id(part)] = plan.get(id(part), 0) + take
            cents -= take
    return cents


def _reverse_part(refund: Any, payout: Payout, part: ReversiblePart, cents: int, now: datetime) -> str | None:
    """Take ``cents`` back from one sent transfer of ``payout`` for ``refund``; the ``trr_`` id, or None to stop.

    Looks first for a reversal an earlier try already made on that transfer (the idempotency key
    expires after a day). No answer from Stripe stops this run (after three days the admins are
    alerted once); a refusal records why on the refund, so Past Lives covers what is left, and alerts.
    """
    from billing import stripe_utils
    from billing.notifications import notify_admins_reversal_failed

    # A credit part's reversal has its own key (``-g<certificate pk>``), as has a second charge's card part
    # (``-b``, #1702); the first charge's card part keeps the key it always had.
    part_key: dict[str, Any] = {}
    if part.transfer is not None and part.transfer.certificate_id is None:
        part_key = {"second_charge": True}
    elif part.transfer is not None:
        part_key = {"certificate_pk": part.transfer.certificate_id}
    try:
        return stripe_utils.find_transfer_reversal(
            transfer_id=part.stripe_transfer_id, refund_pk=refund.pk
        ) or stripe_utils.reverse_transfer(
            transfer_id=part.stripe_transfer_id,
            amount_cents=cents,
            refund_pk=refund.pk,
            payout_pk=payout.pk,
            **part_key,
        )
    except _UNANSWERED:
        # From when this part could first be taken back: a part sent after the refund (#780) waits its own days.
        waiting_since = max(filter(None, [refund.settled_at, payout.sent_at]), default=None)
        if waiting_since is not None and waiting_since < now - PAYOUT_SEND_WINDOW:
            notify_admins_reversal_failed(
                refund, "Stripe could not be reached for three days; plfog keeps trying.", payout
            )
        return None
    except stripe.StripeError as exc:
        refund.share_reversal_error = getattr(exc, "user_message", None) or str(exc)
        refund.save(update_fields=["share_reversal_error"])
        notify_admins_reversal_failed(refund, refund.share_reversal_error, payout)
        return None


def paid_out(sources: Iterable[tuple[str, int]]) -> dict[ShareKey, int]:
    """What each payee of these payments (``(source_kind, source_pk)``) was paid and still holds, in cents (#1897), in two
    queries for any number of them: sent or paid by hand, less what refunds took back. Of a share sent in parts (#1490
    part 5) that is not all sent, the parts that landed, but only while each has an amount on record: the first charge's
    has none until the share is SENT, so that payee is left out.
    """
    pks: dict[str, list[int]] = {}
    for kind, pk in sources:
        pks.setdefault(kind, []).append(pk)
    wanted = Q(pk__in=[])
    for kind, found in pks.items():
        wanted |= Q(**{f"{_SOURCE_FIELDS[kind]}__in": found})
    held: dict[ShareKey, int] = {}
    for payout in Payout.objects.filter(wanted).prefetch_related("credit_transfers").order_by("pk"):
        ids = ((kind, getattr(payout, f"{field}_id")) for kind, field in _SOURCE_FIELDS.items())
        kind, pk = next((kind, pk) for kind, pk in ids if pk is not None)
        if payout.status in _SENT_STATUSES or payout.is_paid_by_hand:
            held[(kind, pk, payout.payee_id)] = payout.amount_cents - payout.reversed_cents
        elif not payout.stripe_transfer_id:
            held[(kind, pk, payout.payee_id)] = sum(part.amount_cents for part in payout.credit_transfers.all())
    return held


def kept_share_notes(lines: Iterable[TransactionLine]) -> dict[tuple[str, int], str]:
    """Reconciliation flags: refunded payments whose producer kept a share already sent through Stripe. A fine's own line
    says it (``reconciliation._fine_line``)."""
    from django.db.models import Q

    from billing.models import PaymentRefund

    lines = [line for line in lines if line.source_kind in ("class", "orientation", "reservation", "piece")]
    class_pks = [line.source_pk for line in lines if line.source_kind == "class"]
    booking_pks = [line.source_pk for line in lines if line.source_kind == "orientation"]
    reservation_pks = [line.source_pk for line in lines if line.source_kind == "reservation"]
    sale_pks = [line.source_pk for line in lines if line.source_kind == "piece"]
    if not lines:
        return {}
    kept = (
        PaymentRefund.objects.filter(status=PaymentRefund.Status.SUCCEEDED)
        .prefetch_related("share_reversals__payout__payee")
        .filter(
            Q(registration_id__in=class_pks)
            | Q(orientation_booking_id__in=booking_pks)
            | Q(reservation_id__in=reservation_pks)
            | Q(sale_id__in=sale_pks)
        )
        .filter(
            Q(share_decision__in=[PaymentRefund.ShareDecision.PL_COVERS, PaymentRefund.ShareDecision.NOT_ASKED])
            | ~Q(share_reversal_error="")
        )
    )
    notes: dict[tuple[str, int], str] = {}
    for refund in kept:
        # One of the four sources, by the query: the kind names which id column holds it.
        source_pk = {
            "class": refund.registration_id,
            "orientation": refund.orientation_booking_id,
            "reservation": refund.reservation_id,
            "piece": refund.sale_id,
        }[refund.source_kind]
        key: tuple[str, int] = (refund.source_kind, cast(int, source_pk))
        taken = [
            f"{reversal.payout.payee.finance_name}'s part (${reversal.amount_cents / 100:.2f})"
            for reversal in refund.share_reversals.all()
        ]
        if refund.share_reversal_error and taken:
            # A class's instructors each sent a part (#780): say which parts came back and which did not.
            notes[key] = (
                f"Taken back from the sent shares: {', '.join(taken)}; Stripe refused to take back the rest "
                f"({refund.share_reversal_error}), so that payee kept it and Past Lives covered that part"
            )
            continue
        if refund.share_reversal_error:
            why = f"Stripe refused to take the share back ({refund.share_reversal_error})"
        elif refund.share_decision == PaymentRefund.ShareDecision.NOT_ASKED:
            why = "refunded where nobody could be asked"
        else:
            why = "an admin chose Past Lives covers it"
        notes[key] = f"Payee kept a share already sent: {why}; Past Lives covered the refund"
    return notes


def flag_refunds_past_a_send(payout: Payout) -> None:
    """When a send completes, flag a refund that landed while the share was pending or mid-send.

    Such a refund found no sent share, so nobody chose and nothing was reversed: a replay
    keeps its pinned amount. If the share due now is less than what was sent, the refund is
    recorded as Not asked (Past Lives covers it), like a Stripe dashboard refund, and
    Reconciliation flags the line.

    A class's instructors send their parts separately (#780), so an admin may already have
    chosen Take it back because another instructor's part was sent. That take back closed
    without this part; it is reopened, and the next send run reverses this part's share of
    the refund too, so the parts always sum to the share after refunds.
    """
    from billing.models import PaymentRefund
    from billing.reconciliation import ShareSource

    if payout.cubby_payment_id is not None or payout.tour_credit_id is not None or payout.fine_id is not None:
        # A cubby payment is never refunded through a PaymentRefund (#979), a tour credit has no
        # payment (#1311), and a fine's payee keeps their share whatever its refunds (#1676): nothing to flag.
        return
    source = payout.source
    due = ShareSource().for_payout(payout)
    if due >= payout.amount_cents - payout.reversed_cents:
        return
    succeeded = source.refunds.filter(status=PaymentRefund.Status.SUCCEEDED)
    succeeded.filter(share_decision=PaymentRefund.ShareDecision.NOT_APPLICABLE).update(
        share_decision=PaymentRefund.ShareDecision.NOT_ASKED
    )
    succeeded.filter(share_decision=PaymentRefund.ShareDecision.TAKE_BACK, share_reversal_error="").exclude(
        stripe_transfer_reversal_id=""
    ).exclude(share_reversals__payout=payout).update(stripe_transfer_reversal_id="")
