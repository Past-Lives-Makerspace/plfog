# Spec: a replaced photo is deleted only after its row saves (#1821)

Issue #1821 is the spec; this file records the design.

### The trap the design avoids
Requests are not atomic (`ATOMIC_REQUESTS` off). `transaction.on_commit` registered with no transaction open runs at once, so registering it where the helper is called today (before `super().save()`) would still delete before the write. The delete has to be scheduled after the row is written.

### Design
- `core.files.delete_orphan_on_replace(instance, field_name)` keeps its name, signature and call sites. It no longer deletes: it reads the stored name and, when the save moves the field off it, records it on the instance (a per instance dict, field name to old storage key). When the field is unchanged it drops any entry left for that field, so a save that failed earlier can never leave a stale entry that a later save acts on.
- One `post_save` receiver in `core/signals.py` (no sender filter, a `dispatch_uid`) pops the recorded names and, for each field the save wrote (all of them, or only those in `update_fields`), schedules `transaction.on_commit(partial(delete_if_unreferenced, model, field, old, exclude_pk=pk), robust=True)`. A save that raises never sends `post_save`, so the old file stays and the row still names it. With no transaction open it runs right after the write; inside one, after the commit, and a rollback keeps the file.
- `robust=True`: a storage error on the delete is logged by Django and does not fail the save.
- `CommunityEvent._sync_hero_crop_copy` already goes through the helper for `photo_cropped`, so it follows. Confirm by spec.
- Neighbour with the same bug, fixed the same way: `GuildAnnouncementDraft._discard_replaced_image` (`membership/models.py`, about line 8241) deletes before `super().save()`; it notes the old key before and deletes after the write through `on_commit(..., robust=True)`, keeping its guild post check.
- `ClassOffering._remove_replaced_hero_copy` and `LedgerEntry.save` already delete after the write; leave them, except that `LedgerEntry`'s `on_commit` gains `robust=True` only if a spec shows it is needed (out of scope otherwise).
- No caller changes, no migration.

### Specs (no mocked ORM)
`tests/core/files_after_save_spec.py`, in the style of `tests/core/files_spec.py`, with a real storage file:
- A save the database refuses (a real constraint, e.g. a CHECK, inside `transaction.atomic()` with `pytest.raises(IntegrityError)`) keeps the old file in storage, and the row read back still names it. Cover one membership model (a guild banner) and `CommunityEvent`'s photo and `photo_cropped`.
- A successful replace removes the old file after the write (autocommit) and after commit inside `atomic` (`django_capture_on_commit_callbacks(execute=True)`); a rollback keeps it.
- A save with `update_fields` that leaves out the file field deletes nothing.
- A copied row that shares the file keeps it.
- A delete that raises in storage is logged and the save still succeeds.
- A failed save followed by a save that leaves the field unchanged deletes nothing.
- The guild announcement draft: a refused save keeps the old image; a replace removes it after the write; a file a guild post still shows is kept.
Update `tests/core/files_spec.py` where it asserted the delete happens at call time.
