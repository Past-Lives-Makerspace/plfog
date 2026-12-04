"""Read each class's Eventbrite listing: its status there and its orders, counted (#1438).

Wired into ``run_scheduled_tasks`` once a day. Reads only: it never publishes, unpublishes or
edits a listing (#720). For every class with an event plfog has not ended it stores Eventbrite's
status, the placed orders, the attendees, the unfinished checkouts and the newest order time
(:meth:`ClassOffering.record_eventbrite_insight`), which the class's Eventbrite tab shows. A listing
plfog published that now reads as a draft alerts the Webmasters once.

A no-op while Eventbrite sync is off. One listing's failed read does not stop the others; the
command raises after the last one, so the run is recorded as failed and the Webmasters hear of it.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Read each class's Eventbrite listing status and order counts (reads only)."

    def handle(self, *args: Any, **options: Any) -> None:
        from classes.models import ClassOffering
        from core.integrations.eventbrite import EventbriteClient, EventbriteError, read_listing_insight

        client = EventbriteClient.from_settings()
        if not client.enabled:
            self.stdout.write("Eventbrite sync is off, nothing to check.")
            return
        checked, down, failures = 0, 0, []
        for offering in ClassOffering.objects.eventbrite_listings_to_check().order_by("pk"):
            try:
                insight = read_listing_insight(client, offering.eventbrite_event_id)
            except EventbriteError as exc:
                failures.append(f"class {offering.pk}: {exc}")
                continue
            checked += 1
            down += offering.record_eventbrite_insight(insight)
        self.stdout.write(
            self.style.SUCCESS(f"Checked {checked} Eventbrite listing(s); {down} newly down on Eventbrite.")
        )
        if failures:
            raise CommandError(f"Could not read {len(failures)} Eventbrite listing(s): " + "; ".join(failures))
