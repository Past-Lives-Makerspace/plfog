"""Latest in the guild on Home's Guild Officers tab (#1514, part 3): the period's happenings, newest first.

Four sources, each the guild's own rows in the period, merged newest first and capped at :data:`LATEST_LIMIT` on the
page (the CSV carries up to ``hub.admin_home.CSV_ACTIVITY_LIMIT``, as the Admin tab's Latest Activity does):

- **Announcements** published (``GuildAnnouncement.objects.published()`` by ``published_at``), each linked to the
  guild's Past Announcements page and naming its author.
- **Classes published** under the guild (``ClassOffering.objects.listed_under(guild=)``, joint classes included, by
  ``published_at``, naming the instructors) and **classes approved** at the guild lead's gate (an APPROVED
  ``GUILD_LEAD`` ``ClassApproval`` by ``decided_at``, naming who decided), each linked to the class's page. A lead's
  approval publishes the class (#1183), so a class approved in the period is two lines.
- **Orientations completed** as the Orientations completed tile counts them: completed bookings by their slot's day
  and recorded orientations by ``completed_on``. :func:`completed_bookings` and :func:`recorded_orientations` are the
  tile's own querysets, so the card and the tile agree. A record names a day, never a time, and its line says the
  date alone.
- **Guild staff changes**: the ``PERMISSION_GRANTED`` and ``PERMISSION_REMOVED`` rows naming this guild
  (``payload["guild_id"]``, written by ``membership.permission_grants.log_change`` for its lead and its staff), read
  through ``core.activity_feed_filters.feed_queryset`` and ``prime_replaced`` as the Activity Feed reads them: who
  joined or left the staff, with what title (a lead's row says "Lead", and whom they replaced), and who did it.

A fixed number of queries whatever the rows: one per source and its prefetch (the classes with their instructors, the
staff rows with their members and the leads they replaced).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.urls import reverse

from core.models import SiteActivity
from hub.growth import _midnight
from membership.models import GuildAnnouncement, OrientationBooking, OrientationRecord

if TYPE_CHECKING:
    from datetime import datetime

    from django.contrib.auth.models import User

    from hub.growth import DateRange
    from membership.models import Guild, OrientationBookingQuerySet, OrientationRecordQuerySet

#: How many lines the card shows; the CSV carries up to the Admin tab's activity cap.
LATEST_LIMIT = 8

_STAFF_KINDS = (SiteActivity.Kind.PERMISSION_GRANTED, SiteActivity.Kind.PERMISSION_REMOVED)

#: The name for an account deleted since, as the Announcements page names a sender whose account is gone.
UNKNOWN = "Unknown"


@dataclass(frozen=True)
class LatestLine:
    """One happening: when, what kind of thing ("Class published"), the thing, who, and the thing's page when it has one.

    ``key`` names the source for specs and the markup (``class-published``, ``class-approved``, ``announcement``,
    ``orientation``, ``staff-added``, ``staff-removed``).
    """

    key: str
    when: datetime
    what: str
    title: str
    who: str = ""
    url: str = ""
    #: A recorded orientation names the day it happened, never a time, so its line shows the date alone.
    day_only: bool = False

    @property
    def headline(self) -> str:
        """The line as the CSV carries it: "Class published: Box Joints 101"."""
        return f"{self.what}: {self.title}"


def _named(user: User | None) -> str:
    """How the card names an account: its member's staff label, else the account's name or email; "" for none."""
    if user is None:
        return ""
    member = getattr(user, "member", None)
    if member is not None:
        return str(member.staff_label)
    return str(user.get_full_name() or user.email)


# ---------------------------------------------------------------------------
# The sources
# ---------------------------------------------------------------------------


def _announcement_lines(guild: Guild, rng: DateRange, limit: int) -> list[LatestLine]:
    """The guild's published announcements in the period, newest first, each linked to Past Announcements. One query."""
    page = reverse("hub_guild_announcements", args=[guild.slug])
    rows = (
        GuildAnnouncement.objects.published()
        .filter(rng.q("published_at"), guild=guild)
        .select_related("author__member")
        .order_by("-published_at", "-pk")[:limit]
    )
    return [
        LatestLine("announcement", row.published_at, "Announcement", row.title, who=_named(row.author), url=page)
        for row in rows
    ]


def _class_lines(guild: Guild, rng: DateRange, limit: int) -> list[LatestLine]:
    """Classes listed under the guild published in the period, and those its lead's gate approved. Four queries."""
    from classes.models import ClassApproval, ClassOffering

    listed = ClassOffering.objects.listed_under(guild=guild)
    published = (
        listed.filter(rng.q("published_at"))
        .select_related("category", "class_record")
        .prefetch_related("instructor_rows")
        .order_by("-published_at", "-pk")[:limit]
    )
    lines = []
    for offering in published:
        assert offering.published_at is not None  # the period filter above
        lines.append(
            LatestLine(
                "class-published",
                offering.published_at,
                "Class published",
                offering.title,
                who=offering.staff_instructor_names,
                url=offering.public_path,
            )
        )
    gates = (
        ClassApproval.objects.filter(
            rng.q("decided_at"),
            role=ClassApproval.Role.GUILD_LEAD,
            decision=ClassApproval.Decision.APPROVED,
            class_offering__in=listed.values("pk"),
        )
        .select_related(
            "class_offering__category",
            "class_offering__class_record",
            "decided_by__member",
            "opened_for_lead__user__member",
        )
        .order_by("-decided_at", "-pk")[:limit]
    )
    for gate in gates:
        assert gate.decided_at is not None  # the period filter above
        lines.append(
            LatestLine(
                "class-approved",
                gate.decided_at,
                "Class approved",
                gate.class_offering.title,
                who=_named(gate.decider),
                url=gate.class_offering.public_path,
            )
        )
    return lines


def completed_bookings(guild: Guild) -> OrientationBookingQuerySet:
    """Completed bookings on the guild's own orientation types: what the Orientations completed tile counts by slot day."""
    return OrientationBooking.objects.completed().filter(orientation_type__guild=guild)


def recorded_orientations(guild: Guild) -> OrientationRecordQuerySet:
    """Orientations recorded by hand on the guild's types: what the tile counts by ``completed_on``."""
    return OrientationRecord.objects.for_guild(guild.pk)


def _orientation_lines(guild: Guild, rng: DateRange, limit: int) -> list[LatestLine]:
    """Orientations completed in the period, the tile's two sources: bookings by their slot's day, records by their day. Two queries."""
    bookings = (
        completed_bookings(guild)
        .filter(rng.q("slot__starts_at"))
        .select_related("member", "slot", "orientation_type")
        .order_by("-slot__starts_at", "-pk")[:limit]
    )
    lines = [
        LatestLine(
            "orientation",
            booking.slot.starts_at,
            "Orientation completed",
            booking.orientation_type.name,
            who=booking.member.staff_label,
        )
        for booking in bookings
    ]
    records = (
        recorded_orientations(guild)
        .filter(completed_on__gte=rng.start, completed_on__lte=rng.end)
        .select_related("member", "orientation_type")
        .order_by("-completed_on", "-created_at", "-pk")[:limit]
    )
    lines += [
        LatestLine(
            "orientation",
            _midnight(record.completed_on),
            "Orientation completed",
            record.orientation_type.name,
            who=record.member.staff_label,
            day_only=True,
        )
        for record in records
    ]
    return lines


def _staff_title(row: SiteActivity) -> str:
    """What the row made or unmade the member: their staff title, or "Lead", with whom a new lead replaced."""
    from membership.permission_grants import GUILD_LEAD, replaced_member

    if row.payload["grant"] != GUILD_LEAD:
        return str(row.payload["title"])
    replaced = replaced_member(row)
    return "Lead" if replaced is None else f"Lead, replacing {replaced.staff_label}"


def _staff_lines(guild: Guild, rng: DateRange, limit: int) -> list[LatestLine]:
    """The guild's lead and staff changes in the period, newest first, as the Activity Feed reads them. Three queries."""
    from core.activity_feed_filters import feed_queryset
    from membership.permission_grants import GUILD_LEAD, GUILD_STAFF, prime_replaced

    rows = list(
        feed_queryset()
        .filter(
            rng.q("created_at"),
            kind__in=_STAFF_KINDS,
            payload__guild_id=guild.pk,
            payload__grant__in=[GUILD_LEAD, GUILD_STAFF],
        )
        .order_by("-created_at", "-pk")[:limit]
    )
    prime_replaced(rows)
    lines = []
    for row in rows:
        added = row.kind == SiteActivity.Kind.PERMISSION_GRANTED
        # The row's target is the member whose role changed; an account deleted since has no name left.
        member = row.target
        name = member.staff_label if member is not None else UNKNOWN
        lines.append(
            LatestLine(
                "staff-added" if added else "staff-removed",
                row.created_at,
                "Added to guild staff" if added else "Removed from guild staff",
                f"{name} ({_staff_title(row)})",
                who=f"by {row.by}" if row.by else "",
            )
        )
    return lines


# ---------------------------------------------------------------------------
# The card
# ---------------------------------------------------------------------------


def latest_lines(guild: Guild, rng: DateRange, limit: int = LATEST_LIMIT) -> list[LatestLine]:
    """Every source merged newest first and capped at ``limit``; each source reads at most ``limit`` rows."""
    lines = (
        _announcement_lines(guild, rng, limit)
        + _class_lines(guild, rng, limit)
        + _orientation_lines(guild, rng, limit)
        + _staff_lines(guild, rng, limit)
    )
    lines.sort(key=lambda line: line.when, reverse=True)
    return lines[:limit]
