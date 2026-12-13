"""BDD specs for ``Member.whats_new_seen`` and ``Member.whats_new_opened`` (#1007): the two lists and their database defaults.

STANDARDS §10: a migration applies while the previous release still serves, and that release's
``INSERT`` omits the column, as does every historical ``Member`` a migration spec builds. Both land
on the database default, so the column must carry one, the way ``name_at_deletion`` does (0255).
"""

from __future__ import annotations

import pytest
from django.db import connection

from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

#: The two list columns.
COLUMNS = ["whats_new_seen", "whats_new_opened"]


def _insert_without(column: str, **values: object) -> int:
    """Insert one Member naming every column but ``column``, as the release before it arrived did.

    Not a historical model from ``project_state``: that one also names columns dropped since (#1651).
    """
    fields = [field for field in Member._meta.local_concrete_fields if not field.primary_key and field.name != column]
    [(pk,)] = Member._base_manager._insert([Member(**values)], fields=fields, returning_fields=[Member._meta.pk])
    return pk


def describe_the_whats_new_lists():
    @pytest.mark.parametrize("column", COLUMNS)
    def it_starts_empty(column):
        assert getattr(MemberFactory(), column) == []
        assert Member._meta.get_field(column).db_default == []

    @pytest.mark.parametrize("column", COLUMNS)
    def it_reads_as_an_empty_list_on_a_row_written_without_the_column(column):
        plan = MembershipPlanFactory()
        pk = _insert_without(column, membership_plan_id=plan.pk, full_legal_name="Zorblax Historical")

        assert getattr(Member.objects.get(pk=pk), column) == []
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT {column} FROM membership_member WHERE id = %s", [pk])  # noqa: S608 - a column name from this file
            assert cursor.fetchone()[0] in ("[]", [])
