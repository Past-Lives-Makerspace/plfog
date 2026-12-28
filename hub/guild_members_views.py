"""The guild page's Members tab writes (#1735): Mark Oriented and Remove Orientation.

The tab itself (#1723) is built in :func:`hub.views.guild_detail` from
:class:`membership.guild_roster.GuildRoster`. Both writes are POST only and gated like the tab:
:func:`membership.permissions.can_manage_cubbies` (the guild's lead, its staff and admins,
``view_as`` aware). Both are silent like Record Orientation (no charge, no email, no Discord)
and land back on the Members tab with a message, which the hub shows as a toast.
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

from hub.forms import MarkOrientedForm
from membership.guild_roster import guild_orientation_types
from membership.models import Guild, OrientationRecord
from membership.permissions import actionable_members, can_manage_cubbies


def _members_tab(guild: Guild) -> str:
    """The guild page opened on its Members tab."""
    return f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=members"


@login_required
@require_POST
def hub_guild_mark_oriented(request: HttpRequest, pk: int) -> HttpResponse:
    """POST only: mark the chosen members oriented on one of the guild's types, at no charge.

    A member who already holds the type is skipped and named in the toast; the rest save.
    A refused form (nobody ticked, a member the viewer cannot act on, another guild's type, a future date) writes
    nothing and lands back with the reasons.
    """
    guild = get_object_or_404(Guild, pk=pk)
    if not can_manage_cubbies(request, guild):
        return HttpResponse("Forbidden", status=403)
    form = MarkOrientedForm(guild, request.POST, members=actionable_members(request))
    if not form.is_valid():
        for error in dict.fromkeys(str(message) for field_errors in form.errors.values() for message in field_errors):
            messages.error(request, error)
        return redirect(_members_tab(guild))
    marking = form.save(recorded_by=cast(User, request.user))
    if marking.recorded:
        messages.success(request, marking.summary)
    else:
        messages.info(request, marking.summary)
    return redirect(_members_tab(guild))


@login_required
@require_POST
def hub_guild_orientation_record_remove(request: HttpRequest, pk: int, record_pk: int) -> HttpResponse:
    """POST only: remove one hand recorded orientation from the member Actions menu.

    Only a record on one of the guild's types (404 otherwise), whether or not the member
    follows the guild (#1889), and only that record: a completed booking is never touched.
    """
    guild = get_object_or_404(Guild, pk=pk)
    if not can_manage_cubbies(request, guild):
        return HttpResponse("Forbidden", status=403)
    record = get_object_or_404(
        OrientationRecord.objects.select_related("member", "orientation_type"),
        pk=record_pk,
        orientation_type__in=guild_orientation_types(guild),
    )
    name, member_name = record.orientation_type.name, record.member.staff_label
    record.remove(removed_by=cast(User, request.user))
    messages.success(request, f"Removed the {name} orientation record for {member_name}.")
    return redirect(_members_tab(guild))
