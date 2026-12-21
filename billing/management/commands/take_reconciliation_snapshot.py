"""Freeze a month's reconciliation allocation into a ReconciliationSnapshot.

Wired into ``run_scheduled_tasks``' always-run set (every ~15 minutes). Self-gating:
with no ``--month``, it targets the just-ended month and no-ops once a snapshot for
that period already exists, so running it every tick takes exactly one auto snapshot
at month rollover. Pass ``--month YYYY-MM`` to freeze a specific month by hand.

An automatic run emails the just-ended month's money report (#1830): with the snapshot it takes, or, when the
month was already snapshotted by hand, with that one. A ``--month`` run sends nothing.
"""

from __future__ import annotations

from argparse import ArgumentParser
from datetime import date, datetime, timedelta
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


def month_bounds(year: int, month: int) -> tuple[date, date]:
    start = date(year, month, 1)
    if month == 12:
        end = date(year, 12, 31)
    else:
        end = date(year, month + 1, 1) - timedelta(days=1)
    return start, end


class Command(BaseCommand):
    help = "Freeze the prior month's reconciliation into a snapshot. Safe to run every 15 minutes."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--month",
            type=str,
            default="",
            help="Month to freeze, YYYY-MM. Defaults to the just-ended month (an automatic run).",
        )
        parser.add_argument(
            "--title",
            type=str,
            default="",
            help="Optional label. Defaults to the month/year.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        from billing.models import ReconciliationSnapshot, SnapshotTooEarlyError

        month_arg: str = options["month"]
        title: str = options["title"]
        is_auto = not month_arg

        if month_arg:
            try:
                parsed = datetime.strptime(month_arg.strip(), "%Y-%m")
            except ValueError as exc:
                raise CommandError(f"--month must be YYYY-MM, got '{month_arg}'.") from exc
            year, month = parsed.year, parsed.month
        else:
            first_of_this_month = timezone.localdate().replace(day=1)
            just_ended = first_of_this_month - timedelta(days=1)
            year, month = just_ended.year, just_ended.month

        start, end = month_bounds(year, month)
        if ReconciliationSnapshot.objects.filter(period_start=start, period_end=end).exists():
            self.stdout.write(f"A snapshot already exists for {start:%B %Y} — skipping.")
            if is_auto:
                self._send_report_for_existing(start, end)
            return

        try:
            snapshot = ReconciliationSnapshot.take(
                period_start=start,
                period_end=end,
                title=title.strip(),
                is_auto=is_auto,
            )
        except SnapshotTooEarlyError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(
            self.style.SUCCESS(
                f"Took reconciliation snapshot for {start:%B %Y} (${snapshot.grand_total_cents / 100:,.2f})."
            )
        )

    def _send_report_for_existing(self, start: date, end: date) -> None:
        """The just-ended month was snapshotted by hand before this run: its money report still goes (#1830).

        Enqueued only while the month has no ``MoneyReportSend``, so later ticks queue nothing; the claim in
        the task keeps it to once. Only an automatic run reaches here, so only the just-ended month is sent.
        """
        from billing.models import MoneyReportSend, ReconciliationSnapshot
        from billing.money_report import send_money_report
        from core.tasks import enqueue_on_commit

        if MoneyReportSend.objects.filter(period_start=start).exists():
            return
        snapshot = ReconciliationSnapshot.latest_for(period_start=start, period_end=end)
        enqueue_on_commit(send_money_report, snapshot.pk)
