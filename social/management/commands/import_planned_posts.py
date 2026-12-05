"""Put ready-made posts on the Content Calendar, dated and boosted by the rules (#1457).

    python manage.py import_planned_posts manifest.json

The manifest names the member the posts are filed under and lists the posts::

    {"member": "someone@pastlives.space",
     "posts": [
       {"kind": "catalog", "year": 2027, "month": 1, "caption": "...", "files": ["/abs/01.png", ...]},
       {"kind": "single", "first_starts_on": "2027-01-13", "last_starts_on": "2027-01-27",
        "registration_closes_at": "2027-01-25T18:00:00-08:00", "open_seats": 6,
        "caption": "...", "files": ["/abs/front.png", "/abs/back.png"]}]}

``registration_closes_at`` (optional, ISO with its offset) stops the boost when sign-ups close: for
a single class, its last run's; for a catalog, the month's last class worth boosting. A single
class with ``open_seats`` under ``schedule.MIN_OPEN_SEATS_TO_BOOST`` is put on the calendar unboosted.

Each post's files go to the private bucket in order, then the post is scheduled for the day
``social.schedule`` gives and boosted for the days and budget it gives. A post whose caption is
already on a live submission is skipped, so the import can be run again safely.
"""

from __future__ import annotations

import datetime
import json
import mimetypes
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from social import schedule, uploads
from social.models import FileSpec, Submission


class Command(BaseCommand):
    help = "Schedule and boost ready-made posts on the Content Calendar from a manifest."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("manifest", type=Path, help="The JSON manifest of posts.")

    def handle(self, *args: Any, **options: Any) -> None:
        from membership.models import Member

        manifest = json.loads(options["manifest"].read_text())
        member = Member.objects.filter(user__emailaddress__email__iexact=manifest["member"]).first()
        if member is None:
            raise CommandError(f"No member with the email {manifest['member']}.")
        for post in manifest["posts"]:
            self._import(post, member)

    def _import(self, post: dict[str, Any], member: Any) -> None:
        caption = post["caption"]
        if Submission.objects.exclude(status=Submission.Status.DECLINED).filter(caption=caption).exists():
            self.stdout.write(f"  skip (already on the calendar): {caption.splitlines()[0]}")
            return
        ideal = self._plan(post)
        # A post whose rule day has passed goes up today, with the same budget squeezed into the days left.
        plan = schedule.replan(max(ideal.post_on, timezone.localdate()), ideal)
        paths = [Path(p) for p in post["files"]]
        specs = [FileSpec(p.name, mimetypes.guess_type(p.name)[0] or "image/png", p.stat().st_size) for p in paths]
        submission = Submission.start(
            member=member, caption=caption, instagram_handles=post.get("handles", []), files=specs
        )
        self._remember_rule(submission, post)
        client, bucket = uploads.client(), uploads.bucket_name()
        for asset, path in zip(submission.assets.order_by("position"), paths, strict=True):
            client.put_object(Bucket=bucket, Key=asset.key, Body=path.read_bytes(), ContentType=asset.content_type)
            asset.confirm_upload()
        submission.schedule(plan.post_on, by=member)
        if not schedule.worth_boosting(post.get("open_seats")):
            self.stdout.write(
                f"  {plan.post_on:%a %b %d}  not boosted ({post['open_seats']} seats left)  {caption.splitlines()[0]}"
            )
            return
        submission.set_boost(plan.boost_budget_cents, plan.boost_starts_on, plan.boost_ends_on)
        self.stdout.write(
            f"  {plan.post_on:%a %b %d}  ${plan.boost_budget_cents / 100:.2f} over {plan.boost_days} days"
            f" (${plan.cents_per_day / 100:.2f}/day)  "
            f"{caption.splitlines()[0]}"
        )

    @staticmethod
    def _remember_rule(submission: Submission, post: dict[str, Any]) -> None:
        """Record which rule covers the post, so moving it on the calendar re-plans its boost."""
        submission.plan_kind = Submission.PlanKind(post["kind"])
        closes = post.get("registration_closes_at")
        submission.plan_registration_closes_at = datetime.datetime.fromisoformat(closes) if closes else None
        if post["kind"] == Submission.PlanKind.CATALOG:
            submission.plan_month = datetime.date(post["year"], post["month"], 1)
        else:
            submission.plan_first_starts_on = datetime.date.fromisoformat(post["first_starts_on"])
            last = post.get("last_starts_on")
            submission.plan_last_starts_on = datetime.date.fromisoformat(last) if last else None
        submission.save(
            update_fields=[
                "plan_kind",
                "plan_month",
                "plan_first_starts_on",
                "plan_last_starts_on",
                "plan_registration_closes_at",
            ]
        )

    @staticmethod
    def _plan(post: dict[str, Any]) -> schedule.PostPlan:
        closes_text = post.get("registration_closes_at")
        closes = datetime.datetime.fromisoformat(closes_text) if closes_text else None
        if post["kind"] == Submission.PlanKind.CATALOG:
            return schedule.catalog_plan(post["year"], post["month"], closes)
        if post["kind"] == Submission.PlanKind.SINGLE:
            first = datetime.date.fromisoformat(post["first_starts_on"])
            last = post.get("last_starts_on")
            return schedule.single_class_plan(first, datetime.date.fromisoformat(last) if last else None, closes)
        raise CommandError(f"Unknown post kind {post['kind']!r}.")
