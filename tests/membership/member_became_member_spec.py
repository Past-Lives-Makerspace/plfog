"""The 0323 data step (#1311): every row that is a member now is stamped from its Join Date, else when it was made.

Delete once 0323 has run in production (STANDARDS section 3).
"""

from __future__ import annotations

import importlib
from datetime import date, datetime, time

import pytest
from django.apps import apps
from django.utils import timezone

from membership.models import Member
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

_migration = importlib.import_module("membership.migrations.0323_member_became_member_at")


def _blank(member: Member) -> None:
    Member.objects.filter(pk=member.pk).update(became_member_at=None)


def describe_stamp_members():
    @pytest.mark.parametrize("status", [Member.Status.ACTIVE, Member.Status.FORMER, Member.Status.SUSPENDED])
    def it_stamps_a_member_from_their_join_date(status):
        member = MemberFactory(status=status, join_date=date(2025, 3, 9))
        _blank(member)

        _migration.stamp_members(apps, None)

        member.refresh_from_db()
        assert member.became_member_at == timezone.make_aware(datetime.combine(date(2025, 3, 9), time.min))

    def it_falls_back_to_when_the_row_was_made():
        member = MemberFactory(join_date=None)
        _blank(member)

        _migration.stamp_members(apps, None)

        member.refresh_from_db()
        assert member.became_member_at == member.created_at

    @pytest.mark.parametrize("status", [Member.Status.INVITED, Member.Status.GUEST])
    def it_leaves_someone_who_was_never_a_member_blank(status):
        member = MemberFactory(status=status)

        _migration.stamp_members(apps, None)

        member.refresh_from_db()
        assert member.became_member_at is None

    def it_reverses_to_blank():
        member = MemberFactory()

        _migration.clear_stamps(apps, None)

        member.refresh_from_db()
        assert member.became_member_at is None
