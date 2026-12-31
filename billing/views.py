"""Views for billing — payment method setup, Stripe AJAX endpoints, admin actions."""

from __future__ import annotations

import hmac
import json
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import stripe
from django.conf import settings
from django.contrib import messages as django_messages
from django.contrib.auth.decorators import login_required
from django.db.models import DecimalField, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from billing import stripe_fees, stripe_utils, webhook_handlers
from classes import eventbrite_orders, webhook_handlers as classes_webhook_handlers
from membership import webhook_handlers as membership_webhook_handlers
from sell import webhook_handlers as sell_webhook_handlers
from billing.exceptions import TabLimitExceededError, TabLockedError
from billing.forms import CONTEXT_ADMIN_DASHBOARD, TabItemForm
from billing.models import BillingSettings, Payout, PayoutAccount, Tab, TabCharge, TabEntry
from billing.reconciliation import ADJUSTABLE_KINDS
from core.integrations.eventbrite import EventbriteError
from hub.permission_setup_views import page_setups
from hub.view_as import (
    billing_admin_access_required,
    fog_admin_required,
    billing_dashboard_access_required,
    financials_required,
    payments_access_required,
    refund_authority_required,
    refund_retry_authority_required,
    reports_access_required,
)

if TYPE_CHECKING:
    from billing.dashboard import DashboardPeriod
    from billing.reconciliation import ReconciliationResult
    from billing.scope import PaymentsScope
    from membership.models import Member

logger = logging.getLogger(__name__)

# Fan-in lists for Checkout events: each registered handler self-filters on
# ``metadata.kind``, so one Stripe event reaches every app that might own it.
_CHECKOUT_COMPLETED_HANDLERS = [
    classes_webhook_handlers.handle_checkout_session_completed,
    membership_webhook_handlers.handle_checkout_session_completed,
    membership_webhook_handlers.handle_reservation_checkout_completed,
    membership_webhook_handlers.handle_cubby_checkout_completed,
    webhook_handlers.handle_late_fee_checkout_completed,
    webhook_handlers.handle_orientation_bill_checkout_completed,
    webhook_handlers.handle_fine_checkout_completed,
    webhook_handlers.handle_gift_certificate_checkout_completed,
    sell_webhook_handlers.handle_checkout_session_completed,
]
_CHECKOUT_EXPIRED_HANDLERS = [
    classes_webhook_handlers.handle_checkout_session_expired,
    membership_webhook_handlers.handle_checkout_session_expired,
    membership_webhook_handlers.handle_reservation_checkout_expired,
    membership_webhook_handlers.handle_cubby_checkout_expired,
    webhook_handlers.handle_late_fee_checkout_expired,
]
# ``checkout.session.async_payment_failed`` fires for delayed-notification methods (bank
# debits) whose money never arrives. Classes and fines only: an orientation hold's release is written
# against a session that was never completed, and an async failure is not that shape.
_CHECKOUT_ASYNC_FAILED_HANDLERS = [
    classes_webhook_handlers.handle_checkout_session_async_payment_failed,
    webhook_handlers.handle_fine_checkout_payment_failed,
]


# ``charge.refunded``: the classes app reconciles a refundable source's refunds; a gift certificate's
# payment refunded in the Stripe dashboard freezes what the certificate still holds. Each self-filters.
_CHARGE_REFUNDED_HANDLERS = [
    classes_webhook_handlers.handle_charge_refunded,
    webhook_handlers.handle_gift_certificate_charge_refunded,
]


def _dispatch_charge_refunded(event: dict[str, Any]) -> None:
    """Deliver ``charge.refunded`` to each registered handler."""
    for handler in _CHARGE_REFUNDED_HANDLERS:
        handler(event)


def _dispatch_checkout_completed(event: dict[str, Any]) -> None:
    """Deliver ``checkout.session.completed`` to each registered kind-filtered handler.

    Also the listener for ``checkout.session.async_payment_succeeded``: a delayed-notification
    payment completes its session with ``payment_status`` of ``unpaid`` and settles later, so
    the completed handler's own ``paid`` gate drops the first event and this is the one that
    carries the money. The handlers are idempotent and gate on ``paid`` either way, so the
    same fan-in serves both without either being able to confirm a seat twice.
    """
    for handler in _CHECKOUT_COMPLETED_HANDLERS:
        handler(event)


def _dispatch_checkout_expired(event: dict[str, Any]) -> None:
    """Deliver ``checkout.session.expired`` to each registered kind-filtered handler."""
    for handler in _CHECKOUT_EXPIRED_HANDLERS:
        handler(event)


def _dispatch_checkout_async_failed(event: dict[str, Any]) -> None:
    """Deliver ``checkout.session.async_payment_failed`` to each registered handler."""
    for handler in _CHECKOUT_ASYNC_FAILED_HANDLERS:
        handler(event)


# Map Stripe event types to handler functions
_WEBHOOK_HANDLERS = {
    "setup_intent.succeeded": webhook_handlers.handle_setup_intent_succeeded,
    "payment_intent.succeeded": webhook_handlers.handle_payment_intent_succeeded,
    "payment_intent.payment_failed": webhook_handlers.handle_payment_intent_failed,
    "payment_method.detached": webhook_handlers.handle_payment_method_detached,
    "payment_method.updated": webhook_handlers.handle_payment_method_updated,
    "charge.dispute.created": webhook_handlers.handle_charge_dispute_created,
    "checkout.session.completed": _dispatch_checkout_completed,
    "checkout.session.async_payment_succeeded": _dispatch_checkout_completed,
    "checkout.session.async_payment_failed": _dispatch_checkout_async_failed,
    "checkout.session.expired": _dispatch_checkout_expired,
    "charge.refunded": _dispatch_charge_refunded,
    "refund.updated": classes_webhook_handlers.handle_refund_updated,
    "account.updated": webhook_handlers.handle_account_updated,
    # Cubby rentals (#978): the subscription lifecycle. Each handler ignores what is not a cubby's.
    "invoice.paid": membership_webhook_handlers.handle_cubby_invoice_paid,
    "invoice.payment_failed": membership_webhook_handlers.handle_cubby_invoice_payment_failed,
    "customer.subscription.updated": membership_webhook_handlers.handle_cubby_subscription_changed,
    "customer.subscription.deleted": membership_webhook_handlers.handle_cubby_subscription_changed,
}

# What a guild's own Stripe account (#1533) may tell plfog: its cubby subscriptions and the Checkouts
# that start them, each handed the account the event was verified with. Every other event from one
# is acknowledged and ignored, like the previous account's, and none reaches the fee ledger.
_GUILD_ACCOUNT_HANDLERS = {
    "checkout.session.completed": membership_webhook_handlers.handle_cubby_checkout_completed,
    "checkout.session.expired": membership_webhook_handlers.handle_cubby_checkout_expired,
    "invoice.paid": membership_webhook_handlers.handle_cubby_invoice_paid,
    "invoice.payment_failed": membership_webhook_handlers.handle_cubby_invoice_payment_failed,
    "customer.subscription.updated": membership_webhook_handlers.handle_cubby_subscription_changed,
    "customer.subscription.deleted": membership_webhook_handlers.handle_cubby_subscription_changed,
}


def _event_dict(event: Any) -> dict[str, Any]:
    """The event as the handlers read it: a plain dict, whether Stripe's object or a dict already."""
    return event.to_dict() if hasattr(event, "to_dict") else dict(event)


def _handle_guild_account_event(event: Any, event_type: str, account: stripe_utils.Account) -> HttpResponse:
    """An event from a guild's own account (#1533): its cubby subscriptions only, never the fee ledger."""
    handler = _GUILD_ACCOUNT_HANDLERS.get(event_type)
    if handler is None:
        logger.info("Ignored %s from guild Stripe account %s.", event_type, account.key)
        return HttpResponse(status=200)
    try:
        handler(_event_dict(event), account)
    except Exception:
        logger.exception("Webhook handler error for guild account event %s", event_type)
        return HttpResponse(status=500)
    return HttpResponse(status=200)


@login_required
def setup_payment_method(request: HttpRequest) -> HttpResponse:
    """Page with Stripe Elements for adding/replacing a payment method."""
    from core.features import is_on

    if not is_on("my_tab"):
        django_messages.info(request, "My Tab isn't available right now.")
        return redirect("home")

    member: Member | None = getattr(request.user, "member", None)
    if member is None:
        return redirect("hub_tab_detail")

    tab, _created = Tab.objects.get_or_create(member=member)

    return render(
        request,
        "billing/setup_payment_method.html",
        {
            "tab": tab,
            "stripe_publishable_key": BillingSettings.load().active_publishable_key,
        },
    )


@login_required
@require_POST
def create_setup_intent_api(request: HttpRequest) -> JsonResponse:
    """AJAX endpoint — creates a Stripe SetupIntent and returns the client_secret."""

    member: Member | None = getattr(request.user, "member", None)
    if member is None:
        return JsonResponse({"error": "No membership found."}, status=400)

    tab, _created = Tab.objects.get_or_create(member=member)
    customer_id = tab.get_or_create_stripe_customer()
    result = stripe_utils.create_setup_intent(customer_id=customer_id)
    return JsonResponse(result)


@login_required
@require_POST
def confirm_setup(request: HttpRequest) -> HttpResponse:
    """Post-setup callback — updates Tab with the new payment method details."""

    member: Member | None = getattr(request.user, "member", None)
    if member is None:
        return redirect("hub_tab_detail")

    tab, _created = Tab.objects.get_or_create(member=member)

    payment_method_id = request.POST.get("payment_method_id", "")
    if not payment_method_id:
        return redirect("billing_setup_payment_method")

    tab.set_payment_method(payment_method_id)
    return redirect("hub_tab_detail")


@login_required
@require_POST
def remove_payment_method(request: HttpRequest) -> HttpResponse:
    """Detach the payment method from Stripe and clear Tab fields."""

    member: Member | None = getattr(request.user, "member", None)
    if member is None:
        return redirect("hub_tab_detail")

    tab, _created = Tab.objects.get_or_create(member=member)
    tab.clear_payment_method()
    return redirect("hub_tab_detail")


@csrf_exempt
@require_POST
def stripe_webhook(request: HttpRequest) -> HttpResponse:
    """Stripe webhook endpoint — verifies signature and dispatches to handlers.

    The signature says which account sent the event (:func:`billing.stripe_utils.verify_webhook_event`):
    the platform's and the previous account's events go through the handler map; a guild's own
    account's (#1533) go to the cubby handlers alone, with the account.
    """
    payload = request.body
    sig_header = request.META.get("HTTP_STRIPE_SIGNATURE", "")

    try:
        event, account = stripe_utils.verify_webhook_event(payload=payload, sig_header=sig_header)
    except Exception:
        logger.exception("Webhook signature verification failed.")
        return HttpResponse(status=400)
    if event is None:
        # A previous Stripe account event plfog acknowledges without handling (#702).
        return HttpResponse(status=200)

    event_type = event.type if hasattr(event, "type") else event.get("type", "")
    if account.is_guild:
        return _handle_guild_account_event(event, event_type, account)
    handler = _WEBHOOK_HANDLERS.get(event_type)

    if handler:
        try:
            event_data = _event_dict(event)
            handler(event_data)
            # After the handler, so confirming a payment never waits on it; a DB write only (#984).
            stripe_fees.note_event(event_data)
        except Exception:
            logger.exception("Webhook handler error for event %s", event_type)
            return HttpResponse(status=500)
    else:
        logger.debug("Unhandled webhook event type: %s", event_type)

    return HttpResponse(status=200)


@csrf_exempt
@require_POST
def eventbrite_webhook(request: HttpRequest, secret: str) -> HttpResponse:
    """Eventbrite order webhook (#652): a secret path, then plfog refetches the order itself.

    404 for a wrong or unset secret; 400 for a body that names no Eventbrite order; 503 while
    Eventbrite sync is off or the order cannot be fetched, so Eventbrite delivers it again.
    """
    expected = settings.EVENTBRITE_WEBHOOK_SECRET
    if not expected or not hmac.compare_digest(secret.encode(), expected.encode()):
        raise Http404
    try:
        order_id = eventbrite_orders.order_id_from_delivery(request.body)
    except eventbrite_orders.UnverifiedDeliveryError:
        logger.warning("Rejected an Eventbrite webhook delivery.", exc_info=True)
        return HttpResponse(status=400)
    if order_id is None:
        return HttpResponse(status=200)
    try:
        eventbrite_orders.apply_order(order_id)
    except EventbriteError:
        logger.exception("Eventbrite order %s could not be applied.", order_id)
        return HttpResponse(status=503)
    return HttpResponse(status=200)


# ---------------------------------------------------------------------------
# Payouts (#662): Stripe Express signup for instructors and orientors
# ---------------------------------------------------------------------------


def _payouts_tab_url() -> str:
    """Settings, Payouts: where every payouts action lands."""
    return f"{reverse('hub_user_settings')}?tab=payouts"


def _payout_member_or_none(request: HttpRequest) -> Member | None:
    """The requesting member when payouts are on and they are a payee, else None."""
    from billing import payouts

    member: Member | None = getattr(request.user, "member", None)
    if member is None or not payouts.payouts_on() or not payouts.is_payee(request, member):
        return None
    return member


@login_required
@require_POST
def payouts_start(request: HttpRequest) -> HttpResponse:
    """Set up payouts, Finish setup and Fix in Stripe: send the payee to Stripe's hosted signup."""
    member = _payout_member_or_none(request)
    if member is None:
        return redirect(_payouts_tab_url())
    try:
        account = PayoutAccount.open_for(member)
        url = account.onboarding_url(return_url=request.build_absolute_uri(reverse("billing_payouts_return")))
    except stripe.StripeError:
        logger.exception("Payouts signup could not start for member %s.", member.pk)
        django_messages.error(request, "Stripe could not start payouts setup just now. Try again in a minute.")
        return redirect(_payouts_tab_url())
    return redirect(url)


@login_required
def payouts_return(request: HttpRequest) -> HttpResponse:
    """Stripe's return and refresh URL: read the account's status back, then land on the Payouts tab."""
    member = _payout_member_or_none(request)
    account = PayoutAccount.for_member(member) if member is not None else None
    if account is not None:
        try:
            account.refresh_from_stripe()
        except stripe.StripeError:
            # The account.updated webhook writes the same status; the tab shows the last one known.
            logger.exception("Could not read payout account %s back from Stripe.", account.stripe_account_id)
    return redirect(_payouts_tab_url())


@login_required
def payouts_dashboard(request: HttpRequest) -> HttpResponse:
    """Open Stripe: a fresh single use login link to the payee's Express dashboard."""
    member = _payout_member_or_none(request)
    account = PayoutAccount.for_member(member) if member is not None else None
    if account is None or not account.is_connected:
        return redirect(_payouts_tab_url())
    try:
        return redirect(account.dashboard_url())
    except stripe.StripeError:
        logger.exception("Could not open the Stripe dashboard for %s.", account.stripe_account_id)
        django_messages.error(request, "Stripe could not open your dashboard just now. Try again in a minute.")
        return redirect(_payouts_tab_url())


def _payments_panel_context(request: HttpRequest) -> dict[str, object]:
    """Shared context for the Payments tab and its standalone table partial.

    The same filters feed the page render, the ``refund-done`` HTMX refresh, and
    the CSV export, so all three always agree on what "the current view" means. A guild lead,
    staffer or instructor sees only their own rows (#1294, :class:`billing.scope.PaymentsScope`)
    and no refund control; an admin or Billing Administrator without Financials sees every row with
    the amounts hidden (#1892).
    """
    from urllib.parse import urlencode

    from django.core.paginator import Paginator

    from billing.dashboard import PER_PAGE, DashboardPeriod, payments_tiles, period_bar
    from billing.payments_panel import (
        GIFT_UP,
        REDEEMED_FILTERS,
        SOURCE_CHOICES,
        STATUS_CHOICES,
        build_payments_ledger,
    )
    from billing.scope import PaymentsScope
    from hub.view_as import has_refund_authority

    period = DashboardPeriod.from_params(request.GET)
    source = request.GET.get("source", "all")
    source = source if source in SOURCE_CHOICES else "all"
    status = request.GET.get("status", "all")
    status = status if status in dict(STATUS_CHOICES) else "all"
    search = " ".join(request.GET.get("search", "").split())
    window = period.window
    view_as = request.view_as  # type: ignore[attr-defined]
    viewer_is_fog_admin = view_as.has_actual("admin")
    scope = PaymentsScope.for_request(request)
    ledger = build_payments_ledger(
        window=window,
        source=source,
        status=status,
        viewer_is_admin=viewer_is_fog_admin,
        scope=scope,
        search=search,
    )
    # A chosen source or status and the search go everywhere the dates go; "all" is none chosen.
    chosen = {"source": source, "status": status, "search": search}
    filters = {key: value for key, value in chosen.items() if value and value != "all"}
    page = Paginator(ledger.rows, PER_PAGE).get_page(request.GET.get("page", "1"))
    payments_query = urlencode({**period.params, **filters, **({"page": page.number} if page.number > 1 else {})})
    # A piece sale and a gift certificate are nobody's guild or class, so a scoped viewer is not offered them (#1294),
    # nor fines when they may open none (#1676).
    unlisted = {"piece", "certificate", GIFT_UP, *REDEEMED_FILTERS} if scope.is_scoped else set()
    if not scope.sees_fines:
        unlisted.add("fine")
    return {
        "ledger": ledger,
        "payments_page": page,
        "payments_base_params": urlencode({"tab": "payments", **period.params, **filters}),
        "payments_cleared_query": urlencode({"tab": "payments", **period.params}),
        "payments_search": search,
        "payments_filtered": bool(filters),
        "payments_sources": [(key, label) for key, label in SOURCE_CHOICES.items() if key not in unlisted],
        "payments_statuses": [(key, label) for key, label in STATUS_CHOICES if key not in unlisted],
        "payments_tiles": payments_tiles(ledger.collected_cents, ledger.refunded_cents, ledger.net_cents),
        "payments_bar": period_bar(
            period, key="payments", tab="payments", filters=filters, csv_url=reverse("billing_admin_payments_csv")
        ),
        "payments_source": source,
        "payments_status": status,
        "payments_start": window.start.isoformat(),
        "payments_end": window.end.isoformat(),
        "payments_query": payments_query,
        "viewer_has_refund_authority": has_refund_authority(request) and scope.everything,
        "viewer_is_fog_admin": viewer_is_fog_admin,
        "payments_scoped": scope.is_scoped,
    }


_DASHBOARD_TAB_ORDER = (
    "overview",
    "open-tabs",
    "payments",
    "transactions",
    "reconciliation",
    "credits",
    "snapshots",
    "settings",
    "stripe",
)
_DASHBOARD_TAB_LABELS = {
    "overview": "Overview",
    "open-tabs": "Open Tabs",
    "payments": "Payments",
    "transactions": "Transactions",
    "reconciliation": "Reconciliation",
    "credits": "Credits",
    "snapshots": "Snapshots",
    "settings": "Settings",
    "stripe": "Stripe",
}


@dataclass(frozen=True)
class _DashboardTabs:
    """The Payments dashboard's tab set for one viewer: a function of (My Tab on, role, billing scope).

    ``allowed`` renders; ``refused`` answers 403 (Settings and Stripe to a non-admin, Reconciliation and
    Transactions to someone with no share in them, Credits to someone with no credit, Snapshots to anyone but a
    holder of Financials); anything else falls back to ``default``. ``row`` is the tab row in
    page order, with Reconciliation called Reports for anyone but a holder of Financials (#1294, #1892).
    """

    allowed: frozenset[str]
    refused: frozenset[str]
    default: str
    tabs_on: bool
    scoped: bool
    row: list[tuple[str, str]]

    @classmethod
    def for_request(cls, request: HttpRequest, *, my_tab_on: bool) -> _DashboardTabs:
        from billing.scope import PaymentsScope

        view_as = request.view_as  # type: ignore[attr-defined]
        is_admin = view_as.has_actual("admin")
        payments_scope = PaymentsScope.for_request(request)
        scoped = payments_scope.is_scoped
        reports_scope = PaymentsScope.for_request(request, reports=True)
        # The tab ledger tabs list every member's tab, so a scoped viewer never gets them.
        tabs_on = my_tab_on and not scoped
        allowed = {"overview", "open-tabs", "payments"} if tabs_on else {"payments"}
        refused: set[str] = set()
        if payments_scope.is_empty:
            # Reports alone (#1311): a member whose only earning is a credit has no payments to see.
            allowed.discard("payments")
            refused.add("payments")
        if is_admin:
            allowed |= {"settings", "stripe"}
        else:
            refused |= {"settings", "stripe"}
        report_tabs = {
            "transactions": not reports_scope.is_empty,
            "reconciliation": not reports_scope.is_empty,
            "credits": reports_scope.shows_credits,
            "snapshots": reports_scope.everything,
        }
        for tab, opens in report_tabs.items():
            if opens:
                allowed.add(tab)
            elif tab != "credits" or reports_scope.is_scoped:  # a holder with no credit yet has nothing to refuse
                refused.add(tab)
        labels = {
            **_DASHBOARD_TAB_LABELS,
            "reconciliation": "Reconciliation" if reports_scope.everything else "Reports",
        }
        return cls(
            allowed=frozenset(allowed),
            refused=frozenset(refused),
            default="overview" if tabs_on else ("payments" if "payments" in allowed else "reconciliation"),
            tabs_on=tabs_on,
            scoped=scoped,
            row=[(tab, labels[tab]) for tab in _DASHBOARD_TAB_ORDER if tab in allowed],
        )


def _splits_context(request: HttpRequest, settings_obj: BillingSettings) -> dict[str, object]:
    """The Settings tab's Reconciliation Splits form, read only without Financials (#1892).

    The splits decide who is paid what, so only a holder changes them; every admin still reads them.
    """
    from billing.forms import ReconciliationSettingsForm
    from membership import financials

    form = ReconciliationSettingsForm(instance=settings_obj)
    may_change = financials.is_holder(request.user)
    for field in form.fields.values():
        field.disabled = not may_change
    return {"reconciliation_settings_form": form, "may_change_splits": may_change}


@billing_dashboard_access_required
def admin_tab_dashboard(request: HttpRequest) -> HttpResponse:
    """Admin payments dashboard — tabbed view of billing data.

    The tab set is a function of ``(My Tab feature is On, role)``. With My Tab off, the
    Overview and Open Tabs tabs (100% tab-ledger content) disappear and Payments
    becomes the first and default tab; the Settings and Stripe tabs stay admin-only
    in every state (they configure Stripe, which powers class and orientation
    payments regardless of the flag — config never hides behind its own feature).

    A guild lead, staffer or instructor (#1294) gets three tabs, Payments, Transactions and Reports (the
    Reconciliation tab, read only), each narrowed to their own money, and Credits when they earned one (#1897); the tab ledger tabs show
    the whole makerspace's tabs, so they stay with Billing Administrators and admins. A Billing
    Administrator who is not an admin gets Reports too when they lead, staff or teach. Without
    Financials (#1892) the amounts on Overview and Open Tabs are hidden, and Reports is the
    viewer's own share.
    """
    from django.contrib import admin as django_admin

    from billing.forms import (
        BillingSettingsForm,
        ConnectPlatformSettingsForm,
        NewStripeAccountForm,
    )
    from billing.models import BillingSettings, Product
    from billing.scope import PaymentsScope
    from core.features import is_on
    from membership.models import Guild

    view_as = request.view_as  # type: ignore[attr-defined]
    amounts_hidden = PaymentsScope.for_request(request).hides_amounts
    viewer_is_fog_admin = view_as.has_actual("admin")
    tabs = _DashboardTabs.for_request(request, my_tab_on=is_on("my_tab"))
    active_tab = request.GET.get("tab", tabs.default)
    # A non-admin probing Settings/Stripe is an access question → 403 (money-disbursement
    # config stays actual-admin only), and so is Reconciliation for someone with no share in
    # it; a feature-hidden tab (?tab=overview with tabs off) is a feature question → fall back.
    if active_tab in tabs.refused:
        return HttpResponse("Admin access required.", status=403)
    if active_tab not in tabs.allowed:
        active_tab = tabs.default
    tabs_on = tabs.tabs_on
    scoped = tabs.scoped

    context: dict[str, object] = {
        **django_admin.site.each_context(request),
        "active_tab": active_tab,
        "viewer_is_fog_admin": viewer_is_fog_admin,
        "payments_scoped": scoped,
        "amounts_hidden": amounts_hidden,
        # The tab row, in page order; a single tab draws no row.
        "dashboard_tabs": tabs.row,
        "money_tabs": tuple(_MONEY_TABS),
        # Whose What's New the header's button opens: the treasurer's tabs are Reconciliation's own entries.
        "treasurer_tab": active_tab in _MONEY_TABS
        and active_tab != "payments"
        and (viewer_is_fog_admin or "snapshots" in tabs.allowed),
    }

    # --- Overview + Open Tabs context (tab-ledger tables — only when My Tab is on) ---
    # No point walking three Tab tables for tabs that cannot render with the flag off; the
    # template never references these keys when tabs_on is false (the guarding {% if %} is false).
    if tabs_on:
        now = timezone.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

        total_outstanding = collected_this_month = None
        if not amounts_hidden:
            total_outstanding = TabEntry.objects.pending().aggregate(
                total=Coalesce(Sum("amount"), Value(Decimal("0.00")), output_field=DecimalField())
            )["total"]
            collected_this_month = TabCharge.objects.filter(
                status=TabCharge.Status.SUCCEEDED,
                charged_at__gte=month_start,
            ).aggregate(total=Coalesce(Sum("amount"), Value(Decimal("0.00")), output_field=DecimalField()))["total"]

        failed_count = TabCharge.objects.filter(status=TabCharge.Status.FAILED).count()
        locked_count = Tab.objects.filter(is_locked=True).count()

        outstanding_tabs = (
            Tab.objects.filter(
                entries__tab_charge__isnull=True,
                entries__voided_at__isnull=True,
            )
            .distinct()
            .select_related("member")
        )

        failed_charges = (
            TabCharge.objects.filter(status=TabCharge.Status.FAILED)
            .select_related("tab__member")
            .order_by("-created_at")[:20]
        )

        # --- Open Tabs tab ---
        # Annotate with pending balance so we can exclude $0 tabs
        _pending_balance = Coalesce(
            Sum(
                "entries__amount",
                filter=Q(entries__tab_charge__isnull=True, entries__voided_at__isnull=True),
            ),
            Value(Decimal("0.00")),
            output_field=DecimalField(),
        )
        tab_filter = request.GET.get("filter", "outstanding")
        if tab_filter == "all":
            open_tabs = Tab.objects.select_related("member").order_by("member__full_legal_name")
        elif tab_filter == "failed":
            open_tabs = Tab.objects.filter(charges__status=TabCharge.Status.FAILED).distinct().select_related("member")
        else:  # outstanding (default)
            open_tabs = (
                Tab.objects.filter(
                    entries__tab_charge__isnull=True,
                    entries__voided_at__isnull=True,
                )
                .distinct()
                .select_related("member")
            )
        open_tabs = open_tabs.annotate(_balance=_pending_balance).exclude(_balance__lte=Decimal("0.00"))

        # --- Add Charge modal form ---
        add_charge_form = TabItemForm(context=CONTEXT_ADMIN_DASHBOARD, user=request.user)

        context.update(
            {
                "tab_filter": tab_filter,
                # Overview
                "total_outstanding": total_outstanding,
                "collected_this_month": collected_this_month,
                "failed_count": failed_count,
                "locked_count": locked_count,
                "outstanding_tabs": outstanding_tabs,
                "failed_charges": failed_charges,
                # Open Tabs
                "open_tabs": open_tabs,
                # Shared
                "add_charge_form": add_charge_form,
            }
        )

    # --- Settings + Stripe tab context (admin config + product overview; flag-independent) ---
    settings_obj = BillingSettings.load()
    context.update(
        {
            **_splits_context(request, settings_obj),
            "settings_form": BillingSettingsForm(instance=settings_obj),
            "connect_platform_form": ConnectPlatformSettingsForm(instance=settings_obj),
            "new_stripe_account_form": NewStripeAccountForm(),
            "billing_settings": settings_obj,
            "products": Product.objects.select_related("guild").order_by("guild__name", "name"),
            "guilds": Guild.objects.filter(is_active=True).order_by("name"),
        }
    )

    # Each money tab is built only when it is the one open: they walk every payment stream.
    if active_tab in _MONEY_TABS:
        context.update(_MONEY_TABS[active_tab](request))

    from membership.models import AdminCapability

    context.update(page_setups(request, AdminCapability.Capability.BILLING_APPROVER))
    return render(request, "billing/admin_dashboard.html", context)


def _reports(request: HttpRequest) -> tuple[DashboardPeriod, PaymentsScope, ReconciliationResult]:
    """The dates asked for, the viewer's Reports scope, and the reconciliation of those dates as they may see it.

    The one way Transactions, Reconciliation and Credits read the engine, so no tab, refresh or export can skip
    :meth:`billing.scope.PaymentsScope.scope_reconciliation`.
    """
    from billing.dashboard import DashboardPeriod
    from billing.reconciliation import build_reconciliation
    from billing.scope import PaymentsScope

    period = DashboardPeriod.from_params(request.GET)
    scope = PaymentsScope.for_request(request, reports=True)
    return period, scope, scope.scope_reconciliation(build_reconciliation(window=period.window))


def _reports_context(period: DashboardPeriod, scope: PaymentsScope, result: ReconciliationResult) -> dict[str, object]:
    """What the Transactions, Reconciliation and Credits partials share."""
    from urllib.parse import urlencode

    return {
        "reconciliation": result,
        "reconciliation_scoped": scope.is_scoped,
        "reconciliation_query": urlencode(period.params),
        # The dates Mark all paid and the credits' menu post with (#1249), as hx-vals JSON.
        "reconciliation_window_vals": json.dumps(period.params),
    }


def _why_no_tables(result: ReconciliationResult, *, scoped: bool, search: str) -> str:
    """What the tab says when it has no recipient to list, "" when the old class site's card says it all.

    No recipient is not no payment: a scoped viewer may see a payment none of whose share is theirs, and a month may
    hold old class site signups alone, which are owed to nobody.
    """
    if search:
        return "search"
    if scoped and any(line.source_kind != "tour_credit" for line in result.lines):
        return "no_share"
    if result.tour_credit_rows:
        return "credits"
    return "none" if scoped or not result.has_any else ""


def _reconciliation_context(request: HttpRequest) -> dict[str, object]:
    """Context for the Reconciliation tab and its refresh.

    For anyone but a holder of Financials (#1892) it is Reports (#1294): :meth:`billing.scope.PaymentsScope.scope_reconciliation`
    narrows the result to the viewer's payments and recipient rows, the tab payout summary to
    their guilds, and leaves out the payouts needing attention, which are the
    treasurer's. ``?search=`` narrows the recipient tables by guild or person and leaves the tiles whole.
    """
    from urllib.parse import urlencode

    from billing.dashboard import period_bar, reconciliation_tiles, scoped_tiles
    from billing.ledger_search import fold
    from billing.reports import build_report

    period, scope, result = _reports(request)
    window = period.window
    search = " ".join(request.GET.get("search", "").split())
    filters = {"search": search} if search else {}
    _rows, payout_summary, _admin_total = build_report(start_date=window.start, end_date=window.end)
    if scope.is_scoped:
        payout_summary = [row for row in payout_summary if row.guild_id in scope.guild_ids]
    shown = result.recipients_named(search) if search else result
    tables = [group for group in shown.ordered_groups() if group[2]]
    context = _reports_context(period, scope, result)
    context.update(
        {
            "reconciliation_bar": period_bar(
                period,
                key="reconciliation",
                tab="reconciliation",
                filters=filters,
                csv_url=reverse("billing_admin_reconciliation_csv"),
                print_url=reverse("billing_admin_reconciliation_print"),
            ),
            "reconciliation_tiles": scoped_tiles(result) if scope.is_scoped else reconciliation_tiles(result),
            "reconciliation_search": search,
            "reconciliation_tables": tables,
            "reconciliation_empty": "" if tables else _why_no_tables(result, scoped=scope.is_scoped, search=search),
            "reconciliation_refresh_query": urlencode({**period.params, **filters}),
            "reconciliation_payout_summary": [
                row for row in payout_summary if fold(search) in fold(row.recipient_label)
            ],
            "payouts_needing_attention": Payout.objects.none()
            if scope.is_scoped
            else Payout.objects.needs_attention().select_related(
                "payee",
                "registration__class_offering",
                "orientation_booking__orientation_type",
                "reservation__equipment",
                "cubby_payment__rental__cubby",
                "sale__piece",
                "tour_credit__new_member",
                "fine__guild",
                "counted_as_stripe_in",
            ),
        }
    )
    return context


def _transactions_context(request: HttpRequest) -> dict[str, object]:
    """Context for the Transactions tab and its refresh (#1897): the lines behind Reconciliation, filtered, a page at a
    time. A scoped viewer's are the ones Reports gives them, with their own share."""
    from django.core.paginator import Paginator

    from billing.dashboard import PER_PAGE, period_bar
    from billing.transactions_panel import PAYOUTS, Filters, build_transactions

    period, scope, result = _reports(request)
    ledger = build_transactions(result, Filters.from_params(request.GET), scope=scope, params=period.params)
    filters = ledger.filters  # the ones in use: a scoped viewer's Payout filter is dropped
    page = Paginator(ledger.rows, PER_PAGE).get_page(request.GET.get("page", "1"))
    context = _reports_context(period, scope, result)
    context.update(
        {
            "transactions": ledger,
            "transactions_page": page,
            "transactions_refresh_query": ledger.url_query(page=str(page.number) if page.number > 1 else ""),
            "transactions_payouts": [(value, label) for value, (label, _test) in PAYOUTS.items()],
            "transactions_recipient": filters.params.get("recipient", ""),
            "transactions_bar": period_bar(
                period,
                key="transactions",
                tab="transactions",
                filters=filters.params,
                csv_url=reverse("billing_admin_transactions_csv"),
            ),
        }
    )
    return context


def _credits_context(request: HttpRequest) -> dict[str, object]:
    """Context for the Credits tab and its refresh (#1897): Tour and Referral Credits, and Gift Credit for a holder of
    Financials. The CSV and the print page are Reconciliation's, which hold both."""
    from billing.dashboard import period_bar

    period, scope, result = _reports(request)
    context = _reports_context(period, scope, result)
    context["credits_bar"] = period_bar(
        period,
        key="credits",
        tab="credits",
        filters={},
        csv_url=reverse("billing_admin_reconciliation_csv"),
        print_url=reverse("billing_admin_reconciliation_print"),
    )
    return context


def _snapshots_context(request: HttpRequest) -> dict[str, object]:
    """Context for the Snapshots tab (#1897): what was frozen. Take Snapshot loads its form when pressed."""
    from billing.models import ReconciliationSnapshot

    return {"snapshots": ReconciliationSnapshot.objects.all()}


#: The money tabs and what builds each one's context.
_MONEY_TABS = {
    "payments": _payments_panel_context,
    "transactions": _transactions_context,
    "reconciliation": _reconciliation_context,
    "credits": _credits_context,
    "snapshots": _snapshots_context,
}


@reports_access_required
def reconciliation_table(request: HttpRequest) -> HttpResponse:
    """The reconciliation allocation table alone — the HTMX refresh target; scoped for anyone without Financials (#1294)."""
    return render(request, "billing/partials/reconciliation_table.html", _reconciliation_context(request))


@reports_access_required
def transactions_table(request: HttpRequest) -> HttpResponse:
    """The Transactions tab's card alone, re-fetched with its filters after an action (#1897)."""
    return render(request, "billing/partials/transactions_table.html", _transactions_context(request))


@reports_access_required
def admin_transactions_csv(request: HttpRequest) -> StreamingHttpResponse:
    """The Transactions tab's rows, every page of them, with the same dates, filters and search (#1897)."""
    from billing.transactions_panel import Filters, build_transactions, stream_transactions_csv

    _period, scope, result = _reports(request)
    return stream_transactions_csv(build_transactions(result, Filters.from_params(request.GET), scope=scope))


def _transaction_context(request: HttpRequest, kind: str, pk: int) -> dict[str, object]:
    """One transaction's page as this viewer may see it (#1897). A missing one and one out of their scope are the same
    404, so an address tells nobody that a payment exists."""
    from billing.scope import PaymentsScope
    from billing.transaction_page import KINDS, build_transaction_page

    page = build_transaction_page(request, kind, pk) if kind in KINDS else None
    if page is None:
        raise Http404("No transaction here.")
    return {
        "page": page,
        "viewer_has_refund_authority": page.may_refund,
        # What the tab detail window reads (_tab_detail_modal.html), as on the dashboard.
        "viewer_is_fog_admin": request.view_as.has_actual("admin"),  # type: ignore[attr-defined]
        "amounts_hidden": PaymentsScope.for_request(request).hides_amounts,
    }


@login_required
def transaction_detail(request: HttpRequest, kind: str, pk: int) -> HttpResponse:
    """A page for one transaction (#1897): where the money goes, who pays Stripe, each payout, what happened, records.

    ``kind`` is a Payments source, a tour credit, or a purchase on a tab, which is what a tab payment is to a guild lead
    or staffer. A holder of Financials who opens a purchase's address goes to the charge that carried it.
    """
    from billing.payments_panel import PURCHASE, detail_url
    from billing.scope import PaymentsScope
    from billing.transaction_page import charge_of

    if kind == PURCHASE and PaymentsScope.for_request(request, reports=True).everything:
        charge_pk = charge_of(pk)
        if charge_pk is None:
            raise Http404("No transaction here.")
        return redirect(detail_url("tab", charge_pk))
    return render(request, "billing/transaction_detail.html", _transaction_context(request, kind, pk))


@login_required
def transaction_pane(request: HttpRequest, kind: str, pk: int) -> HttpResponse:
    """The page without its frame, fetched again after an action on it."""
    return render(request, "billing/partials/transaction_pane.html", _transaction_context(request, kind, pk))


@login_required
def transaction_print(request: HttpRequest, kind: str, pk: int) -> HttpResponse:
    """The same page as one Letter sheet, which opens the print dialog."""
    context = {**_transaction_context(request, kind, pk), "printed_on": timezone.localdate()}
    return render(request, "billing/transaction_print.html", context)


def _statement_context(request: HttpRequest, recipient: str) -> dict[str, object]:
    """One guild's or person's statement for the dates asked for (#1897). Someone who is not the viewer's to look up and
    someone who does not exist are the same 404, answered before any money is read."""
    from django.core.paginator import Paginator

    from billing.dashboard import PER_PAGE, period_bar
    from billing.reconciliation import parse_recipient
    from billing.scope import PaymentsScope
    from billing.statement_page import build_statement, not_on_reports
    from billing.transactions_panel import recipient_name
    from hub.view_as import has_piece_sales_access

    key = parse_recipient(recipient)
    name = "" if key is None else recipient_name(key, PaymentsScope.for_request(request, reports=True))
    if key is None or not name:
        raise Http404("No statement here.")
    period, scope, result = _reports(request)
    statement = build_statement(result, key, name, scope=scope, params=period.params)
    context = _reports_context(period, scope, result)
    context.update(
        {
            "statement": statement,
            "statement_covers": None
            if scope.everything
            else not_on_reports(
                statement.alloc.kind,
                sell_url=reverse("sell:pieces") if has_piece_sales_access(request) else "",
                payouts_url=_payouts_tab_url() if _payout_member_or_none(request) is not None else "",
            ),
            "statement_recipient": recipient,
            "statement_rows": Paginator(statement.rows, PER_PAGE).get_page(request.GET.get("page", "1")),
            # No buttons on the bar: the heading holds the print link, and View Transactions leads to the CSV.
            "statement_bar": {**period_bar(period, key="statement", tab="", filters={}, csv_url=""), "page": False},
        }
    )
    return context


@login_required
def statement_detail(request: HttpRequest, recipient: str) -> HttpResponse:
    """A guild's or person's statement (#1897): how their Reconciliation row adds up, where it is now, who pays Stripe, and
    every transaction. ``recipient`` is the row as ``recipient_param`` writes it: "instructor:12", or "pl"."""
    return render(request, "billing/statement_detail.html", _statement_context(request, recipient))


@login_required
def statement_pane(request: HttpRequest, recipient: str) -> HttpResponse:
    """The statement without its frame, fetched again after an action on it."""
    return render(request, "billing/partials/statement_pane.html", _statement_context(request, recipient))


@login_required
def statement_print(request: HttpRequest, recipient: str) -> HttpResponse:
    """The same statement on Letter sheets, every transaction on it, which opens the print dialog."""
    context = {**_statement_context(request, recipient), "printed_on": timezone.localdate()}
    return render(request, "billing/statement_print.html", context)


@reports_access_required
def credits_table(request: HttpRequest) -> HttpResponse:
    """The Credits tab's cards alone, re-fetched after an action (#1897); refused as the tab is."""
    from django.core.exceptions import PermissionDenied

    from billing.scope import PaymentsScope

    scope = PaymentsScope.for_request(request, reports=True)
    if scope.is_scoped and not scope.shows_credits:
        raise PermissionDenied
    return render(request, "billing/partials/credits_table.html", _credits_context(request))


@reports_access_required
def reconciliation_tour_credit(request: HttpRequest, credit_pk: int) -> HttpResponse:
    """Where a digest line's link lands (#1896): the Credits tab on the month that lists the credit, at its card.

    A scoped viewer finds only their own credits, as on the tab.
    """
    from urllib.parse import urlencode

    from django.shortcuts import get_object_or_404

    from billing.models import TourCredit
    from billing.payouts import credit_month
    from billing.scope import PaymentsScope

    scope = PaymentsScope.for_request(request, reports=True)
    credit = get_object_or_404(scope.restrict("tour_credit", TourCredit.objects.all()), pk=credit_pk)
    start, end = credit_month(credit.pk)
    query = urlencode({"tab": "credits", "start": start.isoformat(), "end": end.isoformat()})
    return redirect(f"{reverse('billing_admin_dashboard')}?{query}#tour-credit-{credit.pk}")


@reports_access_required
def admin_reconciliation_csv(request: HttpRequest) -> StreamingHttpResponse:
    """Streaming CSV of the per-recipient allocation for the current window; without Financials, the viewer's own rows
    only (#1294). A ``?search=`` narrows it to the rows the tab lists (#1897)."""
    from billing.reconciliation import stream_reconciliation_csv

    _period, scope, result = _reports(request)
    return stream_reconciliation_csv(
        result, scoped=scope.is_scoped, search=" ".join(request.GET.get("search", "").split())
    )


@reports_access_required
def reconciliation_print(request: HttpRequest) -> HttpResponse:
    """Print-optimized allocation table (Print -> Save as PDF from the browser); scoped without Financials (#1294).

    For a holder of Financials (#1892) it is the audit report (#986); ``?snapshot=<pk>`` prints a frozen month,
    for holders only.
    """
    from django.core.exceptions import PermissionDenied
    from django.shortcuts import get_object_or_404

    from billing.models import ReconciliationSnapshot
    from billing.reconciliation import snapshot_audit_result
    from billing.scope import PaymentsScope

    scope = PaymentsScope.for_request(request, reports=True)
    snapshot = None
    snapshot_pk = request.GET.get("snapshot", "")
    if snapshot_pk:
        if scope.is_scoped:
            raise PermissionDenied
        if not snapshot_pk.isdigit():
            raise Http404
        snapshot = get_object_or_404(ReconciliationSnapshot, pk=int(snapshot_pk))
        result = snapshot_audit_result(snapshot)
    else:
        _period, scope, result = _reports(request)
    return render(
        request,
        "billing/reconciliation_print.html",
        {
            "reconciliation": result,
            "audit": None if scope.is_scoped else result.audit_report(),
            "snapshot": snapshot,
            "generated_at": timezone.now(),
            "reconciliation_scoped": scope.is_scoped,
        },
    )


@payments_access_required
def billing_admin_payments_table(request: HttpRequest) -> HttpResponse:
    """The payments ledger table alone — the ``refund-done`` HTMX refresh target."""
    return render(request, "billing/partials/payments_pane.html", _payments_panel_context(request))


@payments_access_required
def admin_payments_csv(request: HttpRequest) -> StreamingHttpResponse:
    """Streaming CSV of the payments ledger, same filters via GET; a scoped viewer's own rows only (#1294)."""
    from billing.dashboard import DashboardPeriod
    from billing.payments_panel import build_payments_ledger, stream_payments_csv
    from billing.scope import PaymentsScope

    view_as = request.view_as  # type: ignore[attr-defined]
    ledger = build_payments_ledger(
        window=DashboardPeriod.from_params(request.GET).window,
        source=request.GET.get("source", "all"),
        status=request.GET.get("status", "all"),
        viewer_is_admin=view_as.has_actual("admin"),
        scope=PaymentsScope.for_request(request),
        search=request.GET.get("search", ""),
    )
    return stream_payments_csv(ledger)


def _render_orientation_refund_form(request: HttpRequest, booking: Any, form: Any) -> HttpResponse:
    """Render the orientation refund modal body — the retry confirm when the latest attempt failed.

    Mirrors the classes refund partial: the FAILED state's only action is Retry
    (the failed row is the anchor); otherwise the editable amount/reason form.
    """
    from billing.models import PaymentRefund

    failed_refund = None
    if booking.refund_state == "failed":
        failed_refund = booking.refunds.filter(status=PaymentRefund.Status.FAILED).first()
    return render(
        request,
        "billing/partials/orientation_refund_form.html",
        {"booking": booking, "form": form, "failed_refund": failed_refund},
    )


@refund_authority_required
def payment_orientation_refund_form(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """GET partial — the orientation refund modal body, loaded via HTMX by the Payments panel."""
    from django.shortcuts import get_object_or_404

    from billing.forms import OrientationRefundForm
    from membership.models import OrientationBooking

    booking = get_object_or_404(OrientationBooking.objects.select_related("slot", "guild", "member"), pk=booking_pk)
    return _render_orientation_refund_form(request, booking, OrientationRefundForm(booking=booking))


@refund_authority_required
@require_POST
def payment_orientation_refund(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """Issue a real Stripe refund for an orientation booking — 204 + toast + ``refund-done``.

    Validation errors re-render the form partial in place. A Stripe rejection is
    loud: an error toast carries Stripe's message and the modal stays open,
    re-rendered in the failed state whose action is Retry.
    """
    from django.shortcuts import get_object_or_404

    from billing.exceptions import RefundError
    from billing.forms import OrientationRefundForm
    from billing.models import PaymentRefund
    from hub.toast import trigger_client_event, trigger_toast
    from membership.models import OrientationBooking

    booking = get_object_or_404(OrientationBooking.objects.select_related("slot", "guild", "member"), pk=booking_pk)
    form = OrientationRefundForm(request.POST, booking=booking)
    if not form.is_valid():
        return _render_orientation_refund_form(request, booking, form)
    from billing.refunds import issue_refund

    try:
        # The service directly, to carry the required share choice (#662) the delegate does not take.
        refund = issue_refund(
            booking,
            amount_cents=form.amount_cents,
            reason=form.cleaned_data["reason"],
            actor=request.user,  # type: ignore[arg-type]
            share_decision=form.chosen_share_decision,
        )
    except RefundError as exc:
        booking.refresh_from_db()
        response = _render_orientation_refund_form(request, booking, OrientationRefundForm(booking=booking))
        trigger_toast(response, f"Refund failed: {exc}", "error")
        return response
    response = HttpResponse(status=204)
    if refund.status == PaymentRefund.Status.SUCCEEDED:
        trigger_toast(response, f"Refunded ${form.cleaned_data['amount']:.2f}.", "success")
    else:
        # Stripe accepted the refund but hasn't settled it; refund.updated will.
        trigger_toast(response, "Refund sent. Stripe is processing it.", "success")
    trigger_client_event(response, "refund-done")
    return response


def _reservation_for_refund(reservation_pk: int) -> Any:
    """The paid equipment reservation behind a refund modal (#749), with its equipment and member, else 404."""
    from django.shortcuts import get_object_or_404

    from membership.models import EquipmentReservation

    return get_object_or_404(EquipmentReservation.objects.select_related("equipment", "member"), pk=reservation_pk)


def _render_reservation_refund_form(request: HttpRequest, reservation: Any, form: Any) -> HttpResponse:
    """Render the reservation refund modal body (#749): the retry confirm when the latest attempt failed.

    Mirrors the orientation refund partial: the FAILED state's only action is Retry (the
    failed row is the anchor); otherwise the editable amount, reason and share choice.
    """
    from billing.models import PaymentRefund

    failed_refund = None
    if reservation.refund_state == "failed":
        failed_refund = reservation.refunds.filter(status=PaymentRefund.Status.FAILED).first()
    return render(
        request,
        "billing/partials/reservation_refund_form.html",
        {"reservation": reservation, "form": form, "failed_refund": failed_refund},
    )


@refund_authority_required
def payment_reservation_refund_form(request: HttpRequest, reservation_pk: int) -> HttpResponse:
    """GET partial: the reservation refund modal body, loaded via HTMX by the Payments panel."""
    from billing.forms import ReservationRefundForm

    reservation = _reservation_for_refund(reservation_pk)
    return _render_reservation_refund_form(request, reservation, ReservationRefundForm(reservation=reservation))


@refund_authority_required
@require_POST
def payment_reservation_refund(request: HttpRequest, reservation_pk: int) -> HttpResponse:
    """Issue a real Stripe refund for a paid equipment reservation (#749): 204 + toast + ``refund-done``.

    Validation errors re-render the form partial in place. A Stripe rejection is loud: an
    error toast carries Stripe's message and the modal stays open, re-rendered in the failed
    state whose action is Retry. The reservation itself is unchanged.
    """
    from billing.exceptions import RefundError
    from billing.forms import ReservationRefundForm
    from billing.models import PaymentRefund
    from billing.refunds import issue_refund
    from hub.toast import trigger_client_event, trigger_toast

    reservation = _reservation_for_refund(reservation_pk)
    form = ReservationRefundForm(request.POST, reservation=reservation)
    if not form.is_valid():
        return _render_reservation_refund_form(request, reservation, form)
    try:
        # The service directly, to carry the required share choice (#662) the delegate does not take.
        refund = issue_refund(
            reservation,
            amount_cents=form.amount_cents,
            reason=form.cleaned_data["reason"],
            actor=request.user,  # type: ignore[arg-type]
            share_decision=form.chosen_share_decision,
        )
    except RefundError as exc:
        reservation.refresh_from_db()
        response = _render_reservation_refund_form(request, reservation, ReservationRefundForm(reservation=reservation))
        trigger_toast(response, f"Refund failed: {exc}", "error")
        return response
    response = HttpResponse(status=204)
    if refund.status == PaymentRefund.Status.SUCCEEDED:
        trigger_toast(response, f"Refunded ${form.cleaned_data['amount']:.2f}.", "success")
    else:
        # Stripe accepted the refund but hasn't settled it; refund.updated will.
        trigger_toast(response, "Refund sent. Stripe is processing it.", "success")
    trigger_client_event(response, "refund-done")
    return response


def _late_fee_for_refund(fee_pk: int) -> Any:
    """The fee behind a refund modal, with what its label and receipt read, else 404."""
    from django.shortcuts import get_object_or_404

    from billing.models import LateCancellationFee

    return get_object_or_404(
        LateCancellationFee.objects.select_related(
            "member",
            "reservation__equipment",
            "orientation_booking__slot",
            "orientation_booking__orientation_type__guild",
            "orientation_booking__orientation_type__equipment",
        ),
        pk=fee_pk,
    )


def _render_late_fee_refund_form(request: HttpRequest, fee: Any, form: Any) -> HttpResponse:
    """Render the late fee refund modal body (#456): the retry confirm when the latest attempt failed.

    Mirrors the orientation refund partial: the FAILED state's only action is Retry (the
    failed row is the anchor); otherwise the editable amount/reason form.
    """
    from billing.models import PaymentRefund

    failed_refund = None
    if fee.refund_state == "failed":
        failed_refund = fee.refunds.filter(status=PaymentRefund.Status.FAILED).first()
    return render(
        request,
        "billing/partials/late_fee_refund_form.html",
        {"fee": fee, "form": form, "failed_refund": failed_refund},
    )


@refund_authority_required
def payment_late_fee_refund_form(request: HttpRequest, fee_pk: int) -> HttpResponse:
    """GET partial: the late fee refund modal body, loaded via HTMX by the Payments panel."""
    from billing.forms import LateFeeRefundForm

    fee = _late_fee_for_refund(fee_pk)
    return _render_late_fee_refund_form(request, fee, LateFeeRefundForm(fee=fee))


@refund_authority_required
@require_POST
def payment_late_fee_refund(request: HttpRequest, fee_pk: int) -> HttpResponse:
    """Issue a real Stripe refund for a late cancellation fee: 204 + toast + ``refund-done``.

    Validation errors re-render the form partial in place. A Stripe rejection is loud: an
    error toast carries Stripe's message and the modal stays open, re-rendered in the
    failed state whose action is Retry. A full refund marks the fee refunded and lifts
    nothing: it was paid, so no block existed.
    """
    from billing.exceptions import RefundError
    from billing.forms import LateFeeRefundForm
    from billing.models import PaymentRefund
    from hub.toast import trigger_client_event, trigger_toast

    fee = _late_fee_for_refund(fee_pk)
    form = LateFeeRefundForm(request.POST, fee=fee)
    if not form.is_valid():
        return _render_late_fee_refund_form(request, fee, form)
    try:
        refund = fee.issue_refund(
            amount_cents=form.amount_cents,
            reason=form.cleaned_data["reason"],
            actor=request.user,
        )
    except RefundError as exc:
        fee.refresh_from_db()
        response = _render_late_fee_refund_form(request, fee, LateFeeRefundForm(fee=fee))
        trigger_toast(response, f"Refund failed: {exc}", "error")
        return response
    response = HttpResponse(status=204)
    if refund.status == PaymentRefund.Status.SUCCEEDED:
        trigger_toast(response, f"Refunded ${form.cleaned_data['amount']:.2f}.", "success")
    else:
        # Stripe accepted the refund but hasn't settled it; refund.updated will.
        trigger_toast(response, "Refund sent. Stripe is processing it.", "success")
    trigger_client_event(response, "refund-done")
    return response


def _render_resend_form(request: HttpRequest, certificate: Any, form: Any, refused: str = "") -> HttpResponse:
    """Resend Email's modal body (#1932): the address form, or why this certificate cannot be sent again."""
    context = {"certificate": certificate, "form": form, "refused": refused}
    return render(request, "billing/partials/certificate_resend_form.html", context)


@billing_admin_access_required
def certificate_resend_form(request: HttpRequest, certificate_pk: int) -> HttpResponse:
    """GET partial: Resend Email's modal body, loaded by a gift certificate's menu (#1932)."""
    from uuid import uuid4

    from billing.exceptions import CertificateNotResendableError
    from billing.forms import ResendCertificateForm
    from billing.gift_certificates import left_to_send
    from billing.models import GiftCertificate

    certificate = get_object_or_404(GiftCertificate, pk=certificate_pk, issued_at__isnull=False)
    try:
        left_to_send(certificate)
    except CertificateNotResendableError as exc:
        return _render_resend_form(request, certificate, None, str(exc))
    form = ResendCertificateForm(initial={"recipient_email": certificate.recipient_email, "press": uuid4()})
    return _render_resend_form(request, certificate, form)


@billing_admin_access_required
@require_POST
def certificate_resend(request: HttpRequest, certificate_pk: int) -> HttpResponse:
    """Save the address and send the certificate's email again (#1932): 204, a toast and ``certificate-resent``."""
    from billing.exceptions import CertificateNotResendableError
    from billing.forms import ResendCertificateForm
    from billing.gift_certificates import resend
    from billing.models import GiftCertificate
    from hub.toast import trigger_client_event, trigger_toast

    certificate = get_object_or_404(GiftCertificate, pk=certificate_pk, issued_at__isnull=False)
    form = ResendCertificateForm(request.POST)
    if not form.is_valid():
        return _render_resend_form(request, certificate, form)
    try:
        sent = resend(
            certificate.pk,
            email=form.cleaned_data["recipient_email"],
            by=request.user,  # type: ignore[arg-type]
            press=form.cleaned_data["press"],
        )
    except CertificateNotResendableError as exc:
        return _render_resend_form(request, certificate, None, str(exc))
    response = HttpResponse(status=204)
    # The email goes out by task, so whether it was sent is not known yet: the certificate's page says, once it is.
    words = f"Address saved. The email to {sent.sent_to} is queued. The certificate's page says when it is sent."
    trigger_toast(response, words, "success")
    trigger_client_event(response, "certificate-resent")
    return response


@refund_retry_authority_required
@require_POST
def payment_refund_retry(request: HttpRequest, refund_pk: int) -> HttpResponse:
    """Retry a failed refund from the panel — 204 + toast + ``refund-done`` on success.

    A class's instructor may retry a refund of their own class's registration (#1613);
    the retry keeps the share choice the failed attempt recorded.

    A Stripe rejection is loud: an error toast carries Stripe's message and the
    modal stays open (no ``refund-done``, which would close it) — the row keeps
    its FAILED state with the fresh failure reason for the next attempt.
    """
    from billing import refunds as refunds_service
    from billing.exceptions import RefundError
    from billing.models import PaymentRefund
    from django.shortcuts import get_object_or_404
    from hub.toast import trigger_client_event, trigger_toast

    refund = get_object_or_404(PaymentRefund, pk=refund_pk)
    try:
        result = refunds_service.retry_refund(refund, actor=request.user)
    except RefundError as exc:
        response = HttpResponse(status=204)
        trigger_toast(response, f"Refund failed: {exc}", "error")
        return response
    response = HttpResponse(status=204)
    if result.status == PaymentRefund.Status.SUCCEEDED:
        trigger_toast(response, f"Refunded ${result.amount_cents / 100:.2f}.", "success")
    else:
        # Stripe accepted the retry but hasn't settled it; refund.updated will.
        trigger_toast(response, "Refund sent. Stripe is processing it.", "success")
    trigger_client_event(response, "refund-done")
    return response


@fog_admin_required
def admin_add_tab_entry(request: HttpRequest) -> HttpResponse:
    """Admin quick-add: add a charge to any member's tab.

    Two paths:
      * Product selected — splits come from the product; no formset needed.
      * Custom entry (no product) — ``CustomSplitFormSet`` is required and
        validated before any entry is created.
    """
    from django.contrib import admin

    from billing.forms import CustomSplitFormSet
    from billing.scope import PaymentsScope
    from core.features import is_on
    from membership.models import Guild

    # New tab charges make no sense with My Tab off — members cannot see or pay them and
    # bill_tabs skips the run. Gate the view server-side so a mid-session flag flip cannot
    # leave an already-open dashboard POSTing entries onto a frozen ledger. Covers both the
    # modal POST and the standalone add-entry page. (Flag on = structural no-op.)
    if not is_on("my_tab"):
        django_messages.info(request, "My Tab is off, so new tab charges can't be added right now.")
        return redirect("billing_admin_dashboard")

    def _render(form: TabItemForm, splits_formset: Any) -> HttpResponse:
        context = {
            **admin.site.each_context(request),
            "form": form,
            "splits_formset": splits_formset,
            "all_guilds": Guild.objects.filter(is_active=True).order_by("name"),
        }
        return render(request, "billing/admin_add_entry.html", context)

    if request.method == "POST":
        form = TabItemForm(request.POST, context=CONTEXT_ADMIN_DASHBOARD, user=request.user)
        splits_formset = CustomSplitFormSet(data=request.POST, prefix="splits")
        if form.is_valid():
            member = form.cleaned_data["member"]
            tab, _created = Tab.objects.get_or_create(member=member)
            product = form.cleaned_data.get("product")
            try:
                if product is not None:
                    form.save(tab=tab)
                else:
                    if not splits_formset.is_valid():
                        django_messages.error(
                            request,
                            f"Invalid splits: {splits_formset.non_form_errors() or 'see row errors'}",
                        )
                        return _render(form, splits_formset)
                    form.save(tab=tab, splits=splits_formset.to_split_dicts())  # type: ignore[attr-defined]  # formset_factory loses _BaseCustomSplitFormSet methods
            except (TabLockedError, TabLimitExceededError) as exc:
                refusal = str(exc)
                if isinstance(exc, TabLimitExceededError) and PaymentsScope.for_request(request).hides_amounts:
                    # The full message names the tab's balance and limit, which this viewer may not see (#1892).
                    refusal = "This entry would take the tab over its limit."
                django_messages.error(request, refusal)
                return _render(form, splits_formset)
            django_messages.success(request, f"Added ${form.cleaned_data['amount']} to {member.staff_label}'s tab.")
            return redirect("billing_admin_dashboard")
    else:
        form = TabItemForm(context=CONTEXT_ADMIN_DASHBOARD, user=request.user)
        splits_formset = CustomSplitFormSet(prefix="splits")

    return _render(form, splits_formset)


@billing_admin_access_required
def billing_admin_tab_detail_api(request: HttpRequest, tab_pk: int) -> JsonResponse:
    """Return JSON tab detail for the tab detail modal; without Financials every amount reads Hidden (#1892).

    The receipt links go too: Stripe's receipt page prints the amount to anyone who has its link.
    """
    from billing.payments_panel import HIDDEN
    from billing.scope import PaymentsScope

    hidden = PaymentsScope.for_request(request).hides_amounts

    def dollars(amount: Decimal) -> str:
        return HIDDEN if hidden else f"{amount:.2f}"

    try:
        tab = Tab.objects.select_related("member").get(pk=tab_pk)
    except Tab.DoesNotExist:
        from django.http import Http404

        raise Http404

    pending_entries = list(
        tab.entries.filter(tab_charge__isnull=True, voided_at__isnull=True)
        .select_related("product__guild")
        .order_by("-created_at")
        .values("description", "amount", "created_at")
    )

    charge_history = list(
        tab.charges.exclude(status=TabCharge.Status.PENDING)
        .order_by("-created_at")[:20]
        .values("amount", "status", "charged_at", "stripe_receipt_url")
    )

    payment_method = ""
    if tab.payment_method_brand and tab.payment_method_last4:
        payment_method = f"{tab.payment_method_brand} {tab.payment_method_last4}"

    return JsonResponse(
        {
            "member_name": tab.member.staff_label,
            "amounts_hidden": hidden,
            "balance": dollars(tab.current_balance),
            "limit": dollars(tab.effective_tab_limit),
            "payment_method": payment_method,
            "is_locked": tab.is_locked,
            "locked_reason": tab.locked_reason,
            "tab_pk": tab.pk,
            "pending_entries": [
                {
                    "description": e["description"],
                    "amount": dollars(e["amount"]),
                    "date": e["created_at"].strftime("%-d %b") if e["created_at"] else "",
                }
                for e in pending_entries
            ],
            "charge_history": [
                {
                    "amount": dollars(c["amount"]),
                    "status": c["status"],
                    "date": c["charged_at"].strftime("%-d %b %Y") if c["charged_at"] else "—",
                    "receipt_url": "" if hidden else c["stripe_receipt_url"] or "",
                }
                for c in charge_history
            ],
        }
    )


@fog_admin_required
@require_POST
def billing_admin_save_settings(request: HttpRequest) -> HttpResponse:
    """Save BillingSettings singleton from the Settings tab form."""
    from billing.forms import BillingSettingsForm

    settings_obj = BillingSettings.load()
    form = BillingSettingsForm(request.POST, instance=settings_obj)
    if form.is_valid():
        form.save()
        django_messages.success(request, "Billing settings saved.")
    else:
        django_messages.error(request, f"Billing settings not saved. {form.error_summary()}")
    return redirect("/billing/admin/dashboard/?tab=settings")


@billing_admin_access_required
@require_POST
def billing_admin_retry_charge(request: HttpRequest, charge_pk: int) -> JsonResponse:
    """Immediately retry a single failed charge. Returns JSON with new status."""
    import uuid as _uuid

    try:
        charge = TabCharge.objects.select_related("tab").get(pk=charge_pk)
    except TabCharge.DoesNotExist:
        from django.http import Http404

        raise Http404

    idempotency_key = f"admin-retry-{charge.pk}-{_uuid.uuid4()}"
    success = charge.execute_stripe_charge(idempotency_key)
    if success:
        return JsonResponse({"status": "succeeded"})
    logger.exception("Admin retry failed for charge %s.", charge.pk)
    return JsonResponse({"status": "failed"})


@payments_access_required
def admin_reports(request: HttpRequest) -> HttpResponse:
    """Retired: the Reports page folded into the Reconciliation tab (301 to it).

    The per-guild payout summary now renders as a section of the Reconciliation tab. Old links /
    bookmarks land there instead of 404ing. The Tools page's Reports cards open this URL, for
    admins, holders of Financials and, scoped to their own money, for guild leads, staff and instructors (#1294).
    """
    from urllib.parse import urlencode

    from billing.payments_panel import parse_window

    window = parse_window(request.GET.get("start_date", "") or request.GET.get("start", ""), "")
    query = {"tab": "reconciliation", "start": window.start.isoformat(), "end": window.end.isoformat()}
    if "show" in request.GET:  # the control a What's New entry lands on (docs/GUIDANCE.md)
        query["show"] = request.GET["show"]
    return redirect(f"/billing/admin/dashboard/?{urlencode(query)}", permanent=True)


@payments_access_required
def admin_reports_csv(request: HttpRequest) -> HttpResponse:
    """Retired: superseded by the reconciliation CSV (a superset). 301 to it."""
    from urllib.parse import urlencode

    from billing.payments_panel import parse_window

    window = parse_window(request.GET.get("start_date", "") or request.GET.get("start", ""), "")
    query = urlencode({"start": window.start.isoformat(), "end": window.end.isoformat()})
    return redirect(f"/billing/admin/reconciliation/export/csv/?{query}", permanent=True)


@fog_admin_required
@financials_required
@require_POST
def billing_admin_save_reconciliation_settings(request: HttpRequest) -> HttpResponse:
    """Save the reconciliation split percentages from the Settings tab."""
    from billing.forms import ReconciliationSettingsForm

    settings_obj = BillingSettings.load()
    form = ReconciliationSettingsForm(request.POST, instance=settings_obj)
    if form.is_valid():
        form.save()
        django_messages.success(request, "Reconciliation splits saved.")
    else:
        for errors in form.errors.values():
            for error in errors:
                django_messages.error(request, error)
    return redirect("/billing/admin/dashboard/?tab=settings")


def _adjustable_or_404(source_kind: str, source_pk: int) -> None:
    """404 for a transaction whose split is not to be changed: a piece sale, a tour credit, or an old class site signup
    (#1003), which counts nothing and is owed to nobody."""
    from classes.models import Registration

    if source_kind not in ADJUSTABLE_KINDS:
        raise Http404
    if source_kind == "class" and Registration.objects.pre_cms().filter(pk=source_pk).exists():
        raise Http404


def _reconciliation_adjustment_context(source_kind: str, source_pk: int) -> dict[str, object]:
    """Build the adjust-modal form (existing adjustment prefilled, else the configured split)."""
    from billing.forms import TransactionAdjustmentForm
    from billing.models import BillingSettings, TransactionAdjustment
    from billing.reconciliation import _class_percents, _cubby_percents, _orientation_percents, _reservation_percents

    existing = TransactionAdjustment.objects.filter(source_kind=source_kind, source_pk=source_pk).first()
    initial: dict[str, object] = {}
    if existing is not None:
        initial["is_omitted"] = existing.is_omitted
        initial["reason"] = existing.reason
    if source_kind != "tab":
        settings_obj = BillingSettings.load()
        percents = {
            "class": _class_percents,
            "orientation": _orientation_percents,
            "reservation": _reservation_percents,
            "cubby": _cubby_percents,
        }[source_kind](settings_obj)
        if existing is not None and existing.override_percents is not None:
            percents = {k: existing.override_percents.get(k, v) for k, v in percents.items()}
        for key, value in percents.items():
            initial.setdefault(f"percent_{key}", value)
    form = TransactionAdjustmentForm(source_kind=source_kind, source_pk=source_pk, initial=initial)
    return {"form": form, "source_kind": source_kind, "source_pk": source_pk, "has_existing": existing is not None}


@financials_required
def reconciliation_adjust_form(request: HttpRequest, source_kind: str, source_pk: int) -> HttpResponse:
    """GET the adjust-modal body for one transaction."""
    _adjustable_or_404(source_kind, source_pk)
    context = _reconciliation_adjustment_context(source_kind, source_pk)
    return render(request, "billing/partials/reconciliation_adjust_form.html", context)


@financials_required
@require_POST
def reconciliation_adjust(request: HttpRequest, source_kind: str, source_pk: int) -> HttpResponse:
    """Save (create or update) a transaction adjustment -> 204 + toast + refresh trigger."""
    from billing.forms import TransactionAdjustmentForm
    from hub.toast import trigger_client_event, trigger_toast

    _adjustable_or_404(source_kind, source_pk)
    form = TransactionAdjustmentForm(request.POST, source_kind=source_kind, source_pk=source_pk)
    if not form.is_valid():
        context = {"form": form, "source_kind": source_kind, "source_pk": source_pk, "has_existing": True}
        return render(request, "billing/partials/reconciliation_adjust_form.html", context)
    form.save(actor=request.user)
    response = HttpResponse(status=204)
    trigger_toast(response, "Adjustment saved.", "success")
    trigger_client_event(response, "reconciliation-changed")
    return response


@financials_required
@require_POST
def reconciliation_clear(request: HttpRequest, source_kind: str, source_pk: int) -> HttpResponse:
    """Remove a transaction adjustment (back to the standard split) -> 204 + toast + refresh."""
    from billing.models import TransactionAdjustment
    from hub.toast import trigger_client_event, trigger_toast

    TransactionAdjustment.objects.filter(source_kind=source_kind, source_pk=source_pk).delete()
    response = HttpResponse(status=204)
    trigger_toast(response, "Adjustment removed.", "success")
    trigger_client_event(response, "reconciliation-changed")
    return response


_PAID_BY_HAND_LINE_KINDS = {"class", "orientation", "reservation", "cubby", "piece", "tour_credit", "fine"}


def _reconciliation_refresh(message: str, toast_type: str) -> HttpResponse:
    """204 with a toast and the ``reconciliation-changed`` refresh, the Reconciliation tab's write response."""
    from hub.toast import trigger_client_event, trigger_toast

    response = HttpResponse(status=204)
    trigger_toast(response, message, toast_type)
    trigger_client_event(response, "reconciliation-changed")
    return response


def _posted_number(request: HttpRequest, name: str) -> int | None:
    """A posted whole number, or None when it is missing, not one, or longer than any id or amount."""
    from billing.reconciliation import MAX_DIGITS

    raw = request.POST.get(name, "")
    return int(raw) if raw.isdecimal() and len(raw) <= MAX_DIGITS else None


def _posted_payee(request: HttpRequest) -> int | None:
    """The member pk a line's Mark paid or Undo posts as ``payee`` (#780), or None when missing or not a number."""
    return _posted_number(request, "payee")


def _posted_cents(request: HttpRequest) -> int | None:
    """The amount a Paid by Hand confirm named (#1897), posted as ``cents``, or None when missing or no such amount."""
    return _posted_number(request, "cents")


def _posted_paid_as(request: HttpRequest) -> Payout.PaidAs | None:
    """How a mark paid posts it was settled (``paid_as``, #1774): cash when not posted, None when not a known value."""
    try:
        return Payout.PaidAs(request.POST.get("paid_as", Payout.PaidAs.CASH))
    except ValueError:
        return None


@financials_required
@require_POST
def reconciliation_mark_paid(request: HttpRequest, source_kind: str, source_pk: int) -> HttpResponse:
    """Mark one Owed now share of a Transaction Detail line paid by hand (#1249) -> 204 + toast + refresh.

    The posted ``payee`` names whose share: a class's instructors each have one (#780). A posted ``paid_as`` of
    ``credit`` marks a tour or referral credit paid by credit instead (#1896); on any other kind it is a 404. The posted
    ``cents`` is the amount the confirm named, which is what gets recorded: a share that changed since is refused (#1897).
    """
    from billing.payouts import ShareChangedError, ShareNotOwedError, mark_paid_by_hand

    if source_kind not in _PAID_BY_HAND_LINE_KINDS:
        raise Http404
    payee_pk = _posted_payee(request)
    if payee_pk is None:
        return HttpResponse("Malformed payee.", status=400)
    paid_as = _posted_paid_as(request)
    if paid_as is None:
        return HttpResponse("Malformed paid_as.", status=400)
    if paid_as == Payout.PaidAs.CREDIT and source_kind != "tour_credit":
        raise Http404
    cents = _posted_cents(request)
    if cents is None:  # a page open since before the confirm posted its amount (#1897)
        return _reconciliation_refresh(str(ShareChangedError()), "error")
    try:
        mark_paid_by_hand([(source_kind, source_pk, payee_pk)], by=request.user, paid_as=paid_as, confirmed_cents=cents)
    except ShareChangedError as exc:
        return _reconciliation_refresh(str(exc), "error")
    except ShareNotOwedError:
        return _reconciliation_refresh("This share is no longer in Owed now, so nothing was marked.", "error")
    if paid_as == Payout.PaidAs.CREDIT:
        return _reconciliation_refresh("Marked paid by credit.", "success")
    return _reconciliation_refresh("Marked paid by hand.", "success")


@financials_required
@require_POST
def reconciliation_mark_row_paid(request: HttpRequest, recipient_kind: str, member_pk: int) -> HttpResponse:
    """Mark every share a producer row counts in Owed now for the posted dates paid by hand (#1249).

    A posted ``paid_as`` of ``credit`` marks a Tour and Referral Credits row paid by credit instead (#1774); any other
    row kind asking for credit is a 404. ``cents`` is the total the confirm named, refused when it changed (#1897).
    """
    from billing.payments_panel import parse_window
    from billing.payouts import ShareChangedError, ShareNotOwedError
    from billing.reconciliation import RecipientKind, mark_row_paid_by_hand, parse_line_keys

    try:
        kind = RecipientKind(recipient_kind)
    except ValueError:
        raise Http404 from None
    if not kind.is_producer:
        raise Http404
    paid_as = _posted_paid_as(request)
    if paid_as is None:
        return HttpResponse("Malformed paid_as.", status=400)
    if paid_as == Payout.PaidAs.CREDIT and kind != RecipientKind.TOUR_CREDIT:
        raise Http404
    window = parse_window(request.POST.get("start", ""), request.POST.get("end", ""))
    try:
        confirmed = parse_line_keys(request.POST.get("lines", ""))
    except ValueError:
        return HttpResponse("Malformed lines.", status=400)
    cents = _posted_cents(request)
    if cents is None:  # a page open since before the confirm posted its amount (#1897)
        return _reconciliation_refresh(str(ShareChangedError()), "error")
    try:
        count = mark_row_paid_by_hand(
            window, (kind.value, member_pk), confirmed, by=request.user, paid_as=paid_as, confirmed_cents=cents
        )
    except ShareNotOwedError as exc:
        return _reconciliation_refresh(str(exc), "error")
    if paid_as == Payout.PaidAs.CREDIT:
        return _reconciliation_refresh(f"Marked {count} credit{'' if count == 1 else 's'} paid by credit.", "success")
    return _reconciliation_refresh(f"Marked {count} share{'' if count == 1 else 's'} paid by hand.", "success")


@financials_required
@require_POST
def reconciliation_send_credits(request: HttpRequest, member_pk: int) -> HttpResponse:
    """Choose Send through Stripe for one earner's posted tour and referral credits (#1896) -> 204 + toast + refresh.

    ``lines`` holds the credits the confirm named ("tour_credit:3,tour_credit:5"). The payout job sends them.
    """
    from billing.payouts import CreditNotSendableError, ShareNotOwedError, send_credits_through_stripe
    from billing.reconciliation import parse_line_keys

    try:
        confirmed = parse_line_keys(request.POST.get("lines", ""))
    except ValueError:
        return HttpResponse("Malformed lines.", status=400)
    if any(kind != "tour_credit" for kind, _pk in confirmed):
        raise Http404
    try:
        count = send_credits_through_stripe({pk for _kind, pk in confirmed}, payee_pk=member_pk, by=request.user)
    except (CreditNotSendableError, ShareNotOwedError) as exc:
        return _reconciliation_refresh(str(exc), "error")
    credits = "1 credit" if count == 1 else f"{count} credits"
    return _reconciliation_refresh(f"Stripe starts sending {credits} within 15 minutes.", "success")


@financials_required
@require_POST
def reconciliation_undo_paid(request: HttpRequest, source_kind: str, source_pk: int) -> HttpResponse:
    """Put one share marked paid by hand back in Owed now (#1249) -> 204 + toast + refresh; the posted ``payee``
    names whose share (#780)."""
    from billing.payouts import ShareNotOwedError, undo_paid_by_hand

    if source_kind not in _PAID_BY_HAND_LINE_KINDS:
        raise Http404
    payee_pk = _posted_payee(request)
    if payee_pk is None:
        return HttpResponse("Malformed payee.", status=400)
    try:
        undo_paid_by_hand(source_kind, source_pk, payee_pk)
    except Payout.DoesNotExist:
        raise Http404 from None
    except ShareNotOwedError as exc:
        return _reconciliation_refresh(str(exc), "error")
    except ValueError:
        return _reconciliation_refresh("This share is not marked paid by hand or paid by credit.", "error")
    return _reconciliation_refresh("Back in Owed now.", "success")


@financials_required
def reconciliation_snapshot_form(request: HttpRequest) -> HttpResponse:
    """A fresh Take Snapshot form, fetched each time the modal opens, so a refusal never outlives a Cancel (#1897)."""
    from billing.forms import TakeSnapshotForm

    return render(request, "billing/partials/_take_snapshot_form.html", {"snapshot_form": TakeSnapshotForm()})


@financials_required
@require_POST
def reconciliation_snapshot_take(request: HttpRequest) -> HttpResponse:
    """Freeze the month or the dates the Snapshots tab's form names, whatever dates another tab is on (#1897).

    An htmx post from the modal: refused, the form comes back in place with what was typed and why; taken, the tab
    reloads with the new row.
    """
    from billing.forms import TakeSnapshotForm
    from billing.models import ReconciliationSnapshot, SnapshotTooEarlyError
    from core.reports import ReportPeriod

    form = TakeSnapshotForm(request.POST)
    if form.is_valid():
        start, end = form.period
        try:
            ReconciliationSnapshot.take(
                period_start=start, period_end=end, title=form.cleaned_data["title"], actor=request.user
            )
        except SnapshotTooEarlyError as exc:
            form.add_error(None, str(exc))
        else:
            django_messages.success(request, f"Snapshot taken for {ReportPeriod(*form.window).period_label}.")
            response = HttpResponse(status=204)
            response["HX-Redirect"] = f"{reverse('billing_admin_dashboard')}?tab=snapshots"
            return response
    return render(request, "billing/partials/_take_snapshot_form.html", {"snapshot_form": form})


@financials_required
def reconciliation_snapshot_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Read-only render of a frozen snapshot's allocation."""
    from django.contrib import admin as django_admin
    from django.shortcuts import get_object_or_404

    from billing.models import ReconciliationSnapshot
    from billing.reconciliation import result_from_snapshot

    snapshot = get_object_or_404(ReconciliationSnapshot, pk=pk)
    context = {
        **django_admin.site.each_context(request),
        "snapshot": snapshot,
        "reconciliation": result_from_snapshot(snapshot),
        "reconciliation_query": "",  # a frozen month's numbers open nothing: its transactions have moved on since
    }
    return render(request, "billing/reconciliation_snapshot_detail.html", context)


@financials_required
@require_POST
def reconciliation_snapshot_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a frozen snapshot (the record only; no payments change)."""
    from django.shortcuts import get_object_or_404

    from billing.models import ReconciliationSnapshot
    from core.models import SiteActivity

    snapshot = get_object_or_404(ReconciliationSnapshot, pk=pk)
    SiteActivity.log(SiteActivity.Kind.RECONCILIATION_SNAPSHOT_DELETED, actor=request.user)
    snapshot.delete()
    django_messages.success(request, "Snapshot deleted.")
    return redirect(f"{reverse('billing_admin_dashboard')}?tab=snapshots")


@fog_admin_required
@require_POST
def billing_test_platform_connection(request: HttpRequest) -> JsonResponse:
    """AJAX: verify a candidate platform Stripe secret key.

    Used by the "Test connection" button on the Settings tab. Always returns
    200 so the frontend can render results inline.
    """
    secret_key = request.POST.get("secret_key", "").strip()
    if not secret_key:
        return JsonResponse({"ok": False, "error": "Secret key is required."})
    if not (secret_key.startswith("sk_test_") or secret_key.startswith("sk_live_") or secret_key.startswith("rk_")):
        return JsonResponse({"ok": False, "error": "Key must start with sk_test_, sk_live_, or rk_."})
    try:
        result = stripe_utils.verify_platform_credentials(secret_key)
    except Exception as exc:
        return JsonResponse({"ok": False, "error": f"Stripe rejected the key: {exc}"})
    return JsonResponse({"ok": True, **result})


@fog_admin_required
@require_POST
def billing_save_connect_platform(request: HttpRequest) -> HttpResponse:
    """Save the platform Stripe credentials to BillingSettings."""
    from billing.forms import ConnectPlatformSettingsForm

    settings_obj = BillingSettings.load()
    form = ConnectPlatformSettingsForm(request.POST, instance=settings_obj)
    if form.is_valid():
        form.save()
        django_messages.success(request, "Stripe platform settings saved.")
    else:
        for field, errors in form.errors.items():
            for error in errors:
                django_messages.error(request, f"{field}: {error}")
    return redirect("/billing/admin/dashboard/?tab=stripe")


@fog_admin_required
@require_POST
def billing_switch_stripe_account(request: HttpRequest) -> HttpResponse:
    """Put new account credentials (#702): the new account becomes active, the current one moves to Previous account."""
    from billing.forms import NewStripeAccountForm

    form = NewStripeAccountForm(request.POST)
    if form.is_valid() and form.switch(BillingSettings.load()):
        django_messages.success(
            request,
            "New Stripe account credentials saved. The old secret key and webhook signing secret moved to Previous account.",
        )
    else:
        for field, errors in form.errors.items():
            for error in errors:
                django_messages.error(request, f"{field}: {error}")
    return redirect("/billing/admin/dashboard/?tab=stripe")
