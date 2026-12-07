"""Fire the community events' "happening now" pings due this tick.

The ping goes out as a date begins, so it cannot ride the morning run the 7/3/1 day reminders
use (``send_daily_reminders``): :func:`core.events.scheduler.run_sources` due-checks
:func:`membership.events.event_happening_now_occurrences` against the 15 minute tick window and
fires them via ``emit``. Each occurrence's per-(event, date) ``period`` dedupes on
:class:`core.models.EventDelivery`, so every-tick execution is safe.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.events.scheduler import run_sources
from membership.events import event_happening_now_occurrences


class Command(BaseCommand):
    help = "Fire the community events' 'happening now' pings due this tick."

    def handle(self, *args: Any, **options: Any) -> None:
        fired = run_sources([event_happening_now_occurrences], now=timezone.now())
        if fired:
            self.stdout.write(self.style.SUCCESS(f"Fired {fired} happening now ping(s)."))
        else:
            self.stdout.write("No happening now ping due this tick.")
