"""The Council Reminders page (#1737): the reminders sent before every Council Meeting, for the Council Secretary.

Every URL here sits behind :func:`hub.view_as.council_secretary_required`: an admin by the actual role, or a member
holding ``AdminCapability.Capability.COUNCIL_SECRETARY``; anyone else gets a 403. The page lists the schedule
(``membership.council_reminders.schedule_rows``) with each reminder's next send for the next Council Meeting, adds and
edits a reminder in a modal (``hub.forms.CouncilReminderForm``; a refused form re-renders the page with its modal
open) and deletes one behind a confirm. Sending is the ``send_council_reminders`` job's, never this page's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from hub.forms import CouncilReminderForm
from hub.view_as import council_secretary_required
from membership.council_reminders import ReminderRow, schedule_rows
from membership.models import CouncilReminder

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse, HttpResponseRedirect

#: The add form's prefix; each edit form's is ``r<pk>``, so every modal's fields have their own ids.
ADD_PREFIX = "add"
ADD_MODAL = "council-reminder-add"


def _edit_prefix(reminder: CouncilReminder) -> str:
    return f"r{reminder.pk}"


@dataclass(frozen=True)
class ReminderModal:
    """One add or edit modal on the page: its id, title, form and where it posts."""

    modal_id: str
    title: str
    form: CouncilReminderForm
    action: str


@dataclass(frozen=True)
class PageRow:
    """One table row: the reminder, its next send, and its edit modal's id and delete confirm's id."""

    row: ReminderRow
    edit_modal: str
    confirm_id: str


def _page(
    request: HttpRequest,
    *,
    add_form: CouncilReminderForm | None = None,
    refused: CouncilReminder | None = None,
    refused_form: CouncilReminderForm | None = None,
) -> HttpResponse:
    """The page, with a refused add or edit form shown in its modal, opened on load."""
    from hub.officer_home import next_council_meeting
    from hub.views import _get_hub_context

    meeting = next_council_meeting()
    rows = schedule_rows(meeting, timezone.now())
    page_rows: list[PageRow] = []
    modals = [
        ReminderModal(
            ADD_MODAL,
            "Add Reminder",
            add_form or CouncilReminderForm(prefix=ADD_PREFIX, initial={"days_before": 3}),
            reverse("hub_council_reminder_add"),
        )
    ]
    for row in rows:
        reminder = row.reminder
        modal_id = f"council-reminder-edit-{reminder.pk}"
        form = (
            refused_form
            if refused is not None and refused.pk == reminder.pk and refused_form is not None
            else CouncilReminderForm(instance=reminder, prefix=_edit_prefix(reminder))
        )
        modals.append(
            ReminderModal(modal_id, "Edit Reminder", form, reverse("hub_council_reminder_edit", args=[reminder.pk]))
        )
        page_rows.append(PageRow(row, modal_id, f"council-reminder-delete-{reminder.pk}"))
    open_modal = ""
    if add_form is not None:
        open_modal = ADD_MODAL
    elif refused is not None:
        open_modal = f"council-reminder-edit-{refused.pk}"
    context = {
        **_get_hub_context(request),
        "next_council_meeting": meeting,
        "meeting_day": timezone.localdate(meeting.start) if meeting is not None else None,
        "reminder_rows": page_rows,
        "reminder_modals": modals,
        "open_modal": open_modal,
    }
    return render(request, "hub/council_reminders.html", context)


@require_GET
@council_secretary_required
def council_reminders(request: HttpRequest) -> HttpResponse:
    """Every reminder and when it next goes out, with Add Reminder and each row's Edit and Delete."""
    return _page(request)


@require_POST
@council_secretary_required
def council_reminder_add(request: HttpRequest) -> HttpResponse:
    """Add a reminder; a refused form comes back in the open Add Reminder modal."""
    form = CouncilReminderForm(request.POST, prefix=ADD_PREFIX)
    if not form.is_valid():
        return _page(request, add_form=form)
    form.save()
    messages.success(request, "Reminder added.")
    return redirect("hub_council_reminders")


@require_POST
@council_secretary_required
def council_reminder_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Save one reminder's changes; a refused form comes back in its open Edit Reminder modal."""
    reminder = get_object_or_404(CouncilReminder, pk=pk)
    form = CouncilReminderForm(request.POST, instance=reminder, prefix=_edit_prefix(reminder))
    if not form.is_valid():
        return _page(request, refused=reminder, refused_form=form)
    form.save()
    messages.success(request, "Reminder saved.")
    return redirect("hub_council_reminders")


@require_POST
@council_secretary_required
def council_reminder_delete(request: HttpRequest, pk: int) -> HttpResponseRedirect:
    """Delete one reminder; it sends nothing from now on."""
    get_object_or_404(CouncilReminder, pk=pk).delete()
    messages.success(request, "Reminder deleted.")
    return redirect("hub_council_reminders")
