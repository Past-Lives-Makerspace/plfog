"""#1311 part 2: a tour or referral credit as a Payout source."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0042_payouttransfer_second_charge"),
        ("classes", "0129_registration_balance_charge"),
        ("membership", "0323_member_became_member_at"),
        ("sell", "0007_piece_is_draft"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="payout",
            name="tour_credit",
            field=models.OneToOneField(
                blank=True,
                help_text="The $50 tour or referral credit this pays (#1311; exactly one source is set). No payment is behind it, so its transfer names no charge and comes from the platform's Stripe balance.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payout",
                to="billing.tourcredit",
            ),
        ),
        migrations.AlterField(
            model_name="payout",
            name="payee",
            field=models.ForeignKey(
                help_text="The instructor, orientor, equipment manager, cubby payee, artist or tour credit earner who earned the share.",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payouts",
                to="membership.member",
            ),
        ),
        # Add before remove (STANDARDS §10): the column exists before the check is widened to it, and the previous
        # release, which never sets ``tour_credit``, satisfies both the old and the new check.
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
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", False),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", False),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", False),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", False),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="payout_exactly_one_source",
            ),
        ),
    ]
