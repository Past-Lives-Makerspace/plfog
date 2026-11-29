"""The Council Meeting's notes (#1359): the full list, add and edit, and delete, for guild officers and admins.

Every URL here sits behind :func:`_officer_or_404`, the HQ's officer rule (``hq.access.may_run``): an admin or an
ACTIVE member who leads or staffs a guild (ADR 0004), read on every request. A render reads the effective role
(``request.view_as``) and an action the actual one, so an admin previewing as a member sees what that member sees and
a preview never grants or takes away a write. Anyone else, signed in or not, gets the themed 404, so the URLs never
reveal the feature, and a crafted POST writes nothing. Notes are ``GuildMeetingNote.objects.council()`` rows only: a
guild's note id here is a 404, as a council note's id is on every guild note URL. The form, the attachment formset and
the edit page are the guild meeting notes' own (#891); saving and the officers' notification are
``membership.council_notes``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.contrib import messages
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render

from hq.access import may_run
from hub.forms import GuildMeetingNoteAttachmentFormSet, GuildMeetingNoteForm
from membership import council_notes
from membership.models import GuildMeetingNote

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.http import HttpRequest, HttpResponse


def _officer_or_404(request: HttpRequest) -> None:
    """The themed 404 for anyone but a guild officer or an admin, signed out included."""
    if not may_run(request):
        raise Http404("No such page.")


def council_notes_list(request: HttpRequest) -> HttpResponse:
    """Every council note, newest meeting first: the tab's "All council notes (N)" page."""
    from hub.views import _get_hub_context

    _officer_or_404(request)
    notes = GuildMeetingNote.objects.council().select_related("created_by__member").prefetch_related("attachments")
    return render(request, "hub/council_notes.html", {**_get_hub_context(request), "council_notes": notes})


def council_note_edit(request: HttpRequest, pk: int | None = None) -> HttpResponse:
    """Add (no ``pk``) or edit a council note and its files and links, on the guild meeting notes' edit page."""
    from hub.views import _get_hub_context

    _officer_or_404(request)
    note = get_object_or_404(GuildMeetingNote.objects.council(), pk=pk) if pk is not None else GuildMeetingNote()
    if request.method == "POST":
        form = GuildMeetingNoteForm(request.POST, instance=note)
        formset = GuildMeetingNoteAttachmentFormSet(request.POST, request.FILES, instance=note, prefix="att")
        if form.is_valid() and formset.is_valid():
            council_notes.save(form, formset, by=cast("User", request.user))
            messages.success(request, "Council notes saved.")
            return redirect(council_notes.home_path())
    else:
        form = GuildMeetingNoteForm(instance=note)
        formset = GuildMeetingNoteAttachmentFormSet(instance=note, prefix="att")
    return render(
        request,
        "hub/guild_meeting_note_edit.html",
        {
            **_get_hub_context(request),
            "note": note,
            "form": form,
            "attachment_formset": formset,
            "notes_scope": "Council Meeting",
            "notes_council": True,
            "notes_back_url": council_notes.home_path(),
            "notes_back_label": "Guild Officers · Council Meeting Notes",
        },
    )


def council_note_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a council note and its attachments, after the confirm. POST only, and the 404 comes first."""
    _officer_or_404(request)
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    get_object_or_404(GuildMeetingNote.objects.council(), pk=pk).delete()
    messages.success(request, "Council notes deleted.")
    return redirect(council_notes.home_path())
