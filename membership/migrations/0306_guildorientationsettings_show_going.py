from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0305_merge_waiting_digest_and_dead_code"),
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
