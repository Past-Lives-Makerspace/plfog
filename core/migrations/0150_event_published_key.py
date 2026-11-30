"""#512 part 6, step 1 of 2: copy event.community_published rows to event.event_published.

The rows are COPIED, not moved: while this runs the previous release still serves and still reads the
old key, so a member's opt out must hold on both releases until step 2 deletes the old rows. On a
unique clash the new key's row wins. A digest row still PENDING stays where it is (the flush sends it
once); only SENT ledger rows are copied, so the new key still knows what has gone out. The reverse
deletes every new key row, which before this migration did not exist.
"""

from typing import Any

from django.apps.registry import Apps as StateApps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

OLD = "event.community_published"
NEW = "event.event_published"

#: Each model holding the key, and the fields that, with the key, make a row unique.
KEYED = {
    "NotificationPreference": ("user_id", "channel"),
    "NotificationTemplate": ("channel",),
    "DiscordWebhookRoute": (),
    "EventDelivery": ("target_ref", "channel", "period"),
}


def _copies(model: Any, old_rows: list[Any]) -> list[Any]:
    """Unsaved copies of ``old_rows`` under the new key, less any the new key already has."""
    unique = KEYED[model.__name__]
    taken = {tuple(getattr(row, field) for field in unique) for row in model.objects.filter(event_key=NEW)}
    copies = []
    for row in old_rows:
        identity = tuple(getattr(row, field) for field in unique)
        if identity in taken:
            continue
        taken.add(identity)
        row.pk = None
        row.event_key = NEW
        copies.append(row)
    return copies


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    for name in KEYED:
        model = apps.get_model("core", name)
        old_rows = model.objects.filter(event_key=OLD)
        if name == "EventDelivery":
            old_rows = old_rows.filter(status="sent")
        model.objects.bulk_create(_copies(model, list(old_rows)))


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    for name in KEYED:
        apps.get_model("core", name).objects.filter(event_key=NEW).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0149_permission_activity"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
