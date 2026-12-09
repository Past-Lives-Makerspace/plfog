"""BDD specs for the GuildStaffMembership model and its Guild / email helpers."""

from __future__ import annotations

import pytest
from django.db import IntegrityError, transaction

from core.events import resolvers
from membership.models import GuildStaffHeading, GuildStaffMembership, GuildStaffOrderStaleError
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, acting_admin

pytestmark = pytest.mark.django_db

Role = GuildStaffMembership.Role


def describe_GuildStaffMembership():
    def describe___str__():
        def it_names_the_member_role_and_guild():
            guild = GuildFactory(name="Ceramics")
            member = MemberFactory(full_legal_name="Ada Lovelace")
            sm = GuildStaffMembershipFactory(guild=guild, member=member, role=Role.TREASURER)
            assert str(sm) == f"{member.display_name} — Treasurer of Ceramics"

        def it_uses_the_custom_title_when_set():
            guild = GuildFactory(name="Ceramics")
            member = MemberFactory(full_legal_name="Ada Lovelace")
            sm = GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Glaze Technician")
            assert str(sm) == f"{member.display_name} — Glaze Technician of Ceramics"

    def describe_display_title():
        def it_returns_the_custom_title_when_set():
            sm = GuildStaffMembershipFactory(custom=True, custom_title="Studio Technician")
            assert sm.display_title == "Studio Technician"

        def it_falls_back_to_the_preset_role_label():
            sm = GuildStaffMembershipFactory(role=Role.ORIENTER)
            assert sm.display_title == "Orientor"

    def describe_constraints():
        def it_rejects_a_row_with_neither_role_nor_custom_title():
            with pytest.raises(IntegrityError), transaction.atomic():
                GuildStaffMembershipFactory(role="", custom_title="")

        def it_rejects_a_row_with_both_a_role_and_a_custom_title():
            with pytest.raises(IntegrityError), transaction.atomic():
                GuildStaffMembershipFactory(role=Role.CO_LEAD, custom_title="Studio Technician")

        def it_rejects_a_duplicate_preset_role_for_the_same_member():
            guild = GuildFactory()
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=member, role=Role.SECRETARY)
            with pytest.raises(IntegrityError), transaction.atomic():
                GuildStaffMembershipFactory(guild=guild, member=member, role=Role.SECRETARY)

        def it_rejects_a_duplicate_custom_title_for_the_same_member():
            guild = GuildFactory()
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Studio Technician")
            with pytest.raises(IntegrityError), transaction.atomic():
                GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Studio Technician")

        def it_allows_one_member_to_hold_a_preset_role_and_a_custom_title():
            guild = GuildFactory()
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=member, role=Role.ORIENTER)
            GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Studio Technician")
            assert guild.staff_memberships.filter(member=member).count() == 2


def describe_Guild_staff_helpers():
    def describe_is_staffed_by():
        def it_is_true_only_for_staff_members():
            guild = GuildFactory()
            staff = MemberFactory()
            stranger = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=staff, role=Role.SECRETARY)
            assert guild.is_staffed_by(staff) is True
            assert guild.is_staffed_by(stranger) is False

    def describe_staff_by_role():
        def it_groups_members_in_role_declaration_order():
            guild = GuildFactory()
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.SECRETARY)
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.ORIENTER)
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.CO_LEAD)
            labels = [label for label, _ in guild.staff_by_role()]
            assert labels == ["Co-Lead", "Secretary", "Orientor"]

        def it_sorts_members_within_a_role_by_name():
            guild = GuildFactory()
            zoe = MemberFactory(full_legal_name="Zoe")
            amy = MemberFactory(full_legal_name="Amy")
            GuildStaffMembershipFactory(guild=guild, member=zoe, role=Role.CO_LEAD)
            GuildStaffMembershipFactory(guild=guild, member=amy, role=Role.CO_LEAD)
            _label, rows = guild.staff_by_role()[0]
            assert [r.member_id for r in rows] == [amy.pk, zoe.pk]

        def it_is_empty_with_no_staff():
            assert GuildFactory().staff_by_role() == []

        def it_lists_presets_first_then_custom_titles_alphabetically():
            guild = GuildFactory()
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.SECRETARY)
            GuildStaffMembershipFactory(
                guild=guild, member=MemberFactory(), custom=True, custom_title="Studio Technician"
            )
            GuildStaffMembershipFactory(
                guild=guild, member=MemberFactory(), custom=True, custom_title="Glaze Technician"
            )
            labels = [label for label, _ in guild.staff_by_role()]
            assert labels == ["Secretary", "Glaze Technician", "Studio Technician"]

        def it_groups_a_custom_title_as_its_own_heading():
            guild = GuildFactory()
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Glaze Technician")
            grouped = dict(guild.staff_by_role())
            assert [s.member_id for s in grouped["Glaze Technician"]] == [member.pk]

    def describe_staff_by_member():
        def it_lists_each_member_once_with_all_their_titles():
            guild = GuildFactory()
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=member, role=Role.ORIENTER)
            GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Glaze Technician")
            grouped = guild.staff_by_member()
            assert [m.pk for m, _rows in grouped] == [member.pk]
            titles = [sm.display_title for sm in grouped[0][1]]
            assert titles == ["Orientor", "Glaze Technician"]

        def it_orders_a_members_titles_presets_first_then_custom_alphabetically():
            guild = GuildFactory()
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Studio Technician")
            GuildStaffMembershipFactory(guild=guild, member=member, role=Role.TREASURER)
            GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Glaze Technician")
            GuildStaffMembershipFactory(guild=guild, member=member, role=Role.CO_LEAD)
            titles = [sm.display_title for sm in guild.staff_by_member()[0][1]]
            assert titles == ["Co-Lead", "Treasurer", "Glaze Technician", "Studio Technician"]

        def it_lists_members_in_role_order_whatever_their_names():
            # Names run against the role order, so a name sort would reverse this list (#1527).
            guild = GuildFactory()
            co_lead = MemberFactory(full_legal_name="Zoe")
            secretary = MemberFactory(full_legal_name="Yusuf")
            treasurer = MemberFactory(full_legal_name="Xena")
            orientor = MemberFactory(full_legal_name="Wren")
            glaze = MemberFactory(full_legal_name="Vic")
            studio = MemberFactory(full_legal_name="Amy")
            GuildStaffMembershipFactory(guild=guild, member=studio, custom=True, custom_title="Studio Technician")
            GuildStaffMembershipFactory(guild=guild, member=glaze, custom=True, custom_title="Glaze Technician")
            GuildStaffMembershipFactory(guild=guild, member=orientor, role=Role.ORIENTER)
            GuildStaffMembershipFactory(guild=guild, member=treasurer, role=Role.TREASURER)
            GuildStaffMembershipFactory(guild=guild, member=secretary, role=Role.SECRETARY)
            GuildStaffMembershipFactory(guild=guild, member=co_lead, role=Role.CO_LEAD)
            ordered = [m.pk for m, _rows in guild.staff_by_member()]
            assert ordered == [co_lead.pk, secretary.pk, treasurer.pk, orientor.pk, glaze.pk, studio.pk]

        def it_breaks_a_tie_in_the_same_title_by_name_case_insensitively():
            guild = GuildFactory()
            zoe = MemberFactory(full_legal_name="zoe")
            amy = MemberFactory(full_legal_name="Amy")
            bea = MemberFactory(full_legal_name="bea")
            GuildStaffMembershipFactory(guild=guild, member=zoe, role=Role.TREASURER)
            GuildStaffMembershipFactory(guild=guild, member=amy, role=Role.TREASURER)
            GuildStaffMembershipFactory(guild=guild, member=bea, role=Role.TREASURER)
            assert [m.pk for m, _rows in guild.staff_by_member()] == [amy.pk, bea.pk, zoe.pk]

        def it_places_a_member_by_their_highest_title_and_keeps_their_badge_order():
            guild = GuildFactory()
            # Zara's Secretary outranks her custom title; Yuki's Treasurer outranks his Orientor; Amy holds
            # Orientor alone; Aaron holds only a custom title, so he reads after every preset role.
            zara = MemberFactory(full_legal_name="Zara")
            yuki = MemberFactory(full_legal_name="Yuki")
            amy = MemberFactory(full_legal_name="Amy")
            aaron = MemberFactory(full_legal_name="Aaron")
            GuildStaffMembershipFactory(guild=guild, member=aaron, custom=True, custom_title="Glaze Technician")
            GuildStaffMembershipFactory(guild=guild, member=amy, role=Role.ORIENTER)
            GuildStaffMembershipFactory(guild=guild, member=yuki, role=Role.ORIENTER)
            GuildStaffMembershipFactory(guild=guild, member=yuki, role=Role.TREASURER)
            GuildStaffMembershipFactory(guild=guild, member=zara, custom=True, custom_title="Studio Technician")
            GuildStaffMembershipFactory(guild=guild, member=zara, role=Role.SECRETARY)
            grouped = guild.staff_by_member()
            assert [m.pk for m, _rows in grouped] == [zara.pk, yuki.pk, amy.pk, aaron.pk]
            assert [sm.display_title for sm in grouped[0][1]] == ["Secretary", "Studio Technician"]
            assert [sm.display_title for sm in grouped[1][1]] == ["Treasurer", "Orientor"]

        def it_is_empty_with_no_staff():
            assert GuildFactory().staff_by_member() == []

        def it_takes_a_single_query_with_no_n_plus_one(django_assert_num_queries):
            guild = GuildFactory()
            for member in (MemberFactory(), MemberFactory()):
                GuildStaffMembershipFactory(guild=guild, member=member, role=Role.ORIENTER)
                GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Glaze Technician")
            with django_assert_num_queries(1):
                for member, rows in guild.staff_by_member():
                    _ = member.display_name
                    for sm in rows:
                        _ = sm.display_title

    def describe_leadership_members():
        def it_returns_the_lead_plus_staff_without_duplicates():
            lead = MemberFactory()
            guild = GuildFactory(guild_lead=lead)
            staff = MemberFactory()
            GuildStaffMembershipFactory(guild=guild, member=staff, role=Role.SECRETARY)
            # The lead also holds a staff role — they must not appear twice.
            GuildStaffMembershipFactory(guild=guild, member=lead, role=Role.TREASURER)
            ids = [m.pk for m in guild.leadership_members()]
            assert ids.count(lead.pk) == 1
            assert staff.pk in ids

        def it_is_empty_for_a_leadless_guild_with_no_staff():
            assert GuildFactory(guild_lead=None).leadership_members() == []


def describe_guild_leadership_audience():
    """The review and orientation requests reach the leadership through the event system
    (#524), so the audience is the ``guild_leadership`` resolver, not an address list."""

    def _linked(email):
        from django.contrib.auth.models import User

        return User.objects.create_user(username=email, email=email).member

    def it_resolves_nobody_for_no_guild():
        assert resolvers.guild_leadership({"guild": None}) == []

    def it_dedupes_and_skips_members_without_a_login_or_an_email():
        lead = _linked("lead@example.com")
        guild = GuildFactory(guild_lead=lead)
        with_login = _linked("staff@example.com")
        no_login = MemberFactory(_pre_signup_email="nologin@example.com")
        GuildStaffMembershipFactory(guild=guild, member=with_login, role=Role.CO_LEAD)
        GuildStaffMembershipFactory(guild=guild, member=no_login, role=Role.ORIENTER)
        # The lead also holds a staff role; they must resolve once.
        GuildStaffMembershipFactory(guild=guild, member=lead, role=Role.TREASURER)
        users = [user.email for user, _reason in resolvers.guild_leadership({"guild": guild})]
        assert users == ["lead@example.com", "staff@example.com"]


def describe_staff_layout():
    """The Guild Staff list as the guild arranged it: one row per title, in ``position`` order (#1535)."""

    def it_lists_one_row_per_title_in_position_order():
        guild = GuildFactory()
        dana = MemberFactory(full_legal_name="Dana")
        secretary = GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.SECRETARY)
        laser = GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), custom=True, custom_title="Laser")
        orientor = GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.ORIENTER)
        guild.reorder_staff([f"row:{orientor.pk}", f"row:{laser.pk}", f"row:{secretary.pk}"])
        assert [row.pk for row in guild.staff_layout()] == [orientor.pk, laser.pk, secretary.pk]

    def it_falls_back_to_the_1529_order_when_nothing_was_arranged():
        # Rows on one position read as the card did before #1535: role order, then name.
        guild = GuildFactory()
        zoe = MemberFactory(full_legal_name="Zoe")
        amy = MemberFactory(full_legal_name="Amy")
        studio = GuildStaffMembershipFactory(guild=guild, member=amy, custom=True, custom_title="Studio Technician")
        orientor = GuildStaffMembershipFactory(guild=guild, member=zoe, role=Role.ORIENTER)
        co_lead = GuildStaffMembershipFactory(guild=guild, member=zoe, role=Role.CO_LEAD)
        secretary = GuildStaffMembershipFactory(guild=guild, member=amy, role=Role.SECRETARY)
        GuildStaffMembership.objects.filter(guild=guild).update(position=0)
        assert [row.pk for row in guild.staff_layout()] == [co_lead.pk, orientor.pk, secretary.pk, studio.pk]

    def it_is_empty_with_no_staff():
        assert GuildFactory().staff_layout() == []

    def it_takes_two_queries_rows_and_headings_however_long(django_assert_num_queries):
        guild = GuildFactory()
        for _ in range(3):
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.ORIENTER)
            guild.add_staff_heading("Section")
        with django_assert_num_queries(2):
            for item in guild.staff_layout():
                _ = item.name if item.is_heading else (item.member.display_name, item.display_title)

    def it_names_every_row_as_a_token():
        guild = GuildFactory()
        first = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        second = GuildStaffMembershipFactory(guild=guild, role=Role.ORIENTER)
        assert guild.staff_order_tokens() == [f"row:{first.pk}", f"row:{second.pk}"]


def describe_new_staff_rows_land_last():
    def it_puts_the_first_row_at_zero_and_each_new_row_after_the_last():
        guild = GuildFactory()
        first = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        second = GuildStaffMembershipFactory(guild=guild, role=Role.TREASURER)
        assert (first.position, second.position) == (0, 1)

    def it_lands_a_row_added_through_add_staff_last_after_an_arrangement():
        guild = GuildFactory()
        a = GuildStaffMembershipFactory(guild=guild, role=Role.ORIENTER)
        b = GuildStaffMembershipFactory(guild=guild, role=Role.CO_LEAD)
        guild.reorder_staff([f"row:{b.pk}", f"row:{a.pk}"])
        added = guild.add_staff(MemberFactory(), role=Role.CO_LEAD, granted_by=acting_admin())
        assert [row.pk for row in guild.staff_layout()] == [b.pk, a.pk, added.pk]

    def it_keeps_a_position_given_on_create_and_never_moves_a_saved_row():
        guild = GuildFactory()
        GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        placed = GuildStaffMembershipFactory(guild=guild, role=Role.TREASURER, position=7)
        assert placed.position == 7
        placed.can_review_classes = True
        placed.save()
        placed.refresh_from_db()
        assert placed.position == 7

    def it_counts_positions_per_guild():
        GuildStaffMembershipFactory(guild=GuildFactory(), role=Role.SECRETARY)
        other = GuildStaffMembershipFactory(guild=GuildFactory(), role=Role.SECRETARY)
        assert other.position == 0


def describe_reorder_staff():
    def _three() -> tuple[object, list[GuildStaffMembership]]:
        guild = GuildFactory()
        rows = [
            GuildStaffMembershipFactory(guild=guild, role=role)
            for role in (Role.SECRETARY, Role.TREASURER, Role.ORIENTER)
        ]
        return guild, rows

    def it_puts_each_row_at_its_index():
        guild, (a, b, c) = _three()
        guild.reorder_staff([f"row:{c.pk}", f"row:{a.pk}", f"row:{b.pk}"])
        positions = dict(GuildStaffMembership.objects.filter(guild=guild).values_list("pk", "position"))
        assert positions == {c.pk: 0, a.pk: 1, b.pk: 2}

    def it_writes_only_the_rows_that_moved(django_assert_num_queries):
        guild, (a, b, c) = _three()
        # The two lock reads (rows, headings), the savepoint pair and one bulk update of the two rows that moved.
        with django_assert_num_queries(5):
            guild.reorder_staff([f"row:{b.pk}", f"row:{a.pk}", f"row:{c.pk}"])
        assert [row.pk for row in guild.staff_layout()] == [b.pk, a.pk, c.pk]

    @pytest.mark.parametrize("shape", ["missing", "twice", "stranger"])
    def it_refuses_a_list_that_is_not_exactly_the_guilds_rows_and_moves_nothing(shape):
        guild, (a, b, c) = _three()
        stranger = GuildStaffMembershipFactory(role=Role.SECRETARY)
        order = {
            "missing": [f"row:{c.pk}", f"row:{a.pk}"],
            "twice": [f"row:{c.pk}", f"row:{c.pk}", f"row:{a.pk}", f"row:{b.pk}"],
            "stranger": [f"row:{c.pk}", f"row:{a.pk}", f"row:{b.pk}", f"row:{stranger.pk}"],
        }[shape]
        with pytest.raises(GuildStaffOrderStaleError, match="The list changed since this page loaded"):
            guild.reorder_staff(order)
        assert [row.pk for row in guild.staff_layout()] == [a.pk, b.pk, c.pk]

    def it_keeps_every_other_row_in_place_when_one_is_removed():
        guild = GuildFactory()
        dana = MemberFactory()
        secretary = GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.SECRETARY)
        other = GuildStaffMembershipFactory(guild=guild, role=Role.TREASURER)
        orientor = GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.ORIENTER)
        guild.reorder_staff([f"row:{orientor.pk}", f"row:{other.pk}", f"row:{secretary.pk}"])
        guild.remove_staff(secretary, changed_by=acting_admin())
        assert [row.pk for row in guild.staff_layout()] == [orientor.pk, other.pk]


def describe_position_backfill_migration():
    """Migration 0310 writes every existing row's place in #1529's order, per guild (#1535)."""

    def it_writes_the_1529_order_as_positions_per_guild():
        import importlib

        from django.apps import apps

        migration = importlib.import_module("membership.migrations.0310_guildstaffmembership_position")
        guild = GuildFactory()
        zoe = MemberFactory(full_legal_name="zoe")
        amy = MemberFactory(full_legal_name="Amy")
        custom = GuildStaffMembershipFactory(guild=guild, member=amy, custom=True, custom_title="Glaze")
        orientor = GuildStaffMembershipFactory(guild=guild, member=zoe, role=Role.ORIENTER)
        secretary = GuildStaffMembershipFactory(guild=guild, member=amy, role=Role.SECRETARY)
        treasurer = GuildStaffMembershipFactory(guild=guild, member=zoe, role=Role.TREASURER)
        lone = GuildStaffMembershipFactory(guild=GuildFactory(), role=Role.ORIENTER)
        GuildStaffMembership.objects.update(position=5)
        migration.backfill_positions(apps, None)
        positions = dict(GuildStaffMembership.objects.values_list("pk", "position"))
        # Amy's Secretary outranks Zoe's Treasurer, so Amy and both her rows come first.
        assert [positions[row.pk] for row in (secretary, custom, treasurer, orientor)] == [0, 1, 2, 3]
        assert positions[lone.pk] == 0

    def it_puts_every_row_back_on_position_zero_on_the_way_back():
        import importlib

        from django.apps import apps

        migration = importlib.import_module("membership.migrations.0310_guildstaffmembership_position")
        guild = GuildFactory()
        GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        GuildStaffMembershipFactory(guild=guild, role=Role.TREASURER)
        migration.clear_positions(apps, None)
        assert set(GuildStaffMembership.objects.values_list("position", flat=True)) == {0}


def describe_staff_headings():
    """Section headings the guild names itself, in one list with its staff rows (#1535)."""

    def it_adds_a_heading_as_typed_at_the_end_of_the_list():
        guild = GuildFactory()
        row = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        heading = guild.add_staff_heading("work studies, go crazy")
        assert heading.name == "work studies, go crazy"
        assert guild.staff_layout() == [row, heading]
        assert str(heading) == f"work studies, go crazy on {guild.name}'s Guild Staff card"

    def it_lands_a_new_row_after_the_last_heading():
        guild = GuildFactory()
        heading = guild.add_staff_heading("Officers")
        row = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        assert (heading.position, row.position) == (0, 1)
        assert guild.staff_layout() == [heading, row]

    def it_interleaves_headings_and_rows_in_the_saved_order():
        guild = GuildFactory()
        dana = MemberFactory()
        secretary = GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.SECRETARY)
        orientor = GuildStaffMembershipFactory(guild=guild, member=dana, role=Role.ORIENTER)
        co_lead = GuildStaffMembershipFactory(guild=guild, role=Role.CO_LEAD)
        officers = guild.add_staff_heading("Officers")
        studies = guild.add_staff_heading("Work Studies")
        order = [co_lead, officers, secretary, studies, orientor]
        guild.reorder_staff([item.staff_token for item in order])
        assert guild.staff_layout() == order
        assert guild.staff_order_tokens() == [
            f"row:{co_lead.pk}",
            f"heading:{officers.pk}",
            f"row:{secretary.pk}",
            f"heading:{studies.pk}",
            f"row:{orientor.pk}",
        ]

    def it_refuses_an_order_that_leaves_a_heading_out_and_moves_nothing():
        guild = GuildFactory()
        row = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        heading = guild.add_staff_heading("Officers")
        with pytest.raises(GuildStaffOrderStaleError):
            guild.reorder_staff([row.staff_token])
        with pytest.raises(GuildStaffOrderStaleError):
            guild.reorder_staff([heading.staff_token, row.staff_token, f"heading:{heading.pk + 1}"])
        assert guild.staff_layout() == [row, heading]

    def it_renames_a_heading_in_place():
        guild = GuildFactory()
        heading = guild.add_staff_heading("Officers")
        heading.rename("Council")
        heading.refresh_from_db()
        assert (heading.name, heading.position) == ("Council", 0)

    def it_leaves_every_row_in_place_when_a_heading_is_removed():
        guild = GuildFactory()
        first = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        heading = guild.add_staff_heading("Work Studies")
        second = GuildStaffMembershipFactory(guild=guild, role=Role.ORIENTER)
        heading.delete()
        assert guild.staff_layout() == [first, second]
        assert [row.position for row in guild.staff_layout()] == [0, 2]

    def it_keeps_headings_per_guild_and_off_the_info_staff_lines():
        guild = GuildFactory()
        GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        guild.add_staff_heading("Officers")
        GuildFactory().add_staff_heading("Elsewhere")
        assert [item.name for item in guild.staff_layout() if item.is_heading] == ["Officers"]
        assert all(not row.is_heading for _member, rows in guild.staff_by_member() for row in rows)
        assert GuildStaffHeading.objects.count() == 2
