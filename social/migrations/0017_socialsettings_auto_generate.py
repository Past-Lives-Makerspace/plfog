"""SocialSettings.auto_generate, switched OFF on the live row (Morlock, 2026-12-23: "PLease pause that feature").

Every class save redrew every month's newsletter and catalog and ran the 512 MiB worker out of memory. The field
defaults on for a new site; the existing row is set off here. Reversing turns it back on, then drops the column.
"""

from django.db import migrations, models


def pause(apps, schema_editor):
    apps.get_model("social", "SocialSettings").objects.filter(pk=1).update(auto_generate=False)


def resume(apps, schema_editor):
    apps.get_model("social", "SocialSettings").objects.filter(pk=1).update(auto_generate=True)


class Migration(migrations.Migration):
    dependencies = [("social", "0016_caption_edited")]

    operations = [
        migrations.AddField(
            model_name="socialsettings",
            name="auto_generate",
            field=models.BooleanField(
                default=True,
                help_text=(
                    "Whether the portal draws and files class posts, catalogs and newsletters by itself when a "
                    "class changes. Off: nothing is drawn in the background; Rebuild Now on the Newsletter tab "
                    'still works (Morlock, 2026-12-23: "PLease pause that feature").'
                ),
            ),
        ),
        migrations.RunPython(pause, resume),
    ]
