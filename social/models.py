"""The Social Media tab's content library (#1457).

A :class:`Submission` is one thing a member wants posted: the files and the copy that go
with them. Its :class:`Asset` rows are the files, in carousel order, each uploaded by the
browser straight to the private social bucket (:mod:`social.uploads`), so a large video never
passes through the web process. This is the bronze layer of the tab: raw material as it
arrived. The team's side (#1457, part 3) moves a submission through its status: the Inbox,
then Scheduled for a day on the Content Calendar, then Posted, once it is on Instagram (shared by
hand, or published by the portal itself at its day and time, #1545), when it joins the Archive. Declined is the soft no: kept, and reversible.
Each move is a method here that checks the status it starts from (:class:`SubmissionStatusError`).
"""

from __future__ import annotations

import calendar
import datetime
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from django.db import models, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from social import instagram_limits, schedule

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from social.schedule import PostPlan
    from membership.models import Member

#: How long a run of the publishing job holds a post it claimed before another run may take it over
#: (``social.autopost``). Each step it finishes renews the hold.
PUBLISH_LEASE = datetime.timedelta(minutes=10)

#: The hosts a live Instagram post's link may be on.
INSTAGRAM_HOSTS = frozenset({"instagram.com", "www.instagram.com"})


class SubmissionStatusError(ValueError):
    """A move the submission's status does not allow, such as posting one still in the Inbox.

    Usually two people acting on the same post at once; the message says what happened, for the team.
    """


class DayFullError(SubmissionStatusError):
    """A post put on a day that already holds ``schedule.MAX_POSTS_PER_DAY`` posts."""


class NotYourSubmissionError(PermissionError):
    """A member tried to edit a submission someone else sent in."""


class FileOrderError(ValueError):
    """A proposed carousel order naming a file the submission does not have, or a file twice."""


class ChangeRequestStatusError(ValueError):
    """A decision on a change request that is no longer pending (someone else already decided it)."""


class BoostError(ValueError):
    """A boost schedule with one day and not the other, or ending before it starts."""


class LostPublishClaim(RuntimeError):
    """Another run of the publishing job holds the post now, or it left the calendar: stop touching it."""


class InstagramUrlError(ValueError):
    """Mark as posted was given a link that is not a post on Instagram."""


def check_instagram_url(url: str) -> str:
    """The link to a live Instagram post, trimmed.

    Raises:
        InstagramUrlError: Not an http(s) link on instagram.com with a path to a post.
    """
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or parts.hostname not in INSTAGRAM_HOSTS or parts.path in {"", "/"}:
        raise InstagramUrlError("Paste the link to the post on Instagram, starting https://www.instagram.com/.")
    return url


@dataclass(frozen=True)
class FileSpec:
    """One file a member is about to upload, as the browser describes it before sending it."""

    name: str
    content_type: str
    size_bytes: int
    #: A video's length, read by the browser; ``None`` for a photo.
    duration_seconds: float | None = None


class SubmissionQuerySet(models.QuerySet["Submission"]):
    """Filters for the team's tabs."""

    def complete(self) -> SubmissionQuerySet:
        """Submissions whose every file arrived; one whose upload was abandoned is never shown to the team."""
        missing = Asset.objects.filter(submission=OuterRef("pk"), uploaded_at__isnull=True)
        return self.exclude(Exists(missing))

    def for_cards(self) -> SubmissionQuerySet:
        """With what a preview card reads: who sent and posted it, its files in carousel order, and
        ``has_pending_change`` and ``has_pending_delete`` for the team's Change and Delete Requested badges."""
        pending = SubmissionChange.objects.filter(submission=OuterRef("pk"), status=SubmissionChange.Status.PENDING)
        return (
            self.select_related("submitted_by", "posted_by")
            .prefetch_related("assets")
            .annotate(has_pending_change=Exists(pending), has_pending_delete=Exists(pending.filter(asks_delete=True)))
        )

    def with_pending_change(self) -> SubmissionQuerySet:
        """Posts a submitter asked to change, waiting for a manager, oldest request first."""
        return self.filter(changes__status=SubmissionChange.Status.PENDING).order_by("changes__created_at")

    def inbox(self) -> SubmissionQuerySet:
        """The Inbox: complete submissions waiting for the team, newest first."""
        return self.complete().filter(status=Submission.Status.INBOX).order_by("-created_at")

    def declined(self) -> SubmissionQuerySet:
        """Declined submissions, newest first."""
        return self.complete().filter(status=Submission.Status.DECLINED).order_by("-created_at")

    def on_calendar(self) -> SubmissionQuerySet:
        """What the Content Calendar shows: scheduled posts and posted ones, on the day they were set for."""
        return self.complete().filter(status__in=(Submission.Status.SCHEDULED, Submission.Status.POSTED))

    def on_calendar_between(self, first: datetime.date, last: datetime.date) -> SubmissionQuerySet:
        """Calendar posts set for ``first`` to ``last``, both included, in day order."""
        return (
            self.on_calendar()
            .filter(scheduled_for__gte=first, scheduled_for__lte=last)
            .order_by("scheduled_for", "created_at")
        )

    def awaiting_publish(self, today: datetime.date) -> SubmissionQuerySet:
        """Scheduled posts on or before ``today`` the publishing job may still act on: never tried, or
        mid publish. A failed or missed one waits for someone to move it (#1545). One whose slides did not
        redraw (``render_error``, #1551) is never started, since its files are stale; a publish already under
        way finishes, so a post Meta has half made is never left behind."""
        return (
            self.complete()
            .filter(status=Submission.Status.SCHEDULED, scheduled_for__lte=today)
            .filter(
                models.Q(publish_status=Submission.PublishStatus.PUBLISHING)
                | models.Q(publish_status=Submission.PublishStatus.NONE, render_error="")
            )
            .prefetch_related("assets")
            .order_by("scheduled_for", "created_at")
        )

    def posted(self) -> SubmissionQuerySet:
        """The Archive: everything posted, newest first."""
        return self.filter(status=Submission.Status.POSTED).order_by("-posted_at")

    def boost_spend_in_month(self, year: int, month: int) -> int:
        """The cents the calendar's boosts spend in ``year``/``month``, every kind of post counted.

        Each boost's budget is spread evenly over its days (``social.schedule.boost_spend_in_month``).
        """
        first = datetime.date(year, month, 1)
        last = datetime.date(year, month, calendar.monthrange(year, month)[1])
        boosts = (
            self.on_calendar()
            .filter(boost_budget_cents__isnull=False, boost_starts_on__lte=last, boost_ends_on__gte=first)
            .values_list("boost_budget_cents", "boost_starts_on", "boost_ends_on")
        )
        # The filter above leaves no blank budget or day, which the stubs can't see.
        return schedule.boost_spend_in_month(
            cast("Iterable[tuple[int, datetime.date, datetime.date]]", boosts), year, month
        )


class SubmissionManager(models.Manager.from_queryset(SubmissionQuerySet)):  # type: ignore[misc]
    """Submissions not deleted, with :class:`SubmissionQuerySet`'s filters. ``all_objects`` includes the deleted ones."""

    def get_queryset(self) -> SubmissionQuerySet:  # type: ignore[override]
        queryset = super().get_queryset().filter(deleted_at__isnull=True)
        return cast("SubmissionQuerySet", queryset)


def _same_words(caption: str, other: str) -> bool:
    """Whether two captions differ only in line endings: a browser sends a caption back with its own."""
    return caption.splitlines() == other.splitlines()


class Submission(models.Model):
    """One thing a member sent in to be posted: files plus the copy for them."""

    class PlanKind(models.TextChoices):
        """Which posting rule in ``social.schedule`` dates and boosts a post; blank is none."""

        NONE = "", "None"
        SINGLE = "single", "Single class"
        CATALOG = "catalog", "Monthly catalog"

    class Status(models.TextChoices):
        INBOX = "inbox", "Inbox"
        SCHEDULED = "scheduled", "Scheduled"
        POSTED = "posted", "Posted"
        DECLINED = "declined", "Declined"

    class PublishStatus(models.TextChoices):
        """Where the portal's own publishing of a scheduled post stands (#1545); blank is not tried yet."""

        NONE = "", "Not tried"
        PUBLISHING = "publishing", "Publishing"
        PUBLISHED = "published", "Published by the portal"
        FAILED = "failed", "Failed"
        MISSED = "missed", "Missed"

    submitted_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        related_name="social_submissions",
        help_text="The member who sent it in. Kept null if they are deleted, so the content survives.",
    )
    caption = models.TextField(blank=True, help_text="The post copy, as the member wrote it.")
    caption_edited = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Someone changed the caption by hand (#1866), so a refresh of an automatic post leaves it alone.",
    )
    instagram_handles = models.JSONField(
        default=list,
        blank=True,
        help_text="Instagram handles to tag, without the @.",
    )
    class_offering = models.ForeignKey(
        "classes.ClassOffering",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="social_submissions",
        help_text="The class this content is about, if any.",
    )
    guild = models.ForeignKey(
        "membership.Guild",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="social_submissions",
        help_text="The guild this content is about, if any.",
    )
    status = models.CharField(
        max_length=10,
        choices=Status.choices,
        default=Status.INBOX,
        help_text=(
            "Inbox: waiting for the team. Scheduled: on the Content Calendar. Posted: shared to Instagram, "
            "in the Archive. Declined: not used, kept."
        ),
    )
    scheduled_for = models.DateField(
        null=True,
        blank=True,
        help_text="The day it is meant to go out. Set while Scheduled, and kept once Posted.",
    )
    posted_at = models.DateTimeField(null=True, blank=True, help_text="When it was marked posted.")
    posted_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="social_posts",
        help_text="Who marked it posted. Kept null if they are deleted, so the archive survives.",
    )
    instagram_url = models.URLField(blank=True, help_text="The link to the live post on Instagram.")
    # Boosting is the managers' alone: no member-facing page ever shows these (#1457, part 3).
    boost_budget_cents = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="What the team plans to spend boosting the post, in cents. Blank: not boosted.",
    )
    boost_starts_on = models.DateField(
        null=True, blank=True, help_text="The boost's first day. Set together with its last day, or neither."
    )
    boost_ends_on = models.DateField(
        null=True, blank=True, help_text="The boost's last day, on or after its first. Set together, or neither."
    )
    post_at = models.TimeField(
        null=True,
        blank=True,
        help_text="The time to post on its day, Pacific. Blank: the recommended time for that weekday (social.schedule).",
    )
    # What a post is for, so moving it re-plans its boost by social.schedule's rules. Blank for a member's own post.
    plan_kind = models.CharField(
        max_length=10,
        choices=PlanKind.choices,
        default=PlanKind.NONE,
        blank=True,
        help_text="Which posting rule dates and boosts this post. Blank: none, the team sets it by hand.",
    )
    plan_first_starts_on = models.DateField(
        null=True, blank=True, help_text="A single-class post's first run, for its rule."
    )
    plan_last_starts_on = models.DateField(
        null=True, blank=True, help_text="A single-class post's last run, for its rule."
    )
    plan_month = models.DateField(null=True, blank=True, help_text="A catalog post's month (its 1st), for its rule.")
    # Which of a class's posts this is (#1551): the class, and the period of its cadence. One live post a key,
    # declined ones included, so refiling never makes a second copy.
    class_record = models.ForeignKey(
        "classes.ClassRecord",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="social_posts",
        help_text="The class an automatic class post belongs to, across its runs. Blank for any other post.",
    )
    plan_key = models.CharField(
        max_length=40,
        blank=True,
        default="",
        db_default="",
        help_text=(
            "Which of its class's posts this is: month:YYYY-MM for a series, every14:YYYY-MM-DD (its post day) "
            "for a class repeated on single days. Blank for any other post."
        ),
    )
    plan_post_on = models.DateField(
        null=True,
        blank=True,
        help_text="The day a repeated single-day class's post is planned for, 14 days after the one before it.",
    )
    plan_registration_closes_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When sign-ups close: a single-class post's last run, or a catalog's last class worth boosting. "
            "The boost stops then. Blank is no cutoff."
        ),
    )
    # The portal publishing a scheduled post to Instagram by itself (#1545, social.autopost).
    publish_status = models.CharField(
        max_length=10,
        choices=PublishStatus.choices,
        default=PublishStatus.NONE,
        db_default=PublishStatus.NONE,
        blank=True,
        help_text=(
            "The portal's own publishing: blank not tried yet, publishing under way, published by the portal, "
            "failed (Meta's reason in publish_error) or missed (its time passed over 2 hours before the job saw it)."
        ),
    )
    publish_error = models.TextField(
        blank=True, default="", db_default="", help_text="Meta's reason the last publish failed, as Meta gave it."
    )
    publish_claimed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a run of the publishing job last claimed or renewed its hold on this post.",
    )
    ig_child_ids = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        help_text="Instagram's container ids for a carousel's files, in order, so a rerun reuses them.",
    )
    ig_container_id = models.CharField(
        max_length=40,
        blank=True,
        default="",
        db_default="",
        help_text="Instagram's container id for the whole post, so a rerun resumes it rather than posting again.",
    )
    ig_media_id = models.CharField(
        max_length=40, blank=True, default="", db_default="", help_text="The live post's Instagram media id."
    )
    # A drawing the portal refused to make (#1551): the catalog cover when a class name cannot fit its line.
    render_error = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text=(
            "Why the portal could not draw this post's slides, for the team. Blank when they drew. "
            "A post with one can't be scheduled until a redraw clears it."
        ),
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When it was submitted.")
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Set when deleted. Deleted submissions are hidden but kept, so a delete can be undone.",
    )
    deleted_by_submitter = models.BooleanField(
        default=False,
        db_default=False,
        help_text=(
            "The member it belongs to deleted it (#1841), so the portal never files that class post again. "
            "Off when the portal took it down itself: that one comes back with its class."
        ),
    )
    deleted_run_ids = models.JSONField(
        default=list,
        db_default=[],
        blank=True,
        help_text=(
            "For a class post its member deleted or asked to delete: the class runs only it stood for, so it is "
            "known again when their dates move (social.class_posts.runs_only_in)."
        ),
    )

    objects = SubmissionManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["status", "-created_at"],
                condition=models.Q(deleted_at__isnull=True),
                name="social_sub_live_status",
            ),
        ]
        constraints = [
            # One live post per class and period, declined ones included: refiling never makes a second copy
            # (#1551 AC4). Soft-deleted posts drop out, so a class that comes back can be filed again.
            models.UniqueConstraint(
                fields=["class_record", "plan_key"],
                condition=models.Q(deleted_at__isnull=True) & ~models.Q(plan_key=""),
                name="social_sub_class_key",
            ),
        ]

    def __str__(self) -> str:
        who = self.submitted_by.display_name if self.submitted_by else "a former member"
        return f"Submission {self.pk} from {who}"

    @property
    def post_key(self) -> str:
        """Which of its class's posts this is: ``plan_key``, or for a class post filed before keys (#1551) the
        month it was filed under. ``""`` for any other post."""
        if self.plan_key:
            return self.plan_key
        if self.plan_kind == Submission.PlanKind.SINGLE and self.plan_month is not None:
            return f"month:{self.plan_month:%Y-%m}"
        return ""

    @classmethod
    def start(
        cls,
        *,
        member: Member,
        caption: str,
        instagram_handles: list[str],
        files: list[FileSpec],
    ) -> Submission:
        """Record a submission and its files before the browser uploads them.

        Every limit is checked before anything is written, so a refused submission leaves no rows.

        Raises:
            InstagramLimitError: Something Instagram would refuse; the message is for the member.
        """
        instagram_limits.check_file_count(len(files))
        instagram_limits.check_caption(caption, instagram_handles)
        kinds = [Asset.kind_for(spec) for spec in files]
        with transaction.atomic():
            submission = cls.objects.create(submitted_by=member, caption=caption, instagram_handles=instagram_handles)
            Asset.objects.bulk_create(
                Asset.for_spec(submission, position, spec, kind)
                for position, (spec, kind) in enumerate(zip(files, kinds, strict=True))
            )
        return submission

    def delete_softly(self, *, by_submitter: bool = False) -> None:
        """Hide the submission and keep it, so a delete can be undone.

        Args:
            by_submitter: The member it belongs to asked for this, so a class post is never filed again
                (``social.class_posts.file_post``). The portal's own take downs leave it off.
        """
        if by_submitter:
            self.remember_runs()
        self.deleted_at = timezone.now()
        self.deleted_by_submitter = by_submitter
        self.save(update_fields=["deleted_at", "deleted_by_submitter"])

    def remember_runs(self) -> None:
        """Add the class runs only this post stands for to ``deleted_run_ids``. Done when a delete is asked for
        and again when it happens, so a date that moved while the ask waited is still known."""
        from social.class_posts import runs_only_in

        self.deleted_run_ids = sorted({*self.deleted_run_ids, *runs_only_in(self)})
        self.save(update_fields=["deleted_run_ids"])

    def restore(self) -> None:
        """Undo :meth:`delete_softly`."""
        self.deleted_at = None
        self.deleted_by_submitter = False
        self.deleted_run_ids = []
        self.save(update_fields=["deleted_at", "deleted_by_submitter", "deleted_run_ids"])

    # -- The team's moves (#1457, part 3). Each locks the row and checks the status it starts from,
    # so two people pressing at once cannot, say, schedule a post the other just declined.

    def schedule(self, day: datetime.date, *, by: Member) -> None:
        """Put an Inbox submission on the Content Calendar for ``day``, and record it in the activity feed.

        Raises:
            SubmissionStatusError: It is not in the Inbox, its slides did not draw (``render_error``), or it is a
                class post whose caption does not name each instructor's @handle.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.INBOX, "scheduled")
            if Submission.objects.filter(pk=self.pk).values_list("render_error", flat=True).get():
                raise SubmissionStatusError("Its slides didn't draw, so it can't be scheduled. Fix what it says first.")
            self._check_instructor_handles()
            self._check_room(day)
            self.status = Submission.Status.SCHEDULED
            self.scheduled_for = day
            self.post_at = None  # a post added to a day takes that day's recommended time
            self.save(update_fields=["status", "scheduled_for", "post_at"])
            self._log("SOCIAL_SCHEDULED", by, {"day": day.isoformat()})

    def _check_instructor_handles(self) -> None:
        """A class post goes on the calendar only once its caption names each instructor's @handle (Morlock,
        2026-12-17: "in the copy of each post, always include the ig handle of instructors").

        Raises:
            SubmissionStatusError: An instructor has no handle on file, or the caption leaves one out.
        """
        problems = self.instructor_handle_problems()
        if problems:
            raise SubmissionStatusError(
                f"Every class post names its instructors' Instagram, and this one can't yet: {'; '.join(problems)}. "
                "Add a missing handle to the instructor's contacts (the post picks it up on its next refresh), "
                "and keep each @handle in the caption."
            )

    def instructor_handle_problems(self) -> list[str]:
        """What keeps this class post off the calendar (``social.class_posts.handle_problems``), read from its saved
        caption; empty for any other post."""
        if self.plan_kind != Submission.PlanKind.SINGLE or self.class_offering is None:
            return []
        from social.class_posts import handle_problems

        caption = Submission.objects.filter(pk=self.pk).values_list("caption", flat=True).get()
        return handle_problems(self.class_offering, caption)

    def _save_copy(self, caption: str, instagram_handles: list[str]) -> None:
        """Save copy a person wrote, noting when they changed the caption so a refresh keeps it (#1866).

        A scheduled class post keeps naming its instructors: a caption that would drop an @handle is refused, as
        :meth:`schedule` refuses it. Call with the row locked.

        Raises:
            SubmissionStatusError: It is a scheduled class post and the new caption leaves an instructor's handle out.
        """
        saved = Submission.objects.filter(pk=self.pk).values_list("caption", flat=True).get()
        changed = not _same_words(caption, saved)
        self.caption = caption
        self.instagram_handles = instagram_handles
        fields = ["caption", "instagram_handles"]
        if changed:
            self.caption_edited = True
            fields.append("caption_edited")
        self.save(update_fields=fields)
        if changed and self.status == Submission.Status.SCHEDULED:
            self._check_instructor_handles()

    def ideal_plan(self) -> PostPlan | None:
        """The rule's own plan for this post, or ``None`` for a post no rule covers."""
        if self.plan_kind == Submission.PlanKind.SINGLE and self.plan_post_on and self.plan_last_starts_on:
            return schedule.repeat_plan(self.plan_post_on, self.plan_last_starts_on, self.plan_registration_closes_at)
        if self.plan_kind == Submission.PlanKind.SINGLE and self.plan_first_starts_on:
            return schedule.single_class_plan(
                self.plan_first_starts_on, self.plan_last_starts_on, self.plan_registration_closes_at
            )
        if self.plan_kind == Submission.PlanKind.CATALOG and self.plan_month:
            return schedule.catalog_plan(self.plan_month.year, self.plan_month.month, self.plan_registration_closes_at)
        return None

    @property
    def suggested_day(self) -> datetime.date | None:
        """The day a post a rule covers should go out: its rule's day, or the first day after it with room,
        never before today. ``None`` for a post no rule covers. The Inbox fills Schedule's day with it, so an
        automatic post (Morlock, 2026-12-05: they wait in the Inbox for review) is one press from the calendar.
        """
        ideal = self.ideal_plan()
        if ideal is None:
            return None
        return Submission.best_day(max(ideal.post_on, timezone.localdate()))

    @property
    def boost_cents_per_day(self) -> int | None:
        """The daily boost spend, rounded to the cent; ``None`` when the post has no full boost."""
        if not (self.boost_budget_cents and self.boost_starts_on and self.boost_ends_on):
            return None
        return round(self.boost_budget_cents / ((self.boost_ends_on - self.boost_starts_on).days + 1))

    @property
    def recommended_time(self) -> datetime.time | None:
        """The researched best time for the scheduled day's weekday (``social.schedule.best_post_time``)."""
        return schedule.best_post_time(self.scheduled_for) if self.scheduled_for else None

    @property
    def post_time(self) -> datetime.time | None:
        """When to post on the scheduled day, Pacific: the team's chosen time, else the recommended one."""
        return self.post_at or self.recommended_time

    @property
    def post_time_is_recommended(self) -> bool:
        """True while the post goes out at its day's recommended time."""
        return self.post_time is not None and self.post_time == self.recommended_time

    def set_post_time(self, at: datetime.time | None) -> None:
        """Choose the time a scheduled post goes out; ``None`` goes back to the recommended time.

        Raises:
            SubmissionStatusError: It is not scheduled.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.SCHEDULED, "timed")
            self.post_at = None if at is None or at == self.recommended_time else at
            self.save(update_fields=["post_at", *self._clear_publish_attempt()])

    @property
    def has_layout(self) -> bool:
        """True for a filed class post not yet on Instagram: Edit Layout (``social:layout``) can redraw it."""
        return (
            self.plan_kind == Submission.PlanKind.SINGLE
            and self.class_offering_id is not None
            and self.plan_month is not None
            and self.status != Submission.Status.POSTED
        )

    @property
    def headline(self) -> str:
        """The caption's first line with words on it, for the calendar's hover panel; ``""`` with no caption."""
        return next((line.strip() for line in self.caption.splitlines() if line.strip()), "")

    @property
    def boost_per_day_dollars(self) -> str:
        """``"$1.50/day"`` for the calendar badge, or ``""`` without a full boost."""
        cents = self.boost_cents_per_day
        return "" if cents is None else f"${cents / 100:.2f}/day"

    def reschedule(self, day: datetime.date) -> None:
        """Move a scheduled post to another day; a post a rule covers gets its boost re-planned for the day.

        The rule's budget stays the same and runs from the new day to the rule's last day, so a later
        post spends more per day over fewer days (``social.schedule.replan``). A post with no boost
        keeps none.

        Raises:
            SubmissionStatusError: It is not scheduled.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.SCHEDULED, "rescheduled")
            self._check_room(day)
            self.scheduled_for = day
            self.post_at = None  # moved to a new day: that day's recommended time, until someone changes it
            fields = ["scheduled_for", "post_at", *self._clear_publish_attempt()]
            ideal = self.ideal_plan()
            # Only a post that is boosted gets its boost re-planned: one left unboosted (a nearly full
            # class, or a boost a manager cleared) stays unboosted wherever it moves.
            if ideal is not None and self.boost_budget_cents is not None:
                plan = schedule.replan(day, ideal)
                self.boost_budget_cents = plan.boost_budget_cents
                self.boost_starts_on = plan.boost_starts_on
                self.boost_ends_on = plan.boost_ends_on
                fields += ["boost_budget_cents", "boost_starts_on", "boost_ends_on"]
            self.save(update_fields=fields)

    def unschedule(self) -> None:
        """Take a scheduled post off the Content Calendar and back to the Inbox.

        Raises:
            SubmissionStatusError: It is not scheduled.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.SCHEDULED, "unscheduled")
            self.status = Submission.Status.INBOX
            self.scheduled_for = None
            self.save(update_fields=["status", "scheduled_for", *self._clear_publish_attempt()])

    def mark_posted(self, instagram_url: str = "", *, by: Member) -> None:
        """Record that ``by`` shared a scheduled post to Instagram now. It joins the Archive.

        The link is optional: the calendar's Posted box is a tick, with no link to paste (Morlock,
        2026-12-05). One given is still held to a post on Instagram.

        Raises:
            InstagramUrlError: A link was given and it is not a post on Instagram.
            SubmissionStatusError: It is not scheduled.
        """
        url = check_instagram_url(instagram_url) if instagram_url.strip() else ""
        with transaction.atomic():
            self._lock_in(Submission.Status.SCHEDULED, "marked posted")
            self.status = Submission.Status.POSTED
            self.posted_at = timezone.now()
            self.posted_by = by
            self.instagram_url = url
            self.save(update_fields=["status", "posted_at", "posted_by", "instagram_url"])
            self._log("SOCIAL_POSTED", by, {"url": url})

    def unmark_posted(self) -> None:
        """Undo :meth:`mark_posted` (the Posted box unticked): back to scheduled on the same day.

        Raises:
            SubmissionStatusError: It is not posted.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.POSTED, "unmarked")
            if self.publish_status == Submission.PublishStatus.PUBLISHED:
                # Back on the calendar it would be published a second time; the live post stays up regardless.
                raise SubmissionStatusError("The portal posted this one to Instagram itself, so it can't be unmarked.")
            if self.posted_outside_portal:
                raise SubmissionStatusError("It is already on Instagram, so it can't be unmarked.")
            self.status = Submission.Status.SCHEDULED
            self.posted_at = None
            self.posted_by = None
            self.instagram_url = ""
            self.save(update_fields=["status", "posted_at", "posted_by", "instagram_url"])

    def decline(self, *, by: Member) -> None:
        """Set an Inbox submission aside. Nothing is deleted, and :meth:`reopen` brings it back.

        Raises:
            SubmissionStatusError: It is not in the Inbox.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.INBOX, "declined")
            self.status = Submission.Status.DECLINED
            self.save(update_fields=["status"])
            self._log("SOCIAL_DECLINED", by, {})

    def reopen(self) -> None:
        """Move a declined submission back to the Inbox.

        Raises:
            SubmissionStatusError: It is not declined.
        """
        with transaction.atomic():
            self._lock_in(Submission.Status.DECLINED, "moved back to the Inbox")
            self.status = Submission.Status.INBOX
            self.save(update_fields=["status"])

    def edit_caption(self, caption: str, instagram_handles: list[str]) -> None:
        """The team's edit of the copy, held to Instagram's limits. Only before it is posted or declined.

        Raises:
            InstagramLimitError: Something Instagram would refuse; the message says what to change.
            SubmissionStatusError: It is posted or declined, or it is a scheduled class post and the caption leaves
                an instructor's @handle out.
        """
        instagram_limits.check_caption(caption, instagram_handles)
        with transaction.atomic():
            self._lock_in((Submission.Status.INBOX, Submission.Status.SCHEDULED), "edited")
            self._save_copy(caption, instagram_handles)

    def set_boost(
        self,
        budget_cents: int | None,
        starts_on: datetime.date | None,
        ends_on: datetime.date | None,
    ) -> None:
        """Set, change or clear the team's boost: a budget and a schedule, each optional.

        Raises:
            BoostError: Only one of the two days, a last day before the first, or a negative budget.
            SubmissionStatusError: It is declined.
        """
        if (starts_on is None) != (ends_on is None):
            raise BoostError("Give the boost both a first and a last day, or neither.")
        if starts_on is not None and ends_on is not None and ends_on < starts_on:
            raise BoostError("The boost's last day can't be before its first.")
        if budget_cents is not None and budget_cents < 0:
            raise BoostError("The boost budget can't be negative.")
        live = (Submission.Status.INBOX, Submission.Status.SCHEDULED, Submission.Status.POSTED)
        with transaction.atomic():
            self._lock_in(live, "boosted")
            self.boost_budget_cents = budget_cents
            self.boost_starts_on = starts_on
            self.boost_ends_on = ends_on
            self.save(update_fields=["boost_budget_cents", "boost_starts_on", "boost_ends_on"])

    @property
    def is_boosted(self) -> bool:
        """True when the team has set a boost budget or a boost schedule."""
        return self.boost_budget_cents is not None or self.boost_starts_on is not None

    @property
    def boost_budget_dollars(self) -> str:
        """The budget as the badge shows it, "$50" or "$12.50"; "" with no budget."""
        if self.boost_budget_cents is None:
            return ""
        dollars, cents = divmod(self.boost_budget_cents, 100)
        return f"${dollars:,}" if cents == 0 else f"${dollars:,}.{cents:02d}"

    def edit_by_submitter(
        self, member: Member, caption: str, instagram_handles: list[str], order: list[int]
    ) -> SubmissionChange | None:
        """The submitter's own edit: the copy, the handles and the carousel order (leaving a file out removes it).

        In the Inbox it applies at once. A declined submission is applied and goes back to the Inbox,
        resubmitted. A scheduled one is on the Content Calendar, so the edit does not touch it: it
        becomes the one pending :class:`SubmissionChange` (replacing any earlier one) for a Social
        Media Manager to approve or decline.

        Returns:
            The pending change for a scheduled submission, else None.

        Raises:
            NotYourSubmissionError: ``member`` did not send it in.
            InstagramLimitError: Something Instagram would refuse.
            FileOrderError: ``order`` names a file it does not have, or one twice.
            SubmissionStatusError: It is posted (already on Instagram).
        """
        if self.submitted_by_id != member.pk:
            raise NotYourSubmissionError("Only the member who sent it in can edit a submission this way.")
        instagram_limits.check_caption(caption, instagram_handles)
        self._check_order(order)
        editable = (Submission.Status.INBOX, Submission.Status.DECLINED, Submission.Status.SCHEDULED)
        with transaction.atomic():
            self._lock_in(editable, "edited, because it's already on Instagram")
            if self.status == Submission.Status.SCHEDULED:
                return SubmissionChange.propose(self, member, caption, instagram_handles, order)
            resubmitted = self.status == Submission.Status.DECLINED
            self.status = Submission.Status.INBOX
            self.save(update_fields=["status"])
            self._save_copy(caption, instagram_handles)
            self._apply_order(order)
            if resubmitted:
                self._log("SOCIAL_SUBMITTED", member, {"files": len(order), "resubmitted": True})
        return None

    @property
    def deletable_by_submitter(self) -> bool:
        """True while My Submissions offers Delete: not on Instagram yet, and not a monthly catalog, which is
        filed under one instructor but covers every class."""
        return self.status != Submission.Status.POSTED and self.plan_kind != Submission.PlanKind.CATALOG

    def delete_by_submitter(self, member: Member) -> SubmissionChange | None:
        """The submitter's own delete (#1841), following :meth:`edit_by_submitter`: in the Inbox or declined it
        goes at once; a scheduled one stays on the Content Calendar until a Social Media Manager approves.

        Returns:
            The pending request for a scheduled submission, else None.

        Raises:
            NotYourSubmissionError: ``member`` did not send it in.
            SubmissionStatusError: It is posted, being published right now, deleted already, or a monthly catalog.
        """
        if self.submitted_by_id != member.pk:
            raise NotYourSubmissionError("Only the member who sent it in can delete a submission this way.")
        if self.plan_kind == Submission.PlanKind.CATALOG:
            raise SubmissionStatusError(
                "The monthly catalog covers every class, so it stays with the social media team."
            )
        deletable = (Submission.Status.INBOX, Submission.Status.DECLINED, Submission.Status.SCHEDULED)
        with transaction.atomic():
            self._lock_in(deletable, "deleted")
            if self.status == Submission.Status.SCHEDULED:
                return SubmissionChange.propose_delete(self, member)
            # An ask from when it was scheduled is answered by this.
            self.changes.filter(status=SubmissionChange.Status.PENDING).delete()
            self.delete_softly(by_submitter=True)
        return None

    def _check_order(self, order: list[int]) -> None:
        """Refuse an order that is not some of this submission's files, each once, within Instagram's count.

        Raises:
            FileOrderError: An unknown file, or one named twice.
            InstagramLimitError: No files left.
        """
        if len(set(order)) != len(order) or not set(order) <= set(self.assets.values_list("pk", flat=True)):
            raise FileOrderError("The files didn't come through. Reload the page and try again.")
        instagram_limits.check_file_count(len(order))

    def _apply_order(self, order: list[int]) -> None:
        """Put the files in ``order`` and drop any it leaves out (their bucket objects are kept).

        Positions are unique per submission, so every file is moved out of the way first.
        """
        self.assets.exclude(pk__in=order).delete()
        assets = {asset.pk: asset for asset in self.assets.all()}
        offset = len(assets) + instagram_limits.MAX_FILES_PER_POST
        for asset in assets.values():
            asset.position += offset
        Asset.objects.bulk_update(assets.values(), ["position"])
        for position, pk in enumerate(order):
            assets[pk].position = position
        Asset.objects.bulk_update(assets.values(), ["position"])

    @property
    def pending_change(self) -> SubmissionChange | None:
        """The change request waiting for a manager, if there is one."""
        return self.changes.filter(status=SubmissionChange.Status.PENDING).first()

    def _lock_in(self, allowed: str | tuple[str, ...], verb: str) -> None:
        """Lock the row and refuse unless its saved status is ``allowed``.

        Reads the status from the database, not from this instance, so a page left open while
        someone else moved the post cannot undo their move.

        Raises:
            SubmissionStatusError: The saved status is not ``allowed``, or it was deleted since the page was read.
        """
        statuses = (allowed,) if isinstance(allowed, str) else allowed
        saved = (
            Submission.objects.select_for_update()
            .values_list("status", "publish_status", "publish_claimed_at")
            .filter(pk=self.pk)
            .first()
        )
        if saved is None:
            raise SubmissionStatusError(f"This post was deleted, so it can't be {verb}.")
        current, publishing, claimed_at = saved
        if current not in statuses:
            label = Submission.Status(current).label.lower()
            raise SubmissionStatusError(f"This post is {label} now, so it can't be {verb}. Reload to see it.")
        held = claimed_at is not None and claimed_at > timezone.now() - PUBLISH_LEASE
        if publishing == Submission.PublishStatus.PUBLISHING and held:
            # A run is sending it to Instagram this minute: a change could not reach the live post. Once
            # the run lets go (Meta busy, a file it couldn't send) the post can be moved or unscheduled.
            raise SubmissionStatusError(
                f"This post is going up on Instagram right now, so it can't be {verb}. Reload in a minute."
            )
        self.status = current
        self.publish_status = publishing

    def _clear_publish_attempt(self) -> list[str]:
        """Forget a failed, missed or abandoned publish, so the job tries again at the post's new day and
        time (moving a post is the retry, #1545). Returns the fields it set, for ``update_fields``.

        The old ``ig_container_id`` and ``ig_media_id`` are kept: Meta may have published that container
        before the failure was recorded, so the next run checks it on Instagram before making a new one
        (``social.autopost``), and a post that is live already is recorded, never posted twice.
        """
        self.publish_status = Submission.PublishStatus.NONE
        self.publish_error = ""
        self.publish_claimed_at = None
        self.ig_child_ids = []
        return ["publish_status", "publish_error", "publish_claimed_at", "ig_child_ids"]

    # -- The portal's own publishing (#1545). ``social.autopost`` drives these; none of them calls Meta.
    # Each is a conditional update, so two runs of the job that overlap cannot both act on one post.

    @property
    def due_at(self) -> datetime.datetime:
        """When it goes out: its day at its time (``post_at``, else the recommended one), Portland time.

        Raises:
            SubmissionStatusError: It has no day.
        """
        if self.scheduled_for is None or self.post_time is None:
            raise SubmissionStatusError(f"{self} has no day, so it has no time to go out.")
        return timezone.make_aware(
            datetime.datetime.combine(self.scheduled_for, self.post_time), timezone.get_default_timezone()
        )

    @property
    def published_by_portal(self) -> bool:
        """True when the portal put it on Instagram itself, rather than a person by hand."""
        return self.publish_status == Submission.PublishStatus.PUBLISHED

    @property
    def posted_outside_portal(self) -> bool:
        """True for a post the portal found on Instagram and filed itself: made in Business Suite or the app (#1605)."""
        return (
            self.status == Submission.Status.POSTED
            and bool(self.ig_media_id)
            and self.posted_by_id is None
            and not self.published_by_portal
        )

    @property
    def publish_note(self) -> str:
        """What the calendar says about the portal publishing a scheduled post; ``""`` when there is nothing to say."""
        if self.status != Submission.Status.SCHEDULED:
            return ""
        if self.publish_status == Submission.PublishStatus.PUBLISHING:
            return "Posting to Instagram now"
        if self.publish_status == Submission.PublishStatus.MISSED:
            return "Missed, post by hand"
        if self.publish_status == Submission.PublishStatus.FAILED:
            return f"Didn't post: {self.publish_error}"
        if self.render_error:
            # The reason itself is the team's (the post page's Slides line); members see the calendar too.
            return "Not posting until its slides redraw"
        return ""

    def mark_missed(self) -> bool:
        """Mark a post whose time passed long before the job saw it as missed: it is never published, and
        the calendar says to post it by hand. Returns False when it was not untried and scheduled any more."""
        return bool(
            Submission.objects.filter(
                pk=self.pk, status=Submission.Status.SCHEDULED, publish_status=Submission.PublishStatus.NONE
            ).update(publish_status=Submission.PublishStatus.MISSED)
        )

    def redraw_refusal(self, seen_status: str, seen_publish_status: str) -> str:
        """Lock the row for a redraw of its files and say why the redraw must not write, or ``""`` (#1553).

        ``seen_status`` and ``seen_publish_status`` are what the redraw read before it spent seconds rendering.
        Call inside a transaction and write before it commits: a publishing run's claim
        (:meth:`claim_for_publishing`) waits on the lock. Refused: a post already on Instagram (the auto poster
        may have claimed and finished it while the slides rendered), one its member deleted since (#1841), one
        being published (an expired hold
        too, since the run that resumes it reuses the Instagram containers made from the old files), and one
        that moved since it was read. The next refresh redraws what it should. A redraw that may write saves
        only the fields it owns, never the status or the publishing fields.
        """
        saved = (
            Submission.objects.select_for_update().values_list("status", "publish_status").filter(pk=self.pk).first()
        )
        if saved is None:
            return "deleted since, left alone"
        status, publish_status = saved
        if status == Submission.Status.POSTED or publish_status == Submission.PublishStatus.PUBLISHED:
            return "posted already"
        if publish_status == Submission.PublishStatus.PUBLISHING:
            return "publishing, left alone"
        if (status, publish_status) != (seen_status, seen_publish_status):
            return "changed since, left for the next refresh"
        return ""

    def claim_for_publishing(self, now: datetime.datetime) -> bool:
        """Take the post for this run before anything is sent to Meta: untried, or mid publish with its
        hold expired (a run that died). Returns False when another run holds it or it left the calendar."""
        expired = now - PUBLISH_LEASE
        claimed = (
            Submission.objects.filter(pk=self.pk, status=Submission.Status.SCHEDULED)
            .filter(
                models.Q(publish_status=Submission.PublishStatus.NONE)
                | models.Q(publish_status=Submission.PublishStatus.PUBLISHING, publish_claimed_at__lt=expired)
            )
            .update(publish_status=Submission.PublishStatus.PUBLISHING, publish_claimed_at=now)
        )
        if claimed:
            self.publish_status = Submission.PublishStatus.PUBLISHING
            self.publish_claimed_at = now
        return bool(claimed)

    def hold_publishing(self, now: datetime.datetime, **progress: Any) -> None:
        """Renew this run's hold, saving ``progress`` (the Instagram ids made so far) with it.

        Raises:
            LostPublishClaim: Another run took the post over, or it is no longer scheduled.
        """
        held = Submission.objects.filter(
            pk=self.pk,
            status=Submission.Status.SCHEDULED,
            publish_status=Submission.PublishStatus.PUBLISHING,
            publish_claimed_at=self.publish_claimed_at,
        ).update(publish_claimed_at=now, **progress)
        if not held:
            raise LostPublishClaim(f"{self} is no longer this run's to publish.")
        self.publish_claimed_at = now
        for name, value in progress.items():
            setattr(self, name, value)

    def release_publishing(self) -> None:
        """Let the next run resume at once (a container still processing, or Meta briefly down)."""
        claimed_at = cast("datetime.datetime", self.publish_claimed_at)  # set by the claim this run holds
        self.hold_publishing(claimed_at - PUBLISH_LEASE)

    def mark_publish_failed(self, reason: str) -> None:
        """Stop trying: Meta refused it. The reason shows on the calendar until someone moves the post.

        Raises:
            LostPublishClaim: Another run holds it now.
        """
        self.hold_publishing(timezone.now(), publish_status=Submission.PublishStatus.FAILED, publish_error=reason)

    def mark_published_by_portal(self, instagram_url: str, media_id: str) -> None:
        """Record that the portal published it: Posted, with its link, by no member. It joins the Archive.

        Raises:
            LostPublishClaim: It is not mid publish any more.
        """
        from core.models import SiteActivity

        url = check_instagram_url(instagram_url) if instagram_url else ""
        with transaction.atomic():
            now = timezone.now()
            done = Submission.objects.filter(
                pk=self.pk, status=Submission.Status.SCHEDULED, publish_status=Submission.PublishStatus.PUBLISHING
            ).update(
                status=Submission.Status.POSTED,
                posted_at=now,
                posted_by=None,
                instagram_url=url,
                publish_status=Submission.PublishStatus.PUBLISHED,
                publish_error="",
                ig_media_id=media_id,
            )
            if not done:
                raise LostPublishClaim(f"{self} is not being published any more.")
            self.status = Submission.Status.POSTED
            self.posted_at = now
            self.posted_by = None
            self.instagram_url = url
            self.publish_status = Submission.PublishStatus.PUBLISHED
            self.ig_media_id = media_id
            SiteActivity.log(
                SiteActivity.Kind.SOCIAL_POSTED, actor=None, target=self, payload={"url": url, "by": "portal"}
            )

    @classmethod
    def file_from_instagram(
        cls,
        *,
        media_id: str,
        permalink: str,
        caption: str,
        posted_at: datetime.datetime,
        files: Sequence[FileSpec],
    ) -> Submission:
        """File a post made outside the portal (Business Suite, the Instagram app) as Posted on its day (#1605).

        No member sent it in or ticked it posted, and the portal did not publish it, which is how the
        calendar knows to say "Posted outside the portal" (:attr:`posted_outside_portal`). Its files are
        recorded here and stored by the caller (``uploads.store``); until they all arrive it stays out of
        the team's view like any unfinished upload.
        """
        from core.models import SiteActivity

        url = check_instagram_url(permalink)
        local = timezone.localtime(posted_at)
        with transaction.atomic():
            submission = cls.objects.create(
                submitted_by=None,
                caption=caption,
                instagram_handles=[],
                status=Submission.Status.POSTED,
                scheduled_for=local.date(),
                post_at=local.time().replace(second=0, microsecond=0),
                posted_at=posted_at,
                posted_by=None,
                instagram_url=url,
                ig_media_id=media_id,
            )
            Asset.objects.bulk_create(
                Asset.for_spec(
                    submission,
                    position,
                    spec,
                    Asset.Kind.VIDEO if spec.content_type.startswith("video/") else Asset.Kind.PHOTO,
                )
                for position, spec in enumerate(files)
            )
            SiteActivity.log(
                SiteActivity.Kind.SOCIAL_POSTED, actor=None, target=submission, payload={"url": url, "by": "outside"}
            )
        return submission

    def mark_found_on_instagram(self, permalink: str, media_id: str, posted_at: datetime.datetime) -> bool:
        """Record a scheduled post the job found on Instagram already, put up by hand (#39): Posted by no member,
        never published. False when it is no longer on the calendar waiting."""
        url = check_instagram_url(permalink)
        done = Submission.objects.filter(
            pk=self.pk,
            status=Submission.Status.SCHEDULED,
            publish_status__in=(Submission.PublishStatus.NONE, Submission.PublishStatus.PUBLISHING),
        ).update(
            status=Submission.Status.POSTED,
            posted_at=posted_at,
            posted_by=None,
            instagram_url=url,
            ig_media_id=media_id,
            publish_status=Submission.PublishStatus.NONE,
            publish_claimed_at=None,
        )
        self.refresh_from_db()
        return bool(done)

    def link_instagram_post(self, permalink: str, media_id: str) -> None:
        """Attach the live post to one the team ticked posted without a link, so it is never filed twice."""
        url = check_instagram_url(permalink)
        Submission.objects.filter(pk=self.pk).update(instagram_url=url, ig_media_id=media_id)
        self.instagram_url = url
        self.ig_media_id = media_id

    @classmethod
    def posts_on(cls, day: datetime.date) -> models.QuerySet[Submission]:
        """The posts holding a slot on ``day``: scheduled or posted, not deleted."""
        return cls.objects.filter(scheduled_for=day, status__in=(Submission.Status.SCHEDULED, Submission.Status.POSTED))

    @classmethod
    def first_open_day(cls, day: datetime.date) -> datetime.date:
        """``day``, or the first day after it with a slot free."""
        while cls.posts_on(day).count() >= schedule.MAX_POSTS_PER_DAY:
            day += datetime.timedelta(days=1)
        return day

    @classmethod
    def best_day(cls, day: datetime.date) -> datetime.date:
        """Where a planned post should go: one a day if a day of its own is near, two only when not.

        ``day`` if it is empty, else the first empty day up to ``schedule.SHARE_LOOK_AHEAD_DAYS``
        later, else the first day from ``day`` with a slot free (Morlock, 2026-12-05: "ideally only
        one post per day, but you're allowed if you have to").
        """
        for ahead in range(schedule.SHARE_LOOK_AHEAD_DAYS + 1):
            candidate = day + datetime.timedelta(days=ahead)
            if not cls.posts_on(candidate).exists():
                return candidate
        return cls.first_open_day(day)

    def _check_room(self, day: datetime.date) -> None:
        """Refuse ``day`` when it already holds the most posts a day may, not counting this one.

        Raises:
            DayFullError: The day is full.
        """
        if self.posts_on(day).exclude(pk=self.pk).count() >= schedule.MAX_POSTS_PER_DAY:
            raise DayFullError(f"{day:%A, %B} {day.day} already has two posts, the most a day holds. Pick another day.")

    def _log(self, kind_name: str, by: Member, payload: dict[str, Any]) -> None:
        """One activity feed row, of the ``SiteActivity.Kind`` called ``kind_name``, for a move by ``by``."""
        from core.models import SiteActivity

        SiteActivity.log(SiteActivity.Kind[kind_name], actor=by.user, target=self, payload=payload)

    @property
    def caption_to_copy(self) -> str:
        """What Copy Caption puts on the clipboard: the caption, then each handle to tag as an @ tag.

        A handle the caption already @ tags is not added twice.
        """
        in_caption = {match.casefold() for match in instagram_limits.mentions_in(self.caption)}
        extra = [f"@{handle}" for handle in self.instagram_handles if handle.casefold() not in in_caption]
        if not extra:
            return self.caption
        return f"{self.caption.rstrip()}\n\n{' '.join(extra)}".lstrip()

    @property
    def cover(self) -> Asset | None:
        """The first file of the carousel, for a thumbnail. Reads the prefetched files when there are any."""
        return next(iter(self.assets.all()), None)

    @property
    def is_complete(self) -> bool:
        """True once every file has arrived in the bucket."""
        return not self.assets.filter(uploaded_at__isnull=True).exists()

    def upload_forms(self) -> list[dict[str, Any]]:
        """One signed upload form per file, in carousel order, for the browser to post each file to.

        Returns:
            ``[{"asset": pk, "url": ..., "fields": {...}}, ...]``.

        Raises:
            SocialStorageNotConfigured: The private bucket or an R2 key is blank.
        """
        from social import uploads

        return [{"asset": asset.pk, **uploads.presign(asset)} for asset in self.assets.all()]

    def log_if_complete(self) -> None:
        """Record the submission in the site activity feed once its last file has arrived, and only once.

        The row is locked so two files confirmed at the same moment cannot both write it.
        """
        from django.contrib.contenttypes.models import ContentType

        from core.models import SiteActivity

        with transaction.atomic():
            Submission.objects.select_for_update().filter(pk=self.pk).first()
            if not self.is_complete:
                return
            logged = SiteActivity.objects.filter(
                kind=SiteActivity.Kind.SOCIAL_SUBMITTED,
                target_ct=ContentType.objects.get_for_model(Submission),
                target_id=self.pk,
            ).exists()
            if logged:
                return
            member = self.submitted_by
            SiteActivity.log(
                SiteActivity.Kind.SOCIAL_SUBMITTED,
                actor=member.user if member is not None else None,
                target=self,
                payload={"files": self.assets.count()},
            )


class SubmissionChange(models.Model):
    """A submitter's edit to a post already on the Content Calendar, or their ask to delete it
    (``asks_delete``), waiting for a Social Media Manager.

    The calendar version is untouched until a manager approves it (:meth:`approve` applies it) or
    declines it, with an optional note. At most one is pending per submission; a newer edit or delete
    replaces it (:meth:`propose`, :meth:`propose_delete`).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"

    submission = models.ForeignKey(
        Submission, on_delete=models.CASCADE, related_name="changes", help_text="The post the change is for."
    )
    requested_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        related_name="social_change_requests",
        help_text="The submitter who asked for it.",
    )
    caption = models.TextField(blank=True, help_text="The proposed caption.")
    changes_caption = models.BooleanField(
        default=True,
        db_default=True,
        help_text="Off when only the tags or files change (#1866): approving then leaves the caption as it is by then.",
    )
    instagram_handles = models.JSONField(default=list, blank=True, help_text="The proposed handles, without the @.")
    asset_order = models.JSONField(
        default=list, help_text="The proposed carousel: asset ids in order. A file left out would be removed."
    )
    asks_delete = models.BooleanField(
        default=False,
        db_default=False,
        help_text="The submitter asked to delete the post (#1841). Approving deletes it; the copy above is as it stood.",
    )
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.PENDING, help_text="Pending until a manager decides."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When it was asked for.")
    decided_at = models.DateTimeField(null=True, blank=True, help_text="When a manager approved or declined it.")
    decided_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The manager who decided it.",
    )
    note = models.TextField(blank=True, help_text="The manager's note when declining, for the submitter.")

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["submission"],
                condition=models.Q(status="pending"),
                name="social_change_one_pending",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_status_display()} change to submission {self.submission_id}"

    @classmethod
    def propose(
        cls, submission: Submission, member: Member, caption: str, instagram_handles: list[str], order: list[int]
    ) -> SubmissionChange:
        """Record the submitter's edit as the one pending change, replacing any earlier pending one."""
        cls.objects.filter(submission=submission, status=cls.Status.PENDING).delete()
        change = cls.objects.create(
            submission=submission,
            requested_by=member,
            caption=caption,
            changes_caption=not _same_words(caption, submission.caption),
            instagram_handles=instagram_handles,
            asset_order=order,
        )
        submission._log("SOCIAL_CHANGE_REQUESTED", member, {"change": change.pk})
        return change

    @classmethod
    def propose_delete(cls, submission: Submission, member: Member) -> SubmissionChange:
        """Record the submitter's ask to delete the post as the one pending change, replacing any earlier one.
        It carries the post's own copy and files, so an edit made while it waits starts from them."""
        order = list(submission.assets.values_list("pk", flat=True))
        change = cls.propose(submission, member, submission.caption, submission.instagram_handles, order)
        change.asks_delete = True
        change.save(update_fields=["asks_delete"])
        submission.remember_runs()
        return change

    @property
    def proposed_assets(self) -> list[Asset]:
        """The files in the proposed order, skipping any removed since it was asked for."""
        assets = {asset.pk: asset for asset in self.submission.assets.all()}
        return [assets[pk] for pk in self.asset_order if pk in assets]

    def approve(self, *, by: Member) -> None:
        """Apply the change to the post, or delete it when that is what was asked, and record the decision.

        Raises:
            ChangeRequestStatusError: It is no longer pending.
            SubmissionStatusError: The post has been posted or deleted since it was asked for, or the change takes an
                instructor's @handle out of a scheduled class post's caption.
        """
        with transaction.atomic():
            self._decide(SubmissionChange.Status.APPROVED, by, "")
            submission = self.submission
            waiting = (Submission.Status.INBOX, Submission.Status.SCHEDULED)
            if self.asks_delete:
                submission._lock_in((*waiting, Submission.Status.DECLINED), "deleted")
                submission.delete_softly(by_submitter=True)
            else:
                submission._lock_in(waiting, "changed")
                # A refresh may have rewritten the caption since the page was read.
                submission.refresh_from_db(fields=["caption"])
                caption = self.caption if self.changes_caption else submission.caption
                submission._save_copy(caption, self.instagram_handles)
                submission._apply_order([asset.pk for asset in self.proposed_assets])
            submission._log("SOCIAL_CHANGE_APPROVED", by, {"change": self.pk})

    def decline(self, *, by: Member, note: str = "") -> None:
        """Leave the post as it is and record the decision, with an optional note for the submitter.

        Raises:
            ChangeRequestStatusError: It is no longer pending.
        """
        with transaction.atomic():
            self._decide(SubmissionChange.Status.DECLINED, by, note.strip())
            self.submission._log("SOCIAL_CHANGE_DECLINED", by, {"change": self.pk})

    def _decide(self, status: str, by: Member, note: str) -> None:
        """Lock the row, refuse unless it is pending, and record the decision."""
        current = SubmissionChange.objects.select_for_update().values_list("status", flat=True).get(pk=self.pk)
        if current != SubmissionChange.Status.PENDING:
            raise ChangeRequestStatusError("This change was already decided. Reload to see it.")
        self.status = status
        self.decided_by = by
        self.decided_at = timezone.now()
        self.note = note
        self.save(update_fields=["status", "decided_by", "decided_at", "note"])


class Asset(models.Model):
    """One file of a submission, at its place in the carousel."""

    class Kind(models.TextChoices):
        PHOTO = "photo", "Photo"
        VIDEO = "video", "Video"

    submission = models.ForeignKey(
        Submission,
        on_delete=models.CASCADE,
        related_name="assets",
        help_text="The submission this file belongs to.",
    )
    position = models.PositiveSmallIntegerField(help_text="Its place in the carousel, from 0.")
    kind = models.CharField(max_length=5, choices=Kind.choices, help_text="Photo or video.")
    original_name = models.CharField(max_length=255, help_text="The file's name on the member's device.")
    content_type = models.CharField(max_length=50, help_text="The file type the browser declared.")
    size_bytes = models.PositiveBigIntegerField(help_text="The size the browser declared, in bytes.")
    duration_seconds = models.FloatField(
        null=True,
        blank=True,
        help_text="A video's length in seconds, as the browser read it. Blank for a photo.",
    )
    key = models.CharField(
        max_length=200,
        unique=True,
        help_text="Where the file lives in the private social bucket. Random, so it cannot be guessed.",
    )
    uploaded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the bucket confirmed the file arrived. Blank while it is still uploading.",
    )

    class Meta:
        ordering = ["submission", "position"]
        constraints = [
            models.UniqueConstraint(fields=["submission", "position"], name="social_asset_one_per_slot"),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} {self.position + 1} of submission {self.submission_id}"

    @staticmethod
    def kind_for(spec: FileSpec) -> Asset.Kind:
        """Decide photo or video from the declared type, and check it against Instagram's limits.

        Raises:
            InstagramLimitError: A file type, size or length Instagram would refuse.
        """
        if spec.content_type in instagram_limits.VIDEO_CONTENT_TYPES:
            if spec.duration_seconds is None:
                raise instagram_limits.InstagramLimitError(
                    f"Couldn't read how long '{spec.name}' is. Try a different video."
                )
            instagram_limits.check_video(spec.content_type, spec.size_bytes, spec.duration_seconds)
            return Asset.Kind.VIDEO
        instagram_limits.check_photo(spec.content_type, spec.size_bytes)
        return Asset.Kind.PHOTO

    @classmethod
    def for_spec(cls, submission: Submission, position: int, spec: FileSpec, kind: Asset.Kind) -> Asset:
        """An unsaved asset for one declared file, with a fresh random key in the inbox."""
        extension = spec.name.rsplit(".", 1)[-1].lower() if "." in spec.name else "bin"
        return cls(
            submission=submission,
            position=position,
            kind=kind,
            original_name=spec.name[:255],
            content_type=spec.content_type,
            size_bytes=spec.size_bytes,
            duration_seconds=spec.duration_seconds,
            key=f"inbox/{uuid.uuid4().hex}.{extension[:8]}",
        )

    def confirm_upload(self) -> None:
        """Mark this file uploaded once the bucket shows it arrived, then log the submission if it was the last.

        A file already confirmed is not checked again, so a retried confirm is harmless.

        Raises:
            UploadNotFound: Nothing is at the asset's key.
            UploadMismatch: The stored size differs from the declared size.
            SocialStorageNotConfigured: The private bucket or an R2 key is blank.
        """
        from social import uploads

        if self.uploaded_at is None:
            uploads.confirm(self)
        self.submission.log_if_complete()

    @property
    def download_name(self) -> str:
        """The file's name in a download: its place in the carousel first, so the files sort in posting order."""
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", self.original_name).strip("-.") or "file"
        return f"{self.position + 1:02d}-{safe}"

    @property
    def max_bytes(self) -> int:
        """The most the bucket will accept for this file, enforced in the signed upload."""
        if self.kind == Asset.Kind.VIDEO:
            return instagram_limits.MAX_VIDEO_BYTES
        return instagram_limits.MAX_RAW_PHOTO_BYTES


class SocialSettings(models.Model):
    """The Social Media team's settings that change without a release: one row (Morlock, 2026-12-04).

    Every other rule is a number in ``social.schedule``; this is what the team sets on the Settings tab.
    """

    monthly_boost_budget_cents = models.PositiveIntegerField(
        default=schedule.DEFAULT_MONTHLY_BOOST_BUDGET_CENTS,
        help_text="What every kind of boost together may spend in a month, in cents.",
    )
    cadence_live_since = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When refile_class_posts --apply first ran (#1551). Until then refreshes file no new class posts and "
            "take none down; they only redraw the ones already filed."
        ),
    )
    auto_publish = models.BooleanField(
        default=False,
        help_text=(
            "Whether the portal posts scheduled posts to Instagram itself. Off: posts go out from Meta Business "
            "Suite, and the portal is the calendar and the submission inbox (Morlock, 2026-12-19)."
        ),
    )
    auto_generate = models.BooleanField(
        default=True,
        help_text=(
            "Whether the portal draws and files class posts, catalogs and newsletters by itself when a class "
            "changes. Off: nothing is drawn in the background; Rebuild Now on the Newsletter tab still works "
            '(Morlock, 2026-12-23: "PLease pause that feature").'
        ),
    )
    updated_at = models.DateTimeField(auto_now=True, help_text="When a setting last changed.")
    updated_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who last changed a setting.",
    )

    class Meta:
        verbose_name = "Social Media settings"
        verbose_name_plural = "Social Media settings"

    def __str__(self) -> str:
        return f"Social Media settings (${self.monthly_boost_budget_cents / 100:.2f}/month)"

    @classmethod
    def current(cls) -> SocialSettings:
        """The one row, made with the defaults the first time it is read."""
        settings, _ = cls.objects.get_or_create(pk=1)
        return settings

    @classmethod
    def generating_is_on(cls) -> bool:
        """True unless the team paused drawing posts in the background; read without making the row."""
        return not cls.objects.filter(pk=1, auto_generate=False).exists()

    @classmethod
    def publishing_is_on(cls) -> bool:
        """True when the portal may post to Instagram itself; read without making the row."""
        return cls.objects.filter(pk=1, auto_publish=True).exists()

    @classmethod
    def cadence_is_live(cls) -> bool:
        """True once the one-off refile has been applied (``cadence_live_since``); read without making the row."""
        return cls.objects.filter(pk=1, cadence_live_since__isnull=False).exists()

    @classmethod
    def turn_cadence_on(cls) -> None:
        """Record that the refile was applied, once: the first time stays."""
        cls.current()
        cls.objects.filter(pk=1, cadence_live_since__isnull=True).update(cadence_live_since=timezone.now())

    def set_monthly_boost_budget(self, cents: int, *, by: Member) -> None:
        """Change the monthly boost budget, recording who did it."""
        self.monthly_boost_budget_cents = cents
        self.updated_by = by
        self.save(update_fields=["monthly_boost_budget_cents", "updated_by", "updated_at"])


class Newsletter(models.Model):
    """A month's class newsletter: built from the month's classes as pictures, tested, then sent (Morlock, 2026-12-05).

    ``social.newsletter.build`` draws it when someone presses Build (:class:`MonthBuild`), until it is sent. It
    reaches Mailchimp only when someone on the team asks: a test first, to their own inbox, and Send to
    the list only once a test has gone out of exactly what would be sent (``html`` is compared by
    ``tested_hash``). The December 2026 send that went out unread in Gmail's dark mode is why.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"

    month = models.DateField(unique=True, help_text="The first day of the month the newsletter is for.")
    status = models.CharField(
        max_length=8,
        choices=Status.choices,
        default=Status.DRAFT,
        db_default=Status.DRAFT,
        help_text=(
            "Draft until someone presses Send to the List; Sending until Mailchimp confirms it (#1867); Sent after. "
            "Only a draft is redrawn, tested or sent."
        ),
    )
    html = models.TextField(blank=True, default="", db_default="", help_text="The email as built, its pictures by URL.")
    built_at = models.DateTimeField(null=True, blank=True, help_text="When it was last drawn from the month's classes.")
    class_count = models.PositiveIntegerField(default=0, db_default=0, help_text="How many classes it shows.")
    mailchimp_campaign_id = models.CharField(
        max_length=32,
        blank=True,
        default="",
        db_default="",
        help_text="The Mailchimp draft holding it, once one exists.",
    )
    tested_hash = models.CharField(
        max_length=64, blank=True, default="", db_default="", help_text="A fingerprint of the html last sent as a test."
    )
    tested_at = models.DateTimeField(null=True, blank=True, help_text="When the last test was sent.")
    tested_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who sent the last test, to their own inbox.",
    )
    sent_at = models.DateTimeField(null=True, blank=True, help_text="When Send to the List was pressed.")
    sent_by = models.ForeignKey(
        "membership.Member",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who pressed Send to the List.",
    )

    class Meta:
        ordering = ["-month"]

    def __str__(self) -> str:
        return f"{self.month:%B %Y} class newsletter ({self.get_status_display()})"

    @classmethod
    def is_being_sent(cls, month: datetime.date) -> bool:
        """Whether Mailchimp has yet to confirm a send of ``month``'s newsletter (#1867)."""
        return cls.objects.filter(month=month, status=cls.Status.SENDING).exists()

    @property
    def html_hash(self) -> str:
        import hashlib

        return hashlib.sha256(self.html.encode()).hexdigest()

    @property
    def tested_as_built(self) -> bool:
        """A test went out of exactly this html: the one condition for Send to the list."""
        return bool(self.html) and self.tested_hash == self.html_hash


class MonthBuild(models.Model):
    """The last build of one month's newsletter or Instagram catalog: asked for, finished, and what it was drawn
    from (#1865).

    Someone on the team presses Build; :meth:`request` queues ``social.tasks.build_month``, and
    ``social.month_builds.build`` draws the month and saves here how it went. ``fingerprint`` is what the month's
    classes said when it was drawn, so the page can say they have changed since.
    """

    #: How long a build may stay unfinished before it counts as lost (the worker was stopped mid build), so Build
    #: can be pressed again. A full month draws in about a minute, plus whatever waits ahead of it in the queue.
    LOST_AFTER = datetime.timedelta(hours=1)

    class Kind(models.TextChoices):
        NEWSLETTER = "newsletter", "Newsletter"
        CATALOG = "catalog", "Catalog"

    kind = models.CharField(max_length=12, choices=Kind.choices, help_text="Which of the month's two builds this is.")
    month = models.DateField(help_text="The first day of the month it covers.")
    requested_at = models.DateTimeField(null=True, blank=True, help_text="When someone last pressed Build.")
    finished_at = models.DateTimeField(null=True, blank=True, help_text="When a build last ended, drawn or not.")
    built_at = models.DateTimeField(null=True, blank=True, help_text="When it was last drawn.")
    fingerprint = models.CharField(
        max_length=64, blank=True, default="", help_text="What the month's classes said when it was last drawn."
    )
    error = models.TextField(
        blank=True, default="", help_text="Why the last build drew nothing, for the team; blank when it drew."
    )

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "month"], name="social_month_build_once")]

    def __str__(self) -> str:
        return f"{self.month:%B %Y} {self.get_kind_display().lower()} build"

    @property
    def is_unfinished(self) -> bool:
        """Asked for, and no build has ended since."""
        return self.requested_at is not None and (self.finished_at is None or self.finished_at < self.requested_at)

    @property
    def is_building(self) -> bool:
        """Waiting for the worker or being drawn now."""
        return self.is_unfinished and not self.is_lost

    @property
    def is_lost(self) -> bool:
        """Asked for over :attr:`LOST_AFTER` ago and never finished."""
        return (
            self.is_unfinished
            and self.requested_at is not None
            and self.requested_at < timezone.now() - self.LOST_AFTER
        )

    @classmethod
    def request(cls, kind: str, month: datetime.date) -> bool:
        """Queue a build of ``month``'s ``kind``; False, and nothing queued, while one is already building or the
        newsletter it would redraw is being sent (#1867)."""
        from core.tasks import enqueue_in_transaction
        from social.tasks import build_month

        if kind == cls.Kind.NEWSLETTER and Newsletter.is_being_sent(month):
            return False
        with transaction.atomic():
            cls.objects.get_or_create(kind=kind, month=month)
            build = cls.objects.select_for_update().get(kind=kind, month=month)
            if build.is_building:
                return False
            build.requested_at = timezone.now()
            build.save(update_fields=["requested_at"])
            enqueue_in_transaction(build_month, kind, month.year, month.month)
        return True

    def finish(self, *, error: str = "", fingerprint: str = "") -> None:
        """Save how a build ended: drawn from the classes ``fingerprint`` stands for, or not drawn and why."""
        self.finished_at, self.error = timezone.now(), error
        fields = ["finished_at", "error"]
        if fingerprint:
            self.built_at, self.fingerprint = self.finished_at, fingerprint
            fields += ["built_at", "fingerprint"]
        self.save(update_fields=fields)
