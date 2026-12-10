"""The Class Calendar (Morlock, 2026-12-09): every public class session on the day it meets.

It sits beside the Content Calendar and uses the same month grid, so the team can see which
classes run when while they plan posts. A day holds as many classes as meet on it, where a
day of the Content Calendar holds two posts.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils import timezone

if TYPE_CHECKING:
    from classes.models import ClassOffering, ClassSession


@dataclass(frozen=True)
class ClassTile:
    """One meeting of a class as the grid draws it: its photo, its time and how many seats are left."""

    session: ClassSession
    spots_left: int | None

    @property
    def offering(self) -> ClassOffering:
        return self.session.class_offering

    @property
    def starts(self) -> datetime.datetime:
        """When it starts, in Portland time."""
        return timezone.localtime(self.session.starts_at)

    @property
    def ends(self) -> datetime.datetime:
        return timezone.localtime(self.session.ends_at)

    @property
    def day(self) -> datetime.date:
        """The Portland day it meets, the square it goes in."""
        return self.starts.date()

    @property
    def is_full(self) -> bool:
        """No seat left. A flexible class (``None``) is never full."""
        return self.spots_left == 0

    @property
    def seats(self) -> str:
        """The seat line: Full, 4 of 6 seats left, or blank for a flexible class, which has no seat count."""
        if self.spots_left is None:
            return ""
        if self.is_full:
            return "Full"
        return f"{self.spots_left} of {self.offering.capacity} seats left"


def tiles_between(first: datetime.date, last: datetime.date) -> list[ClassTile]:
    """Every session of a published public class meeting from ``first`` to ``last`` (Portland days), by start.

    Seats come from one batched count (``spots_remaining_map``), not a count per class, and each tile's
    link reads its class record from the same query (review on #1571: it was one query a tile).
    """
    from classes.models import ClassOffering, ClassSession

    zone = timezone.get_current_timezone()
    start = datetime.datetime.combine(first, datetime.time.min, tzinfo=zone)
    end = datetime.datetime.combine(last + datetime.timedelta(days=1), datetime.time.min, tzinfo=zone)
    sessions = list(
        ClassSession.objects.public()
        .filter(starts_at__gte=start, starts_at__lt=end)
        .select_related("class_offering__category", "class_offering__class_record")
        .prefetch_related("class_offering__instructor_rows")
        .order_by("starts_at", "pk")
    )
    offering_ids = {session.class_offering_id for session in sessions}
    spots = ClassOffering.objects.filter(pk__in=offering_ids).spots_remaining_map()
    return [ClassTile(session=session, spots_left=spots[session.class_offering_id]) for session in sessions]
