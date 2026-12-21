"""Storage helpers for ImageField / FileField models."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.files.storage import default_storage
from django.db import models, transaction

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models.fields.files import FieldFile


def delete_if_unreferenced(
    model: type[models.Model],
    field_name: str,
    name: str,
    *,
    exclude_pk: object = None,
) -> bool:
    """Delete a stored file, unless another row of ``model`` still points at it.

    De-duplicated images are *shared*: several rows carry the same storage key
    (see :func:`core.images.store_content_addressed`), so deleting the object
    because one row moved off it would blank the picture on every other row.
    Checks the database first and only removes a genuine orphan.

    Args:
        model: The model whose ``field_name`` column holds storage keys.
        field_name: Name of the File/ImageField column.
        name: The storage key to delete.
        exclude_pk: Primary key to ignore when looking for other references —
            the row that just moved off this key, whose column may or may not
            have been written yet, so it must never count as a reference.

    Returns:
        True when the object was deleted, False when it is still referenced.
    """
    if not name:
        return False
    others = model._default_manager.filter(**{field_name: name})
    if exclude_pk is not None:
        others = others.exclude(pk=exclude_pk)
    if others.exists():
        return False
    default_storage.delete(name)
    return True


#: Instance attribute where :func:`delete_orphan_on_replace` notes, field name to storage key,
#: the stored files a pending save moves the row off (#1821).
_REPLACED_FILES_ATTR = "_replaced_files"


def delete_orphan_on_replace(instance: models.Model, field_name: str) -> None:
    """Note the stored file ``field_name`` moves off, so it is deleted once the row is written.

    Call from ``Model.save()`` BEFORE ``super().save()``, while the database still holds the
    old name. On update it reads the stored name and, when the user replaced or cleared the
    file, notes the old key on the instance. Nothing is deleted here: the ``post_save``
    receiver (:func:`delete_replaced_after_save`) removes it after the write, so a save that
    raises (a constraint, a refused title, a storage error writing the new upload) keeps the
    file the row still names (#1821).

    A field left unchanged drops any key a failed earlier save noted for it, so a stale note
    never outlives the attempt that made it. Safe to call on creates (returns early) and when
    the old object is still referenced by a sibling row (the delete checks first).
    """
    pending = dict(getattr(instance, _REPLACED_FILES_ATTR, {}))
    pending.pop(field_name, None)
    setattr(instance, _REPLACED_FILES_ATTR, pending)
    if not instance.pk:
        return
    model = type(instance)
    try:
        old_instance = model._default_manager.only(field_name).get(pk=instance.pk)
    except model.DoesNotExist:  # type: ignore[attr-defined]
        return
    old_file = getattr(old_instance, field_name)
    new_file = getattr(instance, field_name)
    new_name = getattr(new_file, "name", "") or ""
    if old_file and old_file.name and old_file.name != new_name:
        pending[field_name] = old_file.name


def delete_replaced_after_save(instance: models.Model, update_fields: Iterable[str] | None, using: str) -> None:
    """Delete the files :func:`delete_orphan_on_replace` noted, once the save that wrote them commits.

    Run from ``post_save``, which a save that raises never sends, so the old file stays with
    the row that still names it. Only the fields the save wrote count: all of them, or those
    in ``update_fields``; a note for a field the save left out is dropped and its file kept.
    Each delete is scheduled with ``on_commit``: with no transaction open (requests are not
    atomic) it runs at once, inside one after the commit, and a rollback keeps the file.

    The delete checks the database after the write, so it keeps a file this row or any other
    still names (a copied row sharing the key). A storage error on the delete is logged by
    Django (``robust``) and does not fail the save.
    """
    pending: dict[str, str] = instance.__dict__.pop(_REPLACED_FILES_ATTR, None) or {}
    written = None if update_fields is None else set(update_fields)
    model = type(instance)
    for field_name, name in pending.items():
        if written is None or field_name in written:
            delete_after_commit(model, field_name, name, using)


def delete_after_commit(model: type[models.Model], field_name: str, name: str, using: str = "default") -> None:
    """Schedule :func:`delete_if_unreferenced` for after the commit, logging rather than raising.

    A named function, not a ``functools.partial``: Django logs a robust callback's failure
    under its ``__qualname__``, which a partial lacks, so the log line itself would raise.
    """

    def delete_replaced_file() -> None:
        delete_if_unreferenced(model, field_name, name)

    transaction.on_commit(delete_replaced_file, using=using, robust=True)


def delete_files_now(files: Iterable[FieldFile]) -> None:
    """Remove stored files whose rows were never saved (or are already gone for good)."""
    for file in files:
        if file.name:
            file.storage.delete(file.name)


def delete_files_after_commit(files: Iterable[FieldFile]) -> None:
    """Remove stored files once the delete of the rows that named them commits; a rollback keeps them.

    The one way a removed photo leaves storage (kiln tickets, thread messages): the names are
    read now, so a row cleared or deleted in the same transaction still has its file removed.
    """
    named = [file for file in files if file.name]
    if named:
        transaction.on_commit(lambda: delete_files_now(named), robust=True)
