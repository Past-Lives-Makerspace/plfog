"""Watch the durable task queue every 15 minutes: alert on failures, fail when it is stuck.

In order:

1. A task RUNNING longer than ``core.tasks.ABANDONED_AFTER`` (6 hours) lost its worker and
   would stay running for ever, so it is marked FAILED (``abandon_stuck_tasks``).
2. Every task that failed in the last day is alerted through the same once per task per
   Pacific day ledger as the signal alert (``alert_unreported_failures``), so a failure the
   signal never reported (a task whose code no longer imports, or step 1's) still reaches
   the Webmasters, and one it did report stays silent.
3. An automation run (``ScheduledTaskRun``) still RUNNING past its job's ``timeout`` lost its
   process, so it is marked FAILED and alerted (``fail_overdue_runs``, #1647).
4. The command fails, which ``record_run`` turns into the job's own once a day alert, when a
   ready task has waited over 10 minutes since it was due (``LATE_AFTER``: no worker is running,
   or a slow task holds it, #1647) or a task has been running over an hour (a worker may have
   died; step 1 clears it at 6 hours).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.scheduled_jobs import fail_overdue_runs
from core.tasks import LATE_AFTER, abandon_stuck_tasks, alert_unreported_failures, stuck_task_counts

FAILURES_LOOK_BACK = timedelta(days=1)


class Command(BaseCommand):
    help = "Alert on failed background tasks and lost automation runs; fail when a task waited over 10 minutes or ran over an hour."

    def handle(self, *args: Any, **options: Any) -> None:
        now = timezone.now()
        abandoned = abandon_stuck_tasks(now)
        if abandoned:
            self.stdout.write(f"Marked {abandoned} abandoned background task(s) failed.")
        alerted = alert_unreported_failures(now - FAILURES_LOOK_BACK)
        if alerted:
            self.stdout.write(f"Checked the failure alert for {', '.join(alerted)}.")
        lost = fail_overdue_runs(now)
        if lost:
            self.stdout.write(f"Marked lost automation runs failed: {', '.join(lost)}.")

        waiting, running = stuck_task_counts(now, waited_over=LATE_AFTER)
        problems = []
        if waiting:
            problems.append(
                f"{waiting} background task(s) waited over 10 minutes; is the db_worker service running, "
                "or is a slow task holding it?"
            )
        if running:
            problems.append(f"{running} background task(s) have run over an hour; a worker may have died mid run.")
        if problems:
            raise CommandError(" ".join(problems))
