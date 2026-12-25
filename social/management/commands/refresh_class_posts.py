"""Queue a refresh of every class's posts (#1551): the daily backstop.

Run daily by ``run_scheduled_tasks`` (registered in ``core/scheduled_jobs.py``). The refresh rolls the 14-day
posts forward as dates pass and redraws what a refused redraw left stale. It draws pictures, so it runs on the
task worker: drawn here, it ran the dispatcher out of memory and the jobs after it never ran (#1865).
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Queue a background refresh of every class's Instagram posts."

    def handle(self, *args: Any, **options: Any) -> None:
        from core.tasks import enqueue_unless_waiting
        from social import uploads
        from social.tasks import refresh_all_class_posts

        if not uploads.is_configured():
            self.stdout.write("  the social bucket is not set up")
        elif enqueue_unless_waiting(refresh_all_class_posts):
            self.stdout.write("  queued")
        else:
            self.stdout.write("  a refresh is already waiting")
