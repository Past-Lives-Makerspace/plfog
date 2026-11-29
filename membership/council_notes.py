"""The Council Meeting's notes (#1359): saving them and telling every guild officer when new ones are posted.

The Council Meeting is the meeting among guild leads and staff. Its notes are :class:`~membership.models.GuildMeetingNote`
rows with ``guild`` NULL (``GuildMeetingNote.objects.council()``), read and written by guild officers and admins on
Home's Guild Officers tab (``hub.council_notes_views``). Posting a note enqueues :func:`notify_posted` once it commits:
``council.notes_posted`` gives every active guild lead and staffer (``Recipients.ALL_GUILD_LEADS``) a bell notice and an
email, each with its own switch in Notification settings. Editing or deleting a note sends nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.tasks import task
from django.urls import reverse

from core.tasks import enqueue_on_commit

if TYPE_CHECKING:
    from django.contrib.auth.models import User
    from django.forms import BaseInlineFormSet, ModelForm

    from membership.models import GuildMeetingNote


def home_path() -> str:
    """The Guild Officers tab's notes section: where the bell, the email and a save all land."""
    return f"{reverse('hub_home')}?tab=officers#council-notes"


def subject(note: GuildMeetingNote) -> str:
    return f"Council Meeting notes: {note.title}"


def save(form: ModelForm[GuildMeetingNote], formset: BaseInlineFormSet[Any, Any, Any], *, by: User) -> GuildMeetingNote:
    """Save a valid council note form and its attachment formset; a new note tells every officer once it commits.

    The note and its attachments are written together, so the task reads the note whole. ``guild`` is always NULL
    here: this is the only writer of council notes.
    """
    note: GuildMeetingNote = form.save(commit=False)
    is_new = note.pk is None
    note.guild = None
    if note.created_by_id is None:
        note.created_by = by
    with transaction.atomic():
        note.save()
        formset.instance = note
        formset.save()
        if is_new:
            enqueue_on_commit(notify_posted, note.pk)
    return note


def email_context(note: GuildMeetingNote) -> dict[str, Any]:
    """What ``membership/emails/council_notes_posted.{txt,html}`` reads."""
    return {
        "headline": "New Council Meeting notes",
        "title": note.title,
        "meeting_date": note.meeting_date,
        "posted_by": note.posted_by_name,
        "notes_url": f"{settings.MEMBER_BASE_URL.rstrip('/')}{home_path()}",
    }


@task
def notify_posted(note_id: int) -> None:
    """``council.notes_posted``: one bell notice and one email to every active guild officer.

    Safe to run twice: the period is the note's own, so the delivery ledger drops a second send. A note deleted
    before this runs sends nothing.
    """
    from core.events.registry import COUNCIL_NOTES_POSTED
    from core.events.senders import emit_with_email_shell
    from membership.models import GuildMeetingNote

    note = GuildMeetingNote.objects.council().select_related("created_by__member").filter(pk=note_id).first()
    if note is None:
        return
    posted_by = note.posted_by_name
    emit_with_email_shell(
        COUNCIL_NOTES_POSTED,
        target=note,
        context={},
        subject=subject(note),
        text_template="membership/emails/council_notes_posted.txt",
        html_template="membership/emails/council_notes_posted.html",
        template_context=email_context(note),
        in_app_title=subject(note),
        in_app_body=(
            f"{posted_by} posted notes from the {note.meeting_date:%B} {note.meeting_date.day} Council Meeting."
            if posted_by
            else f"Notes from the {note.meeting_date:%B} {note.meeting_date.day} Council Meeting are up."
        ),
        url=home_path(),
        period=f"council_note:{note.pk}:posted",
        log_activity=False,
    )
