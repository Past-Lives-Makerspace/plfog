"""The equipment manage page's Who Can Reserve tab (#1952): the setting, and its approved members.

Three POST endpoints, each landing back on ``?tab=access``. Saving the choice takes whoever manages the item. Adding
or removing an approved member is narrower (:func:`membership.permissions.can_approve_reservers`: an admin, or the
lead and staff of the guild Site Settings names, on their own item set to approved members) and touches the
"Can reserve locations" permission alone, through :meth:`Member.set_admin_capability`, which emails the member and
writes the permission row.
"""

from __future__ import annotations

from typing import cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from hub.equipment_views import _equipment_queryset, _render_manage, _require_can_manage
from hub.forms import ApprovedReserverAddForm, EquipmentReserveAccessForm
from membership.models import AdminCapability, Equipment, Member
from membership.permissions import can_approve_reservers

RESERVE_LOCATIONS = AdminCapability.Capability.RESERVE_LOCATIONS


def _access_tab(equipment: Equipment) -> HttpResponse:
    return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=access")


@login_required
@require_POST
def hub_equipment_access_save(request: HttpRequest, slug: str) -> HttpResponse:
    """Save who can reserve the item. Anyone who manages it; bookings already made are untouched."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    form = EquipmentReserveAccessForm(
        request.POST, instance=equipment, lists_approved=can_approve_reservers(request, equipment)
    )
    if not form.is_valid():
        return _render_manage(request, equipment, access_form=form, active_tab="access")
    form.save()
    messages.success(request, "Saved.")
    return _access_tab(equipment)


@login_required
@require_POST
def hub_equipment_reserver_add(request: HttpRequest, slug: str) -> HttpResponse:
    """Give one member "Can reserve locations" and no other permission."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    if not can_approve_reservers(request, equipment):
        return HttpResponse("Forbidden", status=403)
    form = ApprovedReserverAddForm(request.POST)
    if not form.is_valid():
        return _render_manage(request, equipment, approve_form=form, active_tab="access")
    member = cast(Member, form.cleaned_data["member"])
    member.set_admin_capability(RESERVE_LOCATIONS, True, granted_by=cast(User, request.user))
    messages.success(request, f"{member.staff_label} is now an approved member.")
    return _access_tab(equipment)


@login_required
@require_POST
def hub_equipment_reserver_remove(request: HttpRequest, slug: str, member_pk: int) -> HttpResponse:
    """Take "Can reserve locations" from one member, leaving their other permissions and their bookings."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    if not can_approve_reservers(request, equipment):
        return HttpResponse("Forbidden", status=403)
    member = get_object_or_404(Member, pk=member_pk, admin_capabilities__capability=RESERVE_LOCATIONS)
    member.set_admin_capability(RESERVE_LOCATIONS, False, granted_by=cast(User, request.user))
    messages.success(request, f"{member.staff_label} is no longer an approved member.")
    return _access_tab(equipment)
