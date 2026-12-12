"""Fold every group of duplicate classes into its oldest (#1617).

Classes with the same Class Type, instructors and description (``classes.folding.signature``) are one
class: each group's runs move under its oldest class, the emptied classes are deleted, and their old
addresses redirect through ``FoldedClass``. Runs, registrations and payments are never deleted or
changed beyond a run's class, title and grouping key. Running it again folds nothing. The reverse
brings each folded class back at its old address with its runs and their old titles.
"""

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.utils import timezone

from classes import folding


def fold_duplicates(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    results = folding.fold_every_group(apps, timezone.now())
    for result in results:
        print(
            f"Folded {', '.join(result.folded_slugs)} into class {result.survivor_id}: {result.runs_moved} runs moved, "
            f"{result.eventbrite_marked} Eventbrite listings queued, posts {result.posts_repointed} moved, "
            f"{result.posts_taken_down} taken down, {result.posts_unlinked} unlinked."
        )
    print(f"Folded {sum(len(result.folded_slugs) for result in results)} classes into {len(results)}.")


def unfold(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    print(f"Brought back {folding.unfold_every_class(apps)} folded classes.")


class Migration(migrations.Migration):
    dependencies = [
        ("classes", "0125_foldedclass"),
        ("social", "0011_socialsettings_cadence_live_since"),
    ]

    operations = [migrations.RunPython(fold_duplicates, unfold)]
