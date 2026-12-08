"""Publish the Content Calendar's posts to Instagram as their day and time arrive (#1545, ``social.autopost``).

Run every 15 minutes by ``run_scheduled_tasks`` (registered in ``core/scheduled_jobs.py``); safe to
run again or alongside another run, because each post is claimed before anything goes to Meta.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from social import autopost


class Command(BaseCommand):
    help = "Publish scheduled Content Calendar posts whose day and time have come to Instagram."

    def handle(self, *args: Any, **options: Any) -> None:
        for line in autopost.run():
            self.stdout.write(f"  {line}")
