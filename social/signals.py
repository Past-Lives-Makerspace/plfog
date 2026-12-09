"""Keep each class's post in step: any save to a class run or its sessions queues a refresh of that class's posts."""

from __future__ import annotations

from typing import Any

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver


def _queue(record_id: int | None) -> None:
    from core.tasks import enqueue_on_commit
    from social import uploads
    from social.tasks import refresh_class_posts

    if record_id and uploads.is_configured():
        enqueue_on_commit(refresh_class_posts, record_id)


@receiver(post_save, sender="classes.ClassOffering")
@receiver(post_delete, sender="classes.ClassOffering")
def class_run_saved(sender: Any, instance: Any, **kwargs: Any) -> None:
    """A run saved or deleted: its class's posts, and every open catalog, are redrawn (#1551 for delete)."""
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
