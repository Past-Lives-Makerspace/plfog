"""BDD specs for the run_scheduled_tasks dispatcher (task wiring + time-gating)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import respx
from django.core.management import call_command

from core.factories import ScheduledJobStateFactory, ScheduledTaskRunFactory
from core.models import ScheduledTaskRun

# The dispatcher now records each run through ``record_run`` (a ScheduledTaskRun row),
# so every dispatch touches the DB — even when ``call_command`` is mocked.
pytestmark = pytest.mark.django_db


def _boom_on_orientations(cmd, *args, **kwargs):
    """A ``call_command`` side effect that raises for ``auto_complete_orientations`` only."""
    if cmd == "auto_complete_orientations":
        raise RuntimeError("kaboom")


def _tasks_called(hour: int, side_effect=None, day: int = 1, minute: int = 0) -> list[str]:
    """Run the dispatcher at a fixed UTC time with ``call_command`` mocked; return the dispatched
    command names. Pass ``side_effect`` to make a wrapped command raise (failure-path tests).
    ``day`` picks the January 2026 date — 1 is a Thursday, 5 is a Monday (WEEKLY-gate tests).
    ``minute`` moves the tick within the hour (dedup-at-a-mid-hour-tick tests)."""
    with (
        patch("core.management.commands.run_scheduled_tasks.call_command", side_effect=side_effect) as cc,
        patch(
            "core.management.commands.run_scheduled_tasks.timezone.now",
            return_value=datetime(2026, 1, day, hour, minute, tzinfo=UTC),
        ),
    ):
        call_command("run_scheduled_tasks")
    return [c.args[0] for c in cc.call_args_list]


def describe_run_scheduled_tasks():
    def it_runs_nothing_while_a_deploy_has_migrations_unapplied(capsys):
        # New code meeting the old schema fails every job that reads a new column (2026-12-09).
        with (
            patch(
                "core.management.commands.run_scheduled_tasks.skip_for_unapplied_migrations",
                return_value="Skipped: 1 migration(s) not applied yet (core.9999_new)",
            ),
            patch("core.management.commands.run_scheduled_tasks.call_command") as cc,
        ):
            call_command("run_scheduled_tasks")
        assert not cc.called
        assert not ScheduledTaskRun.objects.exists()
        assert "core.9999_new" in capsys.readouterr().out

    def it_auto_completes_orientations_every_tick():
        called = _tasks_called(hour=9)
        assert "auto_complete_orientations" in called
        assert "generate_orientation_slots" not in called

    def it_generates_slots_at_1300_utc():
        called = _tasks_called(hour=13)
        assert "generate_orientation_slots" in called
        assert "sync_all_sources" in called

    def it_takes_the_cycle_snapshot_on_the_1st_at_1300_utc_only():
        assert "take_cycle_snapshot" in _tasks_called(hour=13, day=1)
        assert "take_cycle_snapshot" not in _tasks_called(hour=9, day=1)
        assert "take_cycle_snapshot" not in _tasks_called(hour=13, day=2)

    def it_sends_the_daily_reminders_at_1300_utc_only():
        assert "send_daily_reminders" in _tasks_called(hour=13, day=2)
        assert "send_daily_reminders" not in _tasks_called(hour=9, day=2)

    def it_retries_calendar_pushes_every_tick():
        # Self-gating (no-op when Google sync is off), so it slots into the always-run tuple.
        called = _tasks_called(hour=9)
        assert "retry_calendar_pushes" in called

    def it_publishes_due_events_every_tick():
        # Idempotent (state-guarded), so the deferred-publish promotion runs every tick.
        called = _tasks_called(hour=9)
        assert "publish_due_events" in called

    def it_sends_event_happening_now_pings_every_tick():
        # Idempotent (per-(event, date) period dedupe), and a ping cannot go early, so it runs every tick.
        called = _tasks_called(hour=9)
        assert "send_event_reminders" in called

    def it_syncs_discord_guild_roles_every_tick():
        # Idempotent + no-op when unconfigured, so the reaction reconcile runs every tick.
        called = _tasks_called(hour=9)
        assert "sync_discord_guild_roles" in called

    def it_dispatches_bill_tabs_every_tick():
        # Decision 3: bill_tabs is wired into the always-run tuple (no --force) so
        # receipts + failed-charge retries run automatically. It self-gates inside
        # the command (advisory lock + _is_billing_time), so an always-run dispatch
        # is safe even outside the configured billing schedule.
        called = _tasks_called(hour=9)
        assert "bill_tabs" in called
        # And it must NOT be invoked with --force (the dispatcher relies on the
        # command's own schedule gate, never a forced run).
        with (
            patch("core.management.commands.run_scheduled_tasks.call_command") as cc,
            patch(
                "core.management.commands.run_scheduled_tasks.timezone.now",
                return_value=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
            ),
        ):
            call_command("run_scheduled_tasks")
        bill_calls = [c for c in cc.call_args_list if c.args[0] == "bill_tabs"]
        assert len(bill_calls) == 1
        assert "force" not in bill_calls[0].kwargs

    def it_skips_the_daily_jobs_outside_hour_13():
        called = _tasks_called(hour=9)
        assert "sync_all_sources" not in called
        assert "generate_orientation_slots" not in called

    def it_announces_calendar_events_every_tick():
        # Self-gating (no-op when calendar posts are off) + idempotent (stamps each
        # announced row), so the announcer slots into the always-run set.
        called = _tasks_called(hour=9)
        assert "announce_calendar_events" in called

    def it_announces_new_classes_every_tick():
        # Same shape as the calendar announcer: self-gating + stamp-idempotent.
        called = _tasks_called(hour=9)
        assert "announce_new_classes" in called

    def describe_weekly_cadence():
        def it_posts_the_weekly_digests_on_monday_at_1300_utc():
            called = _tasks_called(hour=13, day=5)  # Monday, Jan 5 2026
            assert "post_weekly_calendar_digest" in called
            assert "post_weekly_classes_digest" in called

        def it_skips_the_digests_on_monday_outside_hour_13():
            called = _tasks_called(hour=9, day=5)
            assert "post_weekly_calendar_digest" not in called
            assert "post_weekly_classes_digest" not in called

        def it_skips_the_digests_at_1300_on_a_non_monday():
            called = _tasks_called(hour=13, day=1)  # Thursday, Jan 1 2026
            assert "post_weekly_calendar_digest" not in called
            assert "post_weekly_classes_digest" not in called
            assert "sync_all_sources" in called  # the DAILY jobs still run at 13:xx

    def it_never_dispatches_the_external_airtable_pull():
        assert "airtable_pull" not in _tasks_called(hour=13)

    def describe_when_a_job_is_paused():
        def it_skips_the_disabled_job_but_runs_the_rest():
            ScheduledJobStateFactory(task_key="publish_due_events", enabled=False)
            called = _tasks_called(hour=9)
            assert "publish_due_events" not in called
            assert "auto_complete_orientations" in called

        def it_records_no_run_for_the_disabled_job():
            ScheduledJobStateFactory(task_key="publish_due_events", enabled=False)
            _tasks_called(hour=9)
            assert not ScheduledTaskRun.objects.filter(task_key="publish_due_events").exists()

    def describe_run_recording():
        def it_records_a_scheduled_ok_run_per_dispatched_job():
            _tasks_called(hour=9)
            run = ScheduledTaskRun.objects.filter(task_key="auto_complete_orientations").latest("started_at")
            assert run.succeeded
            assert run.trigger == "scheduled"
            assert run.actor is None

    def describe_when_a_command_raises():
        def it_continues_to_later_jobs():
            called = _tasks_called(hour=9, side_effect=_boom_on_orientations)
            assert "log_finished_reservations" in called

        def it_records_the_failed_job_and_marks_the_rest_ok():
            _tasks_called(hour=9, side_effect=_boom_on_orientations)
            failed = ScheduledTaskRun.objects.filter(task_key="auto_complete_orientations").latest("started_at")
            ok = ScheduledTaskRun.objects.filter(task_key="log_finished_reservations").latest("started_at")
            assert failed.failed
            assert failed.error == "kaboom"
            assert ok.succeeded


def describe_bill_tabs_self_gates_when_dispatched():
    """End-to-end: a dispatcher-style (no --force) bill_tabs run no-ops outside
    billing time, even with a tab full of pending charges — the schedule gate
    inside the command is what protects against an unwanted charge."""

    def it_makes_no_charge_outside_billing_time(db, midday_now):
        from billing.models import BillingSettings, TabCharge
        from tests.billing.factories import (
            BillingSettingsFactory,
            TabEntryFactory,
            TabFactory,
        )

        # MONTHLY billing configured for day 15; "today" is not day 15 for most
        # of the month, so the command must no-op. Pin via charge_day_of_month to
        # a day that is guaranteed not to be today (today + offset, wrapped).
        today = midday_now.day
        not_today = (today % 28) + 1  # 1..28, never equal to `today`
        BillingSettingsFactory(
            charge_frequency=BillingSettings.ChargeFrequency.MONTHLY,
            charge_day_of_month=not_today,
        )
        from membership.models import Member

        tab = TabFactory(stripe_customer_id="cus_x", stripe_payment_method_id="pm_x")
        Member.objects.filter(pk=tab.member.pk).update(status=Member.Status.ACTIVE)
        TabEntryFactory(tab=tab)

        call_command("bill_tabs")  # no --force, as the dispatcher invokes it

        assert TabCharge.objects.count() == 0


def describe_window_deduplication():
    """DAILY/WEEKLY jobs run once per window, not once per 15-min tick inside the hour."""

    MONDAY_1300 = datetime(2026, 1, 5, 13, 0, tzinfo=UTC)  # day=5 is a Monday
    THURSDAY_1300 = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)  # day=1 is a Thursday

    def it_skips_a_weekly_job_that_already_succeeded_this_window():
        ScheduledTaskRunFactory(
            task_key="post_weekly_classes_digest",
            status=ScheduledTaskRun.Status.OK,
            started_at=MONDAY_1300 + timedelta(minutes=1),
        )
        assert "post_weekly_classes_digest" not in _tasks_called(hour=13, day=5)

    def it_dedupes_at_a_mid_hour_tick_against_the_top_of_the_hour():
        # The :45 tick must still see the :05 success and skip — the window boundary is the
        # top of the hour, not `now`, which is the whole point of the ``.replace(minute=0)``.
        ScheduledTaskRunFactory(
            task_key="post_weekly_classes_digest",
            status=ScheduledTaskRun.Status.OK,
            started_at=MONDAY_1300 + timedelta(minutes=5),
        )
        assert "post_weekly_classes_digest" not in _tasks_called(hour=13, day=5, minute=45)

    def it_skips_a_daily_job_that_already_succeeded_this_window():
        ScheduledTaskRunFactory(
            task_key="sync_all_sources",
            status=ScheduledTaskRun.Status.OK,
            started_at=THURSDAY_1300 + timedelta(minutes=2),
        )
        assert "sync_all_sources" not in _tasks_called(hour=13, day=1)

    def it_still_runs_a_weekly_job_after_only_a_failed_run_this_window():
        # A FAILED run must not block a retry — this is what let the calendar digest
        # recover on a later tick once its Discord permission was fixed.
        ScheduledTaskRunFactory(
            task_key="post_weekly_classes_digest",
            status=ScheduledTaskRun.Status.FAILED,
            started_at=MONDAY_1300 + timedelta(minutes=1),
        )
        assert "post_weekly_classes_digest" in _tasks_called(hour=13, day=5)

    def it_still_runs_a_weekly_job_whose_only_success_was_a_prior_window():
        ScheduledTaskRunFactory(
            task_key="post_weekly_classes_digest",
            status=ScheduledTaskRun.Status.OK,
            started_at=MONDAY_1300 - timedelta(minutes=5),  # before the top of this hour
        )
        assert "post_weekly_classes_digest" in _tasks_called(hour=13, day=5)

    def it_does_not_dedupe_always_jobs():
        # ALWAYS jobs must run every tick even with a success logged this hour.
        ScheduledTaskRunFactory(
            task_key="auto_complete_orientations",
            status=ScheduledTaskRun.Status.OK,
            started_at=datetime(2026, 1, 1, 9, 1, tzinfo=UTC),
        )
        assert "auto_complete_orientations" in _tasks_called(hour=9, day=1)


def describe_a_job_that_killed_the_last_tick():
    """A job left RUNNING earlier in the hour took the process down with it, so it goes last this time (#1865)."""

    THURSDAY_1300 = datetime(2026, 1, 1, 13, 0, tzinfo=UTC)

    def _unfinished(key: str, minute: int = 1, **fields) -> None:
        fields.setdefault("started_at", THURSDAY_1300 + timedelta(minutes=minute))
        ScheduledTaskRunFactory(task_key=key, status=ScheduledTaskRun.Status.RUNNING, **fields)

    def _usual_order() -> list[str]:
        called = _tasks_called(hour=13)
        ScheduledTaskRun.objects.all().delete()
        return called

    def it_runs_after_every_other_job():
        usual = _usual_order()
        _unfinished("refresh_class_posts")
        called = _tasks_called(hour=13, minute=15)
        assert called == [key for key in usual if key != "refresh_class_posts"] + ["refresh_class_posts"]

    def it_gives_the_oldest_try_the_first_turn_when_two_never_finished():
        for key, minute in (("refresh_class_posts", 1), ("check_eventbrite_listings", 16), ("refresh_class_posts", 31)):
            _unfinished(key, minute)
        assert _tasks_called(hour=13, minute=45)[-2:] == ["check_eventbrite_listings", "refresh_class_posts"]

    @pytest.mark.parametrize(
        ("killer", "follower"),
        [
            ("retire_stale_orientor_hours", "generate_orientation_slots"),
            ("sync_all_sources", "check_needs_attention"),
        ],
    )
    def it_keeps_a_job_that_must_follow_it_behind_it(killer, follower):
        _unfinished(killer)
        assert _tasks_called(hour=13, minute=15)[-2:] == [killer, follower]

    def it_keeps_the_list_order_for_an_earlier_hour_a_run_now_or_a_run_that_ended():
        usual = _usual_order()
        _unfinished("refresh_class_posts", started_at=THURSDAY_1300 - timedelta(minutes=5))
        _unfinished("check_eventbrite_listings", trigger="manual")
        ScheduledTaskRunFactory(
            task_key="sync_discord_roles",
            status=ScheduledTaskRun.Status.FAILED,
            started_at=THURSDAY_1300 + timedelta(minutes=1),
        )
        assert _tasks_called(hour=13, minute=15) == usual


def describe_admin_chosen_frequency():
    def it_runs_the_removal_job_on_a_weekday_once_an_admin_picks_daily():
        ScheduledJobStateFactory(task_key="process_discord_removals", enabled=True, cadence="daily")
        assert "process_discord_removals" in _tasks_called(hour=13, day=1)

    def it_holds_the_removal_job_for_monday_at_its_own_weekly_schedule():
        ScheduledJobStateFactory(task_key="process_discord_removals", enabled=True, cadence="")
        assert "process_discord_removals" not in _tasks_called(hour=13, day=1)
        assert "process_discord_removals" in _tasks_called(hour=13, day=5)

    def it_ignores_a_pick_the_job_does_not_offer():
        ScheduledJobStateFactory(task_key="process_discord_removals", enabled=True, cadence="yearly")
        assert "process_discord_removals" not in _tasks_called(hour=9, day=1)
        assert "process_discord_removals" in _tasks_called(hour=13, day=5)

    def it_runs_an_always_on_job_at_the_admins_pick():
        ScheduledJobStateFactory(task_key="sync_discord_guild_roles", enabled=True, cadence="daily")
        assert "sync_discord_guild_roles" not in _tasks_called(hour=9, day=1)
        assert "sync_discord_guild_roles" in _tasks_called(hour=13, day=1)


def _called_at(moment: datetime) -> list[str]:
    """Run the dispatcher at ``moment`` (any timezone-aware time) with ``call_command`` mocked."""
    with (
        patch("core.management.commands.run_scheduled_tasks.call_command") as cc,
        patch("core.management.commands.run_scheduled_tasks.timezone.now", return_value=moment),
    ):
        call_command("run_scheduled_tasks")
    return [c.args[0] for c in cc.call_args_list]


def _boom_on(key: str):
    """A ``call_command`` side effect that raises for ``key`` only."""

    def run(cmd: str, *args, **kwargs) -> None:
        if cmd == key:
            raise RuntimeError("down")

    return run


def _ran(key: str, at: datetime, status: str = ScheduledTaskRun.Status.OK) -> None:
    ScheduledTaskRunFactory(task_key=key, status=status, started_at=at)


def describe_hourly_frequency():
    KEY = "sync_discord_guild_roles"
    TEN = datetime(2026, 1, 7, 10, 0, tzinfo=UTC)

    @pytest.fixture(autouse=True)
    def _hourly():
        ScheduledJobStateFactory(task_key=KEY, enabled=True, cadence="hourly")

    def it_runs_at_the_first_tick_of_any_hour():
        assert KEY in _called_at(TEN + timedelta(minutes=0))

    def it_runs_once_per_hour():
        _ran(KEY, TEN + timedelta(minutes=1))
        assert KEY not in _called_at(TEN + timedelta(minutes=45))
        assert KEY in _called_at(TEN + timedelta(hours=1))

    def it_retries_in_the_hour_after_a_failed_run():
        _ran(KEY, TEN + timedelta(minutes=1), ScheduledTaskRun.Status.FAILED)
        assert KEY in _called_at(TEN + timedelta(minutes=15))

    def it_alerts_a_failed_hourly_run_at_once():
        with (
            patch(
                "core.management.commands.run_scheduled_tasks.call_command",
                side_effect=_boom_on(KEY),
            ),
            patch("core.management.commands.run_scheduled_tasks.timezone.now", return_value=TEN),
            patch("core.scheduled_jobs.alert_webmasters") as alert,
        ):
            call_command("run_scheduled_tasks")
        assert [c.args[0].task_key for c in alert.call_args_list] == [KEY]

    def it_runs_in_each_utc_hour_of_the_fall_back_night():
        # 2026-11-01: Pacific 1 AM happens twice, at 08:00 and 09:00 UTC. The window is the UTC
        # hour, so each runs once, and neither blocks the other.
        first = datetime(2026, 11, 1, 8, 5, tzinfo=UTC)
        assert KEY in _called_at(first)
        _ran(KEY, first)
        assert KEY not in _called_at(first + timedelta(minutes=30))
        assert KEY in _called_at(datetime(2026, 11, 1, 9, 5, tzinfo=UTC))


def describe_monthly_frequency():
    KEY = "sync_all_sources"
    FIRST = datetime(2026, 2, 1, 13, 0, tzinfo=UTC)

    @pytest.fixture(autouse=True)
    def _monthly():
        ScheduledJobStateFactory(task_key=KEY, enabled=True, cadence="monthly")

    def it_runs_on_the_1st_at_1300_utc():
        assert KEY in _called_at(FIRST)

    def it_skips_every_other_day_and_hour():
        assert KEY not in _called_at(FIRST + timedelta(days=1))  # the 2nd, 13:00
        assert KEY not in _called_at(FIRST - timedelta(hours=1))  # the 1st, 12:00
        assert KEY not in _called_at(FIRST + timedelta(hours=1))  # the 1st, 14:00

    def it_reads_the_1st_in_utc_not_pacific():
        # 13:00 UTC on Jan 31 is 5 AM Pacific Jan 31; 13:00 UTC Feb 1 is 5 AM Pacific Feb 1.
        assert KEY not in _called_at(FIRST - timedelta(days=1))
        # A Pacific timestamp for the 1st at 5 AM is the same window.
        from zoneinfo import ZoneInfo

        assert KEY in _called_at(datetime(2026, 2, 1, 5, 30, tzinfo=ZoneInfo("America/Los_Angeles")).astimezone(UTC))

    def it_runs_once_per_window():
        _ran(KEY, FIRST + timedelta(minutes=2))
        assert KEY not in _called_at(FIRST + timedelta(minutes=45))

    def it_retries_in_the_window_after_a_failed_run():
        _ran(KEY, FIRST + timedelta(minutes=2), ScheduledTaskRun.Status.FAILED)
        assert KEY in _called_at(FIRST + timedelta(minutes=15))

    def it_holds_a_failed_run_alert_for_the_hour_after_the_window():
        with (
            patch(
                "core.management.commands.run_scheduled_tasks.call_command",
                side_effect=_boom_on(KEY),
            ),
            patch("core.management.commands.run_scheduled_tasks.timezone.now", return_value=FIRST),
            patch("core.scheduled_jobs.alert_webmasters") as alert,
        ):
            call_command("run_scheduled_tasks")
        assert alert.call_args_list == []
        with patch("core.scheduled_jobs.alert_webmasters") as alert:
            _called_at(FIRST + timedelta(hours=1))
        assert [c.args[0].task_key for c in alert.call_args_list] == [KEY]

    def it_does_not_alert_after_the_window_on_another_day():
        _ran(KEY, FIRST + timedelta(days=1), ScheduledTaskRun.Status.FAILED)
        with patch("core.scheduled_jobs.alert_webmasters") as alert:
            _called_at(FIRST + timedelta(days=1, hours=1))
        assert alert.call_args_list == []


def describe_healthchecks_reporting():
    """Each tick reports to its Healthchecks check; a caught job failure still reports as failed."""

    ping_url = "https://hc.example.test/ping/00000000-0000-0000-0000-000000000000"

    @pytest.fixture()
    def hc(settings):
        settings.HEALTHCHECKS_PING_URL = ping_url
        with respx.mock(assert_all_called=False) as router:
            router.post(ping_url).respond(200)
            router.post(f"{ping_url}/start").respond(200)
            router.post(f"{ping_url}/fail").respond(200)
            yield router

    def _last_ping(router: respx.MockRouter) -> tuple[str, str]:
        request = router.calls.last.request
        return str(request.url), request.content.decode()

    def it_pings_success_naming_the_jobs_that_ran(hc):
        _tasks_called(hour=9)
        url, body = _last_ping(hc)
        assert url == ping_url
        assert "ok auto_complete_orientations" in body.splitlines()
        assert str(hc.calls[0].request.url) == f"{ping_url}/start"

    def it_pings_fail_when_a_job_raised_although_the_command_returns(hc):
        _tasks_called(hour=9, side_effect=_boom_on_orientations)
        url, body = _last_ping(hc)
        assert url == f"{ping_url}/fail"
        assert "FAILED: auto_complete_orientations" in body
        assert "RuntimeError: kaboom" in body
        assert "ok log_finished_reservations" in body.splitlines()
