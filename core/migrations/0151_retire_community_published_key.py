"""#512 part 6, step 2 of 2: retire event.community_published in favour of event.event_published.

Step 1 (0150) copied every preference, template, route and sent ledger row to the new key and kept the
old ones for the release still serving during its deploy. This step folds the old rows in and drops them:

- A preference: the row changed last wins, read from ``changed_at`` (every write stamps it, and 0150's
  copies kept their source's stamp), so a member who opted out on the old release after the copy keeps
  that choice. A row never flipped (no ``changed_at``) loses to its twin. An old row with no twin moves.
- A template or route: the new key's row wins (an admin edits it on the release that reads it); an old
  row with no twin moves, and an old template's saved versions move onto the one kept.
- The send-once ledger: a sent old row with a twin goes; anything else moves, a buffered digest row too.
- History: the bell (``Notification.trigger``) and the Email Log (``trigger_kind``) are renamed, and a
  bell's stored title "New community event: X" becomes "New event: X", as the copy now says.

The stored templates need no step: none is overridden, so ``seed_notification_templates``, which runs
after ``migrate`` on every deploy, refreshes them to the new subject from ``core/events/copy.py``.

Backwards puts step 1's state back: old key copies of the new rows (preferences, templates, routes, sent
ledger rows), and the old title on the bells this migration retitled, which are the ones made before it
was applied (Django records when); a bell the new release sent after reads "New event" and stays. History
stays on the new key, which step 1's code reads.
"""

from typing import Any

from django.apps.registry import Apps as StateApps
from django.db import migrations
from django.db.migrations.recorder import MigrationRecorder
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

OLD = "event.community_published"
NEW = "event.event_published"
OLD_TITLE = "New community event: "
NEW_TITLE = "New event: "

#: Each model holding the key, and the fields that, with the key, make a row unique.
KEYED = {
    "NotificationPreference": ("user_id", "channel"),
    "NotificationTemplate": ("channel",),
    "DiscordWebhookRoute": (),
    "EventDelivery": ("target_ref", "channel", "period"),
}


def _identity(row: Any, fields: tuple[str, ...]) -> tuple[Any, ...]:
    return tuple(getattr(row, field) for field in fields)


def _values(model: Any) -> list[str]:
    """Every stored column but the primary key and the event key."""
    return [field.attname for field in model._meta.concrete_fields if field.attname not in ("id", "event_key")]


def _changed_later(old: Any, new: Any) -> bool:
    """True when ``old`` was flipped after ``new``; a row never flipped counts as oldest."""
    if old.changed_at is None:
        return False
    return new.changed_at is None or old.changed_at > new.changed_at


def _fold_in(apps: StateApps, name: str) -> None:
    """Fold the old key's rows of one model into the new key, then drop them."""
    model = apps.get_model("core", name)
    fields = KEYED[name]
    new_by_identity = {_identity(row, fields): row for row in model.objects.filter(event_key=NEW)}
    for old in model.objects.filter(event_key=OLD):
        twin = new_by_identity.get(_identity(old, fields))
        if twin is None:
            old.event_key = NEW
            old.save(update_fields=["event_key"])
            new_by_identity[_identity(old, fields)] = old
            continue
        if name == "NotificationPreference" and _changed_later(old, twin):
            for attname in _values(model):
                setattr(twin, attname, getattr(old, attname))
            twin.save()
        if name == "NotificationTemplate":
            apps.get_model("core", "NotificationTemplateVersion").objects.filter(template_id=old.pk).update(
                template_id=twin.pk
            )
        old.delete()


def _retitle(bells: Any, old_prefix: str, new_prefix: str) -> None:
    """Swap ``old_prefix`` for ``new_prefix`` at the start of each bell's title; any other title stays."""
    changed = []
    for bell in bells.filter(title__startswith=old_prefix).only("pk", "title"):
        bell.title = new_prefix + bell.title[len(old_prefix) :]
        changed.append(bell)
    bells.model.objects.bulk_update(changed, ["title"], batch_size=500)


def forwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    for name in KEYED:
        _fold_in(apps, name)
    apps.get_model("core", "Notification").objects.filter(trigger=OLD).update(trigger=NEW)
    apps.get_model("core", "TransactionalEmailLog").objects.filter(trigger_kind=OLD).update(trigger_kind=NEW)
    _retitle(apps.get_model("core", "Notification").objects.filter(trigger=NEW), OLD_TITLE, NEW_TITLE)


def backwards(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor | None) -> None:
    applied = (
        MigrationRecorder.Migration.objects.filter(app="core", name="0151_retire_community_published_key")
        .values_list("applied", flat=True)
        .first()
    )
    if applied is not None:
        bells = apps.get_model("core", "Notification").objects.filter(trigger=NEW, created_at__lte=applied)
        _retitle(bells, NEW_TITLE, OLD_TITLE)
    for name in KEYED:
        model = apps.get_model("core", name)
        rows = model.objects.filter(event_key=NEW)
        if name == "EventDelivery":
            rows = rows.filter(status="sent")
        taken = {_identity(row, KEYED[name]) for row in model.objects.filter(event_key=OLD)}
        copies = []
        for row in rows:
            if _identity(row, KEYED[name]) in taken:
                continue
            row.pk = None
            row.event_key = OLD
            copies.append(row)
        model.objects.bulk_create(copies)


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0150_event_published_key"),
    ]

    operations = [
        migrations.RunPython(forwards, backwards),
    ]
