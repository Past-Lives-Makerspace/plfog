"""Forget the legacy CMS sync's three SiteConfiguration columns (#1437) in Django's state only.

The nightly pull from classes.pastlives.space is deleted: that host has been plfog since #560, and
re-enabling the pull would rewrite sessions. Its switch and its two status columns go with it. The
columns stay for one release because the previous release, still serving while this deploy migrates
(STANDARDS.md section 10), reads them. ``legacy_cms_sync_enabled`` is NOT NULL with no database
default, so the database half gives it one (false, what production holds): the new code inserts
SiteConfiguration rows without naming the column. The two status columns are nullable and need
nothing. A follow up to #1437 drops all three with RunSQL once this release is live.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0158_delete_copyreviewcomment"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="siteconfiguration", name="legacy_cms_sync_enabled"),
                migrations.RemoveField(model_name="siteconfiguration", name="legacy_cms_last_synced_at"),
                migrations.RemoveField(model_name="siteconfiguration", name="legacy_cms_last_sync_duration"),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="siteconfiguration",
                    name="legacy_cms_sync_enabled",
                    field=models.BooleanField(
                        default=False,
                        db_default=False,
                        verbose_name="Sync offerings from legacy CMS",
                        help_text="Retired by #1437; the column is dropped in its follow up.",
                    ),
                ),
            ],
        ),
    ]
