"""BDD specs for a guild's approved teachers (#1677): who may file a class under a guild.

``Guild.welcomes_teacher`` is the one rule, ``approve_teacher`` and ``unapprove_teacher`` change
the list and write one permission row each (#1361), and ``teacher_request_text`` is what a member
who is not approved reads.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from core.models import SiteActivity
from membership import permission_grants
from membership.models import DEFAULT_TEACHER_REQUEST_MESSAGE, Member
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory

pytestmark = pytest.mark.django_db


def _restricted(**kwargs: object):
    return GuildFactory(teachers_approved_only=True, **kwargs)


def describe_welcomes_teacher():
    def it_welcomes_everyone_while_the_switch_is_off():
        guild = GuildFactory()
        assert guild.welcomes_teacher(MemberFactory()) is True
        assert guild.welcomes_teacher(None) is True

    def it_refuses_a_member_who_is_not_approved():
        assert _restricted().welcomes_teacher(MemberFactory()) is False

    def it_refuses_nobody_signed_in_as_a_member():
        assert _restricted().welcomes_teacher(None) is False

    def it_welcomes_a_member_on_the_list():
        guild = _restricted()
        teacher = MemberFactory()
        guild.approved_teachers.add(teacher)
        assert guild.welcomes_teacher(teacher) is True

    def it_welcomes_the_lead_and_the_staff_without_listing_them():
        lead = MemberFactory()
        guild = _restricted(guild_lead=lead)
        staff = GuildStaffMembershipFactory(guild=guild).member
        assert guild.welcomes_teacher(lead) is True
        assert guild.welcomes_teacher(staff) is True

    def it_welcomes_an_admin():
        admin = MemberFactory(fog_role=Member.FogRole.ADMIN)
        assert _restricted().welcomes_teacher(admin) is True

    def it_leaves_the_admin_role_out_when_asked():
        admin = MemberFactory(fog_role=Member.FogRole.ADMIN)
        assert _restricted().welcomes_teacher(admin, admin_counts=False) is False

    def it_does_not_carry_approval_to_another_guild():
        teacher = MemberFactory()
        _restricted().approved_teachers.add(teacher)
        assert _restricted().welcomes_teacher(teacher) is False


def describe_the_list():
    def it_adds_once_and_writes_one_permission_row():
        guild = GuildFactory(name="Qzx Clay")
        teacher = MemberFactory()
        by = User.objects.create_user(username="approver")
        assert guild.approve_teacher(teacher, by=by) is True
        assert guild.approve_teacher(teacher, by=by) is False
        assert list(guild.approved_teachers.all()) == [teacher]
        rows = SiteActivity.objects.filter(kind=SiteActivity.Kind.PERMISSION_GRANTED)
        assert rows.count() == 1
        row = rows.get()
        assert row.payload["grant"] == permission_grants.GUILD_TEACHER
        assert row.payload["guild_name"] == "Qzx Clay"
        assert row.actor == by

    def it_removes_once_and_writes_one_permission_row():
        guild = GuildFactory()
        teacher = MemberFactory()
        guild.approved_teachers.add(teacher)
        assert guild.unapprove_teacher(teacher, by=None) is True
        assert guild.unapprove_teacher(teacher, by=None) is False
        assert not guild.approved_teachers.exists()
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.PERMISSION_REMOVED).count() == 1

    def it_words_the_rows():
        granted = {"grant": permission_grants.GUILD_TEACHER, "change": permission_grants.GRANTED, "guild_name": "Clay"}
        removed = {**granted, "change": permission_grants.REMOVED}
        assert permission_grants.change_headline(granted, "Ondine") == "Approved Ondine to teach for Clay"
        assert permission_grants.change_headline(removed, "Ondine") == "Removed Ondine from Clay approved teachers"


def describe_teacher_request_text():
    def it_starts_as_the_ceramics_guilds_sentence():
        assert GuildFactory().teacher_request_text == DEFAULT_TEACHER_REQUEST_MESSAGE
        assert DEFAULT_TEACHER_REQUEST_MESSAGE == (
            "Please reach out to the Guild Lead or Guild Secretary to begin the process of becoming a teacher."
        )

    def it_uses_the_guilds_own_message_trimmed():
        assert GuildFactory(teacher_request_message="  Ask Qzx first.  ").teacher_request_text == "Ask Qzx first."

    def it_falls_back_when_blank():
        assert GuildFactory(teacher_request_message="   ").teacher_request_text == DEFAULT_TEACHER_REQUEST_MESSAGE
