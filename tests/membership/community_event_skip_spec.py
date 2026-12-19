"""BDD specs for skipped dates of a repeating event (#1760): ``occurrences_in`` leaves them out, so
the Calendar, the event page, the ``.ics``, reminders and the happening-now ping all drop them;
``skip_dates`` and ``restore_date`` write them and re-push the event, silently."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.db import IntegrityError, transaction
from django.utils import timezone

from core.events.scheduling import daily_batch
from core.models import Notification
from hub.calendar_entries import community_event_entries
from membership.events import event_happening_now_occurrences, event_reminder_occurrences
from membership.models import CommunityEvent, CommunityEventSkip, Guild, SkipCardDate
from tests.membership.factories import CommunityEventFactory, UserFactory

pytestmark = pytest.mark.django_db

WEEKLY = CommunityEvent.Recurrence.WEEKLY
MONTHLY = CommunityEvent.Recurrence.MONTHLY
SEMI_MONTHLY = CommunityEvent.Recurrence.SEMI_MONTHLY

#: A clock the dated scenarios share: November 1, 2026, ahead of the Dec 30 the ticket names.
NOW = timezone.make_aware(datetime(2026, 11, 1, 9, 0))


def _at(y: int, m: int, d: int, hour: int = 18) -> datetime:
    return timezone.make_aware(datetime(y, m, d, hour, 0))


def _series(recurrence: str, start: datetime, **fields: object) -> CommunityEvent:
    return CommunityEventFactory(recurrence=recurrence, starts_at=start, ends_at=start + timedelta(hours=2), **fields)


def _last_wednesday() -> CommunityEvent:
    """A "last Wednesday" monthly series: it starts on a 5th Wednesday (Sep 30, 2026), which FOG reads as last."""
    return _series(MONTHLY, _at(2026, 9, 30))


def _skip(event: CommunityEvent, *days: date) -> None:
    for day in days:
        CommunityEventSkip.objects.create(event=event, date=day)


def _dates(event: CommunityEvent, frm: date, to: date) -> list[date]:
    return [timezone.localdate(start) for start in CommunityEvent.objects.get(pk=event.pk).occurrences_in(frm, to)]


def describe_occurrences_in():
    def it_leaves_a_skipped_week_out_of_a_weekly_series():
        event = _series(WEEKLY, _at(2026, 12, 2))
        _skip(event, date(2026, 12, 16))
        assert _dates(event, date(2026, 12, 1), date(2026, 12, 31)) == [
            date(2026, 12, 2),
            date(2026, 12, 9),
            date(2026, 12, 23),
            date(2026, 12, 30),
        ]

    def it_leaves_dec_30_out_of_a_last_wednesday_series_and_keeps_the_months_around_it():
        event = _last_wednesday()
        _skip(event, date(2026, 12, 30))
        assert _dates(event, date(2026, 11, 1), date(2027, 1, 31)) == [date(2026, 11, 25), date(2027, 1, 27)]

    def it_leaves_one_of_a_twice_a_month_pair_out_and_keeps_the_other():
        event = _series(SEMI_MONTHLY, _at(2026, 12, 1))  # 1st and 3rd Tuesday
        _skip(event, date(2026, 12, 15))
        assert _dates(event, date(2026, 12, 1), date(2026, 12, 31)) == [date(2026, 12, 1)]

    def it_ignores_a_skip_row_on_a_one_off():
        event = _series(CommunityEvent.Recurrence.NONE, _at(2026, 12, 2))
        _skip(event, date(2026, 12, 2))
        assert _dates(event, date(2026, 12, 1), date(2026, 12, 31)) == [date(2026, 12, 2)]

    def it_reads_the_skips_once_per_instance(django_assert_num_queries):
        event = _series(WEEKLY, _at(2026, 12, 2))
        _skip(event, date(2026, 12, 9))
        fresh = CommunityEvent.objects.get(pk=event.pk)
        with django_assert_num_queries(1):
            fresh.occurrences_in(date(2026, 12, 1), date(2026, 12, 31))
            fresh.occurrences_in(date(2027, 1, 1), date(2027, 1, 31))

    def it_reads_every_rows_skips_in_one_query_with_with_skips(django_assert_num_queries):
        for day in (2, 3, 4):
            _skip(_series(WEEKLY, _at(2026, 12, day)), date(2026, 12, day + 7))
        with django_assert_num_queries(2):
            for event in CommunityEvent.objects.with_skips():
                event.occurrences_in(date(2026, 12, 1), date(2026, 12, 31))

    def it_takes_the_skips_from_a_guild_events_prefetch(django_assert_num_queries):
        event = _series(WEEKLY, _at(2026, 12, 2))
        _skip(event, date(2026, 12, 9))
        guild = Guild.objects.prefetch_related("events__skips").get(pk=event.guild_id)
        with django_assert_num_queries(0):
            assert len(guild.events.all()[0].occurrences_in(date(2026, 12, 1), date(2026, 12, 31))) == 4


def describe_skip_dates():
    def it_skips_one_date_and_records_who():
        event = _last_wednesday()
        user = UserFactory()
        with patch.object(CommunityEvent, "_push_skipped_dates"):
            assert event.skip_dates(date(2026, 12, 30), date(2026, 12, 30), by=user) == [date(2026, 12, 30)]
        skip = CommunityEventSkip.objects.get(event=event)
        assert (skip.date, skip.skipped_by) == (date(2026, 12, 30), user)
        assert str(skip) == f"{event.title} skips 2026-12-30"
        assert date(2026, 12, 30) not in [
            timezone.localdate(s) for s in event.occurrences_in(date(2026, 12, 1), date(2026, 12, 31))
        ]

    def it_skips_one_date_a_month_in_a_stretch_of_a_monthly_series():
        event = _last_wednesday()
        with patch.object(CommunityEvent, "_push_skipped_dates"):
            skipped = event.skip_dates(date(2027, 1, 1), date(2027, 3, 31), by=None)
        assert skipped == [date(2027, 1, 27), date(2027, 2, 24), date(2027, 3, 31)]
        assert _dates(event, date(2027, 1, 1), date(2027, 4, 30)) == [date(2027, 4, 28)]

    def it_skips_every_week_in_a_stretch_of_a_weekly_series():
        event = _series(WEEKLY, _at(2026, 12, 2))
        with patch.object(CommunityEvent, "_push_skipped_dates"):
            skipped = event.skip_dates(date(2027, 1, 1), date(2027, 3, 31), by=None)
        assert len(skipped) == 13
        assert all(day.weekday() == 2 for day in skipped)
        assert _dates(event, date(2027, 1, 1), date(2027, 3, 31)) == []

    def it_leaves_a_date_skipped_already_as_it_was():
        event = _series(WEEKLY, _at(2026, 12, 2))
        _skip(event, date(2026, 12, 9))
        with patch.object(CommunityEvent, "_push_skipped_dates"):
            assert event.skip_dates(date(2026, 12, 9), date(2026, 12, 16), by=None) == [date(2026, 12, 16)]
        assert CommunityEventSkip.objects.filter(event=event).count() == 2

    def it_skips_nothing_on_a_day_the_series_does_not_fall_on():
        event = _series(WEEKLY, _at(2026, 12, 2))
        with patch.object(CommunityEvent, "_push_skipped_dates"):
            assert event.skip_dates(date(2026, 12, 10), date(2026, 12, 10), by=None) == []
        assert not CommunityEventSkip.objects.exists()

    def it_refuses_a_one_off():
        event = _series(CommunityEvent.Recurrence.NONE, _at(2026, 12, 2))
        with pytest.raises(ValueError, match="repeating"):
            event.skip_dates(date(2026, 12, 2), date(2026, 12, 2), by=None)

    def it_holds_one_row_per_date():
        event = _series(WEEKLY, _at(2026, 12, 2))
        _skip(event, date(2026, 12, 9))
        with pytest.raises(IntegrityError), transaction.atomic():
            _skip(event, date(2026, 12, 9))


def describe_restore_date():
    def it_brings_a_skipped_date_back():
        event = _last_wednesday()
        _skip(event, date(2026, 12, 30))
        event.occurrences_in(date(2026, 12, 1), date(2026, 12, 31))  # remember the skip first
        with patch.object(CommunityEvent, "_push_skipped_dates") as push:
            assert event.restore_date(date(2026, 12, 30), by=None) is True
        push.assert_called_once_with(actor=None)
        assert [timezone.localdate(s) for s in event.occurrences_in(date(2026, 12, 1), date(2026, 12, 31))] == [
            date(2026, 12, 30)
        ]

    def it_is_false_and_pushes_nothing_for_a_date_not_skipped():
        event = _last_wednesday()
        with patch.object(CommunityEvent, "_push_skipped_dates") as push:
            assert event.restore_date(date(2026, 12, 30), by=None) is False
        push.assert_not_called()


def describe_re_pushing():
    def it_pushes_a_live_event_to_google_and_discord_after_a_skip():
        event = _last_wednesday()
        user = UserFactory()
        with (
            patch.object(CommunityEvent, "push_to_google") as google,
            patch.object(CommunityEvent, "push_to_discord") as discord,
        ):
            event.skip_dates(date(2026, 12, 30), date(2026, 12, 30), by=user)
            event.restore_date(date(2026, 12, 30), by=user)
        assert google.call_count == discord.call_count == 2
        google.assert_called_with(actor=user)

    def it_pushes_nothing_for_an_event_not_yet_live():
        event = _series(MONTHLY, _at(2026, 9, 30), pending=True)
        with (
            patch.object(CommunityEvent, "push_to_google") as google,
            patch.object(CommunityEvent, "push_to_discord") as discord,
        ):
            event.skip_dates(date(2026, 12, 30), date(2026, 12, 30), by=None)
        google.assert_not_called()
        discord.assert_not_called()

    def it_tells_nobody(mailoutbox):
        event = _last_wednesday()
        with (
            patch.object(CommunityEvent, "push_to_google"),
            patch.object(CommunityEvent, "push_to_discord"),
            patch("core.integrations.discord_channel.post_channel_message") as post,
        ):
            event.skip_dates(date(2026, 12, 30), date(2026, 12, 30), by=UserFactory())
            event.restore_date(date(2026, 12, 30), by=None)
        assert mail.outbox == []
        assert not Notification.objects.exists()
        post.assert_not_called()


def describe_skip_card_dates():
    def it_lists_the_next_twelve_dates_with_a_skipped_one_marked():
        event = _series(WEEKLY, _at(2026, 11, 4))
        _skip(event, date(2026, 11, 18))
        with patch("django.utils.timezone.now", return_value=NOW):
            rows = event.skip_card_dates()
        assert len(rows) == 12
        assert rows[0].on == date(2026, 11, 4)
        assert [row.on for row in rows if row.skipped] == [date(2026, 11, 18)]
        assert rows[-1].on == date(2027, 1, 20)

    def it_adds_a_skipped_date_beyond_the_twelve_so_it_can_be_restored():
        event = _series(WEEKLY, _at(2026, 11, 4))
        _skip(event, date(2027, 6, 2))
        with patch("django.utils.timezone.now", return_value=NOW):
            rows = event.skip_card_dates()
        assert len(rows) == 13
        assert rows[-1] == SkipCardDate(start=_at(2027, 6, 2), skipped=True)

    def it_leaves_out_a_skip_already_past():
        event = _series(WEEKLY, _at(2026, 10, 7))
        _skip(event, date(2026, 10, 14))
        with patch("django.utils.timezone.now", return_value=NOW):
            assert not any(row.skipped for row in event.skip_card_dates())

    def it_starts_from_a_series_first_date_when_that_is_later():
        event = _last_wednesday()
        with patch("django.utils.timezone.now", return_value=timezone.make_aware(datetime(2026, 9, 1, 9))):
            rows = event.skip_card_dates()
        assert [row.on for row in rows[:2]] == [date(2026, 9, 30), date(2026, 10, 28)]
        assert len(rows) == 12


def describe_the_ics_and_add_to_calendar():
    def it_carries_an_exdate_per_skipped_date_in_local_time():
        event = _last_wednesday()
        _skip(event, date(2027, 1, 27), date(2026, 12, 30))
        lines = event.ics_vevent_lines(event.starts_at)
        exdates = [line for line in lines if line.startswith("EXDATE")]
        assert exdates == [
            "EXDATE;TZID=America/Los_Angeles:20261230T180000",
            "EXDATE;TZID=America/Los_Angeles:20270127T180000",
        ]
        assert lines.index(exdates[0]) == lines.index(next(line for line in lines if line.startswith("RRULE"))) + 1
        assert "EXDATE;TZID=America/Los_Angeles:20261230T180000" in event.ics_document(event.starts_at)

    def it_carries_none_without_a_skip():
        event = _last_wednesday()
        assert not [line for line in event.ics_vevent_lines(event.starts_at) if line.startswith("EXDATE")]


def describe_the_event_page_date():
    def it_opens_a_link_to_a_skipped_date_on_the_next_real_date():
        event = _last_wednesday()
        _skip(event, date(2026, 11, 25))
        with patch("django.utils.timezone.now", return_value=NOW):
            assert timezone.localdate(event.occurrence_start(date(2026, 11, 25))) == date(2026, 12, 30)
            assert timezone.localdate(event.next_occurrence_start()) == date(2026, 12, 30)


def describe_the_community_calendar():
    def it_drops_a_skipped_date_from_the_month_and_keeps_the_others():
        event = _last_wednesday()
        _skip(event, date(2026, 12, 30))
        entries = community_event_entries(date(2026, 11, 1), date(2027, 1, 31))
        days = [timezone.localdate(entry.start_dt) for entry in entries if entry.title == event.title]
        assert days == [date(2026, 11, 25), date(2027, 1, 27)]


def describe_reminders():
    def it_sends_no_reminder_for_a_skipped_date_and_still_sends_around_it():
        event = _series(WEEKLY, _at(2026, 12, 2), remind_1d=True)
        _skip(event, date(2026, 12, 9))
        before_skipped = timezone.make_aware(datetime(2026, 12, 8, 9))
        before_next = timezone.make_aware(datetime(2026, 12, 15, 9))
        assert list(event_reminder_occurrences(*daily_batch(before_skipped))) == []
        assert [o.anchor.date() for o in event_reminder_occurrences(*daily_batch(before_next))] == [date(2026, 12, 16)]

    def it_sends_no_happening_now_ping_for_a_skipped_date():
        event = _series(WEEKLY, _at(2026, 12, 2), notify_happening_now=True)
        _skip(event, date(2026, 12, 9))
        assert list(event_happening_now_occurrences(_at(2026, 12, 9) - timedelta(minutes=5))) == []
        assert len(list(event_happening_now_occurrences(_at(2026, 12, 16) - timedelta(minutes=5)))) == 1
