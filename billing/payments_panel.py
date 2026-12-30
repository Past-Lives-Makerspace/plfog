"""Read-time aggregation for the Payments tab — no model, no fourth table.

The panel is a merge over the existing money tables (``TabCharge`` rows, paid
``Registration`` rows, paid orientation bookings, paid equipment reservations, paid late
cancellation fees, paid fines, cubby rent, piece sales and issued gift certificates). Each source keeps its own lifecycle; this module
only derives one row shape (:class:`PaymentRow`) with a source-neutral identity
and a per-source status badge, then sorts and caps the merged list.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, cast

from django.db.models import Q
from django.http import StreamingHttpResponse
from django.utils import timezone

from billing.ledger_search import LedgerSearch
from core.csv_cells import neutralise_formula

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from billing.models import PaymentRefund
    from billing.scope import PaymentsScope

MAX_ROWS = 500

#: What an amount reads for a viewer whose scope hides it (#1892), on the page and in the CSV.
HIDDEN = "Hidden"

STRIPE_DASHBOARD = "https://dashboard.stripe.com/"

SOURCE_LABELS = {
    "tab": "Tab",
    "class": "Class",
    "orientation": "Orientation",
    "reservation": "Reservation",
    "late_fee": "Late fee",
    "fine": "Fine",
    "cubby": "Cubby",
    "piece": "Piece sale",
    "certificate": "Gift certificate",
}

#: The Source choice that narrows gift certificates to the ones bought on Gift Up (#1931). Not a kind of row: those
#: are ``certificate`` rows, listed under Gift certificate too.
GIFT_UP = "gift_up"
GIFT_UP_LABEL = "Gift Up"

#: The Source select, as its value and label.
SOURCE_CHOICES = {**SOURCE_LABELS, GIFT_UP: GIFT_UP_LABEL}

STATUS_LABELS = {
    "paid": "Paid",
    "partial": "Partially refunded",
    "refunded": "Refunded",
    "refund_failed": "Refund failed",
    "charge_failed": "Charge failed",
    "refund_pending": "Refund pending",
}

#: A tab purchase as its page's address names it (#1897): to a scoped viewer a tab payment is their guild's purchase
#: (a ``TabEntry``), never the charge that carried it, and the two are numbered apart.
PURCHASE = "purchase"


def detail_url(kind: str, pk: int) -> str:
    """The page of one transaction (``billing.transaction_page``, #1897), by its kind and its row's pk."""
    from django.urls import reverse

    return reverse("billing_transaction", args=[kind, pk])


# Where each source's refund is made. A tab charge, a gift certificate and a piece sale are refunded in Stripe, and a
# cubby on its guild's Cubbies manager.
_REFUND_FORMS = {
    "class": "classes:admin_registration_refund_form",
    "orientation": "billing_orientation_refund_form",
    "reservation": "billing_reservation_refund_form",
    "late_fee": "billing_late_fee_refund_form",
}

#: The Status select, as its value and label.
STATUS_CHOICES = (
    ("paid", "Paid"),
    ("refunded", "Refunded"),
    ("partial", "Partially refunded"),
    ("failed", "Failed"),
    ("redeemed", "Redeemed"),
    ("unredeemed", "Unredeemed"),
)

#: The two Status choices only a gift certificate can match, by what ``PaymentRow.redeemed`` they ask for (#1931).
REDEEMED_FILTERS = {"redeemed": True, "unredeemed": False}

# The Failed filter chip matches BOTH red-row meanings; the badge text disambiguates.
_STATUS_FILTERS = {
    "paid": {"paid"},
    "partial": {"partial"},
    "refunded": {"refunded"},
    "failed": {"refund_failed", "charge_failed"},
}

CSV_HEADERS = [
    "Date",
    "Source",
    "Payer",
    "Item",
    "Amount",
    "Credit",
    "Status",
    "Refund Status",
    "Refund Amount",
    "Refund Attempt",
    "Refund Source",
    "Refund Settled",
    "Refund Credit",
    "Redeemed",
]


@dataclass(frozen=True)
class PaymentRow:
    """One ledger row with a source-neutral identity (per the cross-spec contract).

    ``amount_cents`` is None once :meth:`with_amounts_hidden` took the money off (#1892), and so is every other
    figure the row had; nothing that draws a row can then show one.
    """

    source_kind: str  # a key of SOURCE_LABELS
    source_pk: int
    payer_name: str
    payer_url: str | None  # set only for fog-admin viewers (§5.5 linking rule)
    item: str
    amount_cents: int | None
    status: str  # key into STATUS_LABELS
    date: datetime
    refund_rows: tuple[PaymentRefund, ...] = ()
    can_refund: bool = False
    tab_pk: int | None = None  # tab rows keep the existing tab-detail modal opener
    stripe_url: str = ""  # muted "Stripe" link on tab rows, "Refund in Stripe" on certificate rows
    pending_age: str = ""  # e.g. "2 h" when status == "refund_pending"
    # Fine rows (#1676): the refused refunds still owed, each with its own Retry Refund. A fine has no refund form to
    # open, since its money only goes back by changing the fine.
    retry_refund_pks: tuple[int, ...] = ()
    item_url: str = ""  # orientation, reservation and late fee rows: the owner page the item text links to
    booking_url: str = ""  # orientation rows: the linked booking's respond page
    # Cubby rows (#1294): a cubby refund is a Stripe refund id on the payment, not a PaymentRefund row.
    # None when hidden: there was one, and its amount is not this viewer's to see.
    direct_refunded_cents: int | None = 0
    # A class signup the old class site took (#1003): badged Drupal / pre-CMS, outside the header stats.
    pre_cms: bool = False
    # The part of ``amount_cents`` paid with dollar credit (#1826): a certificate's dollars, counted when it was bought.
    credit_cents: int | None = 0
    # A scoped viewer's tab row (#1294): one purchase, whose number is a TabEntry's, not the charge's.
    is_purchase: bool = False
    # Gift certificate rows (#1931): whether the code holds nothing any more, an unpaid checkout's hold aside. None on any other row, and on a
    # certificate whose payment went back, which is neither.
    redeemed: bool | None = None
    imported: bool = False  # bought on Gift Up: no money of the portal's, so in no total

    @property
    def detail_url(self) -> str:
        """The payment's own page (#1897)."""
        return detail_url(PURCHASE if self.is_purchase else self.source_kind, self.source_pk)

    @property
    def amount_hidden(self) -> bool:
        return self.amount_cents is None

    def with_amounts_hidden(self) -> PaymentRow:
        """This row without its money: who paid, for what, when and its status stay (#1892).

        A tab charge's receipt goes too, because Stripe's receipt page is open to anyone with its link and prints
        the amount; the Stripe dashboard link needs a Stripe sign in, so it stays.
        """
        in_dashboard = self.stripe_url.startswith(STRIPE_DASHBOARD)
        return replace(
            self,
            amount_cents=None,
            credit_cents=None,
            direct_refunded_cents=None if self.direct_refunded_cents else 0,
            stripe_url=self.stripe_url if in_dashboard else "",
        )

    def matches(self, search: LedgerSearch) -> bool:
        """Whether the search finds this row, by what it shows: a hidden amount is no part of it (#1892)."""
        return search.matches(
            texts=[self.payer_name, self.item, *([GIFT_UP_LABEL] if self.imported else [])],
            source_label=self.source_label,
            number=self.source_pk,
            amounts=[
                self.amount_cents,
                self.credit_cents,
                self.direct_refunded_cents,
                *(cents for refund in self.succeeded_refunds for cents in (refund.card_cents, refund.credit_cents)),
            ],
        )

    @property
    def refund_form_url(self) -> str:
        """The refund (or retry) form for this row, or "" when there is nothing to send back from here (#1897)."""
        from django.urls import reverse

        if self.source_kind not in _REFUND_FORMS or not (self.can_refund or self.status == "refund_failed"):
            return ""
        return reverse(_REFUND_FORMS[self.source_kind], args=[self.source_pk])

    @property
    def resend_form_url(self) -> str:
        """Resend Email's form (#1932), or "" for anything but a gift certificate whose code still holds money."""
        from django.urls import reverse

        return reverse("billing_certificate_resend_form", args=[self.source_pk]) if self.redeemed is False else ""

    def has_menu(self, *, may_refund: bool) -> bool:
        """True when the row has an action that will work, beside opening its page (#1897)."""
        sends_back = bool(self.refund_form_url or self.retry_refund_pks)
        return bool(self.tab_pk or self.stripe_url or self.resend_form_url or (may_refund and sends_back))

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def redeemed_label(self) -> str:
        """ "Redeemed" or "Unredeemed" for a gift certificate (#1931), "" for a row that is neither."""
        return "" if self.redeemed is None else ("Redeemed" if self.redeemed else "Unredeemed")

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS[self.source_kind]

    @property
    def succeeded_refunds(self) -> list[PaymentRefund]:
        """Succeeded refunds, for the muted amount lines beneath the row's amount; none once the money is hidden."""
        from billing.models import PaymentRefund as PaymentRefundModel

        if self.amount_hidden:
            return []
        return [r for r in self.refund_rows if r.status == PaymentRefundModel.Status.SUCCEEDED]

    @property
    def collected_cents(self) -> int:
        """What this row took by card or by hand, for Collected: none for a failed charge or a Gift Up certificate
        (#1931), never its credit part (#1826)."""
        if self.status == "charge_failed" or self.imported:
            return 0
        return (self.amount_cents or 0) - (self.credit_cents or 0)

    @property
    def refunded_cents(self) -> int:
        """What went back to the card, for Refunded: a refund's credit part went back to the credit, not to money (#1826)."""
        sent_back = sum(refund.card_cents for refund in self.succeeded_refunds)
        return sent_back + (self.direct_refunded_cents or 0)


@dataclass(frozen=True)
class PaymentsLedger:
    """The built panel: capped rows plus the header stats for the active filters, None when hidden (#1892)."""

    rows: tuple[PaymentRow, ...]
    total_count: int
    collected_cents: int | None
    refunded_cents: int | None

    @property
    def capped(self) -> bool:
        return self.total_count > len(self.rows)

    @property
    def totals_hidden(self) -> bool:
        return self.collected_cents is None

    @property
    def net_cents(self) -> int | None:
        if self.collected_cents is None or self.refunded_cents is None:
            return None
        return self.collected_cents - self.refunded_cents


@dataclass(frozen=True)
class PanelWindow:
    """The resolved date window — always in the project timezone (Portland)."""

    start: date
    end: date
    start_dt: datetime = field(init=False)
    end_dt: datetime = field(init=False)

    def __post_init__(self) -> None:
        tz = timezone.get_current_timezone()
        object.__setattr__(self, "start_dt", datetime.combine(self.start, time.min, tzinfo=tz))
        object.__setattr__(self, "end_dt", datetime.combine(self.end + timedelta(days=1), time.min, tzinfo=tz))


def between(field: str) -> Callable[[datetime, datetime], Q]:
    """The filter for ``field`` in ``[start, end)``, for :func:`rows_picked`."""
    return lambda start, end: Q(**{f"{field}__gte": start, f"{field}__lt": end})


def rows_picked(rows: Any, which: PanelWindow | Q, dated: Callable[[datetime, datetime], Q]) -> QuerySet[Any]:
    """``rows`` whose money landed in a window, or exactly the ones a ``Q`` names whatever their date (#1897).

    Payments and Reconciliation both read a month, and one transaction for its own page, through the same builders:
    only this choice differs, so a page can never say something its row does not.
    """
    if isinstance(which, Q):
        return rows.filter(which)
    return rows.filter(dated(which.start_dt, which.end_dt))


def parse_window(start_raw: str, end_raw: str) -> PanelWindow:
    """Resolve the GET date filters — defaults to the current month (like the reports page).

    A year outside the ones a report takes (``ReportPeriodForm.YEARS``) reads as no date at all: a window's end is the
    day after it, and some of those days no calendar or database has.
    """
    today = timezone.localdate()
    start, end = _day(start_raw), _day(end_raw)
    return PanelWindow(start=today.replace(day=1) if start is None else start, end=today if end is None else end)


def _day(raw: str) -> date | None:
    """``raw`` as a day in a year a report takes, or None."""
    from core.forms import ReportPeriodForm

    first, last = ReportPeriodForm.YEARS
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    return day if first <= day.year <= last else None


def _age_label(since: datetime) -> str:
    """Short age like "35 m", "2 h", or "3 d" — makes a stuck Pending refund visible."""
    delta = timezone.now() - since
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{max(minutes, 0)} m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} h"
    return f"{hours // 24} d"


def _refund_status(state: str, refunds: tuple[PaymentRefund, ...]) -> tuple[str, str]:
    """The row's status key and pending age from a source's ``refund_state`` and its ledger rows.

    One derivation for every refundable source (class, orientation, late fee, piece sale), so the
    badges never drift between them.
    """
    from billing.models import PaymentRefund as PaymentRefundModel

    pending = next((r for r in refunds if r.status == PaymentRefundModel.Status.PENDING), None)
    if state == "failed":
        return "refund_failed", ""
    if pending is not None:
        return "refund_pending", _age_label(pending.created_at)
    if state == "full":
        return "refunded", ""
    if state == "partial":
        return "partial", ""
    return "paid", ""


def _tab_rows(which: PanelWindow | Q) -> list[PaymentRow]:
    """Tab charge rows. Refund action deferred by locked decision — ``can_refund`` is always False."""
    from django.db.models.functions import Coalesce

    from billing.models import TabCharge

    charges = (
        rows_picked(
            TabCharge.objects.exclude(
                status__in=[TabCharge.Status.PENDING, TabCharge.Status.PENDING_CHECKOUT]
            ).annotate(effective_charged_at=Coalesce("charged_at", "created_at")),
            which,
            between("effective_charged_at"),
        )
        .select_related("tab__member")
        .order_by("-created_at")
    )
    rows: list[PaymentRow] = []
    for charge in charges:
        charged = charge.effective_charged_at
        status = "paid" if charge.status == TabCharge.Status.SUCCEEDED else "charge_failed"
        stripe_url = charge.stripe_receipt_url
        if not stripe_url and charge.stripe_payment_intent_id:
            stripe_url = f"{STRIPE_DASHBOARD}payments/{charge.stripe_payment_intent_id}"
        rows.append(
            PaymentRow(
                source_kind="tab",
                source_pk=charge.pk,
                payer_name=charge.tab.member.finance_name,
                payer_url=None,
                item="Tab charge",
                amount_cents=int(round(charge.amount * 100)),
                status=status,
                date=charged,
                tab_pk=charge.tab_id,
                stripe_url=stripe_url,
                credit_cents=charge.credit_cents,
            )
        )
    return rows


def _tab_entry_rows(which: PanelWindow | Q, scope: PaymentsScope) -> list[PaymentRow]:
    """My Tab purchases of a scoped viewer's guilds' products (#1294), one row per purchase.

    A tab charge bundles everything a member bought, so a guild lead or staffer sees the
    purchases of their guild's products instead of the charge: each dated, and paid or failed,
    by the charge that carried it. Pending purchases have not been charged and are not ledger
    rows, as pending charges are not. No tab detail link: that modal shows the whole tab. A charge
    paid partly with credit gives each purchase its share of the credit (#1826).
    """
    from django.db.models.functions import Coalesce

    from billing.models import TabCharge, TabEntry

    entries = (
        rows_picked(
            scope.restrict("tab", TabEntry.objects.filter(voided_at__isnull=True))
            .filter(tab_charge__status__in=[TabCharge.Status.SUCCEEDED, TabCharge.Status.FAILED])
            .annotate(effective_charged_at=Coalesce("tab_charge__charged_at", "tab_charge__created_at")),
            which,
            between("effective_charged_at"),
        )
        .select_related("tab__member", "tab_charge")
        .prefetch_related("tab_charge__entries")
    )
    charges = {entry.tab_charge_id: cast("TabCharge", entry.tab_charge) for entry in entries}
    credit_shares = {pk: charge.credit_cents_by_entry() for pk, charge in charges.items()}
    rows: list[PaymentRow] = []
    for entry in entries:
        charge = cast("TabCharge", entry.tab_charge)
        rows.append(
            PaymentRow(
                source_kind="tab",
                source_pk=entry.pk,
                payer_name=entry.tab.member.finance_name,
                payer_url=None,
                item=entry.description,
                amount_cents=int(round(entry.amount * 100)),
                status="paid" if charge.status == TabCharge.Status.SUCCEEDED else "charge_failed",
                date=entry.effective_charged_at,
                credit_cents=credit_shares[charge.pk].get(entry.pk, 0),
                is_purchase=True,
            )
        )
    return rows


def _class_rows(which: PanelWindow | Q, *, viewer_is_admin: bool, scope: PaymentsScope) -> list[PaymentRow]:
    """Paid class registration rows, with refund state derived from the ledger.

    Includes rows with NO ``stripe_payment_id`` — a staff Mark as Paid (cash,
    comped) is money collected and belongs in the ledger. Those rows carry no
    refund action: there is nothing on Stripe to refund.
    """
    from django.urls import reverse

    from classes.models import Registration

    registrations = (
        rows_picked(
            scope.restrict("class", Registration.objects.without_demo_money().with_pre_cms()).filter(
                amount_paid_cents__gt=0, confirmed_at__isnull=False
            ),
            which,
            between("confirmed_at"),
        )
        .select_related("class_offering", "member")
        .prefetch_related("refunds")
    )
    rows: list[PaymentRow] = []
    for registration in registrations:
        refunds = tuple(registration.refunds.all())
        status, pending_age = _refund_status(registration.refund_state, refunds)
        guest_name = f"{registration.first_name} {registration.last_name}".strip()
        payer_name = (
            registration.member.finance_name if registration.member is not None else (guest_name or registration.email)
        )
        payer_url = reverse("classes:admin_registration_detail", args=[registration.pk]) if viewer_is_admin else None
        rows.append(
            PaymentRow(
                source_kind="class",
                source_pk=registration.pk,
                payer_name=payer_name,
                payer_url=payer_url,
                item=registration.class_offering.title,
                amount_cents=registration.amount_paid_cents,
                status=status,
                # confirmed_at is non-null here — the queryset filters on it above.
                date=cast(datetime, registration.confirmed_at),
                refund_rows=refunds,
                can_refund=registration.took_payment and registration.refundable_cents > 0,
                pending_age=pending_age,
                pre_cms=registration.is_pre_cms,
                credit_cents=registration.credit_cents,
            )
        )
    return rows


def _orientation_rows(which: PanelWindow | Q, *, viewer_is_admin: bool, scope: PaymentsScope) -> list[PaymentRow]:
    """Paid orientation-booking rows, with refund state derived from the ledger.

    ``PENDING_PAYMENT`` holds are excluded — no money has moved yet. Dated by
    ``OrientationBooking.money_at``: a bill's ``paid_at`` (#1111), else ``requested_at``,
    which stands in for paid at because a checkout's payment lands within its hour.
    """
    from django.urls import reverse

    from membership.models import OrientationBooking

    bookings = (
        rows_picked(
            scope.restrict("orientation", OrientationBooking.objects.all())
            .filter(amount_paid_cents__gt=0)
            .exclude(status=OrientationBooking.Status.PENDING_PAYMENT),
            which,
            OrientationBooking.money_between_q,
        )
        .select_related("guild", "member", "orientation_type__guild", "orientation_type__equipment")
        .prefetch_related("refunds")
    )
    rows: list[PaymentRow] = []
    for booking in bookings:
        refunds = tuple(booking.refunds.all())
        status, pending_age = _refund_status(booking.refund_state, refunds)
        payer_url = reverse("hub_admin_member_edit", args=[booking.member_id]) if viewer_is_admin else None
        rows.append(
            PaymentRow(
                source_kind="orientation",
                source_pk=booking.pk,
                payer_name=booking.member.finance_name,
                payer_url=payer_url,
                item=f"Orientation — {booking.orientation_type.owner_name}",
                amount_cents=booking.amount_paid_cents,
                status=status,
                date=booking.money_at,
                refund_rows=refunds,
                can_refund=bool(booking.stripe_payment_id) and booking.refundable_cents > 0,
                pending_age=pending_age,
                item_url=booking.orientation_type.owner_page_path(),
                booking_url=reverse("hub_orientation_respond", args=[booking.pk]),
            )
        )
    return rows


def _reservation_rows(which: PanelWindow | Q, *, viewer_is_admin: bool, scope: PaymentsScope) -> list[PaymentRow]:
    """Paid equipment reservation rows (#749), with refund state derived from the ledger.

    ``PENDING_PAYMENT`` holds are excluded: no money has moved yet. A declined or cancelled
    reservation stays listed, refunded. ``created_at`` stands in for paid at, like an
    orientation booking's ``requested_at``: the payment lands within the hold's checkout hour.
    """
    from django.urls import reverse

    from membership.models import EquipmentReservation

    reservations = (
        rows_picked(
            scope.restrict("reservation", EquipmentReservation.objects.all())
            .filter(amount_paid_cents__gt=0)
            .exclude(status=EquipmentReservation.Status.PENDING_PAYMENT),
            which,
            between("created_at"),
        )
        .select_related("equipment", "member")
        .prefetch_related("refunds")
    )
    rows: list[PaymentRow] = []
    for reservation in reservations:
        refunds = tuple(reservation.refunds.all())
        status, pending_age = _refund_status(reservation.refund_state, refunds)
        payer_url = reverse("hub_admin_member_edit", args=[reservation.member_id]) if viewer_is_admin else None
        rows.append(
            PaymentRow(
                source_kind="reservation",
                source_pk=reservation.pk,
                payer_name=reservation.member.finance_name,
                payer_url=payer_url,
                item=f"Reservation, {reservation.equipment.name}",
                amount_cents=reservation.amount_paid_cents,
                status=status,
                date=reservation.created_at,
                refund_rows=refunds,
                # Paid by card or with dollar credit (#1490 part 7): a credit only booking refunds with no Stripe call.
                can_refund=reservation.took_payment and reservation.refundable_here_cents > 0,
                pending_age=pending_age,
                item_url=reverse("hub_equipment_detail", args=[reservation.equipment.slug]),
                credit_cents=reservation.credit_cents,
            )
        )
    return rows


def _late_fee_rows(which: PanelWindow | Q, *, viewer_is_admin: bool, scope: PaymentsScope) -> list[PaymentRow]:
    """Paid late cancellation fee rows (#456), with refund state derived from the ledger.

    PAID and REFUNDED fees only: money moved on both (a REFUNDED fee was paid first), and a
    fee with a pending or failed refund is still PAID. UNPAID and WAIVED fees never took
    money and are not ledger rows. ``paid_at`` is the row's date.
    """
    from django.urls import reverse

    from billing.models import LateCancellationFee

    fees = (
        rows_picked(
            scope.restrict("late_fee", LateCancellationFee.objects.all()).filter(
                status__in=[LateCancellationFee.Status.PAID, LateCancellationFee.Status.REFUNDED], paid_at__isnull=False
            ),
            which,
            between("paid_at"),
        )
        .select_related(
            "member",
            "reservation__equipment",
            "orientation_booking__slot",
            "orientation_booking__orientation_type__guild",
            "orientation_booking__orientation_type__equipment",
        )
        .prefetch_related("refunds")
    )
    rows: list[PaymentRow] = []
    for fee in fees:
        refunds = tuple(fee.refunds.all())
        status, pending_age = _refund_status(fee.refund_state, refunds)
        payer_url = reverse("hub_admin_member_edit", args=[fee.member_id]) if viewer_is_admin else None
        rows.append(
            PaymentRow(
                source_kind="late_fee",
                source_pk=fee.pk,
                payer_name=fee.member.finance_name,
                payer_url=payer_url,
                item=f"Late fee: {fee.item_label}",
                amount_cents=fee.amount_cents,
                status=status,
                # paid_at is non-null here: the queryset filters on it above.
                date=cast(datetime, fee.paid_at),
                refund_rows=refunds,
                can_refund=bool(fee.stripe_payment_id) and fee.refundable_cents > 0,
                pending_age=pending_age,
                item_url=fee.owner_page_path(),
            )
        )
    return rows


def _fine_rows(which: PanelWindow | Q, *, viewer_is_admin: bool, scope: PaymentsScope) -> list[PaymentRow]:
    """Paid fines (#1676) in the window, dated by when they were paid.

    No refund action: money goes back only by reducing or voiding the fine, so the row offers Retry on a
    refund Stripe refused and nothing else. ``item_url`` is the fine's own page, for a viewer who may open it.
    """
    from django.urls import reverse

    from billing.models import Fine

    fines = (
        rows_picked(scope.restrict("fine", Fine.objects.filter(paid_at__isnull=False)), which, between("paid_at"))
        .select_related("member", "guild")
        .prefetch_related("refunds", "recompenses")
    )
    rows: list[PaymentRow] = []
    for fine in fines:
        refunds = tuple(fine.refunds.all())
        status, pending_age = _refund_status(fine.refund_state, refunds)
        may_open = viewer_is_admin or fine.guild_id in scope.fine_guild_ids
        rows.append(
            PaymentRow(
                source_kind="fine",
                source_pk=fine.pk,
                payer_name=fine.member.finance_name,
                payer_url=reverse("hub_admin_member_edit", args=[fine.member_id]) if viewer_is_admin else None,
                item=fine.item_label,
                amount_cents=fine.paid_cents,
                status=status,
                # paid_at is non-null here: the queryset filters on it above.
                date=cast(datetime, fine.paid_at),
                refund_rows=refunds,
                pending_age=pending_age,
                retry_refund_pks=tuple(owed.refund.pk for owed in fine.failed_refunds),
                item_url=reverse("hub_fine", args=[fine.pk]) if may_open else "",
            )
        )
    return rows


def _cubby_rows(which: PanelWindow | Q, *, scope: PaymentsScope) -> list[PaymentRow]:
    """Paid cubby invoices (#979) in the window, dated by when Stripe took them (#1294).

    A cubby refund is the whole payment, recorded as ``stripe_refund_id`` on the payment itself, so
    the row carries it as ``direct_refunded_cents``. No refund action: cubby refunds are made from
    the guild's Cubbies manager, as before. The item links to the guild's Cubbies Rentals tab.
    """
    from django.urls import reverse

    from membership.models import CubbyPayment

    payments = rows_picked(
        scope.restrict("cubby", CubbyPayment.objects.all()), which, between("paid_at")
    ).select_related("rental__member", "rental__cubby__unit__guild")
    rows: list[PaymentRow] = []
    for payment in payments:
        cubby = payment.rental.cubby
        guild = cubby.unit.guild
        rows.append(
            PaymentRow(
                source_kind="cubby",
                source_pk=payment.pk,
                payer_name=payment.rental.member.finance_name,
                payer_url=None,
                item=f"Cubby {cubby.label}, {guild.name}",
                amount_cents=payment.amount_cents,
                status="refunded" if payment.refunded_cents else "paid",
                date=payment.paid_at,
                item_url=reverse("hub_guild_cubbies_rentals", args=[guild.pk]),
                direct_refunded_cents=payment.refunded_cents,
            )
        )
    return rows


def _piece_rows(which: PanelWindow | Q, *, scope: PaymentsScope) -> list[PaymentRow]:
    """Piece sales (#1484) in the window, dated by when the card was charged; admins and Billing Administrators only.

    Refunds are made in the Stripe dashboard and recorded against the sale (#1744), so the badge and the
    refund lines come from the ledger like any refundable source (#1771). No refund action: all sales are
    final in the portal. The Shopper gave Stripe their email, never the portal, so the payer is "Shopper".
    The item links to the piece's public page.
    """
    from sell.models import Sale

    sales = (
        rows_picked(scope.restrict("piece", Sale.objects.all()), which, between("sold_at"))
        .select_related("piece")
        .prefetch_related("refunds")
    )
    rows: list[PaymentRow] = []
    for sale in sales:
        refunds = tuple(sale.refunds.all())
        status, pending_age = _refund_status(sale.refund_state, refunds)
        rows.append(
            PaymentRow(
                source_kind="piece",
                source_pk=sale.pk,
                payer_name="Shopper",
                payer_url=None,
                item=sale.piece.title,
                amount_cents=sale.price_cents,
                status=status,
                date=sale.sold_at,
                refund_rows=refunds,
                pending_age=pending_age,
                item_url=sale.piece.public_url,
                credit_cents=sale.credit_cents,
            )
        )
    return rows


def _certificate_rows(which: PanelWindow | Q, *, scope: PaymentsScope) -> list[PaymentRow]:
    """Issued gift certificates (#1826) in the window, dated when issued; admins and Billing Administrators only.

    A pending certificate's checkout took nothing and is no row. Certificates are refunded only in the
    Stripe dashboard, so the action is a link to the payment there. A dispute or full refund froze it,
    reading Refunded; a partial refund reads Partially refunded with the refunded total under the amount.
    One imported from Gift Up (#1931) has no payment in Stripe to link to. What an unpaid
    checkout holds is not spent, so its code still reads Unredeemed. Three queries for any number of them.
    """
    from billing.models import GiftCertificate
    from billing.reconciliation import code_holdings

    certificates = rows_picked(
        scope.restrict("certificate", GiftCertificate.objects.filter(issued_at__isnull=False)),
        which,
        between("issued_at"),
    ).select_related("buyer")
    holdings = code_holdings(certificate.pk for certificate in certificates)
    rows: list[PaymentRow] = []
    for certificate in certificates:
        if certificate.frozen_at is not None:
            status = "refunded"
        else:
            status = "partial" if certificate.reversed_cents else "paid"
        rows.append(
            PaymentRow(
                source_kind="certificate",
                source_pk=certificate.pk,
                payer_name=certificate.buyer.finance_name if certificate.buyer is not None else certificate.buyer_name,
                payer_url=None,
                item=f"Gift certificate for {certificate.recipient_name}",
                amount_cents=certificate.amount_cents,
                status=status,
                # issued_at is non-null here: the queryset filters on it above.
                date=cast(datetime, certificate.issued_at),
                stripe_url=(
                    "" if certificate.is_imported else f"{STRIPE_DASHBOARD}payments/{certificate.stripe_payment_id}"
                ),
                direct_refunded_cents=certificate.refunded_cents,
                redeemed=None if certificate.frozen_at is not None else holdings.get(certificate.pk, 0) <= 0,
                imported=certificate.is_imported,
            )
        )
    return rows


def _hide_amounts(rows: Iterable[PaymentRow], scope: PaymentsScope) -> tuple[PaymentRow, ...]:
    """``rows`` with the money taken off every one that is not the viewer's own (#1892), one query set per source."""
    rows = tuple(rows)
    pks: dict[str, set[int]] = {}
    for row in rows:
        pks.setdefault(row.source_kind, set()).add(row.source_pk)
    own = {kind: scope.own_pks(kind, found) for kind, found in pks.items()}
    return tuple(row if row.source_pk in own[row.source_kind] else row.with_amounts_hidden() for row in rows)


def _row_builders(
    scope: PaymentsScope, *, viewer_is_admin: bool
) -> dict[str, Callable[[PanelWindow | Q], list[PaymentRow]]]:
    """Each source's rows as ``scope`` may see them, by kind. A scoped viewer's tab rows are purchases, not charges."""
    return {
        "tab": lambda which: _tab_entry_rows(which, scope) if scope.is_scoped else _tab_rows(which),
        "class": lambda which: _class_rows(which, viewer_is_admin=viewer_is_admin, scope=scope),
        "orientation": lambda which: _orientation_rows(which, viewer_is_admin=viewer_is_admin, scope=scope),
        "reservation": lambda which: _reservation_rows(which, viewer_is_admin=viewer_is_admin, scope=scope),
        "late_fee": lambda which: _late_fee_rows(which, viewer_is_admin=viewer_is_admin, scope=scope),
        "fine": lambda which: _fine_rows(which, viewer_is_admin=viewer_is_admin, scope=scope),
        "cubby": lambda which: _cubby_rows(which, scope=scope),
        "piece": lambda which: _piece_rows(which, scope=scope),
        "certificate": lambda which: _certificate_rows(which, scope=scope),
    }


def payment_row(kind: str, pk: int, *, scope: PaymentsScope, viewer_is_admin: bool = False) -> PaymentRow | None:
    """The Payments row of one payment, whatever its date, as ``scope`` may see it (#1897): None when it is not a row
    of theirs, and without its money when theirs is hidden (#1892). ``kind`` is a key of :data:`SOURCE_LABELS`."""
    rows = _row_builders(scope, viewer_is_admin=viewer_is_admin)[kind](Q(pk=pk))
    if scope.hides_amounts:
        rows = list(_hide_amounts(rows, scope))
    return rows[0] if rows else None


def build_payments_ledger(
    *,
    window: PanelWindow,
    source: str = "all",
    status: str = "all",
    viewer_is_admin: bool = False,
    scope: PaymentsScope | None = None,
    search: str = "",
) -> PaymentsLedger:
    """Merge, filter, sort (date desc), and cap the ledger; compute the header stats.

    Unknown ``source``/``status`` values behave like ``"all"`` — filter chips are
    URL parameters, and a stale link should show everything rather than nothing.
    ``scope`` (#1294) narrows every source to what the viewer may see; None is everything.
    A scoped viewer's tab rows are purchases, not charges (:func:`_tab_entry_rows`). When the scope hides amounts
    (#1892) the totals are None and only the viewer's own rows keep theirs; the order is by date either way.
    ``search`` (#1897) is asked of the rows as this viewer sees them, so a hidden amount is taken off before it, and
    searching for an amount finds only the rows that show it.
    """
    from billing.scope import PaymentsScope

    scope = PaymentsScope(everything=True) if scope is None else scope
    builders = _row_builders(scope, viewer_is_admin=viewer_is_admin)
    kinds = ["certificate"] if source == GIFT_UP else [source] if source in builders else list(builders)
    rows = [row for kind in kinds for row in builders[kind](window)]
    if source == GIFT_UP:
        rows = [row for row in rows if row.imported]

    wanted = _STATUS_FILTERS.get(status)
    if wanted is not None:
        rows = [row for row in rows if row.status in wanted]
    elif status in REDEEMED_FILTERS:
        rows = [row for row in rows if row.redeemed is REDEEMED_FILTERS[status]]

    rows.sort(key=lambda row: row.date, reverse=True)
    wanted_words = LedgerSearch(search)
    if wanted_words:
        if scope.hides_amounts:
            rows = list(_hide_amounts(rows, scope))
        rows = [row for row in rows if row.matches(wanted_words)]
    return _ledger(rows, scope)


def _ledger(rows: list[PaymentRow], scope: PaymentsScope) -> PaymentsLedger:
    """The sorted ``rows`` capped, with the header stats, or with the money hidden where the scope says so (#1892)."""
    if scope.hides_amounts:
        return PaymentsLedger(
            rows=_hide_amounts(rows[:MAX_ROWS], scope),
            total_count=len(rows),
            collected_cents=None,
            refunded_cents=None,
        )
    # The old class site's signups are listed but were not collected by plfog (#1003).
    counted = [row for row in rows if not row.pre_cms]
    # Credit is counted once, when its certificate was bought, so a row's credit part is in neither (#1826).
    collected = sum(row.collected_cents for row in counted)
    refunded = sum(row.refunded_cents for row in counted)
    return PaymentsLedger(
        rows=tuple(rows[:MAX_ROWS]),
        total_count=len(rows),
        collected_cents=collected,
        refunded_cents=refunded,
    )


class _Echo:
    """File-like object whose write() returns the value — the streaming CSV trick."""

    def write(self, value: str) -> str:
        return value


def _csv_dollars(cents: int | None) -> str:
    """Cents as the CSV's plain dollars, or :data:`HIDDEN`."""
    return HIDDEN if cents is None else f"{cents / 100:.2f}"


def _csv_lines(ledger: PaymentsLedger, writer: Any) -> Iterator[str]:
    yield writer.writerow(CSV_HEADERS)
    for row in ledger.rows:
        base = [
            timezone.localtime(row.date).date().isoformat(),
            GIFT_UP_LABEL if row.imported else row.source_label,
            neutralise_formula(row.payer_name),
            neutralise_formula(row.item),
            _csv_dollars(row.amount_cents),
            _csv_dollars(row.credit_cents),
            row.status_label,
        ]
        if row.direct_refunded_cents != 0:
            # A cubby refund (#1294) or a certificate's (#1826) is on the payment itself, not a PaymentRefund row.
            made_in = "Stripe" if row.source_kind == "certificate" else "Cubbies"
            refunded = _csv_dollars(row.direct_refunded_cents)
            yield writer.writerow([*base, "Succeeded", refunded, "", made_in, "", "", row.redeemed_label])
            continue
        if not row.refund_rows:
            yield writer.writerow([*base, "", "", "", "", "", "", row.redeemed_label])
            continue
        for refund in row.refund_rows:
            yield writer.writerow(
                [
                    *base,
                    refund.get_status_display(),
                    _csv_dollars(None if row.amount_hidden else refund.amount_cents),
                    str(refund.attempt),
                    refund.get_source_display(),
                    timezone.localtime(refund.settled_at).date().isoformat() if refund.settled_at else "",
                    _csv_dollars(None if row.amount_hidden else refund.credit_cents),
                    row.redeemed_label,
                ]
            )


def stream_payments_csv(ledger: PaymentsLedger) -> StreamingHttpResponse:
    """Streaming CSV download mirroring the reports pattern — table columns plus refund detail."""
    writer = csv.writer(_Echo())
    response = StreamingHttpResponse(_csv_lines(ledger, writer), content_type="text/csv")
    stamp = timezone.now().strftime("%Y%m%d")
    response["Content-Disposition"] = f'attachment; filename="plfog-payments-{stamp}.csv"'
    return response
