# The second half of the two phase removal 0156 began (#1432, STANDARDS.md section 10).
# 0156 took ``suspended_members_locked_out`` out of Django's state and gave the column a
# database default of true while the release carrying it was still serving; that release is
# live on production, so no running code reads or writes the column and the real DROP COLUMN
# is safe. The reverse adds it back NOT NULL with that default, the shape 0156 left it in.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0156_remove_siteconfiguration_suspended_members_locked_out_state"),
    ]

    operations = [
        migrations.RunSQL(
            sql="ALTER TABLE core_siteconfiguration DROP COLUMN suspended_members_locked_out;",
            reverse_sql=(
                "ALTER TABLE core_siteconfiguration ADD COLUMN suspended_members_locked_out boolean NOT NULL DEFAULT true;"
            ),
        ),
    ]
