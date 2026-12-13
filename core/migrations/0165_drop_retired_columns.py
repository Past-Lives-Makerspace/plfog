"""Drop the SiteConfiguration columns 0141, 0159 and 0160 forgot in Django's state only, and forget
``general_calendar_url`` and ``UserProfile.tour_status_checked_at`` (#1651).

**Dropped.** 0141 (#1185), 0159 and 0160 (#1437) kept their columns in the database for one release, so
the release still serving while each migrated could read them (STANDARDS.md section 10). Those
releases are long past. The columns drop only where they are: SQLite rebuilds a table from the
migration state on most changes, so a test database lost most of them long ago, and SQLite has no
``DROP COLUMN IF EXISTS``. The reverse adds each back as the state only migration left it.

**Forgotten in state only.** ``general_calendar_url`` (read by nothing since calendar feeds, its URL is
one of them) and ``tour_status_checked_at`` (#950) leave the models in this release, but the release
still serving while it migrates has them on its models and selects them on every load, so their
columns stay one more release. ``general_calendar_url`` is NOT NULL, so it gets a database default:
the new code inserts SiteConfiguration rows without naming it. ``tour_status_checked_at`` is nullable
and needs nothing. A follow up to #1651 drops both columns once this release is live.
"""

from django.db import migrations, models


# (table, column, the column's definition when the reverse adds it back)
COLUMNS = [
    ("core_siteconfiguration", "instructor_discount_codes_need_approval", "boolean NOT NULL DEFAULT false"),
    ("core_siteconfiguration", "legacy_cms_sync_enabled", "boolean NOT NULL DEFAULT false"),
    ("core_siteconfiguration", "legacy_cms_last_synced_at", "timestamp with time zone NULL"),
    ("core_siteconfiguration", "legacy_cms_last_sync_duration", "double precision NULL"),
    ("core_siteconfiguration", "signage_event_qr", "boolean NOT NULL DEFAULT false"),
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
        ("core", "0164_siteactivity_piece_sold"),
    ]

    operations = [
        migrations.RunPython(drop_columns, restore_columns),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="siteconfiguration", name="general_calendar_url"),
                migrations.RemoveField(model_name="userprofile", name="tour_status_checked_at"),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="siteconfiguration",
                    name="general_calendar_url",
                    field=models.URLField(
                        blank=True,
                        default="",
                        db_default="",
                        verbose_name="General Calendar iCal URL",
                        help_text="Retired by #1651; the column is dropped in its follow up.",
                    ),
                ),
            ],
        ),
    ]
