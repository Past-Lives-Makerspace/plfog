"""The guild page's Members tab (#1723): every follower of a guild, when they joined and what they are oriented on.

A follower is a :class:`~membership.models.GuildMembership` row. "Oriented on" reads the same two
sources as :meth:`Member.completed_orientation_type_ids` (a completed booking and an admin's
:class:`~membership.models.OrientationRecord`), over the orientation types the guild owns and the
types its equipment owns, so the tab can never disagree with the equipment and guild gates.
:meth:`GuildRoster.load` reads it all in a fixed number of queries, whatever the follower count,
including the Lead, Staff, Teacher and Cubby pills beside each name (#1735).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from django.db.models import Prefetch, Q, QuerySet

from membership.models import (
    CubbyRental,
    Guild,
    GuildMembership,
    Member,
    OrientationBooking,
    OrientationRecord,
    OrientationType,
)


def guild_orientation_types(guild: Guild) -> QuerySet[OrientationType]:
    """The orientation types the Members tab reads and Mark Oriented offers: the guild's own and its equipment's."""
    return OrientationType.objects.filter(Q(guild=guild) | Q(equipment__guild=guild)).order_by("name", "pk")


def preselected_member(choices: QuerySet[Member], raw: str | None) -> int | None:
    """The member pk a member Actions menu link passed as ``?member=`` (#1735, #1889), when ``choices`` holds them.

    ``choices`` are the members the viewer may act on (:func:`membership.permissions.actionable_members`);
    they need not follow the guild. Anything else (missing, not a number, someone out of reach) is ``None``, so the
    page opens as it always does: a stray link is ignored, never an error.
    """
    try:
        pk = int(raw or "")
    except ValueError:
        return None
    return pk if choices.filter(pk=pk).exists() else None


@dataclass(frozen=True)
class GuildRosterRow:
    """One follower's row: who they are, how they followed, and which of the guild's orientations they hold."""

    membership: GuildMembership
    oriented_on: list[OrientationType]
    #: The follower's hand records (:class:`OrientationRecord`) on the guild's types, each with its
    #: type attached: one Remove Orientation per record in the row menu (#1735).
    records: list[OrientationRecord]
    #: The pills beside the name (#1735): the guild's lead, on its staff, an approved teacher.
    is_lead: bool
    is_staff: bool
    is_teacher: bool
    #: The label of the guild cubby the follower holds ("B3"), or "" for none.
    cubby_label: str

    @property
    def member(self) -> Member:
        """The follower."""
        return self.membership.member

    @property
    def is_oriented(self) -> bool:
        """True when the follower completed at least one of this guild's orientation types."""
        return bool(self.oriented_on)

    @property
    def is_account_active(self) -> bool:
        """True when the follower's account is Active; any other status earns a pill beside the name."""
        return self.member.status == Member.Status.ACTIVE

    @property
    def is_discord_linked(self) -> bool:
        """True when the follower connected Discord in the portal (a verified Discord id)."""
        return bool(self.member.discord_user_id)


@dataclass(frozen=True)
class GuildRoster:
    """The Members tab's list: one row per follower, newest follow first, and the guild's orientation types."""

    rows: list[GuildRosterRow]
    types: list[OrientationType]

    @classmethod
    def load(cls, guild: Guild) -> GuildRoster:
        """Every follower of ``guild`` with the guild's orientation types each one completed.

        Seven queries: the guild's types, the follows (members, users and primary emails joined
        or prefetched), completed bookings and records over those types, then the guild's staff,
        approved teachers and live cubby rentals for the pills. Directory privacy does
        not narrow the list: it governs the public directory, and the guild's leadership already
        sees every follower's email on Email Members.
        """
        from allauth.account.models import EmailAddress

        types = {orientation_type.pk: orientation_type for orientation_type in guild_orientation_types(guild)}
        memberships = list(
            GuildMembership.objects.filter(guild=guild)
            .select_related("member__user")
            .prefetch_related(
                Prefetch(
                    "member__user__emailaddress_set",
                    queryset=EmailAddress.objects.filter(primary=True),
                    to_attr="_primary_emailaddresses",
                )
            )
            .order_by("-joined_at", "-pk")
        )
        member_ids = [membership.member_id for membership in memberships]
        completed: defaultdict[int, set[int]] = defaultdict(set)
        records: defaultdict[int, list[OrientationRecord]] = defaultdict(list)
        if types and member_ids:
            pairs = OrientationBooking.objects.filter(
                member_id__in=member_ids, orientation_type_id__in=types, is_completed=True
            ).values_list("member_id", "orientation_type_id")
            for member_id, type_id in pairs:
                completed[member_id].add(type_id)
            for record in OrientationRecord.objects.filter(
                member_id__in=member_ids, orientation_type_id__in=types
            ).order_by("orientation_type__name", "pk"):
                record.orientation_type = types[record.orientation_type_id]
                completed[record.member_id].add(record.orientation_type_id)
                records[record.member_id].append(record)
        staff_ids = set(guild.staff_memberships.values_list("member_id", flat=True))
        teacher_ids = set(guild.approved_teachers.values_list("pk", flat=True))
        cubbies = dict(
            CubbyRental.objects.live()
            .filter(cubby__unit__guild=guild)
            .exclude(status=CubbyRental.Status.PENDING_PAYMENT)
            .values_list("member_id", "cubby__label")
        )
        order = list(types)
        rows = [
            GuildRosterRow(
                membership=membership,
                oriented_on=[types[pk] for pk in order if pk in completed[membership.member_id]],
                records=records[membership.member_id],
                is_lead=membership.member_id == guild.guild_lead_id,
                is_staff=membership.member_id in staff_ids,
                is_teacher=membership.member_id in teacher_ids,
                cubby_label=cubbies.get(membership.member_id, ""),
            )
            for membership in memberships
        ]
        return cls(rows=rows, types=list(types.values()))

    @property
    def oriented_count(self) -> int:
        """How many followers hold at least one of the guild's orientations."""
        return sum(1 for row in self.rows if row.is_oriented)

    @property
    def not_oriented_count(self) -> int:
        """How many followers hold none of the guild's orientations."""
        return len(self.rows) - self.oriented_count

    @property
    def can_mark(self) -> bool:
        """True when Mark Oriented has something to offer: a type to mark a member on, follower or not (#1889)."""
        return bool(self.types)
