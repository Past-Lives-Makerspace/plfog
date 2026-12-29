"""#1676 part 3: a paid fine as a Payout source, one row per payee, and when payouts first covered fines."""

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0053_fines_invoice"),
        ("classes", "0138_member10_auto_applies"),
        ("membership", "0341_upcoming_members"),
        ("sell", "0009_sale_refunded_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # The default stamps the settings row already on file with the moment this ran, then goes: a site made after
        # it has no share that could have been paid outside the portal first.
        migrations.AddField(
            model_name="billingsettings",
            name="fine_payouts_since",
            field=models.DateTimeField(
                blank=True,
                default=django.utils.timezone.now,
                help_text="When payouts first covered fines (#1676). A fine's share that fell due before it may already have been paid outside the portal, so it is never sent and stays owed by hand. Empty on a site that never had one.",
                null=True,
            ),
        ),
        migrations.AlterField(
            model_name="billingsettings",
            name="fine_payouts_since",
            field=models.DateTimeField(
                blank=True,
                help_text="When payouts first covered fines (#1676). A fine's share that fell due before it may already have been paid outside the portal, so it is never sent and stays owed by hand. Empty on a site that never had one.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="payout",
            name="fine",
            field=models.ForeignKey(
                blank=True,
                help_text="The paid fine this share comes from (#1676; exactly one source is set). One row per payee: their labor and their parts together.",
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payouts",
                to="billing.fine",
            ),
        ),
        migrations.AlterField(
            model_name="payout",
            name="payee",
            field=models.ForeignKey(
                help_text="The instructor, orientor, equipment manager, cubby payee, artist or tour credit earner who earned the share, or who did the work or bought the parts a fine charged for.",
                on_delete=django.db.models.deletion.PROTECT,
                related_name="payouts",
                to="membership.member",
            ),
        ),
        # Add before remove (STANDARDS §10): the new column exists before the check is widened to it, and the
        # previous release, which never sets ``fine``, satisfies both the old and the new check.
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
                        ("fine__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", False),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("fine__isnull", True),
                        ("orientation_booking__isnull", False),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("fine__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", False),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", False),
                        ("fine__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("fine__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", False),
                        ("tour_credit__isnull", True),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("fine__isnull", True),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", False),
                    ),
                    models.Q(
                        ("cubby_payment__isnull", True),
                        ("fine__isnull", False),
                        ("orientation_booking__isnull", True),
                        ("registration__isnull", True),
                        ("reservation__isnull", True),
                        ("sale__isnull", True),
                        ("tour_credit__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="payout_exactly_one_source",
            ),
        ),
        migrations.AddConstraint(
            model_name="payout",
            constraint=models.UniqueConstraint(fields=("fine", "payee"), name="payout_fine_payee_once"),
        ),
    ]
