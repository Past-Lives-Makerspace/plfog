"""#512 part 6, step 1 of 2: copy event.community_published rows to event.event_published.

The rows are COPIED, not moved: while this runs the previous release still serves and still reads the
old key, so a member's opt out must hold on both releases until step 2 deletes the old rows. On a
unique clash the new key's row wins. A digest row still PENDING stays where it is (the flush sends it
once); only SENT ledger rows are copied, so the new key still knows what has gone out.

The reverse first carries each new key preference, template and route back onto the old key, the new
key's row winning a clash, so a choice made on this release (an opt out set after the deploy) survives a
rollback; a template's saved versions move with it. Then it deletes every new key row.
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


#: The rows a member or an admin chose, which a rollback must carry back rather than drop.
CARRIED_BACK = ("NotificationPreference", "NotificationTemplate", "DiscordWebhookRoute")


def _carry_back(apps: StateApps, name: str) -> None:
    """Put each new key row's values on the old key: onto its old key twin when there is one, else a new row."""
    model = apps.get_model("core", name)
    unique = KEYED[name]
    old_by_identity = {
        tuple(getattr(row, field) for field in unique): row for row in model.objects.filter(event_key=OLD)
    }
    copied = [field.attname for field in model._meta.concrete_fields if field.attname not in ("id", "event_key")]
    for row in model.objects.filter(event_key=NEW):
        twin = old_by_identity.get(tuple(getattr(row, field) for field in unique))
        if twin is None:
            twin = model(event_key=OLD)
        for attname in copied:
            setattr(twin, attname, getattr(row, attname))
        twin.save()
        if name == "NotificationTemplate":
            apps.get_model("core", "NotificationTemplateVersion").objects.filter(template_id=row.pk).update(
                template_id=twin.pk
            )


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    for name in CARRIED_BACK:
        _carry_back(apps, name)
    for name in KEYED:
        apps.get_model("core", name).objects.filter(event_key=NEW).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0149_permission_activity"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
