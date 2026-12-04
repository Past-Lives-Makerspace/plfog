"""Forget ClassOffering.legacy_image_url (#1437) in Django's state only.

The legacy CMS sync that filled it, the image proxy that served it and the command that copied it
into storage are deleted; a production read on 2026-12-04 found 0 of 723 classes with a non empty
value, so nothing depended on it. The column stays for one release because the previous release,
still serving while this deploy migrates (STANDARDS.md section 10), selects it. It is NOT NULL with
no database default, so the database half gives it one (the empty string): the new code inserts
ClassOffering rows without naming the column. A follow up to #1437 drops the column with RunSQL
once this release is live.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("classes", "0115_classoffering_share_token"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="classoffering", name="legacy_image_url"),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="classoffering",
                    name="legacy_image_url",
                    field=models.URLField(
                        blank=True,
                        default="",
                        db_default="",
                        help_text="Retired by #1437; the column is dropped in its follow up.",
                    ),
                ),
            ],
        ),
    ]
