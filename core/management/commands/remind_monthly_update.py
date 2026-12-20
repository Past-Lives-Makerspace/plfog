"""Tell every admin, on the 1st, that last month's Monthly Update is ready to send (#1778).

Registered in ``core/scheduled_jobs.py`` as a MONTHLY job, which the dispatcher fires on the 1st.
The command also gates itself on the 1st, so a mid-month Run now on Automations sends nothing, and
the reminder's period is the month, so a rerun on the 1st delivers nothing twice.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.monthly_update import remind_admins


class Command(BaseCommand):
    help = "On the 1st, tell every admin that last month's Monthly Update is ready to send."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--force",
            action="store_true",
            help="Send the reminder even when today is not the 1st. For a shell run; the dashboard never passes it.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        today = timezone.localdate()
        if today.day != 1 and not options["force"]:
            self.stdout.write("Not the 1st, so no reminder today.")
            return
        remind_admins(today)
        self.stdout.write(self.style.SUCCESS("Reminded the admins that the Monthly Update is ready."))
