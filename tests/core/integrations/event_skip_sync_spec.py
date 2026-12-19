"""BDD specs for how a skipped date reaches Google and Discord (#1760). All mocked: nothing reaches either.

Google takes an ``EXDATE`` beside the ``RRULE``. Discord cannot except a date from a native rule,
so a series with a skipped date still ahead takes the single next date fallback, and goes back to
a native rule, without PATCHing its completed single event, once no skipped date is ahead.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from core.integrations import discord_events as de
from core.integrations.google_calendar import _build_event_body
from core.models import SiteConfiguration
from membership.models import CommunityEvent, CommunityEventSkip
from tests.membership.factories import CommunityEventFactory

pytestmark = pytest.mark.django_db

SERVER_ID = "server123"
_State = CommunityEvent.SyncState


def _enable_config() -> None:
    config = SiteConfiguration.load()
    config.discord_events_sync_enabled = True
    config.discord_server_id = SERVER_ID
    config.save(update_fields=["discord_events_sync_enabled", "discord_server_id"])


def _fake_client(**methods: MagicMock) -> MagicMock:
    client = MagicMock(spec=de.DiscordScheduledEventsClient)
    client.enabled = True
    client.server_id = SERVER_ID
    client.insert_event = methods.get("insert_event", MagicMock(return_value={"id": "new1"}))
    client.update_event = methods.get("update_event", MagicMock(return_value={"id": "new1"}))
    client.delete_event = methods.get("delete_event", MagicMock(return_value=None))
    return client


def _weekly(**fields: object) -> CommunityEvent:
    """A weekly 10 AM series that began three weeks ago, so its next dates are all ahead of now."""
    start = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0) - timedelta(days=20)
    return CommunityEventFactory(
        recurrence=CommunityEvent.Recurrence.WEEKLY, starts_at=start, ends_at=start + timedelta(hours=2), **fields
    )


def _next_dates(event: CommunityEvent, count: int) -> list[datetime]:
    today = timezone.localdate()
    return [start for start in event.occurrences_in(today, today + timedelta(days=60)) if start > timezone.now()][
        :count
    ]


def _skip_next(event: CommunityEvent) -> datetime:
    """Skip the series' next date; returns it."""
    skipped = _next_dates(event, 1)[0]
    CommunityEventSkip.objects.create(event=event, date=timezone.localdate(skipped))
    event._forget_skips()
    return skipped


def _push(event: CommunityEvent, client: MagicMock) -> None:
    with patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=client):
        de.push_community_event(event)


def describe_the_google_body():
    def it_sends_an_exdate_beside_the_rrule_for_each_skipped_date():
        start = timezone.make_aware(datetime(2026, 9, 30, 18, 0))
        event = CommunityEventFactory(
            recurrence=CommunityEvent.Recurrence.MONTHLY, starts_at=start, ends_at=start + timedelta(hours=2)
        )
        CommunityEventSkip.objects.create(event=event, date=start.date().replace(month=12, day=30))
        assert _build_event_body(event, actor=None)["recurrence"] == [
            "RRULE:FREQ=MONTHLY;BYDAY=-1WE",
            "EXDATE;TZID=America/Los_Angeles:20261230T180000",
        ]

    def it_sends_the_rrule_alone_without_a_skip():
        event = _weekly()
        assert len(_build_event_body(event, actor=None)["recurrence"]) == 1


def describe_pushes_as_native_series():
    def it_is_false_while_a_skipped_date_is_ahead():
        event = _weekly()
        assert de.pushes_as_native_series(event) is True
        _skip_next(event)
        assert de.pushes_as_native_series(event) is False

    def it_is_true_again_once_every_skipped_date_has_passed():
        event = _weekly()
        CommunityEventSkip.objects.create(event=event, date=timezone.localdate() - timedelta(days=7))
        assert de.pushes_as_native_series(event) is True


def describe_the_switch_to_the_fallback():
    def it_retires_the_native_series_and_pushes_the_next_real_date():
        _enable_config()
        event = _weekly(discord_event_id="series1", discord_sync_state=_State.SYNCED)
        skipped = _skip_next(event)
        client = _fake_client(insert_event=MagicMock(return_value={"id": "single1"}))
        _push(event, client)
        client.delete_event.assert_called_once_with(SERVER_ID, "series1")
        body = client.insert_event.call_args.args[1]
        assert "recurrence_rule" not in body
        assert event.discord_pushed_occurrence == skipped + timedelta(days=7)
        assert event.discord_event_id == "single1"


def describe_the_way_back_to_a_native_rule():
    def it_deletes_a_single_date_still_to_come_and_creates_a_fresh_series():
        _enable_config()
        event = _weekly(
            discord_event_id="single1",
            discord_sync_state=_State.SYNCED,
            discord_pushed_occurrence=timezone.now() + timedelta(days=3),
        )
        client = _fake_client(insert_event=MagicMock(return_value={"id": "series2"}))
        _push(event, client)
        client.delete_event.assert_called_once_with(SERVER_ID, "single1")
        client.update_event.assert_not_called()
        assert "recurrence_rule" in client.insert_event.call_args.args[1]
        assert (event.discord_event_id, event.discord_pushed_occurrence) == ("series2", None)
        assert event.discord_sync_state == _State.SYNCED

    def it_drops_the_id_of_a_single_date_that_has_passed_without_deleting_it():
        _enable_config()
        event = _weekly(
            discord_event_id="single1",
            discord_sync_state=_State.SYNCED,
            discord_pushed_occurrence=timezone.now() - timedelta(days=1),
        )
        client = _fake_client(insert_event=MagicMock(return_value={"id": "series2"}))
        _push(event, client)
        client.delete_event.assert_not_called()
        client.update_event.assert_not_called()
        assert "recurrence_rule" in client.insert_event.call_args.args[1]
        assert event.discord_event_id == "series2"

    def it_treats_a_single_date_already_gone_as_deleted():
        _enable_config()
        event = _weekly(
            discord_event_id="single1",
            discord_sync_state=_State.SYNCED,
            discord_pushed_occurrence=timezone.now() + timedelta(days=3),
        )
        client = _fake_client(delete_event=MagicMock(side_effect=de.DiscordEventsError("Discord API 404: gone")))
        _push(event, client)
        client.insert_event.assert_called_once()
        assert event.discord_sync_state == _State.SYNCED

    def it_keeps_the_single_date_and_fails_when_its_delete_fails():
        _enable_config()
        event = _weekly(
            discord_event_id="single1",
            discord_sync_state=_State.SYNCED,
            discord_pushed_occurrence=timezone.now() + timedelta(days=3),
        )
        client = _fake_client(delete_event=MagicMock(side_effect=de.DiscordEventsError("Discord API 500: down")))
        _push(event, client)
        client.insert_event.assert_not_called()
        assert event.discord_event_id == "single1"
        assert event.discord_sync_state == _State.FAILED
        assert event.discord_sync_error.startswith("Old single date single1")

    def it_goes_back_when_the_skipped_date_is_restored():
        _enable_config()
        event = _weekly(discord_event_id="series1", discord_sync_state=_State.SYNCED)
        skipped = _skip_next(event)
        _push(event, _fake_client(insert_event=MagicMock(return_value={"id": "single1"})))
        assert event.discord_pushed_occurrence is not None
        event.save()
        client = _fake_client(insert_event=MagicMock(return_value={"id": "series2"}))
        with patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=client):
            event.restore_date(timezone.localdate(skipped), by=None)
        client.delete_event.assert_called_once_with(SERVER_ID, "single1")
        assert "recurrence_rule" in client.insert_event.call_args.args[1]
        event.refresh_from_db()
        assert (event.discord_event_id, event.discord_pushed_occurrence) == ("series2", None)


def describe_the_retry_cron():
    def it_returns_a_fallback_series_to_a_rule_once_its_skipped_date_has_passed():
        _enable_config()
        back = _weekly(
            discord_event_id="single1",
            discord_sync_state=_State.SYNCED,
            discord_pushed_occurrence=timezone.now() + timedelta(days=3),
        )
        CommunityEventSkip.objects.create(event=back, date=timezone.localdate() - timedelta(days=4))
        still_skipping = _weekly(
            discord_event_id="single2",
            discord_sync_state=_State.SYNCED,
            discord_pushed_occurrence=timezone.now() + timedelta(days=3),
        )
        _skip_next(still_skipping)
        pushed: list[int] = []
        with (
            patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=_fake_client()),
            patch.object(CommunityEvent, "push_to_discord", lambda self: pushed.append(self.pk)),
        ):
            call_command("retry_discord_event_pushes")
        assert pushed == [back.pk]
