"""Put ready-made posts on the Content Calendar, dated and boosted by the rules (#1457).

    python manage.py import_planned_posts manifest.json
    python manage.py import_planned_posts manifest.json --update   # refresh captions and slides in place

The manifest names the member the posts are filed under and lists the posts::

    {"member": "someone@pastlives.space",
     "posts": [
       {"kind": "catalog", "year": 2027, "month": 1, "caption": "...", "files": ["/abs/01.png", ...]},
       {"kind": "single", "first_starts_on": "2027-01-13", "last_starts_on": "2027-01-27",
        "registration_closes_at": "2027-01-25T18:00:00-08:00", "open_seats": 6,
        "caption": "...", "files": ["/abs/front.png", "/abs/back.png"]}]}

``registration_closes_at`` (optional, ISO with its offset) stops the boost when sign-ups close: for
a single class, its last run's; for a catalog, the month's last class worth boosting. A single
full class (``open_seats`` 0) is put on the calendar unboosted.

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
        parser.add_argument(
            "--update",
            action="store_true",
            help="Refresh posts already on the calendar (caption and slide files) instead of adding new ones.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        from membership.models import Member

        manifest = json.loads(options["manifest"].read_text())
        member = Member.objects.filter(user__emailaddress__email__iexact=manifest["member"]).first()
        if member is None:
            raise CommandError(f"No member with the email {manifest['member']}.")
        for post in manifest["posts"]:
            if options["update"]:
                self._update(post)
            else:
                self._import(post, member)

    def _update(self, post: dict[str, Any]) -> None:
        """Give the post already on the calendar this manifest's caption and slides.

        A catalog is matched by its month; a class by its first slide's file name, which comes from the
        class's catalog title and so stays the same when the post's title changes (two classes can start
        the same day). A posted post is left alone: it is already on Instagram. Each slide's new bytes go
        to the same stored file, so nothing else about the post changes.
        """
        paths = [Path(p) for p in post["files"]]
        candidates = Submission.objects.exclude(status=Submission.Status.DECLINED).filter(plan_kind=post["kind"])
        if post["kind"] == Submission.PlanKind.CATALOG:
            candidates = candidates.filter(plan_month=datetime.date(post["year"], post["month"], 1))
        else:
            candidates = candidates.filter(assets__position=0, assets__original_name=paths[0].name)
        submission = candidates.first()
        first_line = post["caption"].splitlines()[0]
        if submission is None:
            self.stdout.write(f"  no match on the calendar, skipped: {first_line}")
            return
        if submission.status == Submission.Status.POSTED:
            self.stdout.write(f"  already posted, left alone: {first_line}")
            return
        assets = list(submission.assets.order_by("position"))
        if len(assets) != len(paths):
            self.stdout.write(
                f"  {len(assets)} slides on the calendar, {len(paths)} in the manifest, skipped: {first_line}"
            )
            return
        client, bucket = uploads.client(), uploads.bucket_name()
        for asset, path in zip(assets, paths, strict=True):
            body = path.read_bytes()
            client.put_object(Bucket=bucket, Key=asset.key, Body=body, ContentType=asset.content_type)
            asset.size_bytes = len(body)
            asset.save(update_fields=["size_bytes"])
        submission.caption = post["caption"]
        submission.save(update_fields=["caption"])
        self.stdout.write(f"  updated: {first_line}")

    def _import(self, post: dict[str, Any], member: Any) -> None:
        caption = post["caption"]
        if Submission.objects.exclude(status=Submission.Status.DECLINED).filter(caption=caption).exists():
            self.stdout.write(f"  skip (already on the calendar): {caption.splitlines()[0]}")
            return
        if self._runs_already_covered(post):
            self.stdout.write(f"  skip (a live post already covers these runs): {caption.splitlines()[0]}")
            return
        ideal = self._plan(post)
        # A post whose rule day has passed goes up today, with the same budget squeezed into the days left.
        # One post a day where a free day is near; a shared day only when none is.
        day = Submission.best_day(max(ideal.post_on, timezone.localdate()))
        plan = schedule.replan(day, ideal)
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
    def _runs_already_covered(post: dict[str, Any]) -> bool:
        """Whether a live post (not declined) already stands for this class post's runs: the same class
        title on its first line and the same first and last run days, whatever the rest of the copy says.

        The caption check alone let #39 (Hand Embroidery 101) be filed a second time under new copy for runs
        whose post was already up on Instagram, and it would have posted twice.
        """
        if post["kind"] != Submission.PlanKind.SINGLE:
            return False
        last = post.get("last_starts_on")
        title = post["caption"].splitlines()[0].strip()
        same_runs = Submission.objects.exclude(status=Submission.Status.DECLINED).filter(
            plan_kind=Submission.PlanKind.SINGLE,
            plan_first_starts_on=datetime.date.fromisoformat(post["first_starts_on"]),
            plan_last_starts_on=datetime.date.fromisoformat(last) if last else None,
        )
        return any((other.caption.splitlines() or [""])[0].strip() == title for other in same_runs)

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
