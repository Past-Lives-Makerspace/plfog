"""Single dispatcher for all scheduled background tasks.

Runs every 15 minutes via a Render cron service. It iterates the shared job registry
(``core/scheduled_jobs.py``) rather than hard-coded tuples, so the Automations dashboard
in Site Settings and this dispatcher can never disagree about what runs.

Each due job is:
- skipped if it's ``EXTERNAL`` (it has its own Render cron — e.g. ``airtable_pull``),
- skipped if it's ``DAILY`` and it isn't ~6 AM Portland (UTC hour 13),
- skipped if it's ``WEEKLY`` and it isn't Monday ~6 AM Portland (UTC weekday 0, hour 13),
- skipped if it's ``MONTHLY`` and it isn't the 1st ~6 AM Portland (UTC day 1, hour 13),
- skipped if it's ``HOURLY``/``DAILY``/``WEEKLY``/``MONTHLY`` and already succeeded this window
  (each window is one UTC hour, which the cron ticks ~4x, so without this each digest posts ~4
  times — the dedup runs it once per window while still letting a FAILED run retry in-window),
- skipped if an admin has paused it (``is_enabled`` is false),
- otherwise run inside ``record_run`` (which writes a ScheduledTaskRun row) and its own
  try/except, so one failure cannot block the rest.

A job that kills the process (an out of memory kill raises nothing to catch) leaves its run RUNNING. The
later ticks of that hour run it last (``retry_order``, #1865), so it cannot block the rest either.

A failed ALWAYS or HOURLY run alerts the Webmasters at once. A failed DAILY/WEEKLY/MONTHLY run does not, because
a later tick in the window retries it (#933): on each tick of the hour after the window
(``ALERT_UTC_HOUR``), the jobs whose window it was alert if they failed and never recovered.
The alert ledger lets one through per job per Pacific day, so the repeat ticks send nothing.

A tick that finds migrations unapplied runs nothing: Render builds this cron from ``main`` beside the
web service, whose deploy applies them, so for a few ticks new code meets the old schema and every job
touching a new column fails with "column does not exist" (2026-12-07, 2026-12-09).

Each tick reports to its Healthchecks check (``core/healthchecks.py``). A job that raises is
caught here so the rest still run, and the command exits 0 either way, so a tick with any
failed job reports as failed, its log naming each failed job with its traceback.
"""

from __future__ import annotations

import traceback
from datetime import datetime, timedelta
from typing import Any

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.utils import timezone

from core.healthchecks import HealthcheckRun, report_to_healthchecks, skip_for_unapplied_migrations
from core.models import ScheduledJobState
from core.scheduled_jobs import (
    SCHEDULED_JOBS,
    WINDOWED_CADENCES,
    Cadence,
    Trigger,
    alert_unrecovered_failures,
    has_succeeded_since,
    is_enabled,
    record_run,
    retry_order,
)

DAILY_UTC_HOUR = 13  # ~6 AM Portland
WEEKLY_UTC_WEEKDAY = 0  # Monday (WEEKLY jobs run Mondays at DAILY_UTC_HOUR)
MONTHLY_UTC_DAY = 1  # the 1st (MONTHLY jobs run on it at DAILY_UTC_HOUR)
ALERT_UTC_HOUR = DAILY_UTC_HOUR + 1  # a DAILY/WEEKLY/MONTHLY failure no retry fixed alerts in this hour
# The windowed cadences whose failure waits for the window's end before alerting (#933). HOURLY
# alerts at once, like ALWAYS: its window is every hour, so there is no quiet hour after it.
HELD_ALERT_CADENCES = (Cadence.DAILY, Cadence.WEEKLY, Cadence.MONTHLY)


def _outside_window(cadence: str, now: datetime) -> str:
    """Why ``cadence`` does not run at ``now`` (the skip note), or ``""`` when ``now`` is in its window.

    ALWAYS and HOURLY run on every tick (HOURLY once per hour, by the window dedup); the rest
    qualify only in their UTC hour on their day.
    """
    if cadence == Cadence.DAILY and now.hour != DAILY_UTC_HOUR:
        return f"daily, not {DAILY_UTC_HOUR}:xx UTC"
    if cadence == Cadence.WEEKLY and (now.weekday() != WEEKLY_UTC_WEEKDAY or now.hour != DAILY_UTC_HOUR):
        return f"weekly, not Monday {DAILY_UTC_HOUR}:xx UTC"
    if cadence == Cadence.MONTHLY and (now.day != MONTHLY_UTC_DAY or now.hour != DAILY_UTC_HOUR):
        return f"monthly, not the 1st {DAILY_UTC_HOUR}:xx UTC"
    return ""


class Command(BaseCommand):
    help = "Dispatch all scheduled background tasks. Safe to run every 15 minutes."

    def handle(self, *args: Any, **options: Any) -> None:
        skipped = skip_for_unapplied_migrations()
        if skipped:
            self.stdout.write(self.style.WARNING(skipped))
            return
        with report_to_healthchecks() as healthcheck:
            self._dispatch(healthcheck)

    def _dispatch(self, healthcheck: HealthcheckRun) -> None:
        """Run every due job, recording each, and tell ``healthcheck`` which ran and which failed."""
        now = timezone.now()
        window_start = now.replace(minute=0, second=0, microsecond=0)
        failed: list[str] = []

        # ``bill_tabs`` self-gates: it acquires a Postgres advisory lock and exits unless
        # ``BillingSettings.charge_frequency`` says it's billing time, so running it every
        # tick (no ``--force``) is safe — it no-ops outside the configured schedule.
        chosen = ScheduledJobState.objects.cadences()
        for job in retry_order(window_start):
            cadence = job.cadence_from(chosen)
            if cadence == Cadence.EXTERNAL:
                # Runs from its own Render cron, which records around its own work.
                continue
            outside = _outside_window(cadence, now)
            if outside:
                self.stdout.write(f"  – {job.key} skipped ({outside})")
                continue
            # Windowed jobs qualify for a whole UTC hour, but the cron ticks ~4x within it. Run each
            # at most once per window: skip if it already succeeded since the top of this hour —
            # which, given the gates above, is the start of this hour's / today's / this Monday's /
            # this month's window. ALWAYS jobs are exempt (they run every tick); a FAILED run still retries.
            if cadence in WINDOWED_CADENCES and has_succeeded_since(job.key, window_start):
                self.stdout.write(f"  – {job.key} skipped (already ran this window)")
                continue
            if not is_enabled(job.key):
                self.stdout.write(f"  – {job.key} disabled")
                continue
            try:
                with record_run(job.key, trigger=Trigger.SCHEDULED, defer_alert=cadence in HELD_ALERT_CADENCES):
                    call_command(job.command, stdout=self.stdout, stderr=self.stderr)
                self.stdout.write(f"  ✓ {job.key}")
                healthcheck.note(f"ok {job.key}")
            except Exception as exc:
                self.stderr.write(self.style.ERROR(f"  ✗ {job.key}: {exc}"))
                failed.append(job.key)
                healthcheck.fail(f"{job.key}\n{''.join(traceback.format_exception(exc))}")

        if now.hour == ALERT_UTC_HOUR:
            self._alert_after_window(now, chosen)

        if failed:
            self.stderr.write(self.style.ERROR(f"Failed: {', '.join(failed)}"))
        else:
            self.stdout.write(self.style.SUCCESS("All scheduled tasks completed."))

    def _alert_after_window(self, now: datetime, chosen: dict[str, str]) -> None:
        """Alert for each job whose window was the hour before and that failed in it without recovering."""
        window_keys = [
            job.key
            for job in SCHEDULED_JOBS
            if job.cadence_from(chosen) == Cadence.DAILY
            or (job.cadence_from(chosen) == Cadence.WEEKLY and now.weekday() == WEEKLY_UTC_WEEKDAY)
            or (job.cadence_from(chosen) == Cadence.MONTHLY and now.day == MONTHLY_UTC_DAY)
        ]
        window_start = now.replace(hour=DAILY_UTC_HOUR, minute=0, second=0, microsecond=0)
        for key in alert_unrecovered_failures(window_keys, window_start, window_start + timedelta(hours=1)):
            self.stderr.write(self.style.ERROR(f"  ! {key} alerted (failed in its window and never recovered)"))
