"""Record the tour and referral credits earned by members who joined since tours began (#1311).

Runs the same steps as a member joining today over everyone who became a member on or after
``billing.tour_credits.TOURS_BEGAN``, and tells each earner, as a new credit would. Safe to run
twice: a credit already recorded is skipped. ``--dry-run`` lists what it would record and writes nothing.
"""

from __future__ import annotations

from argparse import ArgumentParser
from typing import TYPE_CHECKING, Any

from django.core.management.base import BaseCommand

from billing.models import TourCredit
from billing.tour_credits import backfill_members, credit_member, due_credits, tours_count_until

if TYPE_CHECKING:
    from membership.models import Member

#: One credit as the command prints it: kind, earner, tour pk (blank if the booking is gone) and how it matched.
Line = tuple[str, "Member", int | None, str]


class Command(BaseCommand):
    help = "Record and announce the $50 tour and referral credits for members who joined since tours began (#1311)."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="List the credits it would record; write nothing.")

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run = options["dry_run"]
        recorded = 0
        for member in backfill_members():
            if tours_count_until(member) is None:
                self.stdout.write(
                    f"  no Join Date, on file before tours began: skipped member {member.pk} ({member.staff_label})"
                )
                continue
            lines: list[Line]
            if dry_run:
                lines = [
                    (due.kind, due.earner, due.tour.pk, due.matched_by)
                    for due in due_credits(member)
                    if not TourCredit.objects.filter(new_member=member, kind=due.kind).exists()
                ]
            else:
                lines = [
                    (credit.kind, credit.earner, credit.tour_id, credit.matched_by)
                    for credit in credit_member(member, origin=TourCredit.Origin.BACKFILL)
                ]
            if lines and member.join_date is None:
                self.stdout.write(
                    f"  no Join Date: member {member.pk} ({member.staff_label}); counted from when the row was made"
                )
            for kind, earner, tour_pk, matched_by in lines:
                self.stdout.write(
                    f"  {kind} credit to member {earner.pk} ({earner.staff_label}) for member {member.pk} "
                    f"({member.staff_label}), tour {tour_pk} by {matched_by}"
                )
            recorded += len(lines)
        verb = "Would record" if dry_run else "Recorded"
        self.stdout.write(self.style.SUCCESS(f"{verb} {recorded} credit(s)."))
