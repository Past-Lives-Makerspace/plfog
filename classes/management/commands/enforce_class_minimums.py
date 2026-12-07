"""Cancel classes that closed under their minimum signups (#1182). Scheduled hourly.

The warning to instructors a day before goes out with the daily reminders (``send_daily_reminders``).
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from classes.tasks import enforce_class_minimums


class Command(BaseCommand):
    help = "Cancel and refund the classes whose registration closed under their minimum signups."

    def handle(self, *args: Any, **options: Any) -> None:
        cancelled = enforce_class_minimums()
        self.stdout.write(self.style.SUCCESS(f"Cancelled {cancelled} class(es)."))
