"""Send the Council Meeting reminders due this tick (#1737), each once per meeting.

The schedule is the Council Reminders page's; the send and the once-per-meeting ledger are
:func:`membership.council_reminders.send_due`. It runs on every quarter hour tick and makes up a missed or failed
tick for a few hours after a reminder's time.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from membership.council_reminders import send_due


class Command(BaseCommand):
    help = "Send the Council Meeting reminders due this tick, each once per meeting."

    def handle(self, *args: Any, **options: Any) -> None:
        sent = send_due(timezone.now())
        if sent:
            self.stdout.write(self.style.SUCCESS(f"Sent {sent} council meeting reminder(s)."))
        else:
            self.stdout.write("No council meeting reminder due this tick.")
