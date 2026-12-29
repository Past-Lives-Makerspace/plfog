"""Start and end the memberships whose day has come (#1894), and queue again what Airtable has not received.

The dates are set on Manage Memberships; :func:`membership.memberships.run_due` acts on them. Safe to run twice.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from membership.memberships import run_due


class Command(BaseCommand):
    help = "Start and end the memberships whose day has come, and send Airtable what it is still owed."

    def handle(self, *args: Any, **options: Any) -> None:
        done = run_due()
        self.stdout.write(f"Started {done.started}, ended {done.ended}, queued {done.unsent} unsent change(s).")
