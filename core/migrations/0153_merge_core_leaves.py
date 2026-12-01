"""Joins the two core 0151 branches (#1396 Mailchimp tags and #512 part 6), which merged the same day.

No schema change. 0152_mailchimp_tour_series_launch keeps its name: its applied time is the Tour
Takers launch floor.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0151_retire_community_published_key"),
        ("core", "0152_mailchimp_tour_series_launch"),
    ]

    operations: list[migrations.operations.base.Operation] = []
