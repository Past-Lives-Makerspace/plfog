"""Keep each class's post in step: any save to a class run or its sessions queues a refresh of that class's posts."""

from __future__ import annotations

from typing import Any

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver


class _RefreshOnCommit:
    """The on-commit hook that queues one class's refresh, marked with the class so a second save of it in
    the same transaction finds it already waiting (#1553: one composer save of an 8 session run queued 17)."""

    def __init__(self, record_id: int) -> None:
        self.record_id = record_id
        self.done = False

    def __call__(self) -> None:
        from core.tasks import enqueue_on_commit
        from social.tasks import refresh_class_posts

        self.done = True
        enqueue_on_commit(refresh_class_posts, self.record_id)  # after the commit, this enqueues at once

    def waits_for(self, record_id: int) -> bool:
        """True while this hook has not run yet and is for ``record_id``."""
        return not self.done and self.record_id == record_id


def _queue(record_id: int | None) -> None:
    """Queue a refresh of the class once its transaction commits, at most once per class per transaction.

    The hooks waiting on the transaction are Django's own list, which a rollback (of the transaction or of
    the savepoint the hook was added in) empties, so a refresh is never skipped for a save that stuck.
    """
    from django.db import connection, transaction

    from social import uploads

    if not (record_id and uploads.is_configured()):
        return
    waiting = (entry[1] for entry in connection.run_on_commit)  # (savepoint ids, hook, robust)
    if any(isinstance(hook, _RefreshOnCommit) and hook.waits_for(record_id) for hook in waiting):
        return
    transaction.on_commit(_RefreshOnCommit(record_id), robust=True)


@receiver(post_save, sender="classes.ClassOffering")
@receiver(post_delete, sender="classes.ClassOffering")
def class_run_saved(sender: Any, instance: Any, **kwargs: Any) -> None:
    """A run saved or deleted: its class's posts are redrawn. Its months' newsletter and catalog are not; they
    say their classes changed until someone builds them again (#1865)."""
    _queue(instance.class_record_id)


@receiver(post_save, sender="classes.ClassSession")
@receiver(post_delete, sender="classes.ClassSession")
def class_session_changed(sender: Any, instance: Any, **kwargs: Any) -> None:
    from classes.models import ClassOffering

    try:
        record_id = instance.class_offering.class_record_id
    except ClassOffering.DoesNotExist:  # the run itself is being deleted; its own save path refreshes
        return
    _queue(record_id)
