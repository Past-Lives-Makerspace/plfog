"""BDD specs for hub.calendar_service — sync_local_class_events and sync_all_sources."""

from __future__ import annotations

import itertools
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.integrations.discord_events import DiscordScheduledEventsClient
from core.models import SiteConfiguration
from membership.models import CalendarEvent

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# sync_local_class_events — the sole source of class events on the calendar
# ---------------------------------------------------------------------------


def _published_offering(**kwargs: object) -> ClassOffering:
    return ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, **kwargs)


def _future_session(offering: ClassOffering, days: int = 5) -> object:
    start = timezone.now() + timedelta(days=days)
    return ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))


def _session_at(offering: ClassOffering, days: int) -> object:
    """A session ``days`` from now (negative = already passed)."""
    start = timezone.now() + timedelta(days=days)
    return ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))


def _series(**kwargs: object) -> ClassOffering:
    return _published_offering(scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE, **kwargs)


def describe_to_datetime():
    def it_anchors_an_all_day_date_to_local_midnight_not_utc():
        # An all-day event on the 22nd must render on the 22nd locally, not the 21st. Under
        # the old UTC-midnight anchor, localtime(2026-08-22T00:00Z) in Portland was Aug 21 17:00.
        from datetime import date

        from hub.calendar_service import _to_datetime

        local = timezone.localtime(_to_datetime(date(2026, 8, 22)))
        assert local.date() == date(2026, 8, 22)
        assert (local.hour, local.minute) == (0, 0)

    def it_normalizes_a_timezone_aware_datetime_to_utc():
        from datetime import datetime
        from datetime import timezone as dt_tz

        from hub.calendar_service import _to_datetime

        aware = datetime(2026, 8, 22, 19, 30, tzinfo=dt_tz(timedelta(hours=-7)))
        assert _to_datetime(aware) == aware.astimezone(dt_tz.utc)

    def it_treats_a_naive_datetime_as_utc():
        from datetime import datetime
        from datetime import timezone as dt_tz

        from hub.calendar_service import _to_datetime

        naive = datetime(2026, 8, 22, 19, 30)
        assert _to_datetime(naive) == datetime(2026, 8, 22, 19, 30, tzinfo=dt_tz.utc)


def describe_parse_ical_events():
    def it_stores_an_all_day_event_on_its_own_local_day():
        from datetime import date, datetime
        from datetime import timezone as dt_tz

        from hub.calendar_service import _parse_ical_events

        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "BEGIN:VEVENT\r\n"
            "UID:allday-1@example.com\r\n"
            "SUMMARY:Offline Art Social\r\n"
            "DTSTART;VALUE=DATE:20260822\r\n"
            "DTEND;VALUE=DATE:20260823\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        ).encode()
        events = _parse_ical_events(ics, datetime(2026, 8, 1, tzinfo=dt_tz.utc), datetime(2026, 9, 1, tzinfo=dt_tz.utc))

        assert len(events) == 1
        evt = events[0]
        assert evt["all_day"] is True
        assert timezone.localtime(evt["start_dt"]).date() == date(2026, 8, 22)  # not the 21st


def describe_sync_local_class_events():
    def it_creates_a_calendar_event_per_upcoming_published_session():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering(title="Welding 101")
        session = _future_session(offering)

        count = sync_local_class_events()

        assert count == 1
        event = CalendarEvent.objects.get(source="classes", uid=f"local-class-{session.pk}")
        assert event.title == "Welding 101"
        assert event.start_dt == session.starts_at

    def it_purges_the_old_guild_copy_when_a_class_moves_guilds():
        from hub.calendar_service import sync_local_class_events
        from tests.membership.factories import GuildFactory

        offering = _published_offering()
        _future_session(offering)
        sync_local_class_events()
        assert CalendarEvent.objects.filter(source="classes", guild__isnull=True).count() == 1

        offering.category.guild = GuildFactory()
        offering.category.save()
        sync_local_class_events()

        events = CalendarEvent.objects.filter(source="classes")
        assert events.count() == 1
        assert events.get().guild == offering.category.guild

    def it_strips_cms_date_suffix_from_the_title():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering(title="Intro to Welding - 6/5/26")
        _future_session(offering)

        sync_local_class_events()

        event = CalendarEvent.objects.get(source="classes")
        assert event.title == "Intro to Welding"

    def it_carries_the_description_as_plain_text_not_editor_html():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering(slug="welding-102")
        offering.description = "<p>Make a <strong>hook</strong>.</p><ul><li>Bring gloves</li></ul>"
        offering.save(update_fields=["description"])
        _future_session(offering)

        sync_local_class_events()

        event = CalendarEvent.objects.get(source="classes")
        assert event.description == "Make a hook.\n\n- Bring gloves"

    def it_links_to_the_local_class_page_not_the_legacy_site():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering(slug="welding-101")
        _future_session(offering)

        sync_local_class_events()

        event = CalendarEvent.objects.get(source="classes")
        assert event.url == offering.public_path == f"/classes/{offering.class_record.slug}/"
        assert "pastlives.space" not in event.url

    def it_skips_draft_private_and_past_sessions():
        from hub.calendar_service import sync_local_class_events

        _future_session(ClassOfferingFactory(status=ClassOffering.Status.DRAFT))
        _future_session(_published_offering(is_private=True))
        past_offering = _published_offering()
        past = timezone.now() - timedelta(days=2)
        ClassSessionFactory(class_offering=past_offering, starts_at=past, ends_at=past + timedelta(hours=1))

        count = sync_local_class_events()

        assert count == 0
        assert CalendarEvent.objects.filter(source="classes").count() == 0

    def it_keeps_the_remaining_sessions_of_a_started_series():
        # The catalog closes sign-up the instant the first session begins, but the
        # calendar keeps every session through its last date (#1512): only the one
        # already over is gone.
        from hub.calendar_service import sync_local_class_events

        series = _series(title="Glassblowing Series")
        _session_at(series, -3)
        later = [_session_at(series, 4), _session_at(series, 11)]

        count = sync_local_class_events()

        assert count == 2
        uids = set(CalendarEvent.objects.filter(source="classes").values_list("uid", flat=True))
        assert uids == {f"local-class-{session.pk}" for session in later}

    def it_keeps_a_not_yet_started_series():
        from hub.calendar_service import sync_local_class_events

        series = _series()
        _session_at(series, 2)
        _session_at(series, 9)
        _session_at(series, 16)

        count = sync_local_class_events()

        assert count == 3
        assert CalendarEvent.objects.filter(source="classes").count() == 3

    def it_keeps_future_single_dates_when_a_sibling_date_has_passed():
        # Two single-session offerings sharing a catalog card (same title +
        # category → same grouping_key). The passed date drops; the future date
        # stays — per-offering gating, singles unharmed.
        from classes.factories import CategoryFactory
        from hub.calendar_service import sync_local_class_events

        category = CategoryFactory()
        past = _published_offering(title="Intro to Glass", category=category, slug="intro-glass-past")
        _session_at(past, -2)
        future = _published_offering(title="Intro to Glass", category=category, slug="intro-glass-future")
        future_session = _session_at(future, 6)

        assert past.grouping_key == future.grouping_key  # they collapse into one catalog card

        count = sync_local_class_events()

        assert count == 1
        event = CalendarEvent.objects.get(source="classes")
        assert event.uid == f"local-class-{future_session.pk}"

    def it_purges_leftover_legacy_drupal_calendar_events():
        from hub.calendar_service import sync_local_class_events

        CalendarEvent.objects.create(
            guild=None,
            uid="classes-node-123-0",
            source="classes",
            title="Legacy Welding",
            url="https://classes.pastlives.space/classes/welding-101",
            start_dt=timezone.now() + timedelta(days=3),
            end_dt=timezone.now() + timedelta(days=3, hours=2),
            fetched_at=timezone.now(),
        )

        sync_local_class_events()

        assert not CalendarEvent.objects.filter(uid="classes-node-123-0").exists()

    def it_purges_stale_local_events_when_a_session_is_removed():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering()
        session = _future_session(offering)
        sync_local_class_events()
        assert CalendarEvent.objects.filter(uid=f"local-class-{session.pk}").exists()

        session.delete()
        sync_local_class_events()

        assert not CalendarEvent.objects.filter(uid=f"local-class-{session.pk}").exists()

    def it_updates_an_existing_event_on_resync():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering(title="Original")
        session = _future_session(offering)
        sync_local_class_events()

        offering.title = "Updated"
        offering.save()
        sync_local_class_events()

        event = CalendarEvent.objects.get(uid=f"local-class-{session.pk}")
        assert event.title == "Updated"
        assert CalendarEvent.objects.filter(source="classes").count() == 1

    def it_sets_classes_last_synced_at():
        from hub.calendar_service import sync_local_class_events

        config = SiteConfiguration.load()
        config.classes_last_synced_at = None
        config.save()

        sync_local_class_events()

        config.refresh_from_db()
        assert config.classes_last_synced_at is not None


# ---------------------------------------------------------------------------
# Parity — the catalog and the calendar must agree about a started series
# ---------------------------------------------------------------------------


def describe_catalog_calendar_parity():
    def it_shows_a_series_on_both_catalog_and_calendar_before_it_starts():
        from hub.calendar_service import sync_local_class_events

        series = _series()
        _session_at(series, 2)
        _session_at(series, 9)

        sync_local_class_events()

        assert ClassOffering.objects.bookable().filter(pk=series.pk).exists()
        assert CalendarEvent.objects.filter(source="classes").exists()

    def it_closes_signup_in_the_catalog_but_keeps_the_rest_of_the_series_on_the_calendar():
        # #1512: the catalog's bookable() rule is untouched; the calendar shows what is still to come.
        from hub.calendar_service import sync_local_class_events

        series = _series()
        _session_at(series, -1)
        remaining = _session_at(series, 6)

        sync_local_class_events()

        assert not ClassOffering.objects.bookable().filter(pk=series.pk).exists()
        assert list(CalendarEvent.objects.filter(source="classes").values_list("uid", flat=True)) == [
            f"local-class-{remaining.pk}"
        ]


# ---------------------------------------------------------------------------
# sync_discord_feed_events — Discord Scheduled Events mirror of the general feeds
# ---------------------------------------------------------------------------

_uid_counter = itertools.count()


def _feed_event(days: float = 5, **kwargs: object) -> CalendarEvent:
    start = timezone.now() + timedelta(days=days)
    defaults: dict[str, object] = {
        "source": CalendarEvent.Source.GENERAL,
        "uid": f"feed-uid-{next(_uid_counter)}",
        "title": "Guild Meetup",
        "start_dt": start,
        "end_dt": start + timedelta(hours=1),
        "fetched_at": timezone.now(),
    }
    defaults.update(kwargs)
    return CalendarEvent.objects.create(**defaults)


def _events_client(enabled: bool = True, live_ids: set[str] | None = None) -> MagicMock:
    """A mock client; ``live_ids`` is what Discord's list of the server's events returns."""
    client = MagicMock(spec=DiscordScheduledEventsClient)
    client.enabled = enabled
    client.server_id = "srv1"
    client.insert_event.return_value = {"id": "disc-new"}
    client.list_event_ids.return_value = live_ids or set()
    return client


def _with_client(client: MagicMock):
    return patch.object(DiscordScheduledEventsClient, "from_settings", return_value=client)


def _evt(uid: str, recurrence_id: str, days: float, **kwargs: object) -> dict:
    """A parsed-event dict (the shape `_event_dict` yields) for `_upsert_events`."""
    start = timezone.now() + timedelta(days=days)
    event: dict = {
        "uid": uid,
        "recurrence_id": recurrence_id,
        "title": "Guild Lead Meeting",
        "description": "",
        "location": "",
        "url": "",
        "start_dt": start,
        "end_dt": start + timedelta(hours=1),
        "all_day": False,
    }
    event.update(kwargs)
    return event


def _stored_occurrence(feed, recurrence_id: str, days: float, **kwargs: object) -> CalendarEvent:
    """An already-stored feed occurrence row (guild=None, general source), for orphan setups."""
    start = timezone.now() + timedelta(days=days)
    defaults: dict[str, object] = {
        "source": CalendarEvent.Source.GENERAL,
        "feed": feed,
        "guild": None,
        "uid": "council",
        "recurrence_id": recurrence_id,
        "title": "Guild Lead Meeting",
        "start_dt": start,
        "end_dt": start + timedelta(hours=1),
        "fetched_at": timezone.now() - timedelta(days=1),
    }
    defaults.update(kwargs)
    return CalendarEvent.objects.create(**defaults)


def describe_prune_stale_occurrences():
    """A rescheduled recurring occurrence must not leave an orphan row behind."""

    def _feed():
        from core.models import CalendarFeed

        return CalendarFeed.objects.create(name="Council", ical_url="https://example.com/c.ics")

    def it_prunes_a_stale_occurrence_a_reschedule_left_behind():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        orphan = _stored_occurrence(feed, "rec-0600", days=30)  # the old 6:00 PM row
        # The next fetch returns the same instance moved to 6:15 PM — a new recurrence_id.
        _upsert_events(
            [_evt("council", "rec-0615", days=30)], guild=None, source="general", feed=feed, window=_sync_window()
        )

        assert not CalendarEvent.objects.filter(pk=orphan.pk).exists()  # orphan gone
        assert CalendarEvent.objects.filter(uid="council").count() == 1  # only the live occurrence remains
        assert CalendarEvent.objects.filter(uid="council", recurrence_id="rec-0615").exists()

    def it_leaves_a_clean_series_untouched():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        _stored_occurrence(feed, "rec-0615", days=30)  # already matches what the fetch returns
        _upsert_events(
            [_evt("council", "rec-0615", days=30)], guild=None, source="general", feed=feed, window=_sync_window()
        )

        assert CalendarEvent.objects.filter(uid="council").count() == 1  # updated in place, nothing pruned

    def it_prunes_a_one_off_the_feed_no_longer_returns():
        """Puppet Panic, 2026-09-22: the organizer deleted a one-off in Google and re-created it on a
        new date. Google's ICS export drops a deleted event outright (no STATUS:CANCELLED), so the
        old row was never fetched again — and lived on, on the calendar and as a Discord event."""
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        deleted = _stored_occurrence(feed, "", days=1, uid="puppet-sep@google.com", discord_event_id="disc-sep")
        client = _events_client()
        with _with_client(client):
            # The next fetch carries the re-created event under a fresh UID, and nothing under the old one.
            _upsert_events(
                [_evt("puppet-oct@google.com", "", days=30)],
                guild=None,
                source="general",
                feed=feed,
                window=_sync_window(),
            )

        assert not CalendarEvent.objects.filter(pk=deleted.pk).exists()  # the deleted date is gone
        assert client.delete_event.call_args.args[1] == "disc-sep"  # and so is its Discord copy
        assert list(CalendarEvent.objects.filter(feed=feed).values_list("uid", flat=True)) == ["puppet-oct@google.com"]

    def it_prunes_every_occurrence_of_a_series_the_feed_no_longer_returns():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        retired = _stored_occurrence(feed, "other-rec", days=30, uid="retired-series")  # deleted upstream
        _upsert_events(
            [_evt("council", "rec-0615", days=30)], guild=None, source="general", feed=feed, window=_sync_window()
        )

        assert not CalendarEvent.objects.filter(pk=retired.pk).exists()

    def it_leaves_a_guilds_class_rows_alone_when_its_feed_syncs():
        from tests.membership.factories import GuildFactory

        from hub.calendar_service import _sync_window, _upsert_events

        guild = GuildFactory()
        # A class row shares the guild (and feed=None) with the guild's own feed rows but is
        # written by sync_local_class_events, never by a feed fetch — it is not this fetch's to prune.
        class_row = _feed_event(days=10, guild=guild, source=CalendarEvent.Source.CLASSES, uid="local-class-1")
        _upsert_events([_evt("council", "rec-0615", days=30)], guild=guild, source="guild", window=_sync_window())

        assert CalendarEvent.objects.filter(pk=class_row.pk).exists()

    def it_prunes_nothing_when_the_fetch_returned_no_events():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        orphan = _stored_occurrence(feed, "rec-0600", days=30)
        # An empty fetch (feed unreachable / momentarily blank) must never delete the calendar.
        _upsert_events([], guild=None, source="general", feed=feed, window=_sync_window())

        assert CalendarEvent.objects.filter(pk=orphan.pk).exists()

    def it_does_not_prune_rows_outside_the_expansion_window():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        far_future = _stored_occurrence(feed, "rec-far", days=400)  # beyond the 180-day horizon
        long_past = _stored_occurrence(feed, "rec-past", days=-10)  # before the 1-day look-back
        _upsert_events(
            [_evt("council", "rec-0615", days=30)], guild=None, source="general", feed=feed, window=_sync_window()
        )

        assert CalendarEvent.objects.filter(pk=far_future.pk).exists()
        assert CalendarEvent.objects.filter(pk=long_past.pk).exists()

    def it_does_not_prune_when_no_window_is_given():
        from hub.calendar_service import _upsert_events

        feed = _feed()
        orphan = _stored_occurrence(feed, "rec-0600", days=30)
        _upsert_events([_evt("council", "rec-0615", days=30)], guild=None, source="general", feed=feed)

        assert CalendarEvent.objects.filter(pk=orphan.pk).exists()  # prune is opt-in via `window`

    def it_deletes_the_discord_copy_of_a_pruned_future_orphan():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        orphan = _stored_occurrence(feed, "rec-0600", days=10, discord_event_id="disc-ghost")
        client = _events_client()
        with _with_client(client):
            _upsert_events(
                [_evt("council", "rec-0615", days=10)], guild=None, source="general", feed=feed, window=_sync_window()
            )

        client.delete_event.assert_called_once()  # the ghost scheduled-event is removed
        assert client.delete_event.call_args.args[1] == "disc-ghost"
        assert not CalendarEvent.objects.filter(pk=orphan.pk).exists()

    def it_skips_the_discord_delete_for_a_past_orphan():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        # In-window but already started: its Discord event has auto-completed — no call, still pruned.
        orphan = _stored_occurrence(feed, "rec-0600", days=-0.5, discord_event_id="disc-done")
        client = _events_client()
        with _with_client(client):
            _upsert_events(
                [_evt("council", "rec-0615", days=10)], guild=None, source="general", feed=feed, window=_sync_window()
            )

        client.delete_event.assert_not_called()
        assert not CalendarEvent.objects.filter(pk=orphan.pk).exists()

    def it_prunes_the_row_but_skips_discord_when_sync_is_off():
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        orphan = _stored_occurrence(feed, "rec-0600", days=10, discord_event_id="disc-ghost")
        client = _events_client(enabled=False)
        with _with_client(client):
            _upsert_events(
                [_evt("council", "rec-0615", days=10)], guild=None, source="general", feed=feed, window=_sync_window()
            )

        client.delete_event.assert_not_called()
        assert not CalendarEvent.objects.filter(pk=orphan.pk).exists()  # row still pruned

    def it_prunes_the_row_even_when_the_discord_delete_fails():
        from core.integrations.discord_events import DiscordEventsError
        from hub.calendar_service import _sync_window, _upsert_events

        feed = _feed()
        orphan = _stored_occurrence(feed, "rec-0600", days=10, discord_event_id="disc-ghost")
        client = _events_client()
        client.delete_event.side_effect = DiscordEventsError("boom")  # non-404 → surfaces to our handler
        with _with_client(client):
            _upsert_events(
                [_evt("council", "rec-0615", days=10)], guild=None, source="general", feed=feed, window=_sync_window()
            )

        assert not CalendarEvent.objects.filter(pk=orphan.pk).exists()  # a stale remote event never blocks the prune


def describe_sync_discord_feed_events():
    def it_is_a_noop_when_sync_is_disabled():
        from hub.calendar_service import sync_discord_feed_events

        _feed_event()
        client = _events_client(enabled=False)
        with _with_client(client):
            assert sync_discord_feed_events() == 0
        client.insert_event.assert_not_called()

    def it_creates_discord_events_and_stores_their_ids():
        from hub.calendar_service import sync_discord_feed_events

        event = _feed_event(location="", description="Bring gloves", url="https://example.com/e")
        client = _events_client()
        with _with_client(client):
            assert sync_discord_feed_events() == 1

        event.refresh_from_db()
        assert event.discord_event_id == "disc-new"
        body = client.insert_event.call_args.args[1]
        assert body["name"] == "Guild Meetup"
        assert body["entity_type"] == 3
        assert body["entity_metadata"] == {"location": "Past Lives Makerspace"}
        assert body["description"] == "Bring gloves\n\nhttps://example.com/e"
        assert body["scheduled_end_time"] == event.end_dt.isoformat()

    def it_updates_an_already_pushed_event():
        from hub.calendar_service import sync_discord_feed_events

        event = _feed_event(discord_event_id="disc-77")
        client = _events_client(live_ids={"disc-77"})
        with _with_client(client), patch("hub.calendar_service.time.sleep"):
            sync_discord_feed_events()

        client.update_event.assert_called_once()
        assert client.update_event.call_args.args[1] == "disc-77"
        client.insert_event.assert_not_called()
        event.refresh_from_db()
        assert event.discord_event_id == "disc-77"

    def it_recreates_when_an_update_404s():
        # The copy was deleted by hand between Discord's list and the update.
        from core.integrations.discord_events import DiscordEventsError
        from hub.calendar_service import sync_discord_feed_events

        event = _feed_event(discord_event_id="disc-gone")
        client = _events_client(live_ids={"disc-gone"})
        client.update_event.side_effect = DiscordEventsError("Discord API 404: Unknown Guild Scheduled Event")
        with _with_client(client), patch("hub.calendar_service.time.sleep"):
            sync_discord_feed_events()

        event.refresh_from_db()
        assert event.discord_event_id == "disc-new"

    def it_recreates_an_unchanged_event_whose_discord_copy_was_deleted_by_hand():
        from hub.calendar_service import _discord_body_fingerprint, _discord_event_body, sync_discord_feed_events

        event = _feed_event(discord_event_id="disc-handdeleted")
        event.discord_payload_hash = _discord_body_fingerprint(_discord_event_body(event))
        event.save(update_fields=["discord_payload_hash"])
        client = _events_client(live_ids={"disc-someone-else"})
        with _with_client(client), patch("hub.calendar_service.time.sleep"):
            sync_discord_feed_events()

        client.update_event.assert_not_called()
        client.insert_event.assert_called_once()
        event.refresh_from_db()
        assert event.discord_event_id == "disc-new"
        assert event.discord_payload_hash == _discord_body_fingerprint(_discord_event_body(event))

    def describe_unchanged_events():
        def it_stores_the_fingerprint_of_the_first_push():
            from hub.calendar_service import _discord_body_fingerprint, sync_discord_feed_events

            event = _feed_event(title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()

            event.refresh_from_db()
            sent = client.insert_event.call_args.args[1]
            assert event.discord_payload_hash == _discord_body_fingerprint(sent)
            client.list_event_ids.assert_not_called()  # nothing pushed yet, nothing to check

        def it_makes_no_push_on_a_second_run_with_no_upstream_change():
            from hub.calendar_service import sync_discord_feed_events

            event = _feed_event(title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()
            event.refresh_from_db()

            client = _events_client(live_ids={event.discord_event_id})
            with _with_client(client), patch("hub.calendar_service.time.sleep") as sleep:
                assert sync_discord_feed_events() == 1

            client.update_event.assert_not_called()
            client.insert_event.assert_not_called()
            client.list_event_ids.assert_called_once_with("srv1", retry_on_rate_limit=True)
            sleep.assert_not_called()

        def it_survives_the_feed_upsert_untouched():
            from hub.calendar_service import _upsert_events, sync_discord_feed_events

            event = _feed_event(uid="feed-uid-upsert-qx7", title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()
            event.refresh_from_db()
            stored_hash = event.discord_payload_hash

            _upsert_events(
                [
                    {
                        "uid": event.uid,
                        "recurrence_id": "",
                        "title": event.title,
                        "description": event.description,
                        "location": event.location,
                        "url": event.url,
                        "start_dt": event.start_dt,
                        "end_dt": event.end_dt,
                        "all_day": False,
                    }
                ],
                None,
                CalendarEvent.Source.GENERAL,
            )

            event.refresh_from_db()
            assert event.discord_payload_hash == stored_hash
            assert event.discord_event_id == "disc-new"

        @pytest.mark.parametrize(
            "field, value",
            [
                ("title", "Zinnia potluck renamed qx7"),
                ("location", "Back lot qx7"),
                ("description", "Bring a trowel qx7"),
                ("start_dt", None),
            ],
        )
        def it_pushes_once_when_a_sent_field_changes_upstream(field, value):
            from hub.calendar_service import _discord_body_fingerprint, _discord_event_body, sync_discord_feed_events

            event = _feed_event(title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()
            event.refresh_from_db()
            old_hash = event.discord_payload_hash

            setattr(event, field, value if value is not None else event.start_dt + timedelta(hours=1))
            event.save()
            client = _events_client(live_ids={"disc-new"})
            with _with_client(client), patch("hub.calendar_service.time.sleep"):
                sync_discord_feed_events()
                sync_discord_feed_events()

            client.update_event.assert_called_once()
            client.insert_event.assert_not_called()
            event.refresh_from_db()
            assert event.discord_payload_hash == _discord_body_fingerprint(_discord_event_body(event))
            assert event.discord_payload_hash != old_hash

        def it_ignores_a_change_to_a_field_discord_is_not_sent():
            from hub.calendar_service import sync_discord_feed_events

            event = _feed_event(title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()
            CalendarEvent.objects.filter(pk=event.pk).update(fetched_at=timezone.now() + timedelta(hours=3))

            client = _events_client(live_ids={"disc-new"})
            with _with_client(client):
                sync_discord_feed_events()

            client.update_event.assert_not_called()

        def it_keeps_the_old_fingerprint_when_the_push_fails_so_the_next_run_retries():
            from core.integrations.discord_events import DiscordEventsError
            from hub.calendar_service import sync_discord_feed_events

            event = _feed_event(title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()
            event.refresh_from_db()
            old_hash = event.discord_payload_hash

            event.title = "Zinnia potluck moved qx7"
            event.save()
            client = _events_client(live_ids={"disc-new"})
            client.update_event.side_effect = DiscordEventsError("Discord API 429: slow down")
            with (
                _with_client(client),
                patch("hub.calendar_service.time.sleep"),
                pytest.raises(DiscordEventsError, match="429"),
            ):
                sync_discord_feed_events()
            event.refresh_from_db()
            assert event.discord_payload_hash == old_hash

            client = _events_client(live_ids={"disc-new"})
            with _with_client(client), patch("hub.calendar_service.time.sleep"):
                sync_discord_feed_events()
            client.update_event.assert_called_once()

        def it_fails_the_run_but_skips_unchanged_events_when_the_list_call_fails():
            from core.integrations.discord_events import DiscordEventsError
            from hub.calendar_service import sync_discord_feed_events

            _feed_event(title="Zinnia potluck qx7")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()

            client = _events_client()
            client.list_event_ids.side_effect = DiscordEventsError("Discord API 503: down")
            with (
                _with_client(client),
                patch("hub.calendar_service.time.sleep"),
                pytest.raises(DiscordEventsError, match="listing Discord events"),
            ):
                sync_discord_feed_events()

            client.update_event.assert_not_called()
            client.insert_event.assert_not_called()

        def it_clears_the_fingerprint_when_the_copy_is_deleted():
            from hub.calendar_service import sync_discord_feed_events

            moved = _feed_event(days=40, discord_event_id="disc-moved", discord_payload_hash="a" * 64)
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()

            moved.refresh_from_db()
            assert moved.discord_payload_hash == ""

    def it_only_pushes_the_near_window():
        from hub.calendar_service import sync_discord_feed_events

        _feed_event(days=-1)
        _feed_event(days=40)
        client = _events_client()
        with _with_client(client):
            assert sync_discord_feed_events() == 0
        client.insert_event.assert_not_called()

    def it_caps_the_push_set():
        from hub.calendar_service import sync_discord_feed_events

        for _ in range(3):
            _feed_event()
        client = _events_client()
        with (
            _with_client(client),
            patch("hub.calendar_service._DISCORD_PUSH_CAP", 2),
            patch("hub.calendar_service.time.sleep"),
        ):
            assert sync_discord_feed_events() == 2
        assert client.insert_event.call_count == 2

    def it_deletes_the_copy_of_a_future_event_that_left_the_push_set():
        from hub.calendar_service import sync_discord_feed_events

        moved = _feed_event(days=40, discord_event_id="disc-moved")
        client = _events_client()
        with _with_client(client):
            sync_discord_feed_events()

        client.delete_event.assert_called_once_with("srv1", "disc-moved", retry_on_rate_limit=True)
        moved.refresh_from_db()
        assert moved.discord_event_id == ""

    def it_leaves_past_pushed_events_to_discords_own_lifecycle():
        from hub.calendar_service import sync_discord_feed_events

        past = _feed_event(days=-2, discord_event_id="disc-past")
        client = _events_client()
        with _with_client(client):
            sync_discord_feed_events()

        client.delete_event.assert_not_called()
        past.refresh_from_db()
        assert past.discord_event_id == "disc-past"

    def it_does_not_pace_a_single_push():
        # The very first Discord call of a run is un-paced — a lone event never sleeps.
        from hub.calendar_service import sync_discord_feed_events

        _feed_event()
        client = _events_client()
        with _with_client(client), patch("hub.calendar_service.time.sleep") as sleep:
            sync_discord_feed_events()
        sleep.assert_not_called()

    def it_paces_between_two_pushes():
        from hub.calendar_service import _DISCORD_PUSH_PACE_SECONDS, sync_discord_feed_events

        _feed_event(days=1)
        _feed_event(days=2)
        client = _events_client()
        with _with_client(client), patch("hub.calendar_service.time.sleep") as sleep:
            sync_discord_feed_events()
        sleep.assert_called_once_with(_DISCORD_PUSH_PACE_SECONDS)

    def it_paces_between_a_push_and_a_later_delete_in_the_same_run():
        # One shared counter across both loops: the push is call #1 (un-paced), the
        # later delete is call #2 and sleeps first. A per-loop counter would reset and
        # never sleep the delete — this pins that down.
        from hub.calendar_service import _DISCORD_PUSH_PACE_SECONDS, sync_discord_feed_events

        _feed_event(days=1)  # inside the 30-day window → pushed
        _feed_event(days=40, discord_event_id="disc-drop")  # future but out of window → dropped
        client = _events_client()
        with _with_client(client), patch("hub.calendar_service.time.sleep") as sleep:
            sync_discord_feed_events()
        sleep.assert_called_once_with(_DISCORD_PUSH_PACE_SECONDS)

    def it_attempts_every_event_then_raises_on_failures():
        from core.integrations.discord_events import DiscordEventsError
        from hub.calendar_service import sync_discord_feed_events

        _feed_event(days=1)
        second = _feed_event(days=2)
        client = _events_client()
        client.insert_event.side_effect = [DiscordEventsError("boom"), {"id": "disc-2"}]
        with (
            _with_client(client),
            patch("hub.calendar_service.time.sleep"),
            pytest.raises(DiscordEventsError, match="1 Discord event push"),
        ):
            sync_discord_feed_events()

        second.refresh_from_db()
        assert second.discord_event_id == "disc-2"

    def it_runs_inside_sync_all_sources_and_captures_failures():
        from hub.calendar_service import sync_all_sources

        with patch("hub.calendar_service.sync_discord_feed_events", side_effect=RuntimeError("discord down")):
            errors = sync_all_sources()

        assert any("discord events" in e and "discord down" in e for e in errors)

    def describe_echoes_of_our_own_google_pushed_events():
        def it_never_pushes_an_echo_and_purges_its_row():
            from hub.calendar_service import sync_discord_feed_events
            from tests.membership.factories import CommunityEventFactory

            CommunityEventFactory(google_ical_uid="echo-uid@google.com")
            _feed_event(uid="echo-uid@google.com")
            client = _events_client()
            with _with_client(client):
                assert sync_discord_feed_events() == 0

            client.insert_event.assert_not_called()
            assert not CalendarEvent.objects.filter(uid="echo-uid@google.com").exists()

        def it_deletes_the_discord_copy_an_echo_gained_before_suppression_existed():
            from hub.calendar_service import sync_discord_feed_events
            from tests.membership.factories import CommunityEventFactory

            CommunityEventFactory(google_ical_uid="echo-uid@google.com")
            _feed_event(uid="echo-uid@google.com", discord_event_id="disc-echo")
            client = _events_client()
            with _with_client(client):
                sync_discord_feed_events()

            client.delete_event.assert_called_once_with("srv1", "disc-echo", retry_on_rate_limit=True)
            assert not CalendarEvent.objects.filter(uid="echo-uid@google.com").exists()

        def it_purges_safe_echo_rows_even_while_discord_sync_is_off():
            from hub.calendar_service import sync_discord_feed_events
            from tests.membership.factories import CommunityEventFactory

            CommunityEventFactory(google_ical_uid="echo-uid@google.com")
            _feed_event(uid="echo-uid@google.com")
            client = _events_client(enabled=False)
            with _with_client(client):
                assert sync_discord_feed_events() == 0

            assert not CalendarEvent.objects.filter(uid="echo-uid@google.com").exists()

        def it_keeps_an_echo_row_whose_discord_delete_failed_for_a_retry_next_sweep():
            from core.integrations.discord_events import DiscordEventsError
            from hub.calendar_service import sync_discord_feed_events
            from tests.membership.factories import CommunityEventFactory

            CommunityEventFactory(google_ical_uid="echo-uid@google.com")
            echo = _feed_event(uid="echo-uid@google.com", discord_event_id="disc-echo")
            client = _events_client()
            client.delete_event.side_effect = DiscordEventsError("Discord API 500: oops")
            with _with_client(client), pytest.raises(DiscordEventsError):
                sync_discord_feed_events()

            echo.refresh_from_db()
            assert echo.discord_event_id == "disc-echo"


# ---------------------------------------------------------------------------
# #1512: class dates through their last session, the daily Google reconcile, and the echo
# ---------------------------------------------------------------------------


def _google_client(enabled: bool = True) -> MagicMock:
    from core.integrations.google_calendar import GoogleCalendarClient

    client = MagicMock(spec=GoogleCalendarClient)
    client.enabled = enabled
    client.insert_event.return_value = {"id": "g1"}
    return client


def _google_on() -> None:
    config = SiteConfiguration.load()
    config.google_calendar_sync_enabled = True
    config.public_google_calendar_id = "public@group.calendar.google.com"
    config.save(update_fields=["google_calendar_sync_enabled", "public_google_calendar_id"])


def _pushed_date(uid: str) -> object:
    """A date of a listed class whose Google copy carries ``uid``."""
    offering = _published_offering()
    start = timezone.now() + timedelta(days=5)
    return ClassSessionFactory(
        class_offering=offering,
        starts_at=start,
        ends_at=start + timedelta(hours=2),
        google_ical_uid=uid,
        google_event_id="g1",
        google_calendar_id="public@group.calendar.google.com",
    )


def describe_class_dates_through_their_last_session():
    def it_keeps_a_date_in_progress_until_it_ends():
        from hub.calendar_service import sync_local_class_events

        offering = _published_offering()
        start = timezone.now() - timedelta(hours=1)
        session = ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))

        assert sync_local_class_events() == 1
        assert CalendarEvent.objects.filter(source="classes", uid=f"local-class-{session.pk}").exists()


def describe_the_daily_pass_reconciles_google():
    def it_pushes_the_listed_dates_to_the_public_calendar():
        from core.integrations.google_calendar import GoogleCalendarClient
        from hub.calendar_service import sync_local_class_events

        _google_on()
        session = _future_session(_published_offering())
        client = _google_client()
        with patch.object(GoogleCalendarClient, "from_settings", return_value=client):
            sync_local_class_events()

        client.insert_event.assert_called_once()
        session.refresh_from_db()
        assert (session.google_event_id, session.sync_state) == ("g1", "synced")

    def it_leaves_the_dates_pending_with_the_reason_while_sync_is_off():
        from core.integrations.google_calendar import GoogleCalendarClient, GoogleCalendarConfig
        from hub.calendar_service import sync_local_class_events

        session = _future_session(_published_offering())
        client = _google_client(enabled=False)
        with patch.object(GoogleCalendarClient, "from_settings", return_value=client):
            sync_local_class_events()

        client.insert_event.assert_not_called()
        session.refresh_from_db()
        assert (session.sync_state, session.sync_error) == ("pending", GoogleCalendarConfig.SYNC_OFF)


def describe_echoes_of_pushed_class_dates():
    def it_skips_the_echo_on_import():
        from hub.calendar_service import _upsert_events

        uid = "plfog-session-7@pastlives.space"
        _pushed_date(uid)

        count = _upsert_events([_evt(uid, "", 5), _evt("someone-elses", "", 5)], guild=None, source="general")

        assert count == 1
        assert not CalendarEvent.objects.filter(uid=uid).exists()
        assert CalendarEvent.objects.filter(uid="someone-elses").exists()

    def it_purges_a_row_that_already_echoed_and_never_mirrors_it_to_discord():
        from hub.calendar_service import sync_discord_feed_events

        uid = "plfog-session-8@pastlives.space"
        _pushed_date(uid)
        _feed_event(uid=uid)
        client = _events_client()
        with _with_client(client):
            assert sync_discord_feed_events() == 0

        client.insert_event.assert_not_called()
        assert not CalendarEvent.objects.filter(uid=uid).exists()
