"""BDD specs for GuildRoster (#1723): the guild page's Members tab list.

Every follower of the guild, newest follow first, with the guild's own and its equipment's orientation
types each one completed, by booking or by an admin's record. Another guild's types never count.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from membership.guild_roster import GuildRoster
from membership.models import GuildMembership, Member
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _follow(guild, member: Member, *, days_ago: int = 0) -> GuildMembership:
    membership = GuildMembershipFactory(guild=guild, member=member)
    GuildMembership.objects.filter(pk=membership.pk).update(joined_at=timezone.now() - timedelta(days=days_ago))
    return membership


def describe_load():
    def it_lists_every_follower_newest_first_and_nobody_else():
        guild = GuildFactory()
        older = MemberFactory(show_in_directory=False)
        newer = MemberFactory()
        _follow(guild, older, days_ago=10)
        _follow(guild, newer, days_ago=1)
        GuildMembershipFactory(guild=GuildFactory(), member=MemberFactory())
        roster = GuildRoster.load(guild)
        assert [row.member for row in roster.rows] == [newer, older]

    def it_counts_guild_and_equipment_types_by_booking_or_record_and_ignores_other_guilds():
        guild = GuildFactory()
        shop = OrientationTypeFactory(guild=guild, name="Shop Basics")
        lathe = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=guild), name="Lathe")
        foreign = OrientationTypeFactory(guild=GuildFactory(), name="Kiln")
        booked = MemberFactory()
        recorded = MemberFactory()
        foreign_only = MemberFactory()
        unfinished = MemberFactory()
        for member in (booked, recorded, foreign_only, unfinished):
            _follow(guild, member)
        OrientationBookingFactory(
            member=booked, slot=OrientationSlotFactory(guild=guild, orientation_type=shop), is_completed=True
        )
        OrientationRecordFactory(member=booked, orientation_type=lathe)
        OrientationRecordFactory(member=recorded, orientation_type=lathe)
        OrientationRecordFactory(member=foreign_only, orientation_type=foreign)
        OrientationBookingFactory(
            member=unfinished, slot=OrientationSlotFactory(guild=guild, orientation_type=shop), is_completed=False
        )

        rows = {row.member: row for row in GuildRoster.load(guild).rows}
        assert rows[booked].oriented_on == [lathe, shop]
        assert rows[recorded].oriented_on == [lathe]
        assert rows[foreign_only].oriented_on == []
        assert rows[unfinished].is_oriented is False
        roster = GuildRoster.load(guild)
        assert (roster.oriented_count, roster.not_oriented_count) == (2, 2)

    def it_reads_in_four_queries_whatever_the_follower_count():
        guild = GuildFactory()
        shop = OrientationTypeFactory(guild=guild, name="Shop Basics")
        for _ in range(6):
            member = MemberFactory()
            _follow(guild, member)
            OrientationRecordFactory(member=member, orientation_type=shop)
        with CaptureQueriesContext(connection) as queries:
            roster = GuildRoster.load(guild)
            [(row.member.primary_email, row.member.initials) for row in roster.rows]
        assert len(queries) <= 4

    def it_skips_the_orientation_reads_for_a_guild_with_no_types():
        guild = GuildFactory()
        _follow(guild, MemberFactory())
        with CaptureQueriesContext(connection) as queries:
            roster = GuildRoster.load(guild)
        assert len(queries) == 2
        assert roster.rows[0].is_oriented is False


def describe_row():
    def it_reads_account_status_and_discord_link():
        guild = GuildFactory()
        _follow(guild, MemberFactory(status=Member.Status.FORMER, discord_user_id=""))
        _follow(guild, MemberFactory(discord_user_id="123456789012345678"), days_ago=1)
        former, linked = GuildRoster.load(guild).rows
        assert (former.is_account_active, former.is_discord_linked) == (False, False)
        assert (linked.is_account_active, linked.is_discord_linked) == (True, True)
