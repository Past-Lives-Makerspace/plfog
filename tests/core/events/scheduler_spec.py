"""Generalized scheduled-event walker (§2.5/§2.6) — anchor ± offset → emit, deduped."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from django.utils import timezone

from core.events.registry import Channel
import pytest

from core.events.scheduler import ScheduledOccurrence, flush_digests, run_daily, run_due, run_sources
from core.events.scheduling import daily_batch, local_noon
from core.models import EventDelivery


def _occurrence(*, anchor, offset, period, member=None, title="Hi", body="There"):
    """A minimal single-user occurrence for the ``event.approved`` event (in_app + email).

    ``event.approved`` resolves via SINGLE_USER (the explicit ``user`` in context) and
    has an in-app channel, so it exercises the per-recipient fan-out + dedupe.
    """
    return ScheduledOccurrence(
        event_key="event.approved",
        anchor=anchor,
        offset=offset,
        context={"user": member.user if member is not None else None},
        period=period,
        title=title,
        body=body,
    )


def describe_run_due():
    def it_fires_a_due_occurrence_and_dedupes_on_event_delivery(db, linked_member):
        member = linked_member()
        now = timezone.now()
        anchor = now + timedelta(hours=48)  # 48h-before fires exactly now
        occ = _occurrence(anchor=anchor, offset=timedelta(hours=-48), period="2026-06", member=member)

        fired = run_due([occ], now=now)

        assert fired == 1
        assert EventDelivery.objects.filter(
            event_key="event.approved",
            target_ref=f"user:{member.user.pk}",
            channel=Channel.IN_APP.value,
            period="2026-06",
        ).exists()

    def it_does_not_fire_an_occurrence_outside_the_window(db, linked_member):
        member = linked_member()
        now = timezone.now()
        anchor = now + timedelta(hours=72)  # 48h-before fires in 24h, not this tick
        occ = _occurrence(anchor=anchor, offset=timedelta(hours=-48), period="2026-06", member=member)

        assert run_due([occ], now=now) == 0
        assert EventDelivery.objects.count() == 0

    def it_is_idempotent_across_reruns_in_the_same_window(db, linked_member):
        member = linked_member()
        now = timezone.now()
        anchor = now + timedelta(hours=48)
        occ = _occurrence(anchor=anchor, offset=timedelta(hours=-48), period="2026-06", member=member)

        assert run_due([occ], now=now) == 1
        # A re-run within the same tick window must not re-deliver (EventDelivery dedupe).
        again = _occurrence(anchor=anchor, offset=timedelta(hours=-48), period="2026-06", member=member)
        assert run_due([again], now=now) == 0

    def it_isolates_one_occurrence_per_period_bucket(db, linked_member):
        member = linked_member()
        now = timezone.now()
        anchor = now + timedelta(hours=48)
        run_due([_occurrence(anchor=anchor, offset=timedelta(hours=-48), period="2026-06", member=member)], now=now)
        # A different period (next month) for the same user re-fires.
        fired = run_due(
            [_occurrence(anchor=anchor, offset=timedelta(hours=-48), period="2026-07", member=member)], now=now
        )
        assert fired == 1


def describe_run_sources():
    def it_walks_each_source_and_fires_due_occurrences(db, linked_member):
        m1 = linked_member()
        m2 = linked_member()
        now = timezone.now()
        anchor = now + timedelta(hours=48)

        def source_a(current):
            yield _occurrence(anchor=anchor, offset=timedelta(hours=-48), period="a", member=m1)

        def source_b(current):
            # one due, one not
            yield _occurrence(anchor=anchor, offset=timedelta(hours=-48), period="b", member=m2)
            yield _occurrence(anchor=now + timedelta(days=10), offset=timedelta(hours=-48), period="future", member=m2)

        fired = run_sources([source_a, source_b], now=now)
        assert fired == 2

    def it_defaults_now_to_current_time(db):
        # An empty source list fires nothing and does not raise.
        assert run_sources([]) == 0


def describe_run_daily():
    """The morning run (#1503): everything due before the next run goes out at once, early, never late."""

    # 6 AM Pacific on a summer day: the daily run hour (13:00 UTC).
    MORNING = datetime(2026, 7, 14, 13, 0, tzinfo=UTC)

    def it_sends_what_falls_due_before_tomorrows_run_and_nothing_after(db, linked_member):
        member = linked_member()

        def source(start, end):
            assert (start, end) == daily_batch(MORNING)
            # Due tonight: sent this morning, early.
            yield _occurrence(
                anchor=MORNING + timedelta(hours=38), offset=timedelta(hours=-24), period="tonight", member=member
            )
            # Due after tomorrow's run: left for tomorrow.
            yield _occurrence(
                anchor=MORNING + timedelta(hours=49), offset=timedelta(hours=-24), period="later", member=member
            )

        assert run_daily([source], now=MORNING) == 1
        assert EventDelivery.objects.filter(period="tonight").exists()
        assert not EventDelivery.objects.filter(period="later").exists()

    def it_catches_a_reminder_whose_time_passed_while_its_event_is_still_ahead(db, linked_member):
        member = linked_member()

        def source(start, end):
            # A signup after yesterday's run for a class at 10 AM today: due yesterday, class still ahead.
            yield _occurrence(
                anchor=MORNING + timedelta(hours=4), offset=timedelta(hours=-24), period="late", member=member
            )

        assert run_daily([source], now=MORNING) == 1

    def it_never_sends_once_the_thing_it_is_about_has_happened(db, linked_member):
        member = linked_member()

        def source(start, end):
            yield _occurrence(
                anchor=MORNING - timedelta(minutes=5), offset=timedelta(hours=-1), period="gone", member=member
            )

        assert run_daily([source], now=MORNING) == 0

    def it_sends_nothing_twice_on_a_second_run_the_same_day(db, linked_member):
        member = linked_member()

        def source(start, end):
            yield _occurrence(
                anchor=MORNING + timedelta(hours=30), offset=timedelta(hours=-24), period="once", member=member
            )

        assert run_daily([source], now=MORNING) == 1
        assert run_daily([source], now=MORNING + timedelta(hours=5)) == 0

    def it_runs_every_source_then_raises_the_first_failure(db, linked_member):
        member = linked_member()

        def broken(start, end):
            raise RuntimeError("source broke")

        def working(start, end):
            yield _occurrence(
                anchor=MORNING + timedelta(hours=30), offset=timedelta(hours=-24), period="kept", member=member
            )

        with pytest.raises(RuntimeError, match="source broke"):
            run_daily([broken, working], now=MORNING)
        assert EventDelivery.objects.filter(period="kept").exists()

    def it_defaults_now_to_current_time(db):
        assert run_daily([]) == 0


def describe_daily_batch():
    def it_runs_from_this_mornings_run_hour_to_tomorrows():
        afternoon = datetime(2026, 7, 14, 22, 0, tzinfo=UTC)
        assert daily_batch(afternoon) == (
            datetime(2026, 7, 14, 13, 0, tzinfo=UTC),
            datetime(2026, 7, 15, 13, 0, tzinfo=UTC),
        )

    def it_belongs_to_yesterdays_run_before_the_run_hour():
        early = datetime(2026, 7, 14, 9, 0, tzinfo=UTC)
        assert daily_batch(early)[0] == datetime(2026, 7, 13, 13, 0, tzinfo=UTC)


def describe_local_noon():
    def it_is_noon_on_the_day_in_the_sites_timezone():
        noon = local_noon(date(2026, 12, 28))
        assert timezone.localtime(noon).hour == 12
        assert noon.astimezone(UTC) == datetime(2026, 12, 28, 20, 0, tzinfo=UTC)


def describe_ScheduledOccurrence():
    def it_reports_due_via_the_window_math():
        now = timezone.now()
        occ = ScheduledOccurrence(
            event_key="event.approved", anchor=now + timedelta(hours=48), offset=timedelta(hours=-48)
        )
        assert occ.is_due(now=now) is True
        not_yet = ScheduledOccurrence(
            event_key="event.approved", anchor=now + timedelta(hours=72), offset=timedelta(hours=-48)
        )
        assert not_yet.is_due(now=now) is False

    def it_is_due_at_its_anchor_plus_offset():
        now = timezone.now()
        occ = ScheduledOccurrence(event_key="event.approved", anchor=now, offset=timedelta(hours=-3))
        assert occ.fire_at == now - timedelta(hours=3)


def describe_flush_digests():
    def it_sends_nothing_before_8am_pacific(db):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        EventDelivery.objects.create(
            event_key="class_review_requested",
            target_ref="user:1",
            channel=Channel.DIGEST.value,
            period="approval:1:request",
            status=EventDelivery.Status.PENDING,
            title="Buffered",
            body="Body",
        )
        assert flush_digests(datetime(2026, 10, 24, 7, 45, tzinfo=ZoneInfo("America/Los_Angeles"))) == {}
        assert EventDelivery.objects.get(target_ref="user:1").status == EventDelivery.Status.PENDING
