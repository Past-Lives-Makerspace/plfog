"""Writing Manage Memberships' changes to Airtable (#1894): one member's membership, and one plan.

Airtable is the master list, so a change made here has to reach it before the nightly pull reads it back.
:func:`mark` records on the row which fields changed, each with a stamp; the task writes their current values and
clears only the stamps it wrote, so a change made while it was running is still owed. Until a field is confirmed
written the pull leaves it alone (:func:`held_fields`), and from then on an edit made in Airtable wins as before.

Both tasks raise when Airtable refuses or cannot be reached: the change stands in the portal, the failed task
alerts the Webmasters, and the hourly membership job queues it again (:func:`enqueue_unsent`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.tasks import task
from django.utils import timezone
from pyairtable.formulas import EQ, LOWER, OR, TRIM, Field
from requests import HTTPError

from airtable_sync.client import get_table
from airtable_sync.config import (
    MEMBERS_TABLE_ID,
    MEMBERSHIP_FIELDS,
    PLANS_TABLE_ID,
    membership_to_airtable,
    new_member_to_airtable,
    plan_to_airtable,
)
from core.tasks import enqueue_on_commit

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pyairtable import Table

    from membership.models import Member, MembershipPlan

logger = logging.getLogger("airtable_sync")

#: Connect and read seconds for a queued write. A new record is made under the row's lock, so this bounds it.
PUSH_TIMEOUT = (5, 20)
#: The same for deleting a plan, which an admin waits on.
DELETE_TIMEOUT = (3, 8)
#: The fields a later start chooses. While someone waits to start they are held; anything else owed still goes.
START_TERMS = frozenset({"membership_plan", "own_monthly_price"})


class PlanInUseError(Exception):
    """Someone in Airtable is still on the plan, so its record is not deleted."""

    def __init__(self, count: int) -> None:
        super().__init__(f"{count} people are on this plan in Airtable")
        self.count = count


def mark(row: Member | MembershipPlan, fields: Iterable[str]) -> None:
    """Note on ``row`` that ``fields`` changed here and Airtable does not have them yet; the caller saves the row.

    With the sync off nothing is ever sent, so nothing is marked: a mark that never clears would hold the
    pull off those fields for good.
    """
    if settings.AIRTABLE_SYNC_ENABLED:
        row.airtable_pending = {**row.airtable_pending, **{name: uuid4().hex for name in fields}}


def held_fields(member: Member, read_at: datetime) -> set[str]:
    """The membership fields a pull that read Airtable at ``read_at`` must not write to ``member``.

    Those still owed to Airtable, and all of them when a write landed after the pull read its copy.
    """
    if member.airtable_pushed_at is not None and member.airtable_pushed_at >= read_at:
        return set(MEMBERSHIP_FIELDS)
    return set(member.airtable_pending)


def owed(member: Member) -> dict[str, str]:
    """The stamped fields to send now: all of them, less the terms of a membership still waiting for its day."""
    waiting = member.membership_starts_on is not None
    return {name: stamp for name, stamp in member.airtable_pending.items() if not (waiting and name in START_TERMS)}


def _push_table(table_id: str) -> Table:
    """A table to write to, each call made once.

    pyairtable otherwise sends a request again up to five times when no answer comes, a create included, though
    Airtable may have carried out every one of them: one new member became six records. The hourly job is the
    retry, and it looks for the record before it makes one.
    """
    return get_table(table_id, timeout=PUSH_TIMEOUT, retry=False)


def _confirm(row: Member | MembershipPlan, sent: dict[str, str]) -> None:
    """Clear the stamps that were written, keeping any field changed again meanwhile.

    A queryset update, never ``save``: nothing about the person changed, so none of ``Member.save``'s follow-ups run.
    """
    manager = type(row)._default_manager
    with transaction.atomic():
        pending = manager.select_for_update().values_list("airtable_pending", flat=True).get(pk=row.pk)
        left = {name: stamp for name, stamp in pending.items() if sent.get(name) != stamp}
        manager.filter(pk=row.pk).update(airtable_pending=left, airtable_pushed_at=timezone.now())


def _record_id_for(table: Table, column: str, values: Iterable[str], model: type[Member] | type[MembershipPlan]) -> str:
    """The Airtable record whose ``column`` is one of ``values``, whatever the letter case, or "" when there is none.

    Of several, the one Airtable has as Active, then the oldest, which is the one people there have been using;
    the warning names them so somebody can merge them. Another is never made.

    Raises:
        ValueError: Every match already belongs to another row here, so a new record would be a duplicate.
    """
    wanted = [EQ(LOWER(TRIM(Field(column))), value) for value in sorted(values)]
    records = table.all(formula=OR(*wanted))
    records.sort(key=lambda record: (record["fields"].get("Status") != "Active", record["createdTime"]))
    found = [record["id"] for record in records]
    if len(found) > 1:
        logger.warning("Airtable has %s records for one %s: %s", len(found), model._meta.verbose_name, ", ".join(found))
    taken = set(
        model._default_manager.filter(airtable_record_id__in=found).values_list("airtable_record_id", flat=True)
    )
    free = [record_id for record_id in found if record_id not in taken]
    if found and not free:
        raise ValueError(f"Airtable record {found[0]} already belongs to another {model._meta.verbose_name}")
    return free[0] if free else ""


def _addresses(member: Member) -> set[str]:
    """Every email on file for ``member``, lowercased."""
    from allauth.account.models import EmailAddress

    known = {member.primary_email, member._pre_signup_email, *member.emails.values_list("email", flat=True)}
    known.update(EmailAddress.objects.filter(user_id=member.user_id or 0).values_list("email", flat=True))
    return {address.strip().lower() for address in known if address.strip()}


def push_membership_to_airtable(member_id: int) -> bool:
    """Write the membership fields ``member_id`` still owes Airtable, making or finding their record first.

    The terms of a membership that starts on a later day wait until it does. Someone with no record is looked up by
    every email on file before one is made, under their row lock, so a retry or a second task never makes two.
    Only an Active member gets a new record.

    Returns:
        True when something was written.

    Raises:
        Exception: Whatever Airtable raised, so the task fails and alerts.
    """
    from membership.models import Member

    member = Member.objects.select_related("membership_plan", "user").get(pk=member_id)
    sent = owed(member)
    if not settings.AIRTABLE_SYNC_ENABLED or not sent:
        return False
    # A new record carries the plan whether or not it changed, so it needs the plan's own record too.
    needs_plan = "membership_plan" in sent or not member.airtable_record_id
    if needs_plan and member.plan is not None and not member.plan.airtable_record_id:
        push_plan_to_airtable(member.plan.pk)
        member.membership_plan.refresh_from_db()
        if not member.membership_plan.airtable_record_id:
            sent.pop("membership_plan", None)  # Still owed: the next run tries the plan again.
    table = _push_table(MEMBERS_TABLE_ID)
    if not member.airtable_record_id:
        with transaction.atomic():
            member.airtable_record_id = (
                Member.objects.select_for_update().values_list("airtable_record_id", flat=True).get(pk=member.pk)
            )
            if not member.airtable_record_id:
                record_id = _record_id_for(table, "Email", _addresses(member), Member)
                if not record_id:
                    if member.membership_starts_on is not None:
                        return False  # Nothing there yet to correct; starting makes the record.
                    if member.status == Member.Status.ACTIVE:
                        record_id = table.create(new_member_to_airtable(member))["id"]
                        Member.objects.filter(pk=member.pk).update(airtable_record_id=record_id)
                        logger.info("Created Airtable Member %s (pk=%s)", record_id, member.pk)
                    _confirm(member, sent)
                    return bool(record_id)
                Member.objects.filter(pk=member.pk).update(airtable_record_id=record_id)
                member.airtable_record_id = record_id
    table.update(member.airtable_record_id, membership_to_airtable(member, sent))
    _confirm(member, sent)
    logger.info("Pushed %s to Airtable Member %s (pk=%s)", ", ".join(sent), member.airtable_record_id, member.pk)
    return True


@task
def push_membership(member_id: int) -> None:
    """Send one member's unsent membership changes, as they stand when this runs. Safe to run twice."""
    push_membership_to_airtable(member_id)


def push_plan_to_airtable(plan_id: int) -> bool:
    """Write a plan's unsent name and price to the PLANS table, making or finding its record first.

    Returns:
        True when something was written.

    Raises:
        Exception: Whatever Airtable raised, so the task fails and alerts.
    """
    from membership.models import MembershipPlan

    if not settings.AIRTABLE_SYNC_ENABLED:
        return False
    table = _push_table(PLANS_TABLE_ID)
    with transaction.atomic():
        plan = MembershipPlan.objects.select_for_update().get(pk=plan_id)
        if plan.airtable_record_id and not plan.airtable_pending:
            return False
        record_id = plan.airtable_record_id or _record_id_for(table, "Plan Name", {plan.name.lower()}, MembershipPlan)
        if record_id:
            table.update(record_id, plan_to_airtable(plan, plan.airtable_pending or ("name", "monthly_price")))
        else:
            record_id = table.create(plan_to_airtable(plan, ("name", "monthly_price")))["id"]
        MembershipPlan.objects.filter(pk=plan.pk).update(airtable_record_id=record_id)
        _confirm(plan, plan.airtable_pending)
    logger.info("Pushed plan to Airtable %s (pk=%s)", record_id, plan_id)
    return True


@task
def push_plan(plan_id: int) -> None:
    """Send one plan's unsent name and price. Safe to run twice; a plan deleted since is skipped."""
    from membership.models import MembershipPlan

    if MembershipPlan.objects.filter(pk=plan_id).exists():
        push_plan_to_airtable(plan_id)


def delete_plan_from_airtable(record_id: str) -> None:
    """Delete a plan's record, unless someone in Airtable is on it. A record already gone is fine.

    Raises:
        PlanInUseError: Airtable still links members to the plan, some of whom the portal may not know.
        Exception: Whatever Airtable raised.
    """
    if not settings.AIRTABLE_SYNC_ENABLED:
        return
    table = get_table(PLANS_TABLE_ID, timeout=DELETE_TIMEOUT, retry=False)
    try:
        members: list[Any] = table.get(record_id)["fields"].get("Members", [])
        if members:
            raise PlanInUseError(len(members))
        table.delete(record_id)
    except HTTPError as exc:
        if exc.response.status_code != 404:
            raise
    logger.info("Deleted Airtable plan %s", record_id)


def enqueue_unsent() -> int:
    """Queue every change Airtable still does not have (it was down, or refused), one task per row; return how many.

    Someone waiting for a later start is queued only for what they owed before it: their new terms go when they start.
    """
    from membership.models import Member, MembershipPlan

    if not settings.AIRTABLE_SYNC_ENABLED:
        return 0
    plans = list(MembershipPlan.objects.exclude(airtable_pending={}).values_list("pk", flat=True))
    members = [member.pk for member in Member.objects.exclude(airtable_pending={}) if owed(member)]
    for pk in plans:
        enqueue_on_commit(push_plan, pk)
    for pk in members:
        enqueue_on_commit(push_membership, pk)
    return len(plans) + len(members)
