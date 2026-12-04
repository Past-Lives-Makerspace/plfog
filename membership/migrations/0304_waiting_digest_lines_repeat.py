"""Waiting orientation request digest lines repeat each morning (#1467).

A line already sent once goes back in the queue while its request is still requested, so it
rides tomorrow's digest too (a request whose time has passed is dropped there by the still-open
check). Every such line keeps only who was asked; the digest writes the rest at each send.
"""

from django.db import migrations

WAITING = "orientation.waiting_to_lead"
OLD_MIDDLE = "Nobody has answered it yet. "


def requeue_waiting_lines(apps, schema_editor) -> None:  # noqa: ANN001
    EventDelivery = apps.get_model("core", "EventDelivery")
    OrientationBooking = apps.get_model("membership", "OrientationBooking")
    rows = list(EventDelivery.objects.filter(event_key=WAITING, channel="digest"))
    booking_pks = {int(row.period.split(":")[1]) for row in rows}
    requested = set(
        OrientationBooking.objects.filter(pk__in=booking_pks, status="requested").values_list("pk", flat=True)
    )
    for row in rows:
        row.body = row.body.partition(OLD_MIDDLE)[2] or row.body
        if row.status == "sent" and int(row.period.split(":")[1]) in requested:
            row.status = "pending"
        row.save(update_fields=["body", "status"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0158_delete_copyreviewcomment"),
        ("membership", "0303_full_tour_guide"),
    ]

    operations = [
        migrations.RunPython(requeue_waiting_lines, migrations.RunPython.noop),
    ]
