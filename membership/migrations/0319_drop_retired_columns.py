"""Drop the columns 0284 and 0303 forgot in Django's state only, and forget the teaching
application's columns (#1651).

**Dropped.** 0284 (``membership_member.can_self_approve_discounts``, #1185) and 0303 (LeadershipPage's
``team_heading``, ``team_intro``, ``guilds_heading`` and ``guilds_intro``, #570 and #1437) kept their
columns in the database for one release, so the release still serving while each migrated could
use them (STANDARDS.md section 10). Those releases are long past. The columns drop only where they
are: SQLite rebuilds a table from the migration state on most changes, so a test database can lack
them, and SQLite has no ``DROP COLUMN IF EXISTS``. The reverse adds each back as the state only
migration left it.

**Forgotten in state only.** The 19 teaching application columns (#1295) leave the model in this
release, but the release still serving while it migrates has them on Member and selects them on
every load, so the columns stay one more release. Each NOT NULL one gets a database default, so the
new code inserts members without naming it; the two dates are nullable and need nothing. A follow
up to #1651 drops them once this release is live.
"""

from django.db import migrations, models


# (table, column, the column's definition when the reverse adds it back)
COLUMNS = [
    ("membership_member", "can_self_approve_discounts", "boolean NOT NULL DEFAULT false"),
    ("membership_leadershippage", "team_heading", "varchar(120) NOT NULL DEFAULT 'Leadership & Admin Team'"),
    (
        "membership_leadershippage",
        "team_intro",
        "text NOT NULL DEFAULT 'The people who keep the makerspace running, and how to reach each of them.'",
    ),
    ("membership_leadershippage", "guilds_heading", "varchar(120) NOT NULL DEFAULT 'Guild Leaders'"),
    (
        "membership_leadershippage",
        "guilds_intro",
        "text NOT NULL DEFAULT 'Every active guild and who leads it, straight from the guild''s own settings.'",
    ),
]

# Every teaching application field, in the order it sat on Member.
TEACHING_FIELDS = [
    "teaching_applied_at",
    "teaching_application_note",
    "teaching_contact_method",
    "teaching_contact_detail",
    "teaching_website",
    "teaching_socials",
    "teaching_experience",
    "teaching_class_title",
    "teaching_class_format",
    "teaching_shop_area",
    "teaching_practice_years",
    "teaching_taught_where",
    "teaching_certifications",
    "teaching_space_needs",
    "teaching_class_size",
    "teaching_availability",
    "teaching_anything_else",
    "teaching_decided_at",
    "teaching_decline_reason",
]

RETIRED = "Retired by #1295; the column is dropped in a follow up to #1651."


def _text(max_length: int | None = None) -> models.Field:
    """A NOT NULL text column with a database default of the empty string."""
    if max_length is None:
        return models.TextField(blank=True, default="", db_default="", help_text=RETIRED)
    return models.CharField(max_length=max_length, blank=True, default="", db_default="", help_text=RETIRED)


# The NOT NULL teaching columns and the field that gives each its database default.
NOT_NULL_TEACHING = [
    ("teaching_application_note", _text()),
    ("teaching_contact_method", _text(10)),
    ("teaching_contact_detail", _text(254)),
    (
        "teaching_website",
        models.URLField(blank=True, default="", db_default="", help_text=RETIRED),
    ),
    ("teaching_socials", _text(500)),
    ("teaching_experience", _text(20)),
    ("teaching_class_title", _text(120)),
    ("teaching_class_format", _text(10)),
    ("teaching_shop_area", _text(200)),
    ("teaching_practice_years", _text(10)),
    ("teaching_taught_where", _text()),
    ("teaching_certifications", _text()),
    ("teaching_space_needs", _text()),
    ("teaching_class_size", _text(10)),
    (
        "teaching_availability",
        models.JSONField(blank=True, default=list, db_default=[], help_text=RETIRED),
    ),
    ("teaching_anything_else", _text()),
    ("teaching_decline_reason", _text(300)),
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
        ("membership", "0318_reservation_credit_cents"),
    ]

    operations = [
        migrations.RunPython(drop_columns, restore_columns),
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="member", name=name) for name in TEACHING_FIELDS],
            database_operations=[
                migrations.AlterField(model_name="member", name=name, field=field) for name, field in NOT_NULL_TEACHING
            ],
        ),
    ]
