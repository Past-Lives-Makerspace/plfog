"""Password sign in for one account (#1659): whether it is on and whose password it is, and the dummy account box."""

from django.db import migrations, models

PASSWORD_SIGN_IN = models.CharField(
    choices=[
        ("off", "Off"),
        ("temporary", "Temporary password from an admin"),
        ("chosen", "Password the member chose"),
    ],
    db_default="off",
    default="off",
    help_text=(
        "Whether this account may sign in with email and password. An admin turns it on with a "
        "temporary password; the member then picks their own. Off means login codes only."
    ),
    max_length=20,
)
SHARED_DEVICE = models.BooleanField(
    db_default=False,
    default=False,
    help_text=(
        "A dummy account for a shared iPad (the kiln station). It keeps the admin's password "
        "and never asks anyone to pick their own."
    ),
)


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0318_reservation_credit_cents"),
    ]

    operations = [
        # Plain ADD COLUMN, as 0288 and 0317: Django's AddField makes SQLite rebuild the member table
        # from the migration state, which forgot can_self_approve_discounts (0284) while its column
        # stays, so a rebuild would drop it. Each column keeps a database default, so the release
        # still serving while this migrates inserts members without naming it (STANDARDS section 10).
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(model_name="member", name="password_sign_in", field=PASSWORD_SIGN_IN),
                migrations.AddField(model_name="member", name="shared_device", field=SHARED_DEVICE),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql="ALTER TABLE membership_member ADD COLUMN password_sign_in varchar(20) DEFAULT 'off' NOT NULL",
                    reverse_sql="ALTER TABLE membership_member DROP COLUMN password_sign_in",
                ),
                migrations.RunSQL(
                    sql="ALTER TABLE membership_member ADD COLUMN shared_device boolean DEFAULT false NOT NULL",
                    reverse_sql="ALTER TABLE membership_member DROP COLUMN shared_device",
                ),
            ],
        ),
    ]
