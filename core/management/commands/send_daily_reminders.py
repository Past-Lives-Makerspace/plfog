"""Send the day's reminders in one morning run (#1503).

Each source answers one question, "what is due before tomorrow's run?" (the batch from
:func:`core.events.scheduling.daily_batch`), and :func:`core.events.scheduler.run_daily` sends
it all at once. A reminder goes out on the morning before it is due; one whose time passed
before a run could send it (a signup after the morning run, a failed run) goes on the next run.
None goes after the thing it is about, and the :class:`core.models.EventDelivery` ledger keeps a
retry or Run now from sending anything twice.

The sources: class reminders, the thank you after a class's last date, the warning on a class under its minimum signups, tour reminders,
community event reminders, space agreement expiry, and the voting reminders (members who voted,
members who have not, guild leadership, and the #general-member-chat post), which only have
something to send on their one day a month.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

from django.core.management.base import BaseCommand
from django.utils import timezone

from classes.tasks import class_reminder_occurrences, class_thank_you_occurrences, minimum_warning_occurrences
from core.events.scheduler import ScheduledOccurrence, run_daily
from core.events.scheduling import local_noon
from membership.events import event_reminder_occurrences
from membership.voting import (
    closing_soon_occurrences,
    officers_closing_soon_occurrences,
    vote_soon_occurrences,
    voting_discord_reminder_occurrences,
)
from tours.notify import tour_reminder_occurrences

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import date, datetime

# How long before a space agreement ends its holder is told.
LEASE_EXPIRY_LEAD = timedelta(days=30)


def lease_expiry_occurrences(start: datetime, end: datetime) -> Iterable[ScheduledOccurrence]:
    """The space agreement expiry notices due by ``end``: one per agreement held by a member with an
    account, due at noon 30 days before its end date; one saved later than that is told on the next run."""
    from membership.models import Lease, Member

    first = timezone.localdate(start)
    last = timezone.localdate(end) + LEASE_EXPIRY_LEAD
    leases = (
        Lease.objects.filter(end_date__gte=first, end_date__lte=last).select_related("space").prefetch_related("tenant")
    )
    for lease in leases:
        member = lease.tenant
        if not isinstance(member, Member) or member.user is None:
            continue
        yield ScheduledOccurrence(
            event_key="lease_expiring",
            anchor=local_noon(cast("date", lease.end_date)),  # the filter leaves out a blank end
            offset=-LEASE_EXPIRY_LEAD,
            target=lease,
            context={
                "member": member,
                "member_name": member.display_name,
                "space_name": str(lease.space),
                "end_date": f"{lease.end_date:%B %-d, %Y}",
            },
            url="/",
            period=f"lease:{lease.pk}:expiring",
        )


DAILY_SOURCES = (
    class_reminder_occurrences,
    minimum_warning_occurrences,
    class_thank_you_occurrences,
    tour_reminder_occurrences,
    event_reminder_occurrences,
    lease_expiry_occurrences,
    closing_soon_occurrences,
    vote_soon_occurrences,
    officers_closing_soon_occurrences,
    voting_discord_reminder_occurrences,
)


class Command(BaseCommand):
    help = "Send every reminder due before tomorrow's morning run, all at once."

    def handle(self, *args: Any, **options: Any) -> None:
        sent = run_daily(DAILY_SOURCES)
        self.stdout.write(self.style.SUCCESS(f"Sent {sent} reminder(s)."))
