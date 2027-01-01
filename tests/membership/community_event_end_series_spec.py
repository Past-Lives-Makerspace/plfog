"""BDD specs for ending a repeating event on Delete (#1781): a started series keeps its row, its past
dates and their RSVPs and stops yesterday on every surface; anything else is removed as before."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from core.events.scheduling import daily_batch
from core.integrations import discord_events as de
from core.integrations.discord_events import DiscordEventsConfig, DiscordEventsError
from core.integrations.google_calendar import _build_event_body
from hub.calendar_entries import community_event_entries
from membership.events import event_happening_now_occurrences, event_reminder_occurrences
from membership.models import CommunityEvent, CommunityEventSkip, EventRSVP
from tests.membership.factories import CommunityEventFactory, EventRSVPFactory

pytestmark = pytest.mark.django_db

WEEKLY = CommunityEvent.Recurrence.WEEKLY
Sync = CommunityEvent.SyncState

#: Saturday, December 19, 2026: Delete today ends a series on Friday the 18th.
NOW = timezone.make_aware(datetime(2026, 12, 19, 9, 0))
YESTERDAY = date(2026, 12, 18)


def _at(y: int, m: int, d: int, hour: int = 18) -> datetime:
    return timezone.make_aware(datetime(y, m, d, hour, 0))


def _work_party(**fields: object) -> CommunityEvent:
    """A weekly Wednesday series that began on November 4, 2026."""
    start = _at(2026, 11, 4)
    return CommunityEventFactory(recurrence=WEEKLY, starts_at=start, ends_at=start + timedelta(hours=2), **fields)


def _ended(**fields: object) -> CommunityEvent:
    return _work_party(series_ends_on=YESTERDAY, **fields)


def _dates(event: CommunityEvent, frm: date, to: date) -> list[date]:
    return [timezone.localdate(start) for start in CommunityEvent.objects.get(pk=event.pk).occurrences_in(frm, to)]


def _clock(when: datetime = NOW):  # noqa: ANN202 - a patch context manager
    return patch("django.utils.timezone.now", return_value=when)


def describe_occurrences_in():
    def it_stops_on_the_end_date_and_keeps_every_date_before_it():
        assert _dates(_ended(), date(2026, 11, 1), date(2027, 1, 31)) == [
            date(2026, 11, 4),
            date(2026, 11, 11),
            date(2026, 11, 18),
            date(2026, 11, 25),
            date(2026, 12, 2),
            date(2026, 12, 9),
            date(2026, 12, 16),
        ]

    def it_has_nothing_in_a_window_after_the_end_date():
        assert _dates(_ended(), date(2026, 12, 19), date(2027, 12, 31)) == []

    def it_keeps_going_with_no_end_date():
        assert _dates(_work_party(), date(2026, 12, 19), date(2026, 12, 31)) == [date(2026, 12, 23), date(2026, 12, 30)]


def describe_ical_rrule():
    def it_closes_with_until_at_the_end_of_the_local_day_in_utc():
        # Midnight ending December 18 in Portland (UTC-8) is 07:59:59 UTC on the 19th.
        assert _ended().ical_rrule() == "FREQ=WEEKLY;BYDAY=WE;UNTIL=20261219T075959Z"

    def it_has_no_until_without_an_end_date():
        assert _work_party().ical_rrule() == "FREQ=WEEKLY;BYDAY=WE"

    def it_reaches_the_ics_and_the_google_body():
        event = _ended()
        assert "RRULE:FREQ=WEEKLY;BYDAY=WE;UNTIL=20261219T075959Z" in event.ics_vevent_lines(event.starts_at)
        assert (
            _build_event_body(event, actor=None)["recurrence"][0] == "RRULE:FREQ=WEEKLY;BYDAY=WE;UNTIL=20261219T075959Z"
        )


def describe_has_ended():
    def it_is_true_once_the_end_date_has_passed():
        with _clock():
            assert _ended().has_ended
            assert _ended().status_label == "Past"
            assert _ended().rsvps_closed

    def it_is_false_while_the_end_date_is_today_or_ahead():
        with _clock():
            assert not _work_party(series_ends_on=date(2026, 12, 19)).has_ended

    def it_is_false_without_an_end_date():
        with _clock():
            assert not _work_party().has_ended


def describe_the_upcoming_and_past_split():
    def it_lists_an_ended_series_with_the_past():
        with _clock():
            ended, running = _ended(), _work_party()
            assert set(CommunityEvent.objects.upcoming()) == {running}
            assert set(CommunityEvent.objects.past()) == {ended}

    def it_keeps_a_series_ending_today_upcoming():
        with _clock():
            event = _work_party(series_ends_on=date(2026, 12, 19))
            assert event in CommunityEvent.objects.upcoming()
            assert event not in CommunityEvent.objects.past()

    def it_stops_retrying_pushes_a_week_after_the_end_date():
        with _clock():
            recent = _ended(sync_state=Sync.FAILED)
            long_over = _work_party(series_ends_on=date(2026, 12, 1), sync_state=Sync.FAILED)
            assert set(CommunityEvent.objects.needs_push()) == {recent}
            assert long_over not in CommunityEvent.objects.needs_push()


def describe_delete_ends_series():
    def it_is_true_for_a_series_that_started_before_today():
        with _clock():
            assert _work_party().delete_ends_series

    def it_is_false_for_a_series_not_yet_started_a_one_off_and_an_ended_series():
        with _clock():
            starts_today = CommunityEventFactory(recurrence=WEEKLY, starts_at=_at(2026, 12, 19))
            one_off = CommunityEventFactory(starts_at=_at(2026, 11, 4))
            assert not starts_today.delete_ends_series
            assert not one_off.delete_ends_series
            assert not _ended().delete_ends_series


def describe_delete_or_end():
    def it_ends_a_started_series_yesterday_and_keeps_the_row_and_its_rsvps():
        event = _work_party()
        rsvp = EventRSVPFactory(event=event)
        with (
            _clock(),
            patch.object(CommunityEvent, "push_to_google") as google,
            patch.object(CommunityEvent, "push_to_discord") as discord,
        ):
            assert event.delete_or_end() is True
        google.assert_called_once_with()
        discord.assert_called_once_with()
        event.refresh_from_db()
        assert event.series_ends_on == YESTERDAY
        assert EventRSVP.objects.filter(pk=rsvp.pk).exists()
        assert _dates(event, date(2026, 12, 1), date(2026, 12, 31)) == [
            date(2026, 12, 2),
            date(2026, 12, 9),
            date(2026, 12, 16),
        ]

    def it_ends_today_a_series_whose_first_date_began_this_morning_and_keeps_its_rsvp():
        start = _at(2026, 12, 19, 8)  # Saturday 8 AM; the clock reads 9 AM
        event = CommunityEventFactory(recurrence=WEEKLY, starts_at=start, ends_at=start + timedelta(hours=2))
        rsvp = EventRSVPFactory(event=event)
        with _clock(), patch.object(CommunityEvent, "push_to_google"), patch.object(CommunityEvent, "push_to_discord"):
            assert event.delete_ends_series
            assert event.delete_or_end() is True
        event.refresh_from_db()
        assert event.series_ends_on == date(2026, 12, 19)
        assert EventRSVP.objects.filter(pk=rsvp.pk).exists()
        assert _dates(event, date(2026, 12, 1), date(2027, 1, 31)) == [date(2026, 12, 19)]

    def it_removes_a_series_whose_every_date_so_far_is_skipped():
        start = _at(2026, 12, 19, 8)  # began this morning, but that date is skipped
        event = CommunityEventFactory(recurrence=WEEKLY, starts_at=start, ends_at=start + timedelta(hours=2))
        CommunityEventSkip.objects.create(event=event, date=date(2026, 12, 19))
        with (
            _clock(),
            patch.object(CommunityEvent, "remove_from_google"),
            patch.object(CommunityEvent, "remove_from_discord"),
        ):
            assert not event.delete_ends_series
            assert event.delete_or_end() is False
        assert not CommunityEvent.objects.filter(pk=event.pk).exists()

    @pytest.mark.parametrize(
        ("hour", "ends_on"),
        [(8, date(2026, 12, 19)), (18, YESTERDAY)],
        ids=["today's date already began", "today's date not yet begun"],
    )
    def it_ends_a_long_running_series_today_only_once_todays_date_began(hour, ends_on):
        start = _at(2026, 11, 7, hour)  # a Saturday series, so December 19 is one of its dates
        event = CommunityEventFactory(recurrence=WEEKLY, starts_at=start, ends_at=start + timedelta(hours=2))
        with _clock(), patch.object(CommunityEvent, "push_to_google"), patch.object(CommunityEvent, "push_to_discord"):
            assert event.delete_or_end() is True
        event.refresh_from_db()
        assert event.series_ends_on == ends_on

    def it_pushes_nothing_for_a_draft_series():
        event = _work_party(moderation_state=CommunityEvent.ModerationState.DRAFT)
        with (
            _clock(),
            patch.object(CommunityEvent, "push_to_google") as google,
            patch.object(CommunityEvent, "push_to_discord") as discord,
        ):
            assert event.delete_or_end() is True
        google.assert_not_called()
        discord.assert_not_called()

    @pytest.mark.parametrize(
        "make",
        [
            lambda: CommunityEventFactory(recurrence=WEEKLY, starts_at=_at(2026, 12, 23)),
            lambda: CommunityEventFactory(recurrence=WEEKLY, starts_at=_at(2026, 12, 19)),
            lambda: CommunityEventFactory(starts_at=_at(2026, 11, 4)),
            lambda: _ended(),
        ],
        ids=["never-started series", "first date later today", "one-off", "ended series"],
    )
    def it_removes_anything_else_from_google_discord_and_the_database(make):
        with _clock():
            event = make()
            with (
                patch.object(CommunityEvent, "remove_from_google") as google,
                patch.object(CommunityEvent, "remove_from_discord") as discord,
            ):
                assert event.delete_or_end() is False
        google.assert_called_once_with()
        discord.assert_called_once_with()
        assert not CommunityEvent.objects.filter(pk=event.pk).exists()


def describe_the_discord_push():
    def _client(error: Exception | None = None) -> MagicMock:
        client = MagicMock(enabled=True, server_id="srv")
        client.delete_event = MagicMock(side_effect=error)
        return client

    def it_removes_an_ended_series_and_never_recreates_it():
        event = _ended(discord_event_id="disc-1", discord_sync_state=Sync.SYNCED)
        client = _client()
        with _clock(), patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=client):
            event.push_to_discord()
        client.delete_event.assert_called_once_with("srv", "disc-1")
        client.insert_event.assert_not_called()
        event.refresh_from_db()
        assert (event.discord_event_id, event.discord_sync_state) == ("", Sync.IDLE)
        assert event.discord_sync_error == DiscordEventsConfig.SERIES_ENDED
        assert (event.discord_pushed_occurrence, event.discord_pushed_start) == (None, None)

    def it_keeps_the_id_and_fails_so_the_retry_tries_again():
        event = _ended(discord_event_id="disc-1", discord_sync_state=Sync.SYNCED)
        client = _client(DiscordEventsError("Discord API 500"))
        with _clock(), patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=client):
            event.push_to_discord()
        event.refresh_from_db()
        assert (event.discord_event_id, event.discord_sync_state) == ("disc-1", Sync.FAILED)

    def it_calls_nothing_when_an_ended_series_has_no_discord_copy():
        event = _ended()
        client = _client()
        with _clock(), patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=client):
            event.push_to_discord()
        client.delete_event.assert_not_called()
        event.refresh_from_db()
        assert event.discord_sync_state == Sync.IDLE


def describe_a_series_with_its_last_date_ahead():
    """An end that came with a series from Google (#1953), not one Delete set."""

    def _pushed(event: CommunityEvent) -> MagicMock:
        client = MagicMock(enabled=True, server_id="srv")
        client.insert_event = MagicMock(return_value={"id": "disc-new"})
        with _clock(), patch.object(de.DiscordScheduledEventsClient, "from_settings", return_value=client):
            event.push_to_discord()
        event.refresh_from_db()
        return client

    def it_goes_on_discord_as_its_next_date():
        event = _work_party(series_ends_on=date(2026, 12, 30))
        body = _pushed(event).insert_event.call_args.args[1]
        assert body["scheduled_start_time"] == _at(2026, 12, 23).isoformat()
        assert "recurrence_rule" not in body
        assert (event.discord_event_id, event.discord_pushed_occurrence) == ("disc-new", _at(2026, 12, 23))

    def it_leaves_its_last_date_on_discord_to_finish_by_itself():
        event = _ended(
            discord_event_id="disc-1", discord_sync_state=Sync.SYNCED, discord_pushed_occurrence=_at(2026, 12, 16)
        )
        _pushed(event).delete_event.assert_not_called()
        assert (event.discord_event_id, event.discord_sync_state) == ("", Sync.IDLE)

    def it_ends_now_on_delete_and_keeps_the_dates_that_happened():
        event = _work_party(series_ends_on=date(2026, 12, 30))
        with _clock(), patch.object(CommunityEvent, "push_to_google"), patch.object(CommunityEvent, "push_to_discord"):
            assert event.delete_or_end() is True
        event.refresh_from_db()
        assert event.series_ends_on == YESTERDAY


def describe_every_surface_stops_on_the_end_date():
    def it_leaves_the_community_calendar_with_its_past_dates():
        event = _ended()
        entries = community_event_entries(date(2026, 12, 1), date(2026, 12, 31))
        days = [timezone.localdate(entry.start_dt) for entry in entries if entry.title == event.title]
        assert days == [date(2026, 12, 2), date(2026, 12, 9), date(2026, 12, 16)]

    def it_opens_the_event_page_on_a_past_date():
        event = _ended()
        with _clock():
            assert timezone.localdate(event.occurrence_start(date(2026, 12, 9))) == date(2026, 12, 9)

    def it_sends_no_reminder_and_no_happening_now_ping_after_the_end_date():
        _ended(remind_1d=True, notify_happening_now=True)
        assert list(event_reminder_occurrences(*daily_batch(timezone.make_aware(datetime(2026, 12, 22, 9))))) == []
        assert list(event_happening_now_occurrences(_at(2026, 12, 23) - timedelta(minutes=5))) == []
