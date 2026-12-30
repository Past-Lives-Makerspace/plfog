"""#1931: where a gift certificate was bought, codes of any shape, and the smaller amounts Gift Up ones may hold."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0055_fine_recompense"),
        ("membership", "0341_upcoming_members"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="giftcertificate",
            name="ck_giftcert_amount",
        ),
        migrations.AddField(
            model_name="giftcertificate",
            name="source",
            field=models.CharField(
                choices=[("portal", "Portal"), ("gift_up", "Gift Up")],
                db_default="portal",
                default="portal",
                help_text="Where it was bought: here, through Stripe, or on Gift Up and imported (#1931).",
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="credit",
            name="kind",
            field=models.CharField(
                choices=[
                    ("granted", "Given by a manager"),
                    ("unused", "Unused time credited"),
                    ("taken_back", "Taken back"),
                    ("spent", "Spent"),
                    ("restored", "Given back by a cancel"),
                    ("ended_early", "Ended early"),
                    ("bought", "Gift certificate bought"),
                    ("imported", "Gift certificate imported"),
                    ("redeemed", "Gift certificate redeemed"),
                    ("refunded", "Refunded as credit"),
                    ("frozen", "Gift certificate payment reversed"),
                ],
                help_text="What this line records.",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="giftcertificate",
            name="amount_cents",
            field=models.PositiveIntegerField(
                help_text="What the code is worth, in cents: what the buyer paid here, or what a Gift Up code held when imported."
            ),
        ),
        migrations.AlterField(
            model_name="giftcertificate",
            name="code",
            field=models.CharField(
                blank=True,
                default="",
                help_text="The code the recipient redeems, like PL-7KQM-3VXA, or a Gift Up code as gift_certificates.normalize_code reads it; blank until the payment lands.",
                max_length=40,
            ),
        ),
        migrations.AlterField(
            model_name="giftcertificate",
            name="issued_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When the payment landed and the code was made, or a Gift Up code was imported; blank while pending.",
                null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="giftcertificate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("amount_cents__gt", 0), ("source", "gift_up")),
                    models.Q(
                        ("amount_cents__gte", 1000),
                        ("amount_cents__lte", 50000),
                        ("source", "portal"),
                    ),
                    _connector="OR",
                ),
                name="ck_giftcert_amount",
            ),
        ),
    ]
