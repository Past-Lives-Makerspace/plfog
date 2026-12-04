"""Forget SiteConfiguration.suspended_members_locked_out (#1432) in Django's state only.

A suspended member is now always locked out, so the switch is gone from the model. The column
stays for one release because the previous release, still serving while this deploy migrates
(STANDARDS.md section 10), reads it. It is NOT NULL with no database default, so the database
half gives it one (true, what it held): the new code inserts SiteConfiguration rows without
naming the column. A follow up to #1432 drops the column with RunSQL once this release is live.

The suspended sign in message's help text drops "while suspended members are locked out".
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0155_feature_switched_activity"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="siteconfiguration", name="suspended_members_locked_out"),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="siteconfiguration",
                    name="suspended_members_locked_out",
                    field=models.BooleanField(
                        default=True,
                        db_default=True,
                        verbose_name="Lock out suspended members",
                        help_text="Retired by #1432; the column is dropped in its follow up.",
                    ),
                ),
            ],
        ),
        migrations.AlterField(
            model_name="siteconfiguration",
            name="suspended_member_signin_message",
            field=models.TextField(
                blank=True,
                default="Your membership is paused right now, so this account cannot sign in to the member site.",
                help_text=(
                    "Shown when a suspended member tries to sign in to the member site. The support email is "
                    "shown under it. Blank uses the built in sentence."
                ),
                verbose_name="Suspended member sign in message",
            ),
        ),
    ]
