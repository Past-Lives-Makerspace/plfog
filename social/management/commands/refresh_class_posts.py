"""Refresh every class's posts and every open catalog (#1551): the daily backstop.

Run daily by ``run_scheduled_tasks`` (registered in ``core/scheduled_jobs.py``). It rolls the 14-day posts
forward as dates pass and redraws what a refused redraw left stale. Safe to run again.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Refresh every class's Instagram posts and every open catalog."

    def handle(self, *args: Any, **options: Any) -> None:
        from social.tasks import refresh_every_class

        for line in refresh_every_class():
            self.stdout.write(f"  {line}")
