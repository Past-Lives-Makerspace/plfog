"""BDD specs for the set_fog_role management command."""

from __future__ import annotations

from io import StringIO

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from classes.factories import UserFactory
from core.models import SiteActivity
from membership.models import Member
from tests.membership.factories import MemberFactory

BY = "role-admin@example.com"


@pytest.fixture(autouse=True)
def admin(db) -> Member:
    """The admin the command runs as (``--by``), with a login account."""
    member = UserFactory(username=BY, email=BY).member
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


@pytest.mark.django_db
def describe_set_fog_role_command():
    def it_sets_fog_role_for_existing_member():
        member = MemberFactory(_pre_signup_email="test@example.com", fog_role=Member.FogRole.MEMBER)

        out = StringIO()
        call_command("set_fog_role", "test@example.com", "admin", "--by", BY, stdout=out)

        member.refresh_from_db()
        assert member.fog_role == Member.FogRole.ADMIN
        assert "Admin" in out.getvalue()

    def it_raises_error_for_unknown_email():
        with pytest.raises(CommandError, match="No member found"):
            call_command("set_fog_role", "nobody@example.com", "admin", "--by", BY)

    def it_shows_old_and_new_role_in_output():
        member = MemberFactory(_pre_signup_email="lead@example.com", fog_role=Member.FogRole.ADMIN)

        out = StringIO()
        call_command("set_fog_role", "lead@example.com", "member", "--by", BY, stdout=out)

        member.refresh_from_db()
        assert member.fog_role == Member.FogRole.MEMBER
        output = out.getvalue()
        assert "from 'Admin' to 'Member'" in output

    def it_refuses_the_retired_guild_officer_role():
        MemberFactory(_pre_signup_email="officer@example.com")
        with pytest.raises(CommandError, match="invalid choice"):
            call_command("set_fog_role", "officer@example.com", "guild_officer", "--by", BY)


@pytest.mark.django_db
def describe_who_changed_the_role():
    def it_logs_admin_on_and_off_naming_the_by_admin(admin: Member):
        member = MemberFactory(_pre_signup_email="rowed@example.com", fog_role=Member.FogRole.MEMBER)
        call_command("set_fog_role", "rowed@example.com", "admin", "--by", BY, stdout=StringIO())
        call_command("set_fog_role", "rowed@example.com", "member", "--by", BY, stdout=StringIO())
        rows = SiteActivity.objects.filter(target_id=member.pk, payload__grant="admin_role").order_by("pk")
        assert [(row.kind, row.actor) for row in rows] == [
            (SiteActivity.Kind.PERMISSION_GRANTED, admin.user),
            (SiteActivity.Kind.PERMISSION_REMOVED, admin.user),
        ]

    def it_requires_by():
        MemberFactory(_pre_signup_email="unnamed@example.com")
        with pytest.raises(CommandError, match="--by"):
            call_command("set_fog_role", "unnamed@example.com", "admin")

    def it_refuses_a_by_who_is_not_an_admin():
        UserFactory(username="notadmin@example.com", email="notadmin@example.com")
        MemberFactory(_pre_signup_email="target@example.com")
        with pytest.raises(CommandError, match="Only admins"):
            call_command("set_fog_role", "target@example.com", "admin", "--by", "notadmin@example.com")
