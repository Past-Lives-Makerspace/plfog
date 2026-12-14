"""When a member row first held Active, Former or Suspended (#1311), so a returning member earns nobody a tour credit.

The app keeps no status history, so every row that is a member now is stamped from its Join Date (else when the
row was made). Rows Invited or Guest stay blank: they have never been members.
"""

from datetime import datetime, time

from django.db import migrations, models
from django.utils import timezone

BECAME_MEMBER_AT = models.DateTimeField(
    blank=True,
    null=True,
    help_text=(
        "When this row first held Active, Former or Suspended: blank for someone who has never been a "
        "member. Set once and never cleared, so a returning member earns nobody a tour credit (#1311)."
    ),
)

MEMBER_STATUSES = ("active", "former", "suspended")


def add_column(apps, schema_editor) -> None:
    """Plain ADD COLUMN, as 0320: AddField would make SQLite rebuild the member table from a state that lost a column."""
    column_type = BECAME_MEMBER_AT.db_type(schema_editor.connection)
    schema_editor.execute(f"ALTER TABLE membership_member ADD COLUMN became_member_at {column_type} NULL")


def drop_column(apps, schema_editor) -> None:
    schema_editor.execute("ALTER TABLE membership_member DROP COLUMN became_member_at")


def stamp_members(apps, schema_editor) -> None:
    """Stamp every member row with its Join Date at local midnight, else when the row was made."""
    Member = apps.get_model("membership", "Member")
    rows = list(Member.objects.filter(status__in=MEMBER_STATUSES).only("pk", "join_date", "created_at"))
    for row in rows:
        if row.join_date is not None:
            row.became_member_at = timezone.make_aware(datetime.combine(row.join_date, time.min))
        else:
            row.became_member_at = row.created_at
    Member.objects.bulk_update(rows, ["became_member_at"], batch_size=500)


def clear_stamps(apps, schema_editor) -> None:
    Member = apps.get_model("membership", "Member")
    Member.objects.update(became_member_at=None)


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0322_guild_approved_teachers"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(model_name="member", name="became_member_at", field=BECAME_MEMBER_AT),
            ],
            database_operations=[
                migrations.RunPython(add_column, drop_column),
            ],
        ),
        migrations.RunPython(stamp_members, clear_stamps),
    ]
