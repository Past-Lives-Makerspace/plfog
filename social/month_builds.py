"""Building a month's newsletter or Instagram catalog, and whether its classes have changed since (#1865).

Both are drawn from every class in the month, so they are built when someone on the team asks for one, on the
task worker, and never on a class save. The price is that one can go stale, so what it was drawn from is kept
as a fingerprint and every page that shows it compares that with the classes now.
"""

from __future__ import annotations

import datetime
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.db.models import Min
from django.utils import timezone

from social.models import MonthBuild, Newsletter, Submission

if TYPE_CHECKING:
    from classes.models import ClassRecord
    from social.class_posts import ClassPost, RunRow

Kind = MonthBuild.Kind

#: What ``newsletter.build`` and ``class_posts.file_catalog`` answer when they drew nothing, in the team's words.
#: Any other answer means the month now matches its classes. A catalog whose cover does not fit says why on its
#: own post (``Submission.render_error``), so it adds no second message.
_NOT_DRAWN = {
    "cover does not fit": "",
    "sent already": "",
    "being sent now": "The newsletter is being sent, so it wasn't rebuilt.",
    "sent meanwhile": "The newsletter was sent while it was being rebuilt, so the new version wasn't kept.",
    "posted already": "",
    "publishing, left alone": "The catalog is being posted, so it wasn't rebuilt.",
    "changed since, left for the next refresh": "Someone moved the catalog while it was being drawn. Build it again.",
    "no member to file it under": "None of the month's classes has an instructor to file the catalog under.",
}


class MonthClasses:
    """A month's classes as its newsletter and catalog show them, read without opening a photo."""

    def __init__(self, month: datetime.date) -> None:
        self.month = month
        self.posts = _posts_in(month)

    def fingerprint(self, kind: str) -> str:
        """A hash of everything ``kind`` prints about the month's classes; any change to one changes it."""
        from social.class_posts import flexible_entries, guild_label, note_text, when_line

        shown: list[Any] = []
        for post in self.posts:
            lead: Any = post.lead
            shown.append(
                (post.title, guild_label(lead), post.first_starts_on.isoformat(), when_line(post.runs))
                + (post.who, post.cost, getattr(post.photo_field, "name", ""), post.focus, post.square)
            )
            if kind == Kind.NEWSLETTER:
                guild = lead.category.guild
                # The email counts seats only for the last two (``newsletter.chapters_for``).
                few_seats = post.open_seats if post.open_seats in (1, 2) else None
                shown.append((guild.name if guild else "", note_text(post.about), lead.public_path, few_seats))
        if kind == Kind.NEWSLETTER:
            entries, _left_out = flexible_entries(self.month.year, self.month.month)
            shown += [(entry.title, entry.who, entry.cost, entry.offering.public_path) for entry in entries]
        return hashlib.sha256(repr(shown).encode()).hexdigest()


def _posts_in(month: datetime.date) -> list[ClassPost]:
    """The month's classes in the order the catalog lists them: ``class_posts.catalog_entries``, but the runs are
    fetched together rather than class by class, since pages ask for this and not only the worker."""
    from classes.models import ClassOffering, ClassSession
    from social import class_posts

    after = (month + datetime.timedelta(days=32)).replace(day=1)
    in_month = ClassSession.objects.filter(
        starts_at__date__gte=month - datetime.timedelta(days=1), starts_at__date__lte=after
    )
    runs = (
        ClassOffering.objects.filter(
            status=ClassOffering.Status.PUBLISHED,
            is_private=False,
            class_record__isnull=False,
            pk__in=in_month.values("class_offering_id"),
        )
        .select_related("category__guild", "class_record__square_photo")
        .prefetch_related("sessions", "instructor_rows", "also_listed_under__guild", "price_options")
        .annotate(first_session_at=Min("sessions__starts_at"))  # answers registration_closes_at without a query
        .order_by("pk")
    )
    rows: dict[ClassRecord, list[RunRow]] = {}
    for run in runs:
        sessions = sorted(run.sessions.all(), key=lambda session: session.starts_at)
        first = timezone.localtime(sessions[0].starts_at).date()
        if first.replace(day=1) == month and run.class_record is not None:
            rows.setdefault(run.class_record, []).append((first, run, sessions))
    posts = [
        class_posts._build(record, sorted(found, key=lambda row: (row[0], row[1].pk))) for record, found in rows.items()
    ]
    return sorted(posts, key=lambda post: (post.first_starts_on, post.title))


def build(kind: str, year: int, month: int) -> str:
    """Draw ``kind`` for the month and save how it went; returns what the drawing said it did.

    Raises:
        Exception: Whatever stopped the drawing, once the reason is saved for the page.
    """
    from social import class_posts, newsletter

    record, _ = MonthBuild.objects.get_or_create(kind=kind, month=datetime.date(year, month, 1))
    try:
        # Read before drawing, so a class saved while it draws shows as changed since.
        fingerprint = MonthClasses(record.month).fingerprint(kind)
        draw = newsletter.build if kind == Kind.NEWSLETTER else class_posts.file_catalog
        outcome = draw(year, month)
    except Exception as error:
        record.finish(error=_reason(error))
        raise
    if outcome in _NOT_DRAWN:
        record.finish(error=_NOT_DRAWN[outcome])
    else:
        record.finish(fingerprint=fingerprint)
    return outcome


def _reason(error: Exception) -> str:
    """Why a build broke, for the team: the drawing's own words when it refused, else the kind of error alone."""
    from social.render.catalog import CoverDoesNotFit

    if isinstance(error, CoverDoesNotFit):
        return str(error)
    return f"Something went wrong while drawing it ({type(error).__name__}). Try again, and tell a Webmaster if it keeps happening."


@dataclass(frozen=True)
class BuildStatus:
    """What a page says about one month's newsletter or catalog (``social/partials/_build_status.html``)."""

    build: MonthBuild
    exists: bool
    built_at: datetime.datetime | None
    class_count: int
    #: Its classes are not what they were when it was drawn.
    changed: bool

    @property
    def is_dated(self) -> bool:
        """Built since builds were recorded, so ``changed`` is known. An older one may be out of date."""
        return bool(self.build.fingerprint)

    @property
    def can_build(self) -> bool:
        """Worth a press: the month has classes, or something is drawn that its classes no longer back."""
        return bool(self.class_count or self.exists)


def newsletter_status(letter: Newsletter, classes: MonthClasses) -> BuildStatus:
    """The month's newsletter, for the Newsletter tab."""
    return _status(Kind.NEWSLETTER, classes, exists=bool(letter.html), built_at=letter.built_at)


def catalog_status(post: Submission | None, classes: MonthClasses) -> BuildStatus:
    """The month's catalog, for the Newsletter tab and wherever its post shows."""
    return _status(Kind.CATALOG, classes, exists=post is not None, built_at=None)


def _status(kind: str, classes: MonthClasses, *, exists: bool, built_at: datetime.datetime | None) -> BuildStatus:
    build = MonthBuild.objects.filter(kind=kind, month=classes.month).first() or MonthBuild(
        kind=kind, month=classes.month
    )
    changed = exists and bool(build.fingerprint) and build.fingerprint != classes.fingerprint(kind)
    return BuildStatus(build, exists, build.built_at or built_at, len(classes.posts), changed)


def catalog_post(month: datetime.date) -> Submission | None:
    """The month's catalog post, a declined one aside: Build files a new one beside it."""
    return (
        Submission.objects.filter(plan_kind=Submission.PlanKind.CATALOG, plan_month=month)
        .exclude(status=Submission.Status.DECLINED)
        .first()
    )


def status_of_post(submission: Submission) -> BuildStatus | None:
    """The build behind a catalog post still to go out; ``None`` for any other post."""
    waiting = submission.status in (Submission.Status.INBOX, Submission.Status.SCHEDULED)
    if submission.plan_kind != Submission.PlanKind.CATALOG or submission.plan_month is None or not waiting:
        return None
    return catalog_status(submission, MonthClasses(submission.plan_month))
