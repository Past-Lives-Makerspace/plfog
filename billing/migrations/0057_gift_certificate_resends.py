"""#1932: a record of each time staff sent a gift certificate again, and whether the email went out."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0056_gift_up_certificates"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="GiftCertificateResend",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "sent_to",
                    models.EmailField(
                        help_text="The address it was sent to, saved on the certificate at the same time.",
                        max_length=254,
                    ),
                ),
                (
                    "press",
                    models.UUIDField(help_text="The id of the modal it was sent from, so a double press sends once."),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("waiting", "Waiting to go out"),
                            ("sent", "Sent"),
                            ("refused", "Refused by the email service"),
                            (
                                "nothing_left",
                                "Not sent, the code was used or stopped working first",
                            ),
                            ("corrected", "Not sent, the address was corrected first"),
                        ],
                        default="waiting",
                        help_text="What happened to the email, written once its task has run.",
                        max_length=12,
                    ),
                ),
                (
                    "created_at",
                    models.DateTimeField(auto_now_add=True, help_text="When they pressed Send."),
                ),
                (
                    "certificate",
                    models.ForeignKey(
                        help_text="The certificate sent again.",
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="resends",
                        to="billing.giftcertificate",
                    ),
                ),
                (
                    "sent_by",
                    models.ForeignKey(
                        help_text="Who pressed Send; blank once their account is deleted.",
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "ordering": ["created_at", "pk"],
            },
        ),
    ]
