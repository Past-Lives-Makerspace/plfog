"""Airtable sync service — push/pull/delete for each synced model.

All functions short-circuit when AIRTABLE_SYNC_ENABLED is False.
Errors are logged but never raised — AT is a secondary data store. The one exception is
:func:`push_member_status_to_airtable` (#1432): Airtable is the source of truth for a member's
status, so a failed push raises and its task's failure alert reaches the Webmasters.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.conf import settings
from django.tasks import task

from airtable_sync.client import get_table
from airtable_sync.config import (
    GUILD_VOTES_TABLE_ID,
    MEMBER_STATUS_TO_AT,
    MEMBERS_TABLE_ID,
    SPACES_TABLE_ID,
    VOTING_SESSIONS_TABLE_ID,
    funding_snapshot_to_airtable,
    space_to_airtable,
    vote_preference_to_airtable,
)

if TYPE_CHECKING:
    from membership.models import FundingSnapshot, Member, Space, VotePreference

logger = logging.getLogger("airtable_sync")


def _sync_enabled() -> bool:
    return bool(settings.AIRTABLE_SYNC_ENABLED)


# ---------------------------------------------------------------------------
# Member
# ---------------------------------------------------------------------------


def push_member_status_to_airtable(member: Member) -> bool:
    """Write only ``member``'s Status to their existing Airtable record (#1432).

    Every other member field belongs to Airtable, so nothing else is sent, and a member with no
    Airtable record gets none made. A guest has no Airtable status and is skipped.

    Returns:
        True when the Status was written; False when sync is off or there is nothing to write.

    Raises:
        Exception: Whatever the Airtable client raised, so the task fails and alerts.
    """
    if not _sync_enabled() or not member.airtable_record_id or member.status not in MEMBER_STATUS_TO_AT:
        return False
    get_table(MEMBERS_TABLE_ID).update(member.airtable_record_id, {"Status": MEMBER_STATUS_TO_AT[member.status]})
    logger.info("Pushed Status to Airtable Member %s (pk=%s)", member.airtable_record_id, member.pk)
    return True


@task
def push_member_status(member_id: int) -> None:
    """Push a member's status, as it stands when this runs, to Airtable (#1432).

    Enqueued by :meth:`Member.save` on a status change the Airtable pull did not make, so the
    next pull reads the same status back instead of reverting it. Safe to run twice: it writes
    the current status, never a remembered one.
    """
    from membership.models import Member

    push_member_status_to_airtable(Member.objects.get(pk=member_id))


# ---------------------------------------------------------------------------
# Space
# ---------------------------------------------------------------------------


def sync_space_to_airtable(space: Space) -> str | None:
    """Push a Space to Airtable. Returns the AT record ID, or None on failure/disabled."""
    if not _sync_enabled():
        return None
    try:
        table = get_table(SPACES_TABLE_ID)
        fields = space_to_airtable(space)
        if space.airtable_record_id:
            table.update(space.airtable_record_id, fields)
            logger.info("Updated Airtable Space %s (pk=%s)", space.airtable_record_id, space.pk)
            return space.airtable_record_id
        else:
            record = table.create(fields)
            record_id = record["id"]
            type(space).objects.filter(pk=space.pk).update(airtable_record_id=record_id)
            space.airtable_record_id = record_id
            logger.info("Created Airtable Space %s (pk=%s)", record_id, space.pk)
            return record_id
    except Exception:
        logger.exception("Airtable sync failed for Space pk=%s", space.pk)
        return None


# ---------------------------------------------------------------------------
# VotePreference -> Guild Votes (Django -> AT only)
# ---------------------------------------------------------------------------


def delete_vote_from_airtable(record_id: str) -> None:
    """Delete a VotePreference record from Airtable Guild Votes table."""
    if not _sync_enabled():
        return
    try:
        table = get_table(GUILD_VOTES_TABLE_ID)
        table.delete(record_id)
        logger.info("Deleted Airtable VotePreference %s", record_id)
    except Exception:
        logger.exception("Airtable delete failed for VotePreference %s", record_id)


def sync_vote_to_airtable(vote: VotePreference) -> str | None:
    """Push a VotePreference to Airtable Guild Votes table."""
    if not _sync_enabled():
        return None
    try:
        table = get_table(GUILD_VOTES_TABLE_ID)
        fields = vote_preference_to_airtable(vote)
        if vote.airtable_record_id:
            table.update(vote.airtable_record_id, fields)
            logger.info("Updated Airtable VotePreference %s (pk=%s)", vote.airtable_record_id, vote.pk)
            return vote.airtable_record_id
        else:
            record = table.create(fields)
            record_id = record["id"]
            type(vote).objects.filter(pk=vote.pk).update(airtable_record_id=record_id)
            vote.airtable_record_id = record_id
            logger.info("Created Airtable VotePreference %s (pk=%s)", record_id, vote.pk)
            return record_id
    except Exception:
        logger.exception("Airtable sync failed for VotePreference pk=%s", vote.pk)
        return None


# ---------------------------------------------------------------------------
# FundingSnapshot -> Voting Sessions (Django -> AT only)
# ---------------------------------------------------------------------------


def delete_snapshot_from_airtable(record_id: str) -> None:
    """Delete a FundingSnapshot record from the Airtable Voting Sessions table."""
    if not _sync_enabled():
        return
    try:
        table = get_table(VOTING_SESSIONS_TABLE_ID)
        table.delete(record_id)
        logger.info("Deleted Airtable FundingSnapshot %s", record_id)
    except Exception:
        logger.exception("Airtable delete failed for FundingSnapshot %s", record_id)


def sync_snapshot_to_airtable(snapshot: FundingSnapshot) -> str | None:
    """Push a FundingSnapshot to Airtable Voting Sessions table."""
    if not _sync_enabled():
        return None
    try:
        table = get_table(VOTING_SESSIONS_TABLE_ID)
        fields = funding_snapshot_to_airtable(snapshot)
        if snapshot.airtable_record_id:
            table.update(snapshot.airtable_record_id, fields)
            logger.info("Updated Airtable FundingSnapshot %s (pk=%s)", snapshot.airtable_record_id, snapshot.pk)
            return snapshot.airtable_record_id
        else:
            record = table.create(fields)
            record_id = record["id"]
            type(snapshot).objects.filter(pk=snapshot.pk).update(airtable_record_id=record_id)
            snapshot.airtable_record_id = record_id
            logger.info("Created Airtable FundingSnapshot %s (pk=%s)", record_id, snapshot.pk)
            return record_id
    except Exception:
        logger.exception("Airtable sync failed for FundingSnapshot pk=%s", snapshot.pk)
        return None
