"""The portal draws no pictures any more (#1946): the Newsletter tab's two tables and the pause switch go.

Deletes data: every ``Newsletter`` row (the monthly class newsletter drafts, none of which was ever sent) and
every ``MonthBuild`` row (when each month's newsletter or catalog was last built). Nothing of record is lost.
``SocialSettings.auto_generate`` (the pause switch from 0017) goes with the drawing it paused. Submissions,
drawn posts included, are untouched; the two help texts below change wording only, with no SQL.

Reversing brings the tables and the column back empty (the column on, its default), not the rows.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("social", "0017_socialsettings_auto_generate")]

    operations = [
        migrations.RemoveConstraint(model_name="monthbuild", name="social_month_build_once"),
        migrations.DeleteModel(name="MonthBuild"),
        migrations.DeleteModel(name="Newsletter"),
        migrations.RemoveField(model_name="socialsettings", name="auto_generate"),
        migrations.AlterField(
            model_name="socialsettings",
            name="cadence_live_since",
            field=models.DateTimeField(
                blank=True,
                help_text="When the one-off refile of class posts first ran (#1551), kept as a record.",
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="submission",
            name="deleted_run_ids",
            field=models.JSONField(
                blank=True,
                db_default=[],
                default=list,
                help_text=(
                    "For a class post its member deleted or asked to delete: the class runs only it stood for, so it "
                    "is known again when their dates move (social.class_post_rules.runs_only_in)."
                ),
            ),
        ),
    ]
