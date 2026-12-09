# Merges the two membership 0314 leaves that landed separately on main.

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("membership", "0314_cubbyrental_billing_has_subscription"),
        ("membership", "0314_sell_your_work_capability"),
    ]

    operations = []
