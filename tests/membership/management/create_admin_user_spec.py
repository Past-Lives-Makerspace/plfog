"""BDD specs for the create_admin_user management command."""

from __future__ import annotations

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from classes.factories import UserFactory
from core.activity_log import activity_message
from core.models import Invite, SiteActivity
from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

BY = "root-admin@example.com"


def _admin(email: str = BY) -> Member:
    """The admin the command runs as (``--by``), with a login account."""
    member = UserFactory(username=email, email=email).member
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


def _run(*emails: str) -> None:
    if not Member.objects.filter(user__email=BY).exists():
        _admin()
    call_command("create_admin_user", *emails, "--by", BY)


def describe_create_admin_user_command():
    def it_invites_and_grants_admin_for_a_new_email(db, mailoutbox):
        MembershipPlanFactory()

        _run("newadmin@example.com")

        member = Member.objects.get(_pre_signup_email__iexact="newadmin@example.com")
        assert member.fog_role == Member.FogRole.ADMIN
        assert member.status == Member.Status.INVITED
        assert ["newadmin@example.com"] in [m.to for m in mailoutbox]

    def it_resends_the_invite_for_an_existing_pending_member(db, mailoutbox):
        MembershipPlanFactory()
        _run("pending@example.com")
        mailoutbox.clear()

        _run("pending@example.com")

        member = Member.objects.get(_pre_signup_email__iexact="pending@example.com")
        assert member.fog_role == Member.FogRole.ADMIN
        assert [m.to for m in mailoutbox] == [["pending@example.com"]]

    def it_promotes_an_existing_signed_up_member_found_by_email_address(db):
        # UserFactory's save creates the member (via signal) and a linked
        # EmailAddress. Clearing _pre_signup_email forces the command's lookup
        # to resolve the member through the EmailAddress path instead.
        user = UserFactory(username="signed@example.com", email="signed@example.com")
        member = user.member
        member._pre_signup_email = ""
        member.save(update_fields=["_pre_signup_email"])

        _run("signed@example.com")

        member.refresh_from_db()
        assert member.fog_role == Member.FogRole.ADMIN

    def it_resends_when_a_pending_invite_exists_but_the_member_lookup_misses(db, mailoutbox):
        MembershipPlanFactory()
        member = MemberFactory(_pre_signup_email="other@example.com", status=Member.Status.INVITED)
        Invite.objects.create(email="ghost@example.com", invited_by=None, member=member)

        _run("ghost@example.com")

        member.refresh_from_db()
        assert member.fog_role == Member.FogRole.ADMIN
        assert ["ghost@example.com"] in [m.to for m in mailoutbox]


def describe_who_made_them_admin():
    def it_logs_each_new_admin_as_made_by_the_by_admin(db):
        MembershipPlanFactory()
        _run("logged@example.com")
        member = Member.objects.get(_pre_signup_email__iexact="logged@example.com")
        [row] = SiteActivity.objects.filter(kind=SiteActivity.Kind.PERMISSION_GRANTED, target_id=member.pk)
        assert row.actor == Member.objects.get(user__email=BY).user
        assert row.payload == {"grant": "admin_role", "change": "granted"}

    def it_requires_by_once_an_admin_exists(db):
        _admin()
        with pytest.raises(CommandError, match="--by is required: an admin already exists"):
            call_command("create_admin_user", "nobody@example.com")
        assert not Member.objects.filter(_pre_signup_email__iexact="nobody@example.com").exists()

    def it_refuses_a_by_who_is_not_an_admin(db):
        UserFactory(username="plain@example.com", email="plain@example.com")
        with pytest.raises(CommandError, match="not an admin"):
            call_command("create_admin_user", "x@example.com", "--by", "plain@example.com")


def describe_the_first_admin_of_a_fresh_install():
    def it_makes_one_admin_without_by_as_their_own_doing(db):
        MembershipPlanFactory()
        call_command("create_admin_user", "first@example.com")
        member = Member.objects.get(_pre_signup_email__iexact="first@example.com")
        assert member.fog_role == Member.FogRole.ADMIN
        [row] = SiteActivity.objects.filter(kind=SiteActivity.Kind.PERMISSION_GRANTED, target_id=member.pk)
        assert row.actor is None  # an invited admin has no account yet
        assert row.payload == {"grant": "admin_role", "change": "granted", "self_serve": True}
        assert row.line.headline == f"{member.staff_label} made themselves an Admin"
        assert row.by == member.staff_label  # never "System"
        name = member.activity_log_name
        assert activity_message(row).startswith(f"{name} made themselves an Admin · {name} · [Link](<")

    def it_credits_a_first_admin_who_already_has_an_account(db):
        user = UserFactory(username="early@example.com", email="early@example.com")
        call_command("create_admin_user", "early@example.com")
        user.member.refresh_from_db()
        assert user.member.fog_role == Member.FogRole.ADMIN
        user.refresh_from_db()
        assert user.is_superuser  # synced, as set_fog_role does
        [row] = SiteActivity.objects.filter(kind=SiteActivity.Kind.PERMISSION_GRANTED, target_id=user.member.pk)
        assert row.actor == user
        assert row.line.actor_name == ""  # their account names them

    def it_makes_only_one_first_admin_without_by(db):
        with pytest.raises(CommandError, match="exactly one email"):
            call_command("create_admin_user", "one@example.com", "two@example.com")
        assert not Member.objects.filter(fog_role=Member.FogRole.ADMIN).exists()

    def it_refuses_a_by_on_a_fresh_install_who_is_not_an_admin(db):
        UserFactory(username="hopeful@example.com", email="hopeful@example.com")
        with pytest.raises(CommandError, match="not an admin"):
            call_command("create_admin_user", "x@example.com", "--by", "hopeful@example.com")

    def it_lets_become_first_admin_run_only_while_there_is_none(db):
        _admin()
        member = MemberFactory()
        with pytest.raises(PermissionError, match="An admin already exists"):
            member.become_first_admin()
        member.refresh_from_db()
        assert member.fog_role == Member.FogRole.MEMBER
