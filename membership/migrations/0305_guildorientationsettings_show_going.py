from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0304_delete_meeting_children_and_communityeventdraft"),
        ("membership", "0304_waiting_digest_lines_repeat"),
    ]

    operations = [
        migrations.AddField(
            model_name="guildorientationsettings",
            name="show_going",
            field=models.BooleanField(
                default=True,
                help_text="Orientation times people already booked, with seats left, come first and say how many are going, to invite others to join them. Names are never shown.",
            ),
        ),
    ]
