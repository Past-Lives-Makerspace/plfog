"""Pull every Eventbrite order of a calendar event's linked listing onto its guest list (#832 part 2a).

Run by hand once an admin has set ``eventbrite_event_id`` on the event in Django admin, for the
orders Eventbrite delivered before the link existed (the webhook answered those and dropped
them). Each order goes through the webhook's own mirror, so a second run adds nothing.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser


class Command(BaseCommand):
    help = "Apply every Eventbrite order of a calendar event's linked listing to its guest list."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("community_event_pk", type=int, help="The CommunityEvent whose listing to pull.")

    def handle(self, *args: Any, **options: Any) -> None:
        from classes.eventbrite_orders import pull_event_orders
        from core.integrations.eventbrite import EventbriteError
        from membership.models import CommunityEvent

        pk = options["community_event_pk"]
        event = CommunityEvent.objects.filter(pk=pk).first()
        if event is None:
            raise CommandError(f"No calendar event {pk}.")
        try:
            orders, added = pull_event_orders(event)
        except EventbriteError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            self.style.SUCCESS(
                f"Applied {orders} Eventbrite order(s) to {event.title}; added {added} guest list row(s)."
            )
        )
