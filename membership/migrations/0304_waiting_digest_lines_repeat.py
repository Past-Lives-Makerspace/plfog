"""Waiting orientation request digest lines repeat each morning (#1467).

A line already sent once goes back in the queue while its request is still requested, so it
rides tomorrow's digest too (a request whose time has passed is dropped there by the still-open
check). Every such line keeps only who was asked; the digest writes the rest at each send.

Reverse rebuilds the old frozen line from the booking's slot. Statuses stay as they are: the
old code marks a queued line sent after its next digest, so a requeued line goes out once more.
"""

from typing import Any

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.utils import dateformat, timezone

WAITING = "orientation.waiting_to_lead"
OLD_MIDDLE = "Nobody has answered it yet. "


def _lines(apps: Apps) -> list[Any]:
    EventDelivery = apps.get_model("core", "EventDelivery")
    return list(EventDelivery.objects.filter(event_key=WAITING, channel="digest"))


def _booking_pk(row: Any) -> int:
    return int(row.period.split(":")[1])


def requeue_waiting_lines(apps: Apps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    OrientationBooking = apps.get_model("membership", "OrientationBooking")
    rows = _lines(apps)
    requested = set(
        OrientationBooking.objects.filter(pk__in={_booking_pk(row) for row in rows}, status="requested").values_list(
            "pk", flat=True
        )
    )
    for row in rows:
        row.body = row.body.partition(OLD_MIDDLE)[2] or row.body
        if row.status == "sent" and _booking_pk(row) in requested:
            row.status = "pending"
        row.save(update_fields=["body", "status"])


def restore_frozen_lines(apps: Apps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    OrientationBooking = apps.get_model("membership", "OrientationBooking")
    rows = _lines(apps)
    bookings = OrientationBooking.objects.select_related("slot").in_bulk({_booking_pk(row) for row in rows})
    for row in rows:
        if OLD_MIDDLE in row.body or _booking_pk(row) not in bookings:
            continue
        local = timezone.localtime(bookings[_booking_pk(row)].slot.starts_at)
        when = f"{dateformat.format(local, 'l, F j')} at {dateformat.time_format(local, 'g:i A')}"
        row.body = f"For {when}. {OLD_MIDDLE}{row.body}"
        row.save(update_fields=["body"])


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0158_delete_copyreviewcomment"),
        ("membership", "0303_full_tour_guide"),
    ]

    operations = [
        migrations.RunPython(requeue_waiting_lines, restore_frozen_lines),
    ]
