"""#1484 part 6: the piece sale split pair on Billing Settings, and a piece sale as a Payout source."""

import django.core.validators
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0032_credit_redeemed"),
        ("classes", "0120_classsession_google_calendar"),
        ("membership", "0308_move_equipment_credit_to_billing"),
        ("sell", "0003_sale_past_lives_percent"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="billingsettings",
            name="piece_artist_percent",
            field=models.PositiveSmallIntegerField(
                db_default=80,
                default=80,
                help_text="Whole percent of each piece sale's net (price less Stripe's fee) that goes to its artists (0-100).",
                validators=[django.core.validators.MaxValueValidator(100)],
            ),
        ),
        migrations.AddField(
            model_name="billingsettings",
            name="piece_pl_percent",
            field=models.PositiveSmallIntegerField(
                db_default=20,
                default=20,
                help_text="Whole percent of each piece sale's net (price less Stripe's fee) that Past Lives keeps (0-100).",
                validators=[django.core.validators.MaxValueValidator(100)],
            ),
        ),
        migrations.AddField(
            model_name="payout",
            name="sale",
            field=models.ForeignKey(
                blank=True,
                help_text="The piece sale this share comes from (#1484; exactly one source is set). One row per artist: the artists split their portion of the sale's net by the shares frozen on the sale.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payouts",
                to="sell.sale",
            ),
        ),
        migrations.AlterField(
            model_name="payout",
            name="payee",
            field=models.ForeignKey(
                help_text="The instructor, orientor, equipment manager, cubby payee or artist who earned the share.",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payouts",
                to="membership.member",
            ),
        ),
        # Add before remove (STANDARDS §10): the new column exists before the check is widened to it, and the
        # previous release, which never sets ``sale``, satisfies both the old and the new check.
        migrations.RemoveConstraint(
            model_name="payout",
            name="payout_exactly_one_source",
        ),
        migrations.AddConstraint(
            model_name="payout",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", False),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", False),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", False),
                        ("sale__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", False),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="payout_exactly_one_source",
            ),
        ),
        migrations.AddConstraint(
            model_name="payout",
            constraint=models.UniqueConstraint(fields=("sale", "payee"), name="payout_sale_payee_once"),
        ),
    ]
