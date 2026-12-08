"""#1484 part 6: each sale freezes the Past Lives percent, and remembers when its fee wait was alerted."""

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("sell", "0002_sale"),
    ]

    operations = [
        migrations.AddField(
            model_name="sale",
            name="fee_wait_alerted_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When the Webmasters were told this sale's Stripe fee was still unread a week after payment.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="sale",
            name="past_lives_percent",
            field=models.PositiveSmallIntegerField(
                db_default=20,
                default=20,
                help_text="The whole percent of the sale's net (the price less Stripe's fee) Past Lives keeps, copied from Billing Settings when it sold. The artists split the rest.",
                validators=[django.core.validators.MaxValueValidator(100)],
            ),
        ),
    ]
