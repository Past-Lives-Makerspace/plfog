"""Forget LeadershipPage's four retired heading and intro fields (#570, #1437) in Django's state only.

``team_heading``, ``team_intro``, ``guilds_heading`` and ``guilds_intro`` have been unread since
0190 copied the intros onto the tabs. The columns stay for one release because the previous
release, still serving while this deploy migrates (STANDARDS.md section 10), has them on its
model and writes them. Each is NOT NULL with no database default, so the database half gives
each one its model default as a database default: the new code saves the row without naming
them. A follow up to #1437 drops the columns with RunSQL once this release is live.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0302_alter_discordremoval_source"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="leadershippage", name="guilds_heading"),
                migrations.RemoveField(model_name="leadershippage", name="guilds_intro"),
                migrations.RemoveField(model_name="leadershippage", name="team_heading"),
                migrations.RemoveField(model_name="leadershippage", name="team_intro"),
            ],
            database_operations=[
                migrations.AlterField(
                    model_name="leadershippage",
                    name="team_heading",
                    field=models.CharField(
                        max_length=120,
                        default="Leadership & Admin Team",
                        db_default="Leadership & Admin Team",
                        help_text="Retired by #570; the column is dropped in a follow up to #1437.",
                    ),
                ),
                migrations.AlterField(
                    model_name="leadershippage",
                    name="team_intro",
                    field=models.TextField(
                        blank=True,
                        default="The people who keep the makerspace running, and how to reach each of them.",
                        db_default="The people who keep the makerspace running, and how to reach each of them.",
                        help_text="Retired by #570; the column is dropped in a follow up to #1437.",
                    ),
                ),
                migrations.AlterField(
                    model_name="leadershippage",
                    name="guilds_heading",
                    field=models.CharField(
                        max_length=120,
                        default="Guild Leaders",
                        db_default="Guild Leaders",
                        help_text="Retired by #570; the column is dropped in a follow up to #1437.",
                    ),
                ),
                migrations.AlterField(
                    model_name="leadershippage",
                    name="guilds_intro",
                    field=models.TextField(
                        blank=True,
                        default="Every active guild and who leads it, straight from the guild's own settings.",
                        db_default="Every active guild and who leads it, straight from the guild's own settings.",
                        help_text="Retired by #570; the column is dropped in a follow up to #1437.",
                    ),
                ),
            ],
        ),
    ]
