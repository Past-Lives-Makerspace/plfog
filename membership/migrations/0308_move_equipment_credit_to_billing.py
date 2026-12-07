"""Move #787's hourly credit lines into the one credit ledger, then drop EquipmentCredit (#1490 part 1).

billing.0029 adds ``billing.Credit`` first; this copies every EquipmentCredit row across as an
hours line (production held none on 2026-12-06, so it is a safety net) and only then drops the
old table. The reverse recreates the table and copies the hours lines back.
"""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

_SHARED_FIELDS = ("equipment_id", "member_id", "kind", "reservation_id", "granted_by_id", "note")


def copy_to_credit(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Write one hours ``billing.Credit`` line per EquipmentCredit row, keeping its time."""
    EquipmentCredit = apps.get_model("membership", "EquipmentCredit")
    Credit = apps.get_model("billing", "Credit")
    for old in EquipmentCredit.objects.order_by("pk"):
        new = Credit.objects.create(
            unit="hours", amount=old.minutes, **{field: getattr(old, field) for field in _SHARED_FIELDS}
        )
        # created_at is auto_now_add, so the original time is set after the insert.
        Credit.objects.filter(pk=new.pk).update(created_at=old.created_at)


def copy_back(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Move each hours ``billing.Credit`` line back to an EquipmentCredit row; dollar lines have no old home.

    The moved lines leave the ledger, so applying this migration again copies them once, not twice.
    """
    EquipmentCredit = apps.get_model("membership", "EquipmentCredit")
    Credit = apps.get_model("billing", "Credit")
    hours = Credit.objects.filter(unit="hours")
    for line in hours.order_by("pk"):
        old = EquipmentCredit.objects.create(
            minutes=line.amount, **{field: getattr(line, field) for field in _SHARED_FIELDS}
        )
        EquipmentCredit.objects.filter(pk=old.pk).update(created_at=line.created_at)
    hours.delete()


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0029_credit"),
        ("membership", "0307_merge_guild_orientation_and_social"),
    ]

    operations = [
        migrations.RunPython(copy_to_credit, copy_back),
        migrations.RemoveIndex(
            model_name="equipmentcredit",
            name="idx_equipcredit_member",
        ),
        migrations.RemoveConstraint(
            model_name="equipmentcredit",
            name="ck_equipcredit_nonzero",
        ),
        migrations.DeleteModel(
            name="EquipmentCredit",
        ),
    ]
