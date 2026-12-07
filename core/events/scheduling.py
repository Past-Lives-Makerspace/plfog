"""Scheduled-event due-window computation (design §2.6).

Generalizes the proven class reminder window+dedupe pattern: a
scheduled event fires relative to an **anchor** datetime, offset by a fixed
``±offset`` (e.g. *orientation slot start − 48h*, *class session start − 24h*,
*month-end − 48h*). A 15-minute cron tick only wants events whose fire time has
just crossed *now*, so :func:`is_due` checks whether the fire time falls in the
half-open window ``[now, now + window)`` — at most one tick per fire, deduped
downstream by :class:`core.models.EventDelivery`.

This module owns only the **time math**. The generalized SCHEDULER that walks the
registry for due scheduled events and calls :func:`core.events.emit.emit` is a
LATER phase (Phase 5) — see :func:`due_anchor_window` / :func:`is_due` and the
``ScheduledEmailAdapter`` for the pieces it will compose. It is intentionally NOT
wired into ``run_scheduled_tasks`` here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from django.utils import timezone

# The cron cadence (design §2.6: the existing 15-minute ``run_scheduled_tasks``).
DEFAULT_WINDOW = timedelta(minutes=15)


def next_tick(at: datetime) -> datetime:
    """The first cron tick at or after ``at``.

    The cron runs on the quarter hours (``*/15 * * * *`` on Render), and each tick checks the
    sends due before the next one. Every timezone offset this app runs in is whole hours, so
    the quarter marks are the same in UTC and in local time.
    """
    mark = at.replace(minute=at.minute - at.minute % 15, second=0, microsecond=0)
    return mark if mark == at else mark + DEFAULT_WINDOW


def send_tick(fire_at: datetime) -> datetime:
    """The cron tick that sends something firing at ``fire_at``: the quarter hour at or before it.

    A tick at ``t`` fires everything due in ``[t, t + 15 min)`` (:func:`is_due`), so a send due at
    9:07 goes out on the 9:00 tick.
    """
    return fire_at.replace(minute=fire_at.minute - fire_at.minute % 15, second=0, microsecond=0)


@dataclass(frozen=True)
class DueWindow:
    """The fire time for a scheduled event and the tick window it's due in.

    ``fire_at`` = ``anchor + offset`` (``offset`` negative for "before the anchor",
    the common case). ``window_start`` / ``window_end`` bound the half-open tick
    window the scheduler compares against.
    """

    fire_at: datetime
    window_start: datetime
    window_end: datetime

    @property
    def is_due(self) -> bool:
        """Whether the fire time falls in this tick's ``[start, end)`` window."""
        return self.window_start <= self.fire_at < self.window_end


def fire_time(anchor: datetime, offset: timedelta) -> datetime:
    """The absolute time a scheduled event fires: ``anchor + offset``.

    Args:
        anchor: The reference datetime (slot start, session start, month-end, …).
        offset: Signed offset — negative for "N before the anchor"
            (``timedelta(hours=-48)``), positive for "N after".

    Returns:
        The datetime the event should fire at.
    """
    return anchor + offset


def due_anchor_window(
    anchor: datetime,
    offset: timedelta,
    *,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
) -> DueWindow:
    """Compute the fire time and the current tick window for one scheduled event.

    The window is the proven class reminder shape: ``[now, now +
    window)``. An event is due when its fire time has crossed into this window
    since the previous tick — exactly once, regardless of how often the cron runs
    (the per-target dedupe in :class:`core.models.EventDelivery` is the backstop).

    Args:
        anchor: The reference datetime the offset is measured from.
        offset: Signed ``±offset`` from the anchor.
        now: Override for "current time" (tests pass a fixed value); defaults to
            ``django.utils.timezone.now()``.
        window: The tick width; defaults to the 15-minute cron cadence.

    Returns:
        A :class:`DueWindow` whose :attr:`DueWindow.is_due` says whether to fire.
    """
    current = now or timezone.now()
    return DueWindow(
        fire_at=fire_time(anchor, offset),
        window_start=current,
        window_end=current + window,
    )


def is_due(
    anchor: datetime,
    offset: timedelta,
    *,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
) -> bool:
    """Whether a scheduled event anchored at ``anchor + offset`` is due this tick."""
    return due_anchor_window(anchor, offset, now=now, window=window).is_due


def daily_batch(now: datetime) -> tuple[datetime, datetime]:
    """The day of sends the morning run owns at ``now``: ``[run hour, run hour tomorrow)``.

    The run hour is the daily jobs' UTC hour (about 6 AM Pacific). ``send_daily_reminders`` sends
    every reminder whose time falls in this batch, so each goes out on the morning run before it
    is due: early, never late. A retry or Run now later the same day owns the same batch, and
    the :class:`core.models.EventDelivery` ledger sends nothing twice.
    """
    from core.management.commands.run_scheduled_tasks import DAILY_UTC_HOUR

    current = now.astimezone(UTC)
    start = current.replace(hour=DAILY_UTC_HOUR, minute=0, second=0, microsecond=0)
    if start > current:
        start -= timedelta(days=1)
    return start, start + timedelta(days=1)


def local_noon(day: date) -> datetime:
    """Noon on ``day`` in the site's timezone: the time of a reminder that belongs to a whole day,
    so the morning run on that day sends it."""
    return timezone.make_aware(datetime.combine(day, time(12)), timezone.get_current_timezone())
