"""Buy a Gift Certificate pages (#1490 part 2): the member's page, the public page and the Checkout landings.

Both buy pages answer 404, GET and POST alike, while ``BillingSettings.gift_certificates_enabled``
is off. The landings stay open whatever the switch says, since a Checkout already paid must
still be issued and the buyer told.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.signing import BadSignature
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from billing import gift_certificates
from billing.forms import GiftCertificateForm
from billing.models import GiftCertificate

if TYPE_CHECKING:
    from billing.gift_certificates import Source
    from membership.models import Member

logger = logging.getLogger(__name__)

#: What the buyer reads when Stripe could not open the payment page.
CHECKOUT_FAILED = "We couldn't open the payment page just now. Try again in a minute."
#: The public page's Pay limit, keyed by ``core.abuse_limits.client_rate_key``: each Pay makes a pending
#: certificate and a Stripe Checkout with no account behind it, so this is a cost ceiling per address,
#: sized like the guest RSVP's for a shop's shared wifi.
PUBLIC_BUY_SCOPE = "gift_certificate_buy"
PUBLIC_BUY_HOURLY_LIMIT = 10
PUBLIC_BUY_DAILY_LIMIT = 30
RATE_LIMITED = "Too many gift certificate checkouts from this connection. Try again in an hour."


def _signed_in_member(request: HttpRequest) -> Member | None:
    """The signed in viewer's membership, or None for a visitor."""
    if not request.user.is_authenticated:
        return None
    member: Member | None = getattr(request.user, "member", None)
    return member


def _buy(request: HttpRequest, *, source: Source, member: Member | None) -> HttpResponse:
    """Show the buy form, or open Checkout for a valid one. The two pages differ only in who is buying."""
    if not gift_certificates.is_selling():
        raise Http404("Gift certificates are not on sale.")
    public = source == "public"
    if request.method == "POST":
        form = GiftCertificateForm(request.POST, public=public)
        if form.is_valid():
            opened = _open_checkout(request, form, source=source, member=member)
            if opened is not None:
                return opened
    else:
        initial: dict[str, str] = {}
        if member is not None:
            initial["from_name"] = member.greeting_name.split(" ")[0]
            if public:
                initial["buyer_name"] = member.display_name
                initial["buyer_email"] = member.primary_email
        form = GiftCertificateForm(public=public, initial=initial)
    context = {
        "form": form,
        "public": public,
        "min_dollars": GiftCertificate.MIN_DOLLARS,
        "max_dollars": GiftCertificate.MAX_DOLLARS,
        "default_dollars": GiftCertificate.DEFAULT_DOLLARS,
    }
    if public:
        return render(request, "billing/gift_certificate_public.html", {**context, "public_nav": "gift"})
    from hub.views import _get_hub_context

    return render(request, "billing/gift_certificate.html", {**_get_hub_context(request), **context})


def _open_checkout(
    request: HttpRequest, form: GiftCertificateForm, *, source: Source, member: Member | None
) -> HttpResponse | None:
    """Open Checkout for a valid form; None, with a toast saying why, when it cannot.

    The public page spends one of its address's attempts first, since each Pay makes a row.
    """
    public = source == "public"
    if public and not _within_public_limit(request):
        messages.error(request, RATE_LIMITED)
        return None
    data = form.cleaned_data
    if public or member is None:
        buyer_name, buyer_email = data["buyer_name"], data["buyer_email"]
    else:
        buyer_name, buyer_email = member.display_name, member.primary_email
    try:
        checkout_url = gift_certificates.start_checkout(
            amount_cents=data["amount_cents"],
            recipient_name=data["recipient_name"],
            recipient_email=data["recipient_email"],
            message=data["message"],
            from_name=data["from_name"],
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            buyer=member,
            source=source,
        )
    except Exception:
        logger.exception("Gift certificate Checkout failed to open.")
        messages.error(request, CHECKOUT_FAILED)
        return None
    return redirect(checkout_url)


def _within_public_limit(request: HttpRequest) -> bool:
    """Spend one of this address's public Pay attempts; False once it is over the hour's or the day's cap.

    Only a valid form spends one, since only it makes a row and a Checkout.
    """
    from core.abuse_limits import client_rate_key, record_keyed_attempt

    allowed, reason = record_keyed_attempt(
        PUBLIC_BUY_SCOPE,
        client_rate_key(request),
        hourly_limit=PUBLIC_BUY_HOURLY_LIMIT,
        daily_limit=PUBLIC_BUY_DAILY_LIMIT,
    )
    if not allowed:
        logger.warning("Public gift certificate buy rate limited (%s)", reason)
    return allowed


@login_required
def member_buy(request: HttpRequest) -> HttpResponse:
    """Buy a Gift Certificate from My Tab: the member is the buyer, so the page asks only who it is for."""
    member = _signed_in_member(request)
    if member is None:
        raise Http404("No membership.")
    return _buy(request, source="member", member=member)


def public_buy(request: HttpRequest) -> HttpResponse:
    """Buy a Gift Certificate on the public classes site: anyone, no account; a signed in member is prefilled."""
    return _buy(request, source="public", member=_signed_in_member(request))


def _back_to(source: Source) -> str:
    """Where a landing sends the buyer: the page they bought on, or, once sales are off, its neighbour."""
    if gift_certificates.is_selling():
        return gift_certificates.buy_path(source)
    return reverse("hub_tab_detail" if source == "member" else "classes:public_list")


def _read_token(token: str) -> tuple[GiftCertificate, Source]:
    """A landing's certificate and source, or 404 for a bad or stale token."""
    try:
        return gift_certificates.read_return_token(token)
    except (BadSignature, GiftCertificate.DoesNotExist) as exc:
        raise Http404("No such gift certificate.") from exc


def checkout_paid(request: HttpRequest, token: str) -> HttpResponse:
    """Stripe's ``success_url``: issue the certificate if the webhook has not yet, then say it is on its way."""
    certificate, source = _read_token(token)
    outcome = gift_certificates.reconcile_landed_checkout(certificate)
    name = certificate.recipient_first_name
    if outcome in ("issued", "already"):
        messages.success(request, f"Paid. We emailed {name} the code, and your receipt is on its way.")
    else:
        messages.info(request, f"Your payment is going through. We'll email {name} the code as soon as it lands.")
    return redirect(_back_to(source))


def checkout_cancelled(request: HttpRequest, token: str) -> HttpResponse:
    """Stripe's ``cancel_url``: nothing was charged; back to the page they came from."""
    _certificate, source = _read_token(token)
    messages.info(request, "Payment cancelled. Nothing was charged.")
    return redirect(_back_to(source))
