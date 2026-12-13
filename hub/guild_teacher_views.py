"""Guild Settings' Teachers tab (#1677): who may teach for a guild.

Three POST endpoints behind the tab, each gated like the rest of Guild Settings
(``hub.views._require_can_edit_guild``: the guild's lead, its staff and admins; anyone else gets
a 403): the "Only approved teachers" switch and its message, adding a member to the approved
teachers list, and taking one off it. Each lands back on ``?tab=teachers``. Nothing here emails
or notifies the member; a list change writes one permission row (#1361).
"""

from __future__ import annotations

from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from hub.autosave import autosave_refused, autosave_saved, wants_autosave
from hub.forms import GuildApprovedTeacherAddForm, GuildTeachersSettingsForm
from hub.views import _guild_edit_context, _require_can_edit_guild
from membership.models import Guild


def _teachers_tab(guild: Guild) -> HttpResponse:
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=teachers")


def _rerender(request: HttpRequest, guild: Guild, **bound: Any) -> HttpResponse:
    """Guild Settings on the Teachers tab with a bound form showing its errors (answers 200, per hub rules)."""
    ctx = _guild_edit_context(request, guild)
    ctx.update(bound, active_tab="teachers")
    return render(request, "hub/guild_edit.html", ctx)


@login_required
@require_POST
def guild_teachers_settings_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the Teachers tab's switch and message. Guild editors only."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    form = GuildTeachersSettingsForm(request.POST, instance=guild)
    if not form.is_valid():
        if wants_autosave(request):
            return autosave_refused(form)
        return _rerender(request, guild, teachers_settings_form=form)
    form.save()
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Saved.")
    return _teachers_tab(guild)


@login_required
@require_POST
def guild_approved_teacher_add(request: HttpRequest, pk: int) -> HttpResponse:
    """Put one member on the guild's approved teachers list. Guild editors only; sends nothing."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    form = GuildApprovedTeacherAddForm(request.POST, guild=guild)
    if not form.is_valid():
        return _rerender(request, guild, approved_teacher_add_form=form)
    member = form.save(by=cast(User, request.user))
    messages.success(request, f"{member.staff_label} can now teach for {guild.name}.")
    return _teachers_tab(guild)


@login_required
@require_POST
def guild_approved_teacher_remove(request: HttpRequest, pk: int, member_pk: int) -> HttpResponse:
    """Take one member off the guild's approved teachers list; their classes are untouched. Guild editors only."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    member = get_object_or_404(guild.approved_teachers, pk=member_pk)
    guild.unapprove_teacher(member, by=cast(User, request.user))
    messages.success(request, f"{member.staff_label} is no longer an approved teacher for {guild.name}.")
    return _teachers_tab(guild)
