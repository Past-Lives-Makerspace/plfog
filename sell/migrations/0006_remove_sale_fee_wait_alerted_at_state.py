"""Forget Sale.fee_wait_alerted_at (#1586, #1651) in Django's state only.

Nothing has read or written it since #1586, when a sale's shares stopped waiting on Stripe's fee. The
release still serving while this deploy migrates (STANDARDS.md section 10) has it on its model and
selects it, so the column stays one more release. It is nullable, so the new code inserts sales without
naming it and the database needs no default. A follow up to #1651 drops the column once this release
is live.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("sell", "0005_piece_price_is_shelf_price"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="sale", name="fee_wait_alerted_at")],
        ),
    ]
