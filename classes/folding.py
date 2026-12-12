"""Folding duplicate classes into one (#1617).

Classes that are the same class become one: the same Class Type, the same instructors and the same
description as plain text. Only classes with a date to book take part (#1615's rule, mirrored in
:func:`classes_with_date_to_book`): a past or Retired class is already out of search and is left as
it is. The one time migration ``0126_fold_duplicate_classes`` folds every group of such classes into
its oldest, and a run published later as the only run of a fresh class (a Duplicate) joins the class
with a date to book it matches (``ClassOffering._join_matching_class``).

Every function takes the app registry (``django.apps.apps``, or a migration's historical ``apps``) and
reads models through it, so the migration and the live code share one rule and one fold. Only
queryset reads and updates are used: no model method, no ``save``, so a fold sends nothing (no
Discord post, no email, no Google Calendar task) and never touches a registration or a payment.
"""

from __future__ import annotations

import html
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.db.models import Min, Q
from django.utils import timezone

if TYPE_CHECKING:
    from django.apps.registry import Apps

#: A run a class page may show (published or archived) is what a class is judged by; drafts, cancelled
#: and private runs never make two classes the same.
_SHOWN_STATUSES = ("published", "archived")

#: A demo class's slug starts with this (``classes.models.DEMO_SLUG_PREFIX``); demo classes never fold.
_DEMO_SLUG_PREFIX = "demo-"

#: Best first: a folded class is Scheduled when any class folded into it was.
_STATE_ORDER = ("scheduled", "between_runs", "retired")

#: A class post that has not gone out and is not going out right now may be taken down softly.
_REMOVABLE_POST_STATUSES = ("inbox", "scheduled")
_POST_RANK = {"posted": 0, "scheduled": 1, "inbox": 2, "declined": 3}

#: What a class's identity is for folding: (Class Type id, instructor member ids, description text).
Signature = tuple[int, frozenset[int], str]

_TAG_RE = re.compile(r"<[^>]+>")
#: ``classes_tags.strip_date_suffix``'s pattern, kept here so a migration never depends on a template tag.
_FULL_DATE_SUFFIX_RE = re.compile(r"(\s*[-–]\s*|\s+)\d{1,2}/\d{1,2}/\d{2,4}.*")
_DATE = r"\d{1,2}[-/]\d{1,2}(?:[-/]\d{2,4})?"
#: A trailing run of numeric dates, joined by commas, "&" or "and", after a space or a dash.
_DATE_LIST_SUFFIX_RE = re.compile(rf"(?:\s*[-–]\s*|\s+){_DATE}(?:\s*(?:,\s*&?|&|\band\b)\s*{_DATE})*\s*[,&]?\s*$")
_COPY_SUFFIX_RE = re.compile(r"\s*\(copy\)\s*$")
_SPACE_RE = re.compile(r"\s+")


def description_text(description: str) -> str:
    """``description`` as plain text for comparing: tags dropped, entities read, whitespace collapsed."""
    text = html.unescape(_TAG_RE.sub(" ", description or ""))
    return _SPACE_RE.sub(" ", text).strip()


def signature(category_id: int, instructor_ids: Iterable[int], description: str) -> Signature | None:
    """The one match rule: two classes are the same class when these are equal. ``None`` for a blank
    description, which never matches anything."""
    text = description_text(description)
    if not text:
        return None
    return (category_id, frozenset(instructor_ids), text)


def classes_with_date_to_book(apps: Apps, now: datetime) -> set[int]:
    """The ids of classes with a run open to book at ``now``: ``ClassRecord.with_date_to_book`` (#1615).

    Mirrors ``ClassOfferingQuerySet.bookable()`` over plain columns, so a migration can read it: a
    published run, not private and not a demo, either flexible with no last day or a last day on or
    after the site's local date, or fixed with its first session still to come. Seats are not read.
    """
    offering_model = apps.get_model("classes", "ClassOffering")
    flexible_open = Q(scheduling_model="flexible") & (
        Q(flexible_ends_on__isnull=True) | Q(flexible_ends_on__gte=timezone.localdate(now))
    )
    runs = (
        offering_model._base_manager.filter(status="published", is_private=False)
        .exclude(slug__startswith=_DEMO_SLUG_PREFIX)
        .annotate(first_session_at=Min("sessions__starts_at"))
        .filter(flexible_open | Q(scheduling_model="fixed", first_session_at__gte=now))
    )
    return set(runs.values_list("class_record_id", flat=True))


def class_signatures(
    apps: Apps,
    *,
    category_id: int | None = None,
    record_ids: set[int],
) -> dict[int, Signature]:
    """Each class's signature: its newest run a class page may show (published or archived, not private).

    Only the classes ``record_ids`` names are read. A class with no such run, or whose newest one has
    a blank description, has none.
    """
    offering_model = apps.get_model("classes", "ClassOffering")
    runs = offering_model._base_manager.filter(
        status__in=_SHOWN_STATUSES, is_private=False, class_record_id__in=record_ids
    )
    if category_id is not None:
        runs = runs.filter(category_id=category_id)
    newest: dict[int, tuple[int, int, str]] = {}
    for pk, record_id, run_category_id, description in runs.order_by("class_record_id", "pk").values_list(
        "pk", "class_record_id", "category_id", "description"
    ):
        newest[record_id] = (pk, run_category_id, description)
    instructors = _instructor_ids(apps, [pk for pk, _category, _description in newest.values()])
    found: dict[int, Signature] = {}
    for record_id, (pk, run_category_id, description) in newest.items():
        sig = signature(run_category_id, instructors[pk], description)
        if sig is not None:
            found[record_id] = sig
    return found


def _instructor_ids(apps: Apps, run_ids: list[int]) -> dict[int, set[int]]:
    """Each run's instructors as member ids, read in one query; a run with none maps to an empty set."""
    instructor_model = apps.get_model("classes", "ClassInstructor")
    found: dict[int, set[int]] = defaultdict(set)
    rows = instructor_model._base_manager.filter(class_offering_id__in=run_ids).values_list(
        "class_offering_id", "member_id"
    )
    for run_id, member_id in rows:
        found[run_id].add(member_id)
    return found


def base_title(title: str) -> str:
    """``title`` without a trailing list of dates or the " (copy)" Duplicate adds, for comparing titles.

    Conservative on purpose: only what ``strip_date_suffix`` drops (" - 6/5/26" and all after it) and
    a trailing run of numeric dates ("1-1, 1-8, 1-15", "2-6,2-13, 2-20", "- 4/8", "07/22 & 07/29",
    "9/9 &") come off. Words stay, so "Pick Your November Time" or "September Daytimes" is still part
    of the title. Used only to choose which class survives, never written anywhere.
    """
    text = _COPY_SUFFIX_RE.sub("", title or "")
    text = _FULL_DATE_SUFFIX_RE.sub("", text)
    return _DATE_LIST_SUFFIX_RE.sub("", text).strip()


def duplicate_groups(apps: Apps, now: datetime) -> list[list[int]]:
    """Every fold to make: ``[survivor, *folded]`` for each group of two or more classes with a date to
    book and one signature, ordered by survivor.

    Only the classes with a date to book fold. The survivor is :func:`_survivor_for` the group's oldest:
    an older class with the same signature and the same :func:`base_title` (Glen's original page, past
    or Retired), else that oldest class with a date to book.
    """
    live = classes_with_date_to_book(apps, now)
    by_signature: dict[Signature, list[int]] = defaultdict(list)
    for record_id, sig in class_signatures(apps, record_ids=live).items():
        by_signature[sig].append(record_id)
    groups = [sorted(ids) for ids in by_signature.values() if len(ids) > 1]
    if not groups:
        return []
    record_model = apps.get_model("classes", "ClassRecord")
    titles = dict(record_model._base_manager.values_list("pk", "title"))
    every = class_signatures(apps, record_ids=set(titles))
    folds = []
    for group in groups:
        oldest = group[0]
        named = _same_name(every, titles, every[oldest], titles[oldest])
        survivor = min([oldest, *named])
        folds.append([survivor, *(record_id for record_id in group if record_id != survivor)])
    return sorted(folds)


def _same_name(signatures: dict[int, Signature], titles: dict[int, str], sig: Signature, title: str) -> list[int]:
    """The classes in ``signatures`` with signature ``sig`` whose base title is ``title``'s."""
    base = base_title(title)
    return [
        record_id for record_id, other in signatures.items() if other == sig and base_title(titles[record_id]) == base
    ]


def class_to_join(apps: Apps, run_id: int, now: datetime) -> int | None:
    """The class run ``run_id`` joins when it is published as a fresh class's only run, or ``None``.

    The oldest other class, in any state, with the run's signature and its :func:`base_title`, so a
    Duplicate goes back to the page it was copied from even when that page is past or Retired (the
    join brings it back). Else the oldest other class with the run's signature and a date to book.
    Else none: a run never joins a past class under another name. Only a run a class page may show
    is matched, so a private or unpublished run never joins.
    """
    offering_model = apps.get_model("classes", "ClassOffering")
    record_model = apps.get_model("classes", "ClassRecord")
    run = offering_model._base_manager.get(pk=run_id)
    if run.status not in _SHOWN_STATUSES or run.is_private:
        return None
    own = signature(run.category_id, _instructor_ids(apps, [run_id])[run_id], run.description)
    if own is None:
        return None
    titles = dict(record_model._base_manager.exclude(pk=run.class_record_id).values_list("pk", "title"))
    others = class_signatures(apps, category_id=run.category_id, record_ids=set(titles))
    named = _same_name(others, titles, own, run.title)
    if named:
        return min(named)
    live = classes_with_date_to_book(apps, now)
    return min((record_id for record_id, sig in others.items() if sig == own and record_id in live), default=None)


@dataclass
class FoldResult:
    """What one fold did, for the migration's log and the specs."""

    survivor_id: int
    folded_slugs: list[str] = field(default_factory=list)
    runs_moved: int = 0
    eventbrite_marked: int = 0
    posts_repointed: int = 0
    posts_taken_down: int = 0
    posts_unlinked: int = 0


def fold(apps: Apps, survivor_id: int, folded_ids: Iterable[int], now: datetime) -> FoldResult:
    """Fold the classes ``folded_ids`` into class ``survivor_id``: one class with every run.

    Each folded class's runs move under the survivor and take its title and ``grouping_key``, so the
    catalog shows one card; a retitled run already listed on Eventbrite is queued to send the name.
    Each folded class leaves a ``FoldedClass`` row: its old address 301s to the survivor, and its runs'
    titles are kept for the migration's reverse. Its class posts move to the survivor, or come off the
    calendar softly when the survivor already has that post. Then the survivor takes the newest folded
    Search title, Search description and square photo where its own is blank. A class with a date to
    book folding in brings a past, Retired or No longer offered survivor back (Scheduled, the mark
    cleared, as publishing a new run does); otherwise it takes the best state of the group. The
    emptied classes are deleted. Runs are only moved, never deleted, and no row outside the class,
    its runs and its posts is written.
    """
    record_model = apps.get_model("classes", "ClassRecord")
    survivor = record_model._base_manager.get(pk=survivor_id)
    folded = list(record_model._base_manager.filter(pk__in=list(folded_ids)).exclude(pk=survivor_id).order_by("pk"))
    result = FoldResult(survivor_id=survivor_id)
    banner_before = _banner_file(apps, survivor_id)
    live = classes_with_date_to_book(apps, now)
    for record in folded:
        _move_runs(apps, record, survivor, now, result)
        _move_posts(apps, record, survivor, now, result)
        result.folded_slugs.append(record.slug)
    updates = _survivor_updates(survivor, folded, live)
    if (
        survivor.square_crop_size
        and survivor.square_photo_id is None
        and _banner_file(apps, survivor_id) != banner_before
    ):
        # A square cut from the banner fits the newest run's banner; a newer run with another photo moved in.
        updates.update(square_crop_x=None, square_crop_y=None, square_crop_size=None)
    if updates.get("state", survivor.state) != survivor.state:
        updates["state_changed_at"] = now
    if updates:
        record_model._base_manager.filter(pk=survivor_id).update(**updates)
    record_model._base_manager.filter(pk__in=[record.pk for record in folded]).delete()
    return result


def _banner_file(apps: Apps, record_id: int) -> str | None:
    """The banner a class's banner square is cut from: its newest run with a photo's file name."""
    offering_model = apps.get_model("classes", "ClassOffering")
    runs = offering_model._base_manager.filter(class_record_id=record_id).exclude(image="")
    return runs.order_by("-pk").values_list("image", flat=True).first()


def _move_runs(apps: Apps, record: Any, survivor: Any, now: datetime, result: FoldResult) -> None:
    """Move ``record``'s runs under ``survivor`` with its title, and keep where they came from."""
    from core.integrations.eventbrite import EventbriteSync

    offering_model = apps.get_model("classes", "ClassOffering")
    folded_model = apps.get_model("classes", "FoldedClass")
    runs = offering_model._base_manager.filter(class_record_id=record.pk)
    key = (
        offering_model._base_manager.filter(class_record_id=survivor.pk)
        .order_by("-pk")
        .values_list("grouping_key", flat=True)
        .first()
    )
    before = {
        str(pk): {"title": title, "grouping_key": grouping_key}
        for pk, title, grouping_key in runs.values_list("pk", "title", "grouping_key")
    }
    # As ClassOfferingQuerySet.mark_eventbrite_edit_saved: a listed run whose name changes sends it next tick.
    result.eventbrite_marked += (
        runs.exclude(title=survivor.title)
        .filter(eventbrite_sync_state="listed")
        .exclude(eventbrite_rules_agreed_at__isnull=True)
        .update(eventbrite_sync_state="pending", eventbrite_sync_error=EventbriteSync.EDIT_SAVED)
    )
    result.runs_moved += runs.update(class_record_id=survivor.pk, title=survivor.title, grouping_key=key or "")
    folded_model._base_manager.filter(into_id=record.pk).update(into_id=survivor.pk)
    folded_model._base_manager.create(
        slug=record.slug, into_id=survivor.pk, title=record.title, state=record.state, runs=before, folded_at=now
    )


def _move_posts(apps: Apps, record: Any, survivor: Any, now: datetime, result: FoldResult) -> None:
    """Move ``record``'s live class posts to ``survivor``; one the survivor already has for that period is
    taken down softly when it has not gone out, or else left unlinked, as deleting its class would."""
    submission_model = apps.get_model("social", "Submission")
    posts = submission_model._base_manager.filter(class_record_id=record.pk, deleted_at__isnull=True)
    ranked = sorted(posts, key=lambda post: (_POST_RANK.get(post.status, 9), post.pk))
    for post in ranked:
        held = (
            post.plan_key
            and submission_model._base_manager.filter(
                class_record_id=survivor.pk, plan_key=post.plan_key, deleted_at__isnull=True
            ).exists()
        )
        row = submission_model._base_manager.filter(pk=post.pk)
        if not held:
            row.update(class_record_id=survivor.pk)
            result.posts_repointed += 1
        elif post.status in _REMOVABLE_POST_STATUSES and post.publish_status != "publishing":
            row.update(deleted_at=now)
            result.posts_taken_down += 1
        else:
            row.update(class_record_id=None)
            result.posts_unlinked += 1


def _survivor_updates(survivor: Any, folded: list[Any], live: set[int]) -> dict[str, Any]:
    """What the survivor takes from the classes folded into it (``live``: those with a date to book);
    only what changes."""
    updates: dict[str, Any] = {}
    newest_first = sorted(folded, key=lambda record: record.pk, reverse=True)
    for name in ("search_title", "search_description"):
        if not getattr(survivor, name).strip():
            value = next((getattr(r, name) for r in newest_first if getattr(r, name).strip()), "")
            if value:
                updates[name] = value
    if not survivor.square_crop_size:
        square = next((r for r in newest_first if r.square_photo_id is not None and r.square_crop_size), None)
        if square is not None:
            updates.update(
                square_photo_id=square.square_photo_id,
                square_crop_x=square.square_crop_x,
                square_crop_y=square.square_crop_y,
                square_crop_size=square.square_crop_size,
            )
    offered = any(not r.no_longer_offered and r.pk in live for r in folded)
    no_longer_offered = survivor.no_longer_offered and not offered
    if survivor.no_longer_offered and not no_longer_offered:
        updates.update(no_longer_offered=False, no_longer_offered_at=None, no_longer_offered_by_id=None)
    states = [survivor.state, *(r.state for r in folded if not r.no_longer_offered)]
    if offered:
        states.append("scheduled")
    state = "retired" if no_longer_offered else min(states, key=_STATE_ORDER.index)
    if state != survivor.state:
        updates["state"] = state
    return updates


def fold_every_group(apps: Apps, now: datetime) -> list[FoldResult]:
    """Make every fold :func:`duplicate_groups` finds; safe to run again (it then folds nothing)."""
    return [fold(apps, group[0], group[1:], now) for group in duplicate_groups(apps, now)]


def unfold_every_class(apps: Apps) -> int:
    """Undo every fold its ``FoldedClass`` rows record, newest first; returns how many classes came back.

    Each comes back at its old address with its old title and state, and gets back those of its runs
    still in the class it was folded into, with their old titles; one with none of them left is not
    made. Search text and the square photo a survivor took stay with the survivor, posts taken down
    stay down (each can be restored by hand), and the daily state refresh settles each class's state.
    """
    record_model = apps.get_model("classes", "ClassRecord")
    offering_model = apps.get_model("classes", "ClassOffering")
    folded_model = apps.get_model("classes", "FoldedClass")
    restored = 0
    for row in folded_model._base_manager.select_related("into").order_by("-pk"):
        record = record_model._base_manager.create(
            slug=row.slug, title=row.title, category_id=row.into.category_id, state=row.state
        )
        moved = 0
        for pk, before in row.runs.items():
            moved += offering_model._base_manager.filter(pk=int(pk), class_record_id=row.into_id).update(
                class_record_id=record.pk, title=before["title"], grouping_key=before["grouping_key"]
            )
        row.delete()
        if moved:
            restored += 1
        else:
            record.delete()
    return restored
