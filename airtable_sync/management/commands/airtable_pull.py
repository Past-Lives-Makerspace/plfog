"""Pull changes from Airtable into Django (inbound sync).

Fetches all records from synced Airtable tables and creates/updates Django records.
Designed to run on a cron schedule for polling-based inbound sync.

Usage:
    python manage.py airtable_pull
    python manage.py airtable_pull --model=member
    python manage.py airtable_pull --dry-run

Each run reports to its Healthchecks check (``core/healthchecks.py``). Nothing here catches an
error: one bad table or record aborts the run, which raises, so the run reports failed with
its traceback. A clean run reports the per-table counts; a paused one reports success, saying
it was paused, because pausing is an admin's choice rather than a fault.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from airtable_sync.client import get_table
from airtable_sync.config import (
    MEMBERS_TABLE_ID,
    PLANS_TABLE_ID,
    SPACES_TABLE_ID,
    member_from_airtable,
    plan_from_airtable,
    plan_record_id_from_airtable,
    space_from_airtable,
)
from airtable_sync.membership_push import held_fields

if TYPE_CHECKING:
    from pyairtable.api.types import RecordDict

    from membership.models import Member, MembershipPlan

logger = logging.getLogger("airtable_sync")

MODEL_CHOICES = ["plan", "member", "space", "all"]


class Command(BaseCommand):
    help = "Pull changes from Airtable into Django for synced models."

    #: The records this pull skipped because their email belongs to a member linked to another one.
    shared_emails = 0

    def add_arguments(self, parser: object) -> None:  # type: ignore[override]
        parser.add_argument("--model", choices=MODEL_CHOICES, default="all", help="Which model to pull.")  # type: ignore[attr-defined]
        parser.add_argument("--dry-run", action="store_true", help="Show what would happen without making changes.")  # type: ignore[attr-defined]

    def handle(self, *args: object, **options: object) -> None:
        from core.healthchecks import report_to_healthchecks, skip_for_unapplied_migrations
        from core.scheduled_jobs import Trigger, is_enabled, record_run

        skipped = skip_for_unapplied_migrations()
        if skipped:
            self.stdout.write(self.style.WARNING(skipped))
            return
        with report_to_healthchecks() as healthcheck:
            # This runs from its own Render cron, so its enable-gate + run-recording live here
            # (not in the dispatcher). Absence of a state row means enabled.
            if not is_enabled("airtable_pull"):
                self.stdout.write(self.style.WARNING("airtable_pull is paused — skipping."))
                healthcheck.note("airtable_pull is paused; skipped.")
                return

            with record_run("airtable_pull", trigger=Trigger.SCHEDULED):
                for line in self._pull(options):
                    healthcheck.note(line)

    def _pull(self, options: dict[str, object]) -> list[str]:
        """Pull the chosen models; return one summary line per model for the run's log."""
        model = options["model"]
        dry_run = options["dry_run"]

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN — no changes will be made"))

        # Plans always come before members, whose PLAN link is read against them.
        models_to_pull = {"all": ["plan", "member", "space"], "member": ["plan", "member"]}.get(str(model), [model])

        summary: list[str] = []
        for m in models_to_pull:
            if m == "plan":
                summary.append(f"plans{' (dry run)' if dry_run else ''}: {self._pull_plans(dry_run)}")
            elif m == "member":
                summary.append(f"members{' (dry run)' if dry_run else ''}: {self._pull_members(dry_run)}")
                if self.shared_emails:
                    summary.append(f"members skipped, their email belongs to a linked member: {self.shared_emails}")
            elif m == "space":
                summary.append(f"spaces{' (dry run)' if dry_run else ''}: {self._pull_spaces(dry_run)}")
        return summary

    def _pull_plans(self, dry_run: object) -> str:
        """Bring in the PLANS table (#1894): add, rename and reprice plans, and drop those deleted there.

        A row with no name is skipped. A plan matches by record id, so a rename follows it; a plan just added on
        Manage Memberships matches by name if Airtable made it but the portal never heard back.
        """
        from membership.models import MembershipPlan

        self.stdout.write(self.style.MIGRATE_HEADING("Pulling Plans from Airtable"))
        read_at = timezone.now()
        at_records = get_table(PLANS_TABLE_ID).all()
        self.stdout.write(f"  Found {len(at_records)} Airtable records")
        results = {"created": 0, "updated": 0, "deleted": 0, "skipped": 0}
        for rec in at_records:
            kwargs = plan_from_airtable(rec["fields"], rec["id"])
            if not kwargs["name"]:
                results["skipped"] += 1
                continue
            with transaction.atomic():
                plans = MembershipPlan.objects.select_for_update()
                plan = (
                    plans.filter(airtable_record_id=rec["id"]).first()
                    or plans.real().filter(airtable_record_id=None, name__iexact=kwargs["name"]).first()
                )
                if plan is None:
                    results["created"] += 1
                    if not dry_run:
                        MembershipPlan.objects.create(airtable_record_id=rec["id"], **kwargs)
                    continue
                results["updated"] += 1
                if plan.airtable_pushed_at is not None and plan.airtable_pushed_at >= read_at:
                    continue
                kwargs = {k: v for k, v in kwargs.items() if k not in plan.airtable_pending}
                self._update_instance(plan, {**kwargs, "airtable_record_id": rec["id"]}, dry_run, label=f"Plan {plan}")
        self._drop_deleted_plans({rec["id"] for rec in at_records}, read_at, dry_run, results)
        counts = ", ".join(f"{word}={count}" for word, count in results.items())
        self.stdout.write(f"  Results: {counts}")
        return counts

    def _drop_deleted_plans(
        self, record_ids: set[str], read_at: datetime, dry_run: object, results: dict[str, int]
    ) -> None:
        """Delete the plans Airtable no longer has; whoever was on one has no plan, as in Airtable.

        A table that comes back empty deletes nothing: every plan at once is a mistake there, not a decision.
        """
        from membership.models import Member, MembershipPlan

        gone = MembershipPlan.objects.filter(airtable_record_id__isnull=False).exclude(
            airtable_record_id__in=record_ids
        )
        if not record_ids and gone.exists():
            logger.warning("Airtable's PLANS table came back empty; no plan was deleted.")
            return
        for plan in gone.exclude(airtable_pushed_at__gte=read_at):
            results["deleted"] += 1
            logger.info("Plan %s (at=%s) is gone from Airtable", plan, plan.airtable_record_id)
            if dry_run:
                continue
            with transaction.atomic():
                MembershipPlan.objects.select_for_update().get(pk=plan.pk)
                no_plan = MembershipPlan.objects.no_plan()
                for member in Member.objects.select_for_update().filter(membership_plan=plan):
                    # A choice of this plan still waiting to be sent has nothing left to name.
                    pending = {k: v for k, v in member.airtable_pending.items() if k != "membership_plan"}
                    Member.objects.filter(pk=member.pk).update(membership_plan=no_plan, airtable_pending=pending)
                plan.delete()

    def _pull_members(self, dry_run: object) -> str:
        from membership.models import Member, MembershipPlan

        self.stdout.write(self.style.MIGRATE_HEADING("Pulling Members from Airtable"))
        read_at = timezone.now()
        table = get_table(MEMBERS_TABLE_ID)
        at_records = table.all()
        self.stdout.write(f"  Found {len(at_records)} Airtable records")

        no_plan = MembershipPlan.objects.no_plan()
        plans = {plan.airtable_record_id: plan for plan in MembershipPlan.objects.exclude(airtable_record_id=None)}
        results = {"created": 0, "updated": 0, "skipped": 0}
        at_record_ids = {rec["id"] for rec in at_records}

        self._relink_returned_members(at_records, read_at, dry_run)
        for rec in at_records:
            record_id = rec["id"]
            django_kwargs = member_from_airtable(rec["fields"], record_id=record_id)
            plan = plans.get(plan_record_id_from_airtable(rec["fields"]), no_plan)
            self._upsert_member(
                Member, record_id, django_kwargs, plan, dry_run, results, read_at=read_at, at_record_ids=at_record_ids
            )

        self._report_orphaned_members(Member, at_record_ids)
        counts = f"created={results['created']}, updated={results['updated']}, skipped={results['skipped']}"
        self.stdout.write(f"  Results: {counts}")
        return counts

    def _relink_returned_members(self, at_records: list[RecordDict], read_at: datetime, dry_run: object) -> None:
        """Link whoever left and came back on a second Airtable record to that one, before any record is read in.

        Their old record says Former and an unlinked one with their email says Active. Of several, the newest.
        What they still owe Airtable then goes to the new record.

        - The portal still has them Active and owes Airtable no status: the ending was made in Airtable, which has
          them Active on the other record, so that one is followed whatever its age.
        - The portal has them Former: only a record made after ``left_at`` is a return. An older one is a stale
          duplicate, and following it would undo an ending made here. With no ``left_at`` nobody can tell.
        - Anything else is left for a person to sort out, with the warning a skipped record gets.
        """
        from membership.models import Member

        linked = set(Member.objects.exclude(airtable_record_id=None).values_list("airtable_record_id", flat=True))
        free: dict[str, list[RecordDict]] = {}
        for rec in at_records:
            if rec["fields"].get("Status") == "Active" and rec["id"] not in linked:
                free.setdefault(rec["fields"].get("Email", "").strip().lower(), []).append(rec)
        former = {rec["id"]: rec for rec in at_records if rec["fields"].get("Status") == "Former"}
        for pk in list(Member.objects.filter(airtable_record_id__in=former).values_list("pk", flat=True)):
            with transaction.atomic():
                member = Member.objects.select_for_update().get(pk=pk)
                old = former.get(member.airtable_record_id or "")
                email = member._pre_signup_email.strip().lower()
                if old is None or not email:
                    continue
                back = free.get(email, [])
                if member.status == Member.Status.FORMER and member.left_at is not None:
                    left_at = member.left_at
                    back = [rec for rec in back if datetime.fromisoformat(rec["createdTime"]) > left_at]
                elif member.status != Member.Status.ACTIVE or "status" in held_fields(member, read_at):
                    continue
                if not back:
                    continue
                newest = max(back, key=lambda rec: rec["createdTime"])
                free[email].remove(newest)
                logger.info("Member pk=%s moves from Airtable record %s to %s", pk, old["id"], newest["id"])
                if not dry_run:
                    Member.objects.filter(pk=pk).update(airtable_record_id=newest["id"])

    def _portal_keeps(
        self, member: Member, django_kwargs: dict[str, Any], plan: MembershipPlan | None, read_at: datetime
    ) -> dict[str, Any]:
        """``django_kwargs`` and the plan, less what the portal owns or still owes Airtable (#1894).

        A last day set on Manage Memberships follows the Cancellation Date once Airtable has it: somebody who
        clears or moves that date there has changed their mind about the same cancellation, and Airtable is the
        master list, so holding on to the old day would cut off a person it says is staying. That is the only
        thing a pulled date may do. An Active member with no last day set here is never given one, because 25
        of them carried a date left over from an earlier time they left.
        """
        # The portal owns a member's preferred name once they exist: Airtable rarely carries one, and
        # writing its blank back cleared every name a member set in Settings (2026-11-17).
        held = {"preferred_name", *held_fields(member, read_at)}
        pulled = dict(django_kwargs)
        if plan is not None:
            pulled["membership_plan"] = plan
        if member.is_upcoming and pulled.get("status") == member.Status.INVITED:
            # Waiting to start: Pending there would let a first sign in make them Active early.
            held.add("status")
        kept = {k: v for k, v in pulled.items() if k not in held}
        if member.plan is None and "membership_plan" in kept and kept["membership_plan"].is_placeholder:
            del kept["membership_plan"]  # Already no plan; which placeholder row holds them means nothing.
        sent_before = member.airtable_pushed_at is not None
        if sent_before and member.membership_ends_on is not None and "cancellation_date" in kept:
            kept["membership_ends_on"] = kept["cancellation_date"]
            if kept["cancellation_date"] is None:
                kept["membership_undo"] = {}
        return kept

    @transaction.atomic
    def _upsert_member(
        self,
        model: type[Member],
        record_id: str,
        django_kwargs: dict[str, Any],
        default_plan: MembershipPlan | None,
        dry_run: object,
        results: dict[str, int],
        *,
        read_at: datetime | None = None,
        at_record_ids: frozenset[str] | set[str] = frozenset(),
    ) -> None:
        """Create or update one member, under their row lock so a change an admin is saving is never overwritten.

        Args:
            model: The Member model.
            record_id: Their Airtable record id.
            django_kwargs: What :func:`member_from_airtable` read.
            default_plan: Their plan there, or the placeholder for none; None leaves the plan alone.
            dry_run: Report only.
            results: The run's counts, added to in place.
            read_at: When Airtable was read; now, when the caller has just read this one record.
            at_record_ids: Every record id this pull read. A member linked to one of them is never handed to
                another record with the same email; one whose record is gone may be.
        """
        read_at = read_at or timezone.now()
        # Read after the lock, never joined to it: PostgreSQL finds no row at all when the plan it joined was changed
        # while this waited, and the pull then skipped the person or made a second one.
        locked = model.objects.select_for_update().prefetch_related("membership_plan", "orientation_start")
        existing = locked.filter(airtable_record_id=record_id).first()
        if existing:
            update_kwargs = self._portal_keeps(existing, django_kwargs, default_plan, read_at)
            self._update_instance(existing, update_kwargs, dry_run, label=f"Member {existing.staff_label}")
            results["updated"] += 1
            return

        email = django_kwargs.get("_pre_signup_email", "").strip().lower()
        same_email = list(locked.filter(_pre_signup_email__iexact=email)) if email else []
        existing_by_email = next((m for m in same_email if m.airtable_record_id not in at_record_ids), None)
        if same_email and existing_by_email is None:
            logger.warning(
                "Airtable record %s has the email of record %s, which a member is linked to; it was skipped.",
                record_id,
                same_email[0].airtable_record_id,
            )
            results["skipped"] += 1
            self.shared_emails += 1
            return
        if existing_by_email:
            if not dry_run:
                update_kwargs = self._portal_keeps(existing_by_email, django_kwargs, default_plan, read_at)
                self._update_instance(
                    existing_by_email, update_kwargs, dry_run=False, label=f"Member {existing_by_email.staff_label}"
                )
                existing_by_email.airtable_record_id = record_id
                existing_by_email._skip_airtable_sync = True  # type: ignore[attr-defined]
                existing_by_email.save()
            results["updated"] += 1
            return

        if not email:
            logger.info("Skipping Airtable record %s (no email): %s", record_id, django_kwargs.get("full_legal_name"))
            results["skipped"] += 1
            return

        if not dry_run and default_plan:
            django_kwargs["airtable_record_id"] = record_id
            django_kwargs["membership_plan"] = default_plan
            instance = model(**django_kwargs)
            instance._skip_airtable_sync = True  # type: ignore[attr-defined]
            instance.save()
            logger.info("Created Member from Airtable: %s (at=%s)", instance.display_name, record_id)
        results["created"] += 1

    def _report_orphaned_members(self, model: type, at_record_ids: set[str]) -> None:
        orphaned = model.objects.filter(  # type: ignore[attr-defined]  # dynamic model arg
            airtable_record_id__isnull=False,
        ).exclude(airtable_record_id__in=at_record_ids)
        orphan_count = orphaned.count()
        if orphan_count > 0:
            self.stdout.write(
                self.style.WARNING(
                    f"  {orphan_count} Django Members have AT record IDs not found in Airtable (possible deletions)"
                )
            )
            for m in orphaned[:10]:
                self.stdout.write(f"    - {m.display_name} (pk={m.pk}, at={m.airtable_record_id})")

    def _pull_spaces(self, dry_run: object) -> str:
        from membership.models import Space

        self.stdout.write(self.style.MIGRATE_HEADING("Pulling Spaces from Airtable"))
        table = get_table(SPACES_TABLE_ID)
        at_records = table.all()
        self.stdout.write(f"  Found {len(at_records)} Airtable records")

        results = {"created": 0, "updated": 0, "skipped": 0}

        for rec in at_records:
            record_id = rec["id"]
            django_kwargs = space_from_airtable(rec["fields"])
            self._upsert_space(Space, record_id, django_kwargs, dry_run, results)

        counts = f"created={results['created']}, updated={results['updated']}, skipped={results['skipped']}"
        self.stdout.write(f"  Results: {counts}")
        return counts

    def _upsert_space(
        self,
        model: type,
        record_id: str,
        django_kwargs: dict[str, Any],
        dry_run: object,
        results: dict[str, int],
    ) -> None:
        existing = model.objects.filter(airtable_record_id=record_id).first()  # type: ignore[attr-defined]  # dynamic model arg
        if existing:
            self._update_instance(existing, django_kwargs, dry_run, label=f"Space {existing.space_id}")
            results["updated"] += 1
            return

        space_id = django_kwargs.get("space_id", "")
        existing_by_code = model.objects.filter(space_id=space_id).first() if space_id else None  # type: ignore[attr-defined]  # dynamic model arg
        if existing_by_code:
            if not dry_run:
                self._update_instance(
                    existing_by_code, django_kwargs, dry_run=False, label=f"Space {existing_by_code.space_id}"
                )
                existing_by_code.airtable_record_id = record_id
                existing_by_code._skip_airtable_sync = True  # type: ignore[attr-defined]
                existing_by_code.save()
            results["updated"] += 1
        else:
            results["skipped"] += 1
            self.stdout.write(
                self.style.WARNING(f"  Skipping AT Space {record_id} ({space_id}) — no matching Django record")
            )

    def _update_instance(self, instance: Any, kwargs: dict[str, Any], dry_run: object, label: str = "") -> None:
        """Update a Django model instance, logging each field that actually changed."""
        changes: list[str] = []
        for k, v in kwargs.items():
            old_value = getattr(instance, k, None)
            if old_value != v:
                changes.append(f"{k}: {old_value!r} -> {v!r}")
                if not dry_run:
                    setattr(instance, k, v)

        if changes:
            change_log = "; ".join(changes)
            logger.info("Updated %s: %s", label, change_log)
            self.stdout.write(f"  Updated {label}:")
            for change in changes:
                self.stdout.write(f"    {change}")
        else:
            logger.debug("No changes for %s", label)

        if not dry_run and changes:
            instance._skip_airtable_sync = True  # type: ignore[attr-defined]
            instance.save()
