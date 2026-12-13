"""Drop the table and columns 0103, 0104 and 0116 forgot in Django's state only (#1651).

Each of those migrations kept its piece in the database for one release, so the release still
serving while it migrated could read it (STANDARDS.md section 10). Those releases are long past and
nothing reads ``classes_discountcoderequest`` (#1185), ``classes_classsettings.instructor_approval_required``
(#1183) or ``classes_classoffering.legacy_image_url`` (#1437) any more.

The table is put back into the state for one step so a real ``DeleteModel`` drops it and its reverse
recreates it, in the shape 0103 left it (no foreign key constraints).

The columns drop only where they are: SQLite rebuilds a table from the migration state on most
changes, so a test database lost them long ago, and SQLite has no ``DROP COLUMN IF EXISTS``. The
reverse adds each back as the state only migration left it.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


# (table, column, the column's definition when the reverse adds it back)
COLUMNS = [
    ("classes_classsettings", "instructor_approval_required", "boolean NOT NULL DEFAULT true"),
    ("classes_classoffering", "legacy_image_url", "varchar(200) NOT NULL DEFAULT ''"),
]


def _columns(schema_editor, table: str) -> set[str]:
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, table)}


def drop_columns(apps, schema_editor) -> None:
    """Drop each retired column that is still there."""
    qn = schema_editor.quote_name
    for table, column, _definition in COLUMNS:
        if column in _columns(schema_editor, table):
            schema_editor.execute(f"ALTER TABLE {qn(table)} DROP COLUMN {qn(column)}")


def restore_columns(apps, schema_editor) -> None:
    """Undo :func:`drop_columns`: add back each column that is missing."""
    qn = schema_editor.quote_name
    for table, column, definition in COLUMNS:
        if column not in _columns(schema_editor, table):
            schema_editor.execute(f"ALTER TABLE {qn(table)} ADD COLUMN {qn(column)} {definition}")


class Migration(migrations.Migration):
    dependencies = [
        ("classes", "0126_fold_duplicate_classes"),
        ("membership", "0282_seed_grant_guides"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RunPython(drop_columns, restore_columns),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="DiscountCodeRequest",
                    fields=[
                        (
                            "id",
                            models.BigAutoField(
                                auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                            ),
                        ),
                        ("code", models.CharField(max_length=40)),
                        ("discount_pct", models.PositiveIntegerField(blank=True, null=True)),
                        ("discount_fixed_cents", models.PositiveIntegerField(blank=True, null=True)),
                        ("valid_from", models.DateField(blank=True, null=True)),
                        ("valid_until", models.DateField(blank=True, null=True)),
                        ("max_uses", models.PositiveIntegerField(blank=True, null=True)),
                        ("reason", models.TextField()),
                        ("status", models.CharField(default="pending", max_length=10)),
                        ("decision_note", models.TextField(blank=True, default="")),
                        ("created_at", models.DateTimeField(auto_now_add=True)),
                        ("decided_at", models.DateTimeField(blank=True, null=True)),
                        (
                            "class_offering",
                            models.ForeignKey(
                                db_constraint=False,
                                on_delete=django.db.models.deletion.CASCADE,
                                related_name="+",
                                to="classes.classoffering",
                            ),
                        ),
                        (
                            "decided_by",
                            models.ForeignKey(
                                blank=True,
                                db_constraint=False,
                                null=True,
                                on_delete=django.db.models.deletion.SET_NULL,
                                related_name="+",
                                to=settings.AUTH_USER_MODEL,
                            ),
                        ),
                        (
                            "discount_code",
                            models.OneToOneField(
                                blank=True,
                                db_constraint=False,
                                null=True,
                                on_delete=django.db.models.deletion.SET_NULL,
                                related_name="+",
                                to="classes.discountcode",
                            ),
                        ),
                        (
                            "requested_by",
                            models.ForeignKey(
                                db_constraint=False,
                                on_delete=django.db.models.deletion.PROTECT,
                                related_name="+",
                                to="membership.member",
                            ),
                        ),
                    ],
                    options={
                        "constraints": [
                            models.CheckConstraint(
                                condition=models.Q(
                                    ("discount_pct__isnull", False),
                                    ("discount_fixed_cents__isnull", False),
                                    _connector="OR",
                                ),
                                name="discount_request_has_value",
                            )
                        ],
                    },
                ),
            ],
        ),
        migrations.DeleteModel(name="DiscountCodeRequest"),
    ]
