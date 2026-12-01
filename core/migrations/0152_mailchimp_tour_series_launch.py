"""Marks when the Tour Takers Mailchimp series went live (#1396 part 2). No schema change.

``core.mailchimp_tags.launched_at(TOUR_LAUNCH_MIGRATION)`` reads when this migration was applied,
and no tour that began before then ever starts the series. A squash must keep this name.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0151_mailchimp_series_entry"),
    ]

    operations: list[migrations.operations.base.Operation] = []
