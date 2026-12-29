"""Manage Memberships (#1894): the admin page that adds, prices, cancels and restarts memberships, and its Plans tab.

Every view is ``fog_admin_required``, reads included. The list renders on the server; Edit, Cancel and Restart load
into one shared window over htmx and answer ``HX-Refresh`` once saved, so the list keeps its filters. What a
button does is :mod:`membership.memberships`; nothing here charges, refunds or emails anyone.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import urlencode

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from core.htmx import wants_fragment
from hub.membership_forms import (
    AddMembershipForm,
    CancelMembershipForm,
    EditMembershipForm,
    MembershipFilterForm,
    MembershipPlanForm,
    StartMembershipForm,
    TermsForm,
)
from hub.view_as import fog_admin_required
from membership import memberships
from membership.memberships import EditClashError, MembershipError
from membership.models import Member, MembershipPlan, PlanDeleteError

if TYPE_CHECKING:
    from django import forms
    from django.contrib.auth.models import User

PAGE_SIZE = 50

#: How Airtable spells the ordinary member, whose Type says nothing "Outside the Portal" does not.
_ORDINARY_TYPE = "Paying Member"


@dataclass(frozen=True)
class MembershipRow:
    """One line of the list, read from its member."""

    member: Member

    @property
    def state(self) -> tuple[str, str]:
        """The status pill's words and colour."""
        member = self.member
        if member.status == Member.Status.FORMER:
            return "Former", "neutral"
        if member.membership_ends_on is not None:
            return "Ending", "warn"
        return (member.get_status_display(), "ok" if member.status == Member.Status.ACTIVE else "danger")

    @property
    def kind(self) -> str:
        """Airtable's Type, when it says more than that they pay."""
        return "" if self.member.airtable_type == _ORDINARY_TYPE else self.member.airtable_type

    @property
    def last_day(self) -> object:
        """The last day set here, or the day a former member left. An active member's old one from Airtable never shows."""
        member = self.member
        return member.cancellation_date if member.status == Member.Status.FORMER else member.membership_ends_on


def _admin(request: HttpRequest) -> User:
    return cast("User", request.user)


@require_GET
@fog_admin_required
def hub_admin_memberships(request: HttpRequest) -> HttpResponse:
    """The Memberships tab: who starts soon, then every membership with search, filters and pages."""
    from hub.views import _get_hub_context

    filters = MembershipFilterForm(request.GET)
    page = Paginator(filters.rows(), PAGE_SIZE).get_page(request.GET.get("page"))
    context = {
        **_get_hub_context(request),
        "filters": filters,
        "is_filtered": bool(filters.params),
        "base_params": urlencode(filters.params),
        "page": page,
        "rows": [MembershipRow(member) for member in page],
        "starting_soon": Member.objects.starting_soon(),
    }
    return render(request, "hub/admin/memberships.html", context)


@require_http_methods(["GET", "POST"])
@fog_admin_required
def hub_admin_membership_add(request: HttpRequest) -> HttpResponse:
    """Add New Member. An email on file comes back naming whose it is, with an offer to start theirs when it can."""
    from hub.views import _get_hub_context

    form = AddMembershipForm(request.POST or None)
    if form.is_valid():
        try:
            member = form.save(by=_admin(request))
        except MembershipError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, _started_message(member))
            return redirect("hub_admin_memberships")
    return render(request, "hub/admin/membership_add.html", {**_get_hub_context(request), "form": form})


def _started_message(member: Member) -> str:
    starts_on = member.membership_starts_on
    if starts_on is None:
        return f"{member.staff_label} is a member."
    return f"{member.staff_label} starts on {starts_on:%b} {starts_on.day}, {starts_on.year}."


def _window(
    request: HttpRequest,
    member: Member,
    form: forms.Form,
    template: str,
    save: Callable[[], str | None],
) -> HttpResponse:
    """One membership window: its form, or once a post saves, a refresh of the list behind it.

    ``save`` returns what to say, or None when it refused and put its reasons on the form itself.

    Opened by its address rather than from the list, there is no window to fill, so it goes to the list.
    """
    if request.method == "POST":
        if form.is_valid():
            try:
                message = save()
            except MembershipError as exc:
                form.add_error(None, str(exc))
            else:
                if message is not None:
                    messages.success(request, message)
                    response = HttpResponse(status=204)
                    response["HX-Refresh"] = "true"
                    return response
    elif not wants_fragment(request):
        return redirect("hub_admin_memberships")
    return render(request, template, {"member": member, "form": form, "action": request.path})


def _member(pk: int) -> Member:
    return get_object_or_404(Member.objects.for_membership_rows(), pk=pk, deleted_at=None)


@require_http_methods(["GET", "POST"])
@fog_admin_required
def hub_admin_membership_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """The Edit Membership window: plan, price, start date and note."""
    member = _member(pk)
    form = EditMembershipForm(member, request.POST or None)

    def save() -> str | None:
        try:
            form.save(by=_admin(request))
        except EditClashError as clash:
            form.show_clashes(clash)
            return None
        return f"Saved {member.staff_label}'s membership."

    return _window(request, member, form, "hub/admin/_membership_edit.html", save)


@require_http_methods(["GET", "POST"])
@fog_admin_required
def hub_admin_membership_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """The Cancel Membership window: the last day and a reason."""
    member = _member(pk)
    form = CancelMembershipForm(member, request.POST or None)

    def save() -> str:
        ends_on = form.save(by=_admin(request)).membership_ends_on
        if ends_on is None:
            return f"{member.staff_label}'s membership has ended."
        return f"{member.staff_label}'s last day is {ends_on:%b} {ends_on.day}, {ends_on.year}."

    return _window(request, member, form, "hub/admin/_membership_cancel.html", save)


@require_http_methods(["GET", "POST"])
@fog_admin_required
def hub_admin_membership_restart(request: HttpRequest, pk: int) -> HttpResponse:
    """The Restart Membership window for someone who left, opened on the terms they left with."""
    member = _member(pk)
    form = StartMembershipForm(request.POST or None, initial=TermsForm.initial_terms(member))

    def save() -> str:
        return _started_message(form.start(member, by=_admin(request)))

    return _window(request, member, form, "hub/admin/_membership_restart.html", save)


def _press(request: HttpRequest, action: Callable[[], str]) -> HttpResponse:
    """Run one confirmed button's ``action`` and go back to the list with what it says, or why it was refused."""
    try:
        messages.success(request, action())
    except MembershipError as exc:
        messages.error(request, str(exc))
    return redirect("hub_admin_memberships")


@require_POST
@fog_admin_required
def hub_admin_membership_undo_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """Undo Cancellation, while the last day is still to come."""
    member = _member(pk)

    def undo() -> str:
        memberships.undo_cancel(member, by=_admin(request))
        return f"{member.staff_label} stays a member."

    return _press(request, undo)


@require_POST
@fog_admin_required
def hub_admin_membership_remove_start(request: HttpRequest, pk: int) -> HttpResponse:
    """Remove someone from Starting Soon."""
    member = _member(pk)

    def remove() -> str:
        memberships.remove_start(member, by=_admin(request))
        return f"{member.staff_label} will not start."

    return _press(request, remove)


@dataclass(frozen=True)
class PlanWindow:
    """One plan's add or edit window and the confirm its Save opens."""

    form: MembershipPlanForm
    action: str
    plan: MembershipPlan | None = None

    @property
    def key(self) -> str:
        return f"plan-{self.plan.pk}" if self.plan is not None else "plan-add"

    @property
    def title(self) -> str:
        return "Edit Plan" if self.plan is not None else "Add Plan"

    @property
    def confirm_message(self) -> str:
        """What saving does, with how many people a new price reaches."""
        if self.plan is None:
            return "The plan is added to Airtable too. The price is not changed in Stripe."
        count = self.plan.plan_price_people
        people = "1 active member" if count == 1 else f"{count} active members"
        return f"{people} without their own price will show the new one. The price is not changed in Stripe."


def _plans_page(request: HttpRequest, refused: PlanWindow | None = None) -> HttpResponse:
    """The Plans tab, with a refused add or edit back in its window, opened on load."""
    from hub.views import _get_hub_context

    plans = MembershipPlan.objects.real().with_people().order_by("name", "pk")
    windows = [
        PlanWindow(MembershipPlanForm(instance=plan, prefix=f"p{plan.pk}"), _plan_url("edit", plan), plan)
        for plan in plans
    ]
    windows.append(PlanWindow(MembershipPlanForm(prefix="add"), reverse("hub_admin_membership_plan_add")))
    if refused is not None:
        windows = [refused if window.key == refused.key else window for window in windows]
    context = {
        **_get_hub_context(request),
        "windows": windows,
        "plan_windows": [window for window in windows if window.plan is not None],
        "open_window": refused.key if refused is not None else "",
    }
    return render(request, "hub/admin/membership_plans.html", context)


def _plan_url(action: str, plan: MembershipPlan) -> str:
    return reverse(f"hub_admin_membership_plan_{action}", args=[plan.pk])


@require_GET
@fog_admin_required
def hub_admin_membership_plans(request: HttpRequest) -> HttpResponse:
    """The Plans tab: each plan, its price and how many people are on it."""
    return _plans_page(request)


@require_POST
@fog_admin_required
def hub_admin_membership_plan_add(request: HttpRequest) -> HttpResponse:
    """Add a plan."""
    form = MembershipPlanForm(request.POST, prefix="add")
    if not form.is_valid():
        return _plans_page(request, PlanWindow(form, request.path))
    with transaction.atomic():
        plan = form.save()
    messages.success(request, f"Added {plan.name}.")
    return redirect("hub_admin_membership_plans")


@require_POST
@fog_admin_required
def hub_admin_membership_plan_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Rename or reprice a plan; everyone on it without their own price shows the new one."""
    with transaction.atomic():
        locked = get_object_or_404(MembershipPlan.objects.real().select_for_update(), pk=pk)
        form = MembershipPlanForm(request.POST, instance=locked, prefix=f"p{pk}")
        if form.is_valid():
            plan = form.save()
            messages.success(request, f"Saved {plan.name}.")
            return redirect("hub_admin_membership_plans")
    counted = MembershipPlan.objects.with_people().get(pk=pk)
    return _plans_page(request, PlanWindow(form, request.path, counted))


@require_POST
@fog_admin_required
def hub_admin_membership_plan_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a plan nobody is on, here and in Airtable."""
    plan = get_object_or_404(MembershipPlan.objects.real(), pk=pk)
    try:
        plan.delete_everywhere()
    except PlanDeleteError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Deleted {plan.name}.")
    return redirect("hub_admin_membership_plans")
