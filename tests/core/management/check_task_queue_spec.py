"""Specs for ``check_task_queue``: the 15 minute watch on the durable task queue (#1150)."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from core.models import ScheduledTaskRun
from core.scheduled_jobs import DEFAULT_RUN_TIMEOUT, JOBS_BY_KEY, Cadence, RunLostError, fail_overdue_runs
from core.tasks import ABANDONED_AFTER, error_message_lines

pytestmark = pytest.mark.django_db


def _row(
    status: str,
    *,
    enqueued_hours_ago: float = 0,
    started_hours_ago: float | None = None,
    run_after: datetime | None = None,
) -> DBTaskResult:
    now = timezone.now()
    row: DBTaskResult[..., object] = DBTaskResult(
        task_path="tests.core.tasks_spec.remember",
        args_kwargs={"args": [], "kwargs": {}},
        backend_name="default",
        status=status,
    )
    if run_after is not None:
        row.run_after = run_after
    row.save()  # an unset run_after becomes the package's "no delay" far future date
    # enqueued_at is auto_now_add, so the ages are set after the insert.
    DBTaskResult.objects.filter(pk=row.pk).update(
        enqueued_at=now - timedelta(hours=enqueued_hours_ago),
        started_at=None if started_hours_ago is None else now - timedelta(hours=started_hours_ago),
    )
    row.refresh_from_db()
    return row


def describe_registration():
    def it_runs_every_tick_from_the_dispatcher():
        job = JOBS_BY_KEY["check_task_queue"]
        assert job.command == "check_task_queue"
        assert job.cadence == Cadence.ALWAYS


def describe_check_task_queue():
    def it_passes_when_no_task_has_waited_10_minutes_or_run_an_hour():
        _row("READY", enqueued_hours_ago=9 / 60)
        _row("RUNNING", enqueued_hours_ago=0.5, started_hours_ago=0.5)

        call_command("check_task_queue")

    def it_fails_when_a_ready_task_has_waited_over_10_minutes():
        # A slow task held the one worker for hours on 2026-12-11 while others waited up to 66 minutes (#1647).
        _row("READY", enqueued_hours_ago=11 / 60)

        with pytest.raises(CommandError, match=r"1 background task\(s\) waited over 10 minutes"):
            call_command("check_task_queue")

    def describe_a_delayed_task():
        def it_counts_the_wait_from_when_it_was_due_not_when_it_was_enqueued():
            # Enqueued 3 hours ago to run 5 minutes ago: it has waited 5 minutes, not 3 hours.
            _row("READY", enqueued_hours_ago=3, run_after=timezone.now() - timedelta(minutes=5))

            call_command("check_task_queue")

        def it_fails_once_it_has_waited_over_10_minutes_past_its_time():
            _row("READY", enqueued_hours_ago=3, run_after=timezone.now() - timedelta(minutes=11))

            with pytest.raises(CommandError, match="waited over 10 minutes"):
                call_command("check_task_queue")

    def it_fails_when_a_task_has_run_over_an_hour():
        _row("RUNNING", enqueued_hours_ago=2, started_hours_ago=2)

        with pytest.raises(CommandError, match=r"1 background task\(s\) have run over an hour"):
            call_command("check_task_queue")

    def describe_a_task_its_worker_abandoned():
        def it_marks_one_running_past_the_limit_failed_with_a_clear_message():
            hours = ABANDONED_AFTER / timedelta(hours=1) + 1
            row = _row("RUNNING", enqueued_hours_ago=hours, started_hours_ago=hours)

            call_command("check_task_queue")

            row.refresh_from_db()
            assert row.status == "FAILED"
            assert row.finished_at is not None
            assert row.exception_class_path == "core.tasks.TaskAbandonedError"
            [message] = error_message_lines(row.task_result.errors[-1])
            assert message.startswith("The worker stopped while this task was running")

        def it_leaves_the_queue_clean_for_the_next_run():
            hours = ABANDONED_AFTER / timedelta(hours=1) + 1
            _row("RUNNING", enqueued_hours_ago=hours, started_hours_ago=hours)

            call_command("check_task_queue")
            call_command("check_task_queue")

            assert not DBTaskResult.objects.running().exists()


def _run(task_key: str, *, started_minutes_ago: float) -> ScheduledTaskRun:
    return ScheduledTaskRun.objects.create(
        task_key=task_key,
        status=ScheduledTaskRun.Status.RUNNING,
        started_at=timezone.now() - timedelta(minutes=started_minutes_ago),
    )


def describe_an_automation_run_its_process_lost():
    """A ``ScheduledTaskRun`` left RUNNING past its job's timeout is marked failed and alerted (#1647)."""

    def it_marks_a_run_past_its_jobs_timeout_failed_and_alerts():
        timeout = JOBS_BY_KEY["refresh_class_posts"].timeout
        run = _run("refresh_class_posts", started_minutes_ago=timeout / timedelta(minutes=1) + 5)

        with patch("core.scheduled_jobs.alert_webmasters") as alert:
            call_command("check_task_queue")

        run.refresh_from_db()
        assert run.status == ScheduledTaskRun.Status.FAILED
        assert run.finished_at is not None
        assert run.error.startswith("The run was still marked running 60 minutes after it started")
        [(alerted, error), *_] = [c.args for c in alert.call_args_list]
        assert alerted == run and isinstance(error, RunLostError)

    def it_alerts_once_per_job_naming_its_newest_lost_run():
        _run("refresh_class_posts", started_minutes_ago=300)
        newest = _run("refresh_class_posts", started_minutes_ago=200)

        with patch("core.scheduled_jobs.alert_webmasters") as alert:
            call_command("check_task_queue")

        assert [c.args[0] for c in alert.call_args_list] == [newest]
        assert not ScheduledTaskRun.objects.filter(status=ScheduledTaskRun.Status.RUNNING).exists()

    def it_leaves_a_run_within_its_timeout_running():
        run = _run("refresh_class_posts", started_minutes_ago=30)

        with patch("core.scheduled_jobs.alert_webmasters") as alert:
            call_command("check_task_queue")

        run.refresh_from_db()
        assert run.status == ScheduledTaskRun.Status.RUNNING
        alert.assert_not_called()

    def it_gives_a_job_the_registry_no_longer_knows_the_default_timeout():
        inside = _run("a_retired_job", started_minutes_ago=DEFAULT_RUN_TIMEOUT / timedelta(minutes=1) - 5)
        past = _run("another_retired_job", started_minutes_ago=DEFAULT_RUN_TIMEOUT / timedelta(minutes=1) + 5)

        with patch("core.scheduled_jobs.alert_webmasters"):
            assert fail_overdue_runs(timezone.now()) == ["another_retired_job"]

        inside.refresh_from_db(), past.refresh_from_db()
        assert (inside.status, past.status) == (ScheduledTaskRun.Status.RUNNING, ScheduledTaskRun.Status.FAILED)

    def it_honours_a_longer_timeout_a_job_declares(monkeypatch):
        import dataclasses

        from core import scheduled_jobs

        slow = dataclasses.replace(JOBS_BY_KEY["refresh_class_posts"], timeout=timedelta(hours=3))
        monkeypatch.setitem(scheduled_jobs.JOBS_BY_KEY, "refresh_class_posts", slow)
        run = _run("refresh_class_posts", started_minutes_ago=120)

        with patch("core.scheduled_jobs.alert_webmasters"):
            assert fail_overdue_runs(timezone.now()) == []

        run.refresh_from_db()
        assert run.status == ScheduledTaskRun.Status.RUNNING
