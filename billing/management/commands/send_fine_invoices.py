"""Email the invoice of every fine that now stands and has not been invoiced (#1676).

Registered in ``core/scheduled_jobs.py`` as an HOURLY job. All the work is :func:`billing.fines.send_due_invoices`:
each fine is decided under its own row lock and stamped in the transaction that sent its email, so a rerun or
a missed run sends each invoice once. One that fails is tried again next run and fails this one, so the
Webmasters hear; one whose member has no working account and email is counted, never a failure.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

from billing.fines import send_due_invoices


class Command(BaseCommand):
    help = "Email the invoice of each fine whose 48 hours to contest it are over, or that was upheld or reduced."

    def handle(self, *args: Any, **options: Any) -> None:
        run = send_due_invoices()
        self.stdout.write(f"Sent {run.sent} fine invoice(s); {run.unreachable} with no working account and email.")
        if run.failed:
            raise CommandError(f"{run.failed} fine invoice(s) could not be sent and will be tried again.")
