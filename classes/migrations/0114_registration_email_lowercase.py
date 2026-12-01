"""Lowercase every registration email, so a retype in other capitals finds the same seat (#421).

From this release ``Registration.save`` stores a new or changed address lowercased. This brings
the rows written before it into line.

Each address is stripped and lowercased, as ``Registration.save`` does. A seat-holding row is
left as it is when another seat-holding row in the same class normalizes to the same address:
the two would collide under ``uq_registration_seat_email``, and both are real, paid seats nobody
has decided about yet. A row that holds no seat is outside the constraint and always normalized.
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


def normalize(email: str) -> str:
    """The stored form of an address, as ``Registration.save`` writes it: stripped and lowercased."""
    return email.strip().lower()


def lowercase_registration_emails(apps: Any, schema_editor: Any) -> None:
    """Normalize each registration email the way ``Registration.save`` does, unless that collides.

    A row is kept only when it holds a seat itself and another seat-holding row in its class
    normalizes to the same address: ``uq_registration_seat_email`` ignores a row that holds no
    seat, so such a row is always normalized.
    """
    Registration = apps.get_model("classes", "Registration")
    rows = list(Registration.objects.values_list("pk", "class_offering_id", "email", "status"))

    # Seat-holding pks per (class, normalized address): two or more is a pair the constraint
    # would refuse once the spellings agree.
    seat_holders: dict[tuple[int, str], set[int]] = defaultdict(set)
    for pk, class_id, email, status in rows:
        if status in SEAT_HOLDING:
            seat_holders[(class_id, normalize(email))].add(pk)

    kept: dict[tuple[int, str], set[int]] = defaultdict(set)
    for pk, class_id, email, status in rows:
        normalized = normalize(email)
        if email == normalized:
            continue
        if status in SEAT_HOLDING:
            twins = seat_holders[(class_id, normalized)] - {pk}
            if twins:
                kept[(class_id, normalized)] |= twins | {pk}
                continue
        Registration.objects.filter(pk=pk).update(email=normalized)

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
