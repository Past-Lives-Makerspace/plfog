"""Queued after save work for calendar events (#832 part 2a)."""

from __future__ import annotations

from django.tasks import task


@task
def refresh_event_announcement(event_id: int) -> None:
    """Rebuild the event's Discord announcement embed so its Attendees count matches the guest list.

    Edits the one message in place and posts nothing new. Safe to run twice; an event deleted
    meanwhile is skipped.
    """
    from membership.models import CommunityEvent

    event = CommunityEvent.objects.filter(pk=event_id).first()
    if event is not None:
        event.refresh_discord_announcement()
