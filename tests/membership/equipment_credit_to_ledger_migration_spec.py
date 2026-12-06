"""Data migration spec for membership 0308 (#1490 part 1): EquipmentCredit rows move into billing.Credit and back."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.membership.factories import EquipmentFactory, EquipmentReservationFactory, MemberFactory

_BEFORE = [("membership", "0307_merge_guild_orientation_and_social"), ("billing", "0029_credit")]
_AFTER = [("membership", "0308_move_equipment_credit_to_billing")]
_THEN = datetime(2026, 11, 2, 18, 30, tzinfo=timezone.utc)


def _migrate(targets: list[tuple[str, str]]) -> Any:
    """Migrate to ``targets`` and return that state's historical apps."""
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


def _head() -> None:
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.django_db(transaction=True)
def describe_migration_0308_move_equipment_credit_to_billing():
    def it_moves_each_line_across_as_hours_and_back_again():
        member, manager, router = MemberFactory(), MemberFactory(), EquipmentFactory()
        booking = EquipmentReservationFactory(equipment=router, member=member)
        try:
            apps = _migrate(_BEFORE)
            EquipmentCredit = apps.get_model("membership", "EquipmentCredit")
            granted = EquipmentCredit.objects.create(
                equipment_id=router.pk,
                member_id=member.pk,
                minutes=120,
                kind="granted",
                granted_by_id=manager.pk,
                note="Thanks for the cleanup",
            )
            EquipmentCredit.objects.filter(pk=granted.pk).update(created_at=_THEN)
            EquipmentCredit.objects.create(
                equipment_id=router.pk, member_id=member.pk, minutes=-60, kind="spent", reservation_id=booking.pk
            )

            apps = _migrate(_AFTER)
            Credit = apps.get_model("billing", "Credit")
            lines = list(
                Credit.objects.order_by("pk").values_list(
                    "unit", "amount", "kind", "equipment_id", "member_id", "reservation_id", "granted_by_id", "note"
                )
            )
            assert lines == [
                ("hours", 120, "granted", router.pk, member.pk, None, manager.pk, "Thanks for the cleanup"),
                ("hours", -60, "spent", router.pk, member.pk, booking.pk, None, ""),
            ]
            assert Credit.objects.order_by("pk").first().created_at == _THEN

            apps = _migrate(_BEFORE)
            EquipmentCredit = apps.get_model("membership", "EquipmentCredit")
            back = list(EquipmentCredit.objects.order_by("pk").values_list("minutes", "kind", "note", "created_at"))
            assert back[0] == (120, "granted", "Thanks for the cleanup", _THEN)
            assert [row[:2] for row in back] == [(120, "granted"), (-60, "spent")]
            assert not apps.get_model("billing", "Credit").objects.exists()
        finally:
            _head()
