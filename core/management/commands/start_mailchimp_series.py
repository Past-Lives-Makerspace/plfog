"""Start the Mailchimp email series for contacts whose class or tour was yesterday (#1396)."""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.mailchimp_tags import start_due_series


class Command(BaseCommand):
    help = (
        "Queue a Mailchimp tags sync for every contact whose class or tour was in the last few days, "
        "so a first time student gets first-time-student the day after their class, and a tour "
        "visitor who never joined gets start-tour-series the day after their first tour."
    )

    def handle(self, *args: Any, **options: Any) -> None:
        queued = start_due_series(timezone.localdate())
        self.stdout.write(f"Queued a Mailchimp tags sync for {queued} contact(s).")
