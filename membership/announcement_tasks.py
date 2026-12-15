"""Queued work for the composer's emails: a scheduled class email's send (#1724)."""

from __future__ import annotations

from django.tasks import task


@task
def send_scheduled_announcement(draft_id: int, send_at: str) -> None:
    """Send the scheduled class email ``draft_id`` if it is still due at ``send_at`` (an ISO time).

    Queued by :meth:`membership.models.AnnouncementDraft.schedule` to run at that time. Safe to run
    twice: an email deleted, sent, taken back to a draft or moved to another time since sends nothing
    (:meth:`~membership.models.AnnouncementDraft.send_scheduled`).
    """
    from membership.models import AnnouncementDraft

    draft = AnnouncementDraft.objects.filter(pk=draft_id).first()
    if draft is not None:
        draft.send_scheduled(send_at)
