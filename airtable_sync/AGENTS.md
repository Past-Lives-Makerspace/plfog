# airtable_sync app

Two-way Airtable sync. Members and Spaces are pulled IN; a member's Status, a Space, votes and funding snapshots are pushed OUT. Airtable is the system of record for member and space status: a portal change that is not pushed is reverted by the next pull.

## Direction

| Data | Direction | Trigger |
|------|-----------|---------|
| Member, Space | Airtable -> Django | `airtable_pull` management command |
| Member Status only | Django -> Airtable | `Member.save()` on a portal status change enqueues `push_member_status`; never any other field, never a new record |
| Space | Django -> Airtable | `sync_space_to_airtable`, called by `hub.views._push_space_status_to_airtable` |
| VotePreference | Django -> Airtable | `VotePreference.save()` / `delete()` |
| FundingSnapshot | Django -> Airtable | `FundingSnapshot.save()` / `delete()` |

## Service (`airtable_sync/service.py`)

- `push_member_status(member_id)` (task) -> `push_member_status_to_airtable(member)`. The one push that raises on failure, so the task's failure alert reaches the Webmasters.
- `sync_space_to_airtable(space)`, `sync_vote_to_airtable(vote)`, `delete_vote_from_airtable(record_id)`, `sync_snapshot_to_airtable(snapshot)`, `delete_snapshot_from_airtable(record_id)`: log and swallow errors (Airtable is a secondary store for these).

## Client (`airtable_sync/client.py`)

`get_api()` and `get_table(table_id)` wrap pyairtable. Both take `timeout` (connect, read seconds) and `retry`: the nightly pull keeps the defaults (no timeout, retries); a page an admin waits on passes a short timeout and no retries (`core/new_members.py`). Field mappings are in `airtable_sync/config.py`.

## `airtable_pull`

Upserts Members and Spaces (`config.py` maps leases, but nothing pulls them). A member it turns Former is queued for Discord removal by `Member.save` (`membership/AGENTS.md`). It sets `preferred_name` only when it creates a member; after that the portal owns it, so a blank in Airtable never clears it. Saves from the pull carry `_skip_airtable_sync`, so they are never pushed back.

## Tests and config

- Specs: `tests/airtable_sync/`. Root `conftest.py`'s autouse `_disable_airtable_sync` sets `AIRTABLE_SYNC_ENABLED=False`; models also honour `_skip_airtable_sync`.
- Settings: `AIRTABLE_API_TOKEN`, `AIRTABLE_BASE_ID`, `AIRTABLE_SYNC_ENABLED` (off unless set to `true`; off turns every push off).
