"""The portal activity log on Discord (#1330): one line per happening, in a leadership only channel.

The one seam is :meth:`core.models.SiteActivity.log`: a row whose kind is in
:data:`core.models.ACTIVITY_LOG_KINDS` queues :func:`post_activity` once its transaction
commits. The task posts the row's Activity Feed wording (:attr:`SiteActivity.line`), who did
it, and an absolute link to the thing in the portal, to Site Settings' Activity log webhook.
Through the durable queue, never inline: a slow or failing Discord never reaches the page or
job that wrote the row (#845). Blank webhook or staging posts nothing. A post Discord certainly
did not take (no connection, a 429, a 502 or a 503) is retried a few times with backoff; one it
may have stored (a read timeout, any other 5xx) counts as done, so a line never posts twice.

A class line names its run's date, and a burst folds (#1379): a line of a :data:`FOLD_KINDS`
kind about a run of the same class, by the same person, at most :data:`FOLD_WINDOW` after the
first such line, edits that first message to list every date instead of posting a new one.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from django.db import transaction
from django.db.models import Min, Q
from django.tasks import task
from django.utils import timezone

from core.events.discord import PostOutcome, edit_text, escape_discord_markdown, post_text, send_text
from core.tasks import enqueue_at_on_commit
from core.urls_util import member_absolute_url

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from classes.models import ClassOffering
    from core.models import SiteActivity

logger = logging.getLogger(__name__)

#: Between the parts of a line: what happened, who, and the link.
SEPARATOR = " · "

#: The row's payload key that records its line was handed to Discord, so a second run posts nothing.
POSTED_KEY = "activity_log_posted"

#: The row's payload key that keeps it off Discord (it stays in the feed): a class's publish that
#: its approval already posted, or a run split from a published class.
OFF_LOG_KEY = "activity_log_off"

#: How long each retry waits, in order; one retry per entry, so a line is tried at most four times.
RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=25))
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1

#: The row's payload key holding the Discord message id of a class line, so a later line can fold into it.
MESSAGE_ID_KEY = "activity_log_message_id"

#: The row's payload key naming the row whose message it was folded into: it posted nothing of its own.
FOLDED_INTO_KEY = "activity_log_folded_into"

#: How long after a class line a sibling line still folds into it, counted from the first line.
FOLD_WINDOW = timedelta(minutes=30)

#: The kinds whose lines name a run's date and fold. Registrations stay one line per seat.
FOLD_KINDS = frozenset({"class_submitted", "class_approved", "class_published", "class_cancelled"})

#: How many dates a folded line lists before it ends "+N more".
MAX_LISTED_DATES = 6

# The brackets and parentheses of a masked link, ``[text](url)``: escaped in member text so a
# class titled "[Pay here](https://...)" shows as typed, never as a link.
_LINK_CHARS_RE = re.compile(r"([\[\]()])")


def escape_line_text(text: str) -> str:
    """``text`` as Discord should show it, as typed: no bold, code or masked link from a member's words."""
    return _LINK_CHARS_RE.sub(r"\\\1", escape_discord_markdown(text))


def activity_link(activity: SiteActivity) -> str:
    """The absolute portal link for the row's target, or "" when it has none.

    A target says where it lives with ``activity_url`` (a path or an absolute URL), as it
    words its own line with ``describe_activity``.
    """
    activity_url = getattr(activity.target, "activity_url", None)
    if activity_url is None:
        return ""
    return member_absolute_url(activity_url)


def activity_name(activity: SiteActivity) -> str:
    """Who the line names: never a legal name and never an email address.

    An actor with a member row by their preferred name only (:attr:`Member.activity_log_name`,
    ``Member #<id>`` without one), an account with none as ``User #<id>``. With no actor, the
    target's ``activity_log_name`` (a registrant, a tour's visitor), else "": the line then names
    nobody, never "System" or "Not recorded", which tell leadership nothing. A job's doing
    (:attr:`SiteActivity.is_automatic`, a tour request lapsing) names nobody either: the target's
    person did not do it.
    """
    actor = activity.actor
    if actor is not None:
        member = getattr(actor, "member", None)
        return member.activity_log_name if member is not None else f"User #{actor.pk}"
    if activity.is_automatic:
        return ""
    if name := getattr(activity.target, "activity_log_name", ""):
        return str(name)
    return ""


def activity_headline(activity: SiteActivity) -> str:
    """The row's headline for Discord: the target's ``describe_activity_log`` when it names a member, else the feed's."""
    describe = getattr(activity.target, "describe_activity_log", None)
    return describe(activity).headline if describe is not None else activity.line.headline


def class_run(activity: SiteActivity) -> ClassOffering | None:
    """The run a class line is about, or None when the row is not a :data:`FOLD_KINDS` row on a run."""
    from classes.models import ClassOffering

    if activity.kind not in FOLD_KINDS:
        return None
    target = activity.target
    return target if isinstance(target, ClassOffering) else None


def date_label(moment: datetime) -> str:
    """``moment`` as a line names a date: "Dec 19" in Pacific, "Jan 2 2027" outside the current year."""
    local = timezone.localtime(moment)
    label = f"{local:%b} {local.day}"
    return label if local.year == timezone.localdate().year else f"{label} {local.year}"


def run_dates(run_ids: Sequence[int]) -> str:
    """Each run's first session date, in date order, for a class line: "Dec 19, Jan 2 2027".

    One grouped query. A run with no session yet reads "no date", after the dated ones. Past
    :data:`MAX_LISTED_DATES` the list ends "+N more", so a line stays far inside Discord's limit.
    """
    from classes.models import ClassSession

    firsts = dict(
        ClassSession.objects.filter(class_offering_id__in=run_ids)
        .values("class_offering_id")
        .annotate(first=Min("starts_at"))
        .order_by()
        .values_list("class_offering_id", "first")
    )
    dated = sorted(firsts[pk] for pk in set(run_ids) if pk in firsts)
    labels = [date_label(moment) for moment in dated] + ["no date"] * len(set(run_ids) - firsts.keys())
    if len(labels) > MAX_LISTED_DATES:
        labels = [*labels[:MAX_LISTED_DATES], f"+{len(labels) - MAX_LISTED_DATES} more"]
    return ", ".join(labels)


def activity_message(activity: SiteActivity, runs: Sequence[int] = ()) -> str:
    """The one Discord line for ``activity``: its headline, who acted, and a masked "Link" to its page.

    The feed's wording, with every member named by preferred name only (:func:`activity_headline`,
    :func:`activity_name`). A class line names its run's date after the headline, or the dates of
    ``runs`` when lines were folded into it (:func:`run_dates`).

    A line with nobody to name (a job's doing) is its headline and link alone.

    The headline and the name are escaped (:func:`escape_line_text`), so a member's words show as
    typed; the URL shows as the word Link, and sits in ``<>`` inside it so Discord shows no preview card.
    """
    headline = escape_line_text(activity_headline(activity))
    run = class_run(activity)
    if run is not None:
        headline = f"{headline} ({run_dates(runs or [run.pk])})"
    parts = [headline]
    if name := activity_name(activity):
        parts.append(escape_line_text(name))
    link = activity_link(activity)
    if link:
        parts.append(f"[Link](<{link}>)")
    return SEPARATOR.join(parts)


def _sibling_runs(run_id: int) -> QuerySet[ClassOffering, Any]:
    """The pks of every run of the class run ``run_id`` belongs to, itself included, as a subquery."""
    from classes.models import ClassOffering

    return ClassOffering.objects.filter(class_record__runs__pk=run_id).values("pk")


def line_runs(head: SiteActivity) -> list[int]:
    """The runs a class line names: its own, every line folded into it, and the runs its action split off.

    An approval or publish that splits a class into runs (#1341) keeps each run's publish row off
    Discord; those rows, by the same person on runs of the same class within :data:`FOLD_WINDOW`
    of the line, are its dates too.
    """
    from core.models import SiteActivity

    rows = Q(pk=head.pk) | Q(**{f"payload__{FOLDED_INTO_KEY}": head.pk})
    if head.kind in (SiteActivity.Kind.CLASS_APPROVED, SiteActivity.Kind.CLASS_PUBLISHED):
        rows |= Q(
            kind=SiteActivity.Kind.CLASS_PUBLISHED,
            payload__has_key=OFF_LOG_KEY,
            actor_id=head.actor_id,
            target_ct_id=head.target_ct_id,
            target_id__in=_sibling_runs(cast("int", head.target_id)),
            created_at__gte=head.created_at,
            created_at__lte=head.created_at + FOLD_WINDOW,
        )
    return cast("list[int]", list(SiteActivity.objects.filter(rows).values_list("target_id", flat=True)))


def fold_head(activity: SiteActivity, run: ClassOffering) -> SiteActivity | None:
    """The first line ``activity`` folds into, locked for the edit, or None when it posts its own.

    That is the earliest posted line (one holding :data:`MESSAGE_ID_KEY`) of the same kind, by the
    same person, about a run of the same class, at most :data:`FOLD_WINDOW` before ``activity``.
    A row with no person never folds: the line would have nobody to group by.
    """
    from core.models import SiteActivity

    if activity.actor_id is None:
        return None
    return (
        SiteActivity.objects.select_for_update()
        .filter(
            kind=activity.kind,
            actor_id=activity.actor_id,
            target_ct_id=activity.target_ct_id,
            target_id__in=_sibling_runs(run.pk),
            created_at__gte=activity.created_at - FOLD_WINDOW,
            created_at__lte=activity.created_at,
            payload__has_key=MESSAGE_ID_KEY,
        )
        .exclude(pk=activity.pk)
        .order_by("created_at", "pk")
        .first()
    )


@task
def post_activity(activity_id: int, attempt: int = 1) -> None:
    """Post one activity row's line to the Activity log webhook; blank posts nothing.

    Safe to run twice: the row is claimed first by a conditional update that marks its payload
    (:data:`POSTED_KEY`), and only the run that claimed it posts. When Discord could not take it
    for now (:attr:`PostOutcome.RETRY`) the claim is released and the line queued again after
    :data:`RETRY_DELAYS`; past :data:`MAX_ATTEMPTS`, or on a refusal no retry would change, it
    logs an error and stops. When Discord may have stored it (:attr:`PostOutcome.UNSURE`) the
    claim stays and nothing retries, since a second post could double the line; the poster
    logs that at warning. A row deleted before the worker reached it posts nothing. Never
    raises: Discord's answers are outcomes, not errors.

    A class line (:func:`class_run`) posts with ``?wait=true`` and keeps its message id; a later
    one that :func:`fold_head` matches edits that message to list every folded date and posts
    nothing of its own. An edit is retried on the same terms as a post (a PATCH sets the whole
    text, so a retry cannot double it); any other failed edit is logged and posts nothing more.

    Args:
        activity_id: The :class:`~core.models.SiteActivity` row.
        attempt: Which try this is, from 1.
    """
    from core.models import SiteActivity, SiteConfiguration

    webhook = SiteConfiguration.load().discord_activity_webhook_url.strip()
    if not webhook:
        return
    activity = SiteActivity.objects.select_related("actor__member", "target_ct").filter(pk=activity_id).first()
    if activity is None:
        return
    unclaimed = SiteActivity.objects.filter(pk=activity.pk).exclude(payload__has_key=POSTED_KEY)
    if not unclaimed.update(payload={**activity.payload, POSTED_KEY: True}):
        return
    run = class_run(activity)
    if run is None:
        _settle(activity, post_text(webhook, activity_message(activity)), attempt)
        return
    with transaction.atomic():
        head = fold_head(activity, run)
        if head is None:
            sent = send_text(webhook, activity_message(activity, runs=line_runs(activity)))
            if sent.message_id:
                payload = {**activity.payload, POSTED_KEY: True, MESSAGE_ID_KEY: sent.message_id}
                SiteActivity.objects.filter(pk=activity.pk).update(payload=payload)
            _settle(activity, sent.outcome, attempt)
            return
        folded = {**activity.payload, POSTED_KEY: True, FOLDED_INTO_KEY: head.pk}
        SiteActivity.objects.filter(pk=activity.pk).update(payload=folded)
        message = activity_message(head, runs=line_runs(head))
        _settle(activity, edit_text(webhook, head.payload[MESSAGE_ID_KEY], message), attempt)


def _settle(activity: SiteActivity, outcome: PostOutcome, attempt: int) -> None:
    """Act on Discord's answer to a claimed row's post or edit: queue a retry, log a refusal, or stop.

    A retry releases the claim (and any fold) by putting the row's payload back as it was.
    """
    from core.models import SiteActivity

    if outcome is PostOutcome.RETRY and attempt < MAX_ATTEMPTS:
        SiteActivity.objects.filter(pk=activity.pk).update(payload=activity.payload)
        enqueue_at_on_commit(post_activity, timezone.now() + RETRY_DELAYS[attempt - 1], activity.pk, attempt + 1)
        return
    if outcome in (PostOutcome.RETRY, PostOutcome.REFUSED):
        logger.error(
            "Activity log gave up on activity %s (%s) after %s attempt(s): Discord answered %s.",
            activity.pk,
            activity.kind,
            attempt,
            outcome,
        )
