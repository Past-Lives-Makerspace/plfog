"""A tour's life in the Activity feed and the leadership activity log (#1410).

The one place ``tours/`` writes a :class:`~core.models.SiteActivity` row. Every kind here is in
:data:`core.models.ACTIVITY_LOG_KINDS`, so :meth:`SiteActivity.log` queues the Discord line on
commit; nothing in ``tours/`` posts to Discord itself. Each booking service calls
:func:`log_tour_change` inside its own ``transaction.atomic()``, so a change that rolls back logs
nothing. The row's wording is the booking's own (:meth:`tours.models.TourBooking.describe_activity`).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from core.models import SiteActivity
from tours import signals
from tours.models import TourBooking

if TYPE_CHECKING:
    from django.contrib.auth.models import User

#: Which row each change writes. A booking made at once (Confirm Automatically, or the kiosk) is
#: confirmed from the start, so it writes "Tour confirmed" alone, never a request row as well.
KINDS: dict[str, SiteActivity.Kind] = {
    signals.REQUESTED: SiteActivity.Kind.TOUR_REQUESTED,
    signals.BOOKED: SiteActivity.Kind.TOUR_CONFIRMED,
    signals.CONFIRMED: SiteActivity.Kind.TOUR_CONFIRMED,
    signals.DECLINED: SiteActivity.Kind.TOUR_DECLINED,
    signals.LAPSED: SiteActivity.Kind.TOUR_LAPSED,
    signals.HANDED_OFF: SiteActivity.Kind.TOUR_HANDED_OFF,
    signals.CANCELLED: SiteActivity.Kind.TOUR_CANCELLED,
    signals.MOVED: SiteActivity.Kind.TOUR_MOVED,
    TourBooking.Status.ATTENDED: SiteActivity.Kind.TOUR_ATTENDED,
    TourBooking.Status.NO_SHOW: SiteActivity.Kind.TOUR_NO_SHOW,
}


def log_tour_change(
    booking: TourBooking,
    change: str,
    *,
    actor: User | None = None,
    previous_starts_at: datetime | None = None,
) -> SiteActivity:
    """Write the row for ``change`` to ``booking``, inside the caller's transaction.

    Args:
        booking: The saved booking.
        change: A :mod:`tours.signals` change, or an outcome (attended, no show); see :data:`KINDS`.
        actor: The guide or admin who acted, or None for the visitor's own doing and for a lapse or its
            hand off. A hand off by a guide's Decline (#1510) names that guide.
        previous_starts_at: A move's old start, so the line names the old time and the new.
    """
    payload: dict[str, Any] = {}
    if change in (signals.LAPSED, signals.HANDED_OFF) and actor is None:
        payload["automatic"] = True
    if previous_starts_at is not None:
        payload["previous_starts_at"] = previous_starts_at.isoformat()
    return SiteActivity.log(KINDS[change], actor=actor, target=booking, payload=payload)
