"""Forget SiteConfiguration.signage_event_qr (#1437) in Django's state only.

Event slides always carry a QR, so the switch has been on no form and read by nothing. The column
stays for one release because the previous release, still serving while this deploy migrates
(STANDARDS.md section 10), selects it. It is NOT NULL with no database default, so the database
half gives it one (false, its old default): the new code inserts SiteConfiguration rows without
naming the column. A follow up to #1437 drops the column with RunSQL once this release is live.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0159_remove_siteconfiguration_legacy_cms_sync_state"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="siteconfiguration", name="signage_event_qr"),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="siteconfiguration",
                    name="signage_event_qr",
                    field=models.BooleanField(
                        default=False,
                        db_default=False,
                        verbose_name="Add a QR to event slides",
                        help_text="Retired by #1437; the column is dropped in its follow up.",
                    ),
                ),
            ],
        ),
    ]
