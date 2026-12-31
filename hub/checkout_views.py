"""The admin Checkout page at /manage/checkout/ (#1937), its CSV and its print page.

Admin only, and view-as aware like its Admin Tools card. GET pages: the period is the query string, so
every view of them is a link. The numbers are built in ``hub/checkout_report.py``.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from classes.models import CheckoutCount
from hub.checkout_report import checkout_csv, checkout_report, report_form
from hub.views import _get_hub_context, _require_admin


def _back_to_page(request: HttpRequest) -> HttpResponse:
    """A CSV or print link with a bad period goes to the page, which says what is wrong."""
    return redirect(f"{reverse('hub_admin_checkout')}?{request.GET.urlencode()}")


@login_required
def hub_admin_checkout(request: HttpRequest) -> HttpResponse:
    """How far people get in the class sign-up form, for the month or dates asked for."""
    refused = _require_admin(request)
    if refused is not None:
        return refused
    began_on = CheckoutCount.objects.began_on()
    form = report_form(request.GET, began_on)
    valid = form.is_valid()
    return render(
        request,
        "hub/admin/checkout.html",
        {
            **_get_hub_context(request),
            "form": form,
            "page": checkout_report(form) if valid else None,
            "began_on": began_on,
            "previous_month": form.step(-1),
            "next_month": form.step(1),
            "query": urlencode({name: value for name, value in form.cleaned_data.items() if value}) if valid else "",
        },
    )


@login_required
def hub_admin_checkout_csv(request: HttpRequest) -> HttpResponse:
    """The page's two lists as a CSV, for the same period."""
    refused = _require_admin(request)
    if refused is not None:
        return refused
    form = report_form(request.GET, CheckoutCount.objects.began_on())
    return checkout_csv(checkout_report(form)) if form.is_valid() else _back_to_page(request)


@login_required
def hub_admin_checkout_print(request: HttpRequest) -> HttpResponse:
    """The page as one Letter sheet with no site navigation, for the same period."""
    refused = _require_admin(request)
    if refused is not None:
        return refused
    began_on = CheckoutCount.objects.began_on()
    form = report_form(request.GET, began_on)
    if not form.is_valid():
        return _back_to_page(request)
    return render(
        request,
        "hub/admin/checkout_print.html",
        {"page": checkout_report(form), "began_on": began_on, "printed_on": timezone.localdate()},
    )
