"""The one-off refile after #1551 part 2: give every filed class post its class and key, link the Dec 5
imports, take down the Inbox posts the new cadence replaces, then refresh every class.

``plan`` reads and decides; ``apply`` writes what was decided. ``refile_class_posts`` prints the plan (a dry
run) and applies it only with ``--apply``. Running it twice changes nothing the second time: every row it
writes is one it then skips.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from social import class_posts

if TYPE_CHECKING:
    from classes.models import ClassRecord
    from social.models import Submission


class RefileRefused(Exception):
    """``apply`` was asked to write while an import it could not link still has dates ahead."""


@dataclass(frozen=True)
class KeyAssignment:
    """A row to give its class and key, written with ``update()`` so nothing else on it changes."""

    post_id: int
    record_id: int
    key: str
    post_on: datetime.date | None
    line: str


@dataclass
class RefilePlan:
    """Everything the refile would do, as lines to print and the writes behind them."""

    keys: list[KeyAssignment] = field(default_factory=list)
    keyless: list[str] = field(default_factory=list)
    links: list[KeyAssignment] = field(default_factory=list)
    unlinked: list[str] = field(default_factory=list)
    unlinked_ahead: list[int] = field(default_factory=list)
    take_down: list[tuple[int, str]] = field(default_factory=list)
    check_by_hand: list[str] = field(default_factory=list)
    refresh: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        """The plan, section by section, for the operator and the ticket."""
        sections = [
            ("1. Keys", [k.line for k in self.keys] + self.keyless),
            ("2. Dec 5 imports", [k.line for k in self.links] + self.unlinked),
            ("3. Replaced by the new cadence", [line for _pk, line in self.take_down]),
            ("   Scheduled, check by hand", self.check_by_hand),
            ("4. Refresh", self.refresh),
        ]
        out = []
        for title, rows in sections:
            out.append(f"{title} ({len(rows)})")
            out.extend(f"   {row}" for row in rows)
        return out


def _label(post: Submission) -> str:
    first_line = next((line for line in post.caption.splitlines() if line.strip()), "no caption")
    return f"post {post.pk} [{post.status}] {first_line[:60]!r}"


def _plan_keys(plan: RefilePlan) -> None:
    """Step 1: every live portal-filed class post without a key gets ``month:<its month>`` and its class. Two
    live posts on one key (a declined post and the copy filed after it): the furthest along keeps it."""
    from social.models import Submission

    posts = (
        Submission.objects.filter(plan_kind=Submission.PlanKind.SINGLE, plan_key="", class_offering__isnull=False)
        .exclude(plan_month__isnull=True)
        .select_related("class_offering")
    )
    taken = set(
        Submission.objects.exclude(plan_key="")
        .filter(class_record__isnull=False)
        .values_list("class_record_id", "plan_key")
    )
    groups: dict[tuple[int, str], list[Submission]] = {}
    for post in posts:
        record_id = post.class_offering.class_record_id  # type: ignore[union-attr]
        groups.setdefault((record_id, post.post_key), []).append(post)
    for (record_id, key), group in sorted(groups.items()):
        ordered = sorted(group, key=lambda p: (class_posts._RANK.get(p.status, 9), p.pk))
        keeper, others = ordered[0], ordered[1:]
        if (record_id, key) in taken:
            others = ordered
        else:
            plan.keys.append(
                KeyAssignment(keeper.pk, record_id, key, None, f"{_label(keeper)} -> class {record_id} {key}")
            )
        for other in others:
            plan.keyless.append(f"{_label(other)}: another post holds class {record_id} {key}; left without a key")


def _period_for(record: ClassRecord, post: Submission) -> class_posts.Period | None:
    """The period of ``record`` an imported post stands for: one naming its first date, the nearest to its day."""
    first = post.plan_first_starts_on
    if first is None:
        return None
    naming = [p for p in class_posts.periods(record, today=first) if any(row[0] == first for row in p.rows)]
    day = post.scheduled_for or first
    return min(naming, key=lambda p: abs(((p.post_on or p.month) - day).days), default=None)


def _plan_links(plan: RefilePlan, forced: dict[int, int]) -> None:
    """Step 2: an imported post (no run) is linked to the class whose public run starts on its first date and
    whose post title is its caption's first line; ``forced`` maps post to class for the ones that need a hand."""
    from classes.models import ClassOffering, ClassRecord
    from social.models import Submission

    imports = Submission.objects.filter(
        plan_kind=Submission.PlanKind.SINGLE, class_offering__isnull=True, class_record__isnull=True
    ).exclude(status=Submission.Status.DECLINED)
    taken = set(
        Submission.objects.exclude(plan_key="")
        .filter(class_record__isnull=False)
        .values_list("class_record_id", "plan_key")
    ) | {(k.record_id, k.key) for k in plan.keys}
    today = timezone.localdate()
    # One query for every public run, its class and its sessions, read once for all imports.
    runs = list(
        ClassOffering.objects.filter(
            status=ClassOffering.Status.PUBLISHED, is_private=False, class_record__isnull=False
        )
        .select_related("class_record")
        .prefetch_related("sessions")
    )
    for post in imports:
        title = next((line.strip() for line in post.caption.splitlines() if line.strip()), "").casefold()
        if post.pk in forced:
            candidates = list(ClassRecord.objects.filter(pk=forced[post.pk]))
        else:
            candidates = []
            for run in runs:
                starts = sorted(s.starts_at for s in run.sessions.all())
                if not starts or timezone.localtime(starts[0]).date() != post.plan_first_starts_on:
                    continue
                days = [timezone.localtime(s).date() for s in starts]
                if class_posts.post_title(run.title, days).casefold() == title and run.class_record not in candidates:
                    candidates.append(run.class_record)
        period = _period_for(candidates[0], post) if len(candidates) == 1 else None
        if period is None or (candidates[0].pk, period.key) in taken:
            why = (
                "no class matches"
                if not candidates
                else f"{len(candidates)} classes match"
                if len(candidates) > 1
                else "its class has no period naming its date, or another post holds it"
            )
            plan.unlinked.append(f"{_label(post)}: {why}; left unlinked")
            if (post.plan_last_starts_on or post.plan_first_starts_on or today) >= today:
                plan.unlinked_ahead.append(post.pk)
            continue
        record = candidates[0]
        taken.add((record.pk, period.key))
        plan.links.append(
            KeyAssignment(
                post.pk, record.pk, period.key, period.post_on, f"{_label(post)} -> class {record.pk} {period.key}"
            )
        )


def _plan_replaced(plan: RefilePlan) -> None:
    """Step 3: a class now posted every 14 days keeps no Inbox post filed by month; a scheduled one stays and is
    listed for the team, and posted or declined ones are never touched."""
    from social.models import Submission

    keyed = {k.post_id: k for k in plan.keys}
    posts = Submission.objects.filter(
        plan_kind=Submission.PlanKind.SINGLE,
        class_offering__isnull=False,
        status__in=(Submission.Status.INBOX, Submission.Status.SCHEDULED),
    ).select_related("class_offering__class_record")
    for post in posts:
        key = keyed[post.pk].key if post.pk in keyed else post.post_key
        record = post.class_offering.class_record  # type: ignore[union-attr]
        if not key.startswith("month:") or record is None:
            continue
        found = class_posts.periods(record)
        if any(p.key == key for p in found) or not any(p.post_on is not None for p in found):
            continue
        if post.status == Submission.Status.INBOX:
            plan.take_down.append((post.pk, f"{_label(post)}: class {record.pk} is posted every 14 days now"))
        else:
            plan.check_by_hand.append(
                f"{_label(post)} on {post.scheduled_for}: class {record.pk} is posted every 14 days now; "
                "this post stays and covers its month"
            )


def plan(forced: dict[int, int] | None = None) -> RefilePlan:
    """Read every class post and decide the refile; writes nothing."""
    from classes.models import ClassOffering, ClassSession

    result = RefilePlan()
    _plan_keys(result)
    _plan_links(result, forced or {})
    _plan_replaced(result)
    ahead = ClassSession.objects.filter(
        starts_at__gte=timezone.now(),
        class_offering__status=ClassOffering.Status.PUBLISHED,
        class_offering__is_private=False,
    ).values_list("class_offering__class_record_id", flat=True)
    for record_id in sorted({r for r in ahead if r is not None}):
        result.refresh.append(f"class {record_id}: {', '.join(class_posts.keys_for(record_id)) or 'no posts'}")
    return result


def apply(result: RefilePlan, *, allow_unlinked: bool = False) -> list[str]:
    """Write ``result``: keys and links, the take-downs, then a refresh of every class and month; returns the log.

    Raises:
        RefileRefused: An import with dates ahead is unlinked and ``allow_unlinked`` was not given.
        ClassPostsFailed: The refile is applied, but some classes' posts could not be drawn.
    """
    from social.models import SocialSettings, Submission
    from social.tasks import redraw_every_month, refresh_every_class

    if result.unlinked_ahead and not allow_unlinked:
        raise RefileRefused(
            f"Posts {', '.join(map(str, result.unlinked_ahead))} are imports with dates ahead that match no class. "
            "Link each with --link <post>=<class>, or pass --allow-unlinked to file beside them."
        )
    with transaction.atomic():
        for assignment in [*result.keys, *result.links]:
            Submission.objects.filter(pk=assignment.post_id).update(
                class_record_id=assignment.record_id, plan_key=assignment.key, plan_post_on=assignment.post_on
            )
        for post_id, _line in result.take_down:
            Submission.objects.get(pk=post_id).delete_softly()
    # Every post filed before the cadence is keyed and every import linked: refreshes may file by it from now on.
    SocialSettings.turn_cadence_on()
    return [*refresh_every_class(), *redraw_every_month()]
