"""Lowercase every registration email, so a retype in other capitals finds the same seat (#421).

From this release ``Registration.save`` stores a new or changed address lowercased. This brings
the rows written before it into line.

A row is left as it is when another seat-holding row in the same class already spells its
address case-insensitively: lowercasing it would make the two collide under
``uq_registration_seat_email``, and both are real, paid seats nobody has decided about yet.
Production held two such pairs when this was written (class 667 regs 570/571, class 675 regs
565/566). Each one left is printed as ``class <id>: regs <pks>`` so a person can decide it.

Writes go through a queryset ``.update()``: ``Registration.save`` logs activity and queues
Eventbrite, Mailchimp and email work, and a migration must do none of that. The reverse is a
no-op: the old capitals are not kept, and a lowercase address works the same everywhere.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.db import migrations

# Frozen copy of the statuses that hold a seat, as of this migration. A migration is a historical
# record: it must not follow later edits to ``classes.models.SEAT_HOLDING_REGISTRATION_STATUSES``.
SEAT_HOLDING = ("confirmed", "pending", "waitlisted")


def lowercase_registration_emails(apps: Any, schema_editor: Any) -> None:
    """Lowercase each capitalised registration email that has no seat-holding twin in its class."""
    Registration = apps.get_model("classes", "Registration")
    rows = list(Registration.objects.values_list("pk", "class_offering_id", "email", "status"))

    # Seat-holding pks per (class, lowercased address): two or more is a pair the constraint
    # would refuse once the capitals are gone.
    seat_holders: dict[tuple[int, str], set[int]] = defaultdict(set)
    for pk, class_id, email, status in rows:
        if status in SEAT_HOLDING:
            seat_holders[(class_id, email.lower())].add(pk)

    kept: dict[tuple[int, str], set[int]] = defaultdict(set)
    for pk, class_id, email, _status in rows:
        lowered = email.lower()
        if email == lowered:
            continue
        twins = seat_holders[(class_id, lowered)] - {pk}
        if twins:
            kept[(class_id, lowered)] |= twins | {pk}
            continue
        Registration.objects.filter(pk=pk).update(email=lowered)

    for (class_id, _address), pks in sorted(kept.items()):
        regs = ", ".join(str(pk) for pk in sorted(pks))
        print(f"classes.0114 left a case-variant pair as it is: class {class_id}: regs {regs}")


class Migration(migrations.Migration):
    dependencies = [
        ("classes", "0113_class_offering_space_open"),
    ]

    operations = [
        migrations.RunPython(lowercase_registration_emails, migrations.RunPython.noop),
    ]
