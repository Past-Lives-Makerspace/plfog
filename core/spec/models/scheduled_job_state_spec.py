"""Specs for the ScheduledJobState model + manager (per-job ON/OFF; no row means the job default)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from core.factories import QueuedDiscordMessageFactory, ScheduledJobStateFactory
from core.models import DISCORD_PINGS_JOB, DiscordChannelCursor, QueuedDiscordMessage, ScheduledJobState
from core.scheduled_jobs import SCHEDULED_JOBS

pytestmark = pytest.mark.django_db

RESUMED_AT = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
# RESUMED_AT as a Discord snowflake: milliseconds since the Discord epoch, shifted left 22 bits.
RESUMED_AT_SNOWFLAKE = str((int(RESUMED_AT.timestamp() * 1000) - 1420070400000) << 22)


def _cursors() -> dict[str, str]:
    return dict(DiscordChannelCursor.objects.values_list("channel_id", "last_message_id"))


def _read_to_50() -> None:
    DiscordChannelCursor.objects.create(channel_id="10", last_message_id="50")
    DiscordChannelCursor.objects.create(channel_id="11", last_message_id="0")


def describe_ScheduledJobStateManager():
    def describe_is_enabled():
        def it_defaults_to_true_when_no_row_exists():
            assert ScheduledJobState.objects.is_enabled("send_class_reminders") is True

        def it_returns_the_stored_value_when_a_row_exists():
            ScheduledJobStateFactory(task_key="send_class_reminders", enabled=False)
            assert ScheduledJobState.objects.is_enabled("send_class_reminders") is False

        def it_falls_back_to_the_registry_default_when_no_row_exists_for_a_default_off_job():
            # welcome_new_members declares default_enabled=False, so absence of a row means OFF.
            assert ScheduledJobState.objects.is_enabled("welcome_new_members") is False

        def it_defaults_on_for_a_key_not_in_the_registry():
            assert ScheduledJobState.objects.is_enabled("not_a_real_job") is True

    def describe_set_enabled():
        def it_creates_a_row_and_records_who_flipped_it(django_user_model):
            user = django_user_model.objects.create(username="admin")
            ScheduledJobState.objects.set_enabled("bill_tabs", False, user=user)
            row = ScheduledJobState.objects.get(task_key="bill_tabs")
            assert row.enabled is False
            assert row.updated_by == user

        def it_updates_an_existing_row():
            ScheduledJobStateFactory(task_key="bill_tabs", enabled=True)
            ScheduledJobState.objects.set_enabled("bill_tabs", False)
            assert ScheduledJobState.objects.get(task_key="bill_tabs").enabled is False

        def it_drops_a_user_without_a_pk():
            from django.contrib.auth.models import AnonymousUser

            ScheduledJobState.objects.set_enabled("bill_tabs", True, user=AnonymousUser())
            assert ScheduledJobState.objects.get(task_key="bill_tabs").updated_by is None

    def describe_sync_registry():
        def it_creates_a_row_for_every_registry_job():
            ScheduledJobState.objects.sync_registry()
            keys = set(ScheduledJobState.objects.values_list("task_key", flat=True))
            assert keys == {job.key for job in SCHEDULED_JOBS}

        def it_is_idempotent():
            ScheduledJobState.objects.sync_registry()
            ScheduledJobState.objects.sync_registry()
            assert ScheduledJobState.objects.count() == len(SCHEDULED_JOBS)

        def it_preserves_an_existing_disabled_state():
            ScheduledJobStateFactory(task_key="send_class_reminders", enabled=False)
            ScheduledJobState.objects.sync_registry()
            assert ScheduledJobState.objects.get(task_key="send_class_reminders").enabled is False

        def it_keeps_rows_for_unknown_keys():
            ScheduledJobStateFactory(task_key="retired_job", enabled=False)
            ScheduledJobState.objects.sync_registry()
            assert ScheduledJobState.objects.filter(task_key="retired_job").exists()

        def it_seeds_a_default_off_job_disabled():
            ScheduledJobState.objects.sync_registry()
            assert ScheduledJobState.objects.get(task_key="welcome_new_members").enabled is False

        def it_seeds_a_default_on_job_enabled():
            ScheduledJobState.objects.sync_registry()
            assert ScheduledJobState.objects.get(task_key="send_class_reminders").enabled is True


def describe_ScheduledJobState():
    def describe_str():
        def it_shows_enabled_state():
            row = ScheduledJobStateFactory(task_key="bill_tabs", enabled=True)
            assert str(row) == "bill_tabs (enabled)"

        def it_shows_disabled_state():
            row = ScheduledJobStateFactory(task_key="bill_tabs", enabled=False)
            assert str(row) == "bill_tabs (disabled)"


def describe_turning_discord_pings_back_on():
    """#1426: turning queue_discord_pings on skips every ping posted while it was off."""

    def it_moves_every_channel_cursor_to_the_moment_it_was_turned_on():
        ScheduledJobStateFactory(task_key=DISCORD_PINGS_JOB, enabled=False)
        _read_to_50()

        with patch("django.utils.timezone.now", return_value=RESUMED_AT):
            ScheduledJobState.objects.set_enabled(DISCORD_PINGS_JOB, True)

        assert ScheduledJobState.objects.is_enabled(DISCORD_PINGS_JOB) is True
        assert _cursors() == {"10": RESUMED_AT_SNOWFLAKE, "11": RESUMED_AT_SNOWFLAKE}

    def it_leaves_the_cursors_when_it_was_already_on():
        ScheduledJobStateFactory(task_key=DISCORD_PINGS_JOB, enabled=True)
        _read_to_50()

        ScheduledJobState.objects.set_enabled(DISCORD_PINGS_JOB, True)

        assert _cursors() == {"10": "50", "11": "0"}

    def it_leaves_the_cursors_when_its_first_row_is_on_as_the_job_already_was():
        _read_to_50()

        ScheduledJobState.objects.sync_registry()

        assert ScheduledJobState.objects.get(task_key=DISCORD_PINGS_JOB).enabled is True
        assert _cursors() == {"10": "50", "11": "0"}

    def it_leaves_the_cursors_and_what_waits_when_it_is_turned_off():
        _read_to_50()
        waiting = QueuedDiscordMessageFactory()

        ScheduledJobState.objects.set_enabled(DISCORD_PINGS_JOB, False)

        assert _cursors() == {"10": "50", "11": "0"}
        waiting.refresh_from_db()
        assert waiting.state == QueuedDiscordMessage.State.WAITING

    def it_leaves_what_already_waits_when_it_is_turned_back_on():
        ScheduledJobStateFactory(task_key=DISCORD_PINGS_JOB, enabled=False)
        waiting = QueuedDiscordMessageFactory()

        ScheduledJobState.objects.set_enabled(DISCORD_PINGS_JOB, True)

        waiting.refresh_from_db()
        assert waiting.state == QueuedDiscordMessage.State.WAITING

    def it_leaves_the_cursors_when_another_job_is_turned_on():
        ScheduledJobStateFactory(task_key="bill_tabs", enabled=False)
        _read_to_50()

        ScheduledJobState.objects.set_enabled("bill_tabs", True)

        assert _cursors() == {"10": "50", "11": "0"}


def describe_DiscordChannelCursor_skip_to():
    def it_moves_every_cursor_to_the_snowflake_for_that_moment_and_counts_them():
        _read_to_50()

        assert DiscordChannelCursor.skip_to(RESUMED_AT) == 2

        assert _cursors() == {"10": RESUMED_AT_SNOWFLAKE, "11": RESUMED_AT_SNOWFLAKE}

    def it_lands_between_a_message_posted_before_the_moment_and_one_after():
        DiscordChannelCursor.objects.create(channel_id="10", last_message_id="50")
        DiscordChannelCursor.skip_to(RESUMED_AT)
        before = (int(RESUMED_AT.timestamp() * 1000) - 1 - 1420070400000) << 22
        after = (int(RESUMED_AT.timestamp() * 1000) + 1 - 1420070400000) << 22

        assert before < int(DiscordChannelCursor.objects.get().last_message_id) < after

    def it_counts_whole_milliseconds_without_a_float():
        moment = datetime(2026, 12, 3, 18, 0, 0, 999_999, tzinfo=UTC)
        DiscordChannelCursor.objects.create(channel_id="10", last_message_id="50")

        DiscordChannelCursor.skip_to(moment)

        stored = int(DiscordChannelCursor.objects.get().last_message_id)
        # 18:00:00.999999 on 2026-12-03 is 376250400999 whole milliseconds after the Discord epoch.
        assert stored >> 22 == 376250400999
        assert stored & ((1 << 22) - 1) == 0
