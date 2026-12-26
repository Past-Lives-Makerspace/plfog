"""Background work for the Social Media tab: keeping each class's post in step with its class (Morlock, 2026-12-05),
and building a month's newsletter or catalog when the team asks for one (#1865)."""

from __future__ import annotations

import logging

from django.tasks import task
from django.utils import timezone

logger = logging.getLogger(__name__)


class ClassPostsFailed(Exception):
    """Some classes' posts could not be refreshed; the others were. The message counts and names them."""


def _refresh_class(record_id: int) -> None:
    """File, redraw or take down every post of one class. Never its months' newsletters or catalogs: those load
    every class's photo in the month, so they are built only when the team presses Build (#1865)."""
    from social.class_posts import file_post, keys_for

    for key in keys_for(record_id):
        logger.info("class post %s %s: %s", record_id, key, file_post(record_id, key))


@task
def refresh_class_posts(record_id: int) -> None:
    """File, redraw or take down every post the class gets (``social.class_posts.keys_for``: one a month for a
    series, one every 14 days for a class run on single days, #1551). The newsletters and catalogs it appears in
    are not redrawn; they show that their classes changed (``social.month_builds``).

    Safe to run twice: a second run finds the posts the first one filed and updates them in place. A post the
    auto poster is publishing is left for the next run.
    """
    from social import uploads

    if not uploads.is_configured():
        return
    _refresh_class(record_id)


@task
def redraw_class_months() -> None:
    """Retired (#1865): each class save used to queue this to redraw every month. It draws nothing now, and is
    here only so one the last release queued finishes instead of failing. Delete it in a later release."""


@task
def build_month(kind: str, year: int, month: int) -> None:
    """Build one month's newsletter or catalog, asked for on the Newsletter tab (``MonthBuild.request``, #1865).

    What happened is saved for the tab to show. A build that breaks still fails here, so the Webmasters hear
    of it. Safe to run twice: a second run draws the same month again.
    """
    from social import month_builds

    logger.info("%s %d-%02d: %s", kind, year, month, month_builds.build(kind, year, month))


@task
def refresh_all_class_posts() -> None:
    """The daily refresh of every class's posts, queued by the ``refresh_class_posts`` job (#1865).

    Raises:
        ClassPostsFailed: One or more classes broke; every other class was refreshed first.
    """
    refresh_every_class()


def _upcoming_class_months() -> set[tuple[int, int]]:
    """Every month, Pacific time, with a session of a published public class still ahead: one query."""
    from classes.models import ClassOffering, ClassSession

    starts = ClassSession.objects.filter(
        starts_at__gte=timezone.now(),
        class_offering__status=ClassOffering.Status.PUBLISHED,
        class_offering__is_private=False,
    ).values_list("starts_at", flat=True)
    return {(day.year, day.month) for day in (timezone.localtime(start) for start in starts)}


def release_memory() -> None:
    """Hand the memory a month's drawing used back to the system before the next month starts.

    Pillow's pixels are freed when the pictures go, but glibc keeps the freed pages for the process, so one run
    over every month grew until the 512 MiB worker was killed (bugs/2026-12-23-newsletter-held-every-picture).
    ``malloc_trim`` returns them; it exists only on glibc (Render's Linux), so elsewhere this only collects.
    """
    import ctypes
    import ctypes.util
    import gc

    gc.collect()
    libc = ctypes.util.find_library("c")
    trim = getattr(ctypes.CDLL(libc), "malloc_trim", None) if libc else None
    if trim is not None:
        trim(0)


def _redraw_months(months: set[tuple[int, int]]) -> list[str]:
    """Build each of ``months``' newsletters, then redraw the catalog of each of them and of every open catalog,
    each once. One month that breaks is logged and passed over (#1570 review), and the Newsletter tab says why.
    Returns a line per month."""
    from social import class_posts, month_builds
    from social.models import MonthBuild

    lines = []
    for year, month in sorted(months):
        try:
            outcome = month_builds.build(MonthBuild.Kind.NEWSLETTER, year, month)
        except Exception as error:  # noqa: BLE001  # one month's newsletter must never stop the months after it
            outcome = f"failed ({type(error).__name__}: {error})"
            logger.warning("the %d-%02d newsletter couldn't be built: %s", year, month, type(error).__name__)
        lines.append(f"newsletter {year}-{month:02d}: {outcome}")
        release_memory()
    for year, month in sorted(months | class_posts.open_catalog_months()):
        try:
            outcome = month_builds.build(MonthBuild.Kind.CATALOG, year, month)
        except Exception as error:  # noqa: BLE001  # nor one month's catalog the months after it
            outcome = f"failed ({type(error).__name__}: {error})"
            logger.warning("the %d-%02d catalog couldn't be redrawn: %s", year, month, type(error).__name__)
        lines.append(f"catalog {year}-{month:02d}: {outcome}")
        release_memory()
    return lines


@task
def redraw_post(submission_id: int) -> None:
    """Redraw one post now that no publishing run holds it (#1551): a redraw refused while it was being
    published left its slides stale, and a failed, missed or let-go post is retried from its files.

    A catalog is redrawn by its month, a class post by its class and key; anything else has nothing to redraw.
    Safe to run twice.
    """
    from social import month_builds, uploads
    from social.class_posts import _record_of, file_post
    from social.models import MonthBuild, Submission

    post = Submission.all_objects.filter(pk=submission_id).first()
    if post is None or post.deleted_at is not None or not uploads.is_configured():
        return
    if post.plan_kind == Submission.PlanKind.CATALOG and post.plan_month is not None:
        year, month = post.plan_month.year, post.plan_month.month
        logger.info("catalog %s: %s", post.plan_month, month_builds.build(MonthBuild.Kind.CATALOG, year, month))
        return
    record = _record_of(post) if post.plan_kind == Submission.PlanKind.SINGLE else None
    if record is not None and post.post_key:
        logger.info("class post %s %s: %s", record.pk, post.post_key, file_post(record.pk, post.post_key))


def refresh_every_class() -> list[str]:
    """Refresh the posts of every class with a public run still ahead: the daily backstop (#1551), and part of
    the refile's last step.

    It rolls the 14-day posts forward as dates pass and redraws anything a missed signal or a refused redraw
    left stale. One class that breaks (a missing photo, a refused write) is logged and passed over, so it never
    stops the rest (#1570 review). Returns a line per class.

    Raises:
        ClassPostsFailed: One or more classes broke; every other class was refreshed first (#1865).
    """
    from classes.models import ClassOffering, ClassSession
    from social import uploads

    if not uploads.is_configured():
        return ["the social bucket is not set up"]
    ahead = ClassSession.objects.filter(
        starts_at__gte=timezone.now(),
        class_offering__status=ClassOffering.Status.PUBLISHED,
        class_offering__is_private=False,
    ).values_list("class_offering__class_record_id", flat=True)
    lines: list[str] = []
    failed: list[str] = []
    for record_id in sorted({r for r in ahead if r is not None}):
        try:
            _refresh_class(record_id)
        except Exception as error:  # noqa: BLE001  # one class's trouble must never stop the classes after it
            failed.append(f"class {record_id} ({type(error).__name__})")
            logger.exception("class posts for class %s couldn't be refreshed", record_id)
        else:
            lines.append(f"class {record_id}: refreshed")
    if failed:
        raise ClassPostsFailed(f"{len(failed)} of {len(failed) + len(lines)} classes failed: {', '.join(failed)}")
    return lines


def redraw_every_month() -> list[str]:
    """Build the newsletter and catalog of every month with a public class ahead, and every open catalog: the last
    step of ``refile_class_posts --apply``, run by hand. Nothing scheduled calls it (#1865). A line per month."""
    from social import uploads

    return _redraw_months(_upcoming_class_months()) if uploads.is_configured() else []
