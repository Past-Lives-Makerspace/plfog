"""Background work for the Social Media tab: keeping each class's post in step with its class (Morlock, 2026-12-05)."""

from __future__ import annotations

import logging

from django.tasks import task
from django.utils import timezone

logger = logging.getLogger(__name__)


def _refresh_class(record_id: int, *, month_wide: bool = True) -> set[tuple[int, int]]:
    """File, redraw or take down every post of one class; with ``month_wide``, also rebuild its months'
    newsletters and redraw its months' catalogs and every open one. Returns the class's months.

    Without ``month_wide`` the caller draws each month once after every class (``refresh_every_class``): a
    month's newsletter and catalog load every class's photo in it, so drawing them per class ran the daily
    refresh out of memory (2026-12-10).
    """
    from social.class_posts import file_catalog, file_post, keys_for, months_for, open_catalog_months
    from social.newsletter import build as build_newsletter

    for key in keys_for(record_id):
        logger.info("class post %s %s: %s", record_id, key, file_post(record_id, key))
    record_months = months_for(record_id)
    if month_wide:
        for year, month in sorted(record_months):
            logger.info("newsletter %d-%02d: %s", year, month, build_newsletter(year, month))
        # Every open catalog too, not only this class's months: a run deleted or moved leaves a month this class
        # no longer names, and its catalog (perhaps stuck on render_error) must still be redrawn (#1551).
        for year, month in sorted(record_months | open_catalog_months()):
            logger.info("catalog %d-%02d: %s", year, month, file_catalog(year, month))
    return record_months


@task
def refresh_class_posts(record_id: int) -> None:
    """File, redraw or take down every post the class gets (``social.class_posts.keys_for``: one a month for a
    series, one every 14 days for a class run on single days, #1551), then every month's catalog that could
    have changed: this class's months and every open catalog.

    Each month's catalog is redrawn once a run. Safe to run twice: a second run finds the posts the first one
    filed and updates them in place. A post the auto poster is publishing is left for the next run.
    """
    from social import uploads

    if not uploads.is_configured():
        return
    _refresh_class(record_id)


@task
def redraw_post(submission_id: int) -> None:
    """Redraw one post now that no publishing run holds it (#1551): a redraw refused while it was being
    published left its slides stale, and a failed, missed or let-go post is retried from its files.

    A catalog is redrawn by its month, a class post by its class and key; anything else has nothing to redraw.
    Safe to run twice.
    """
    from social import uploads
    from social.class_posts import _record_of, file_catalog, file_post
    from social.models import Submission

    post = Submission.all_objects.filter(pk=submission_id).first()
    if post is None or post.deleted_at is not None or not uploads.is_configured():
        return
    if post.plan_kind == Submission.PlanKind.CATALOG and post.plan_month is not None:
        logger.info("catalog %s: %s", post.plan_month, file_catalog(post.plan_month.year, post.plan_month.month))
        return
    record = _record_of(post) if post.plan_kind == Submission.PlanKind.SINGLE else None
    if record is not None and post.post_key:
        logger.info("class post %s %s: %s", record.pk, post.post_key, file_post(record.pk, post.post_key))


def refresh_every_class() -> list[str]:
    """Refresh every class with a public run still ahead, then each of their months' newsletters and every
    catalog they or the calendar hold, each once: the daily backstop (#1551), and the refile's last step.

    It rolls the 14-day posts forward as dates pass and redraws anything a missed signal or a refused redraw
    left stale. One class or catalog that breaks (a missing photo, a refused write) is logged and passed over,
    so it never stops the rest (#1570 review). Returns a line per class and catalog for the job's log.
    """
    from classes.models import ClassOffering, ClassSession
    from social import class_posts, uploads
    from social.newsletter import build as build_newsletter

    if not uploads.is_configured():
        return ["the social bucket is not set up"]
    ahead = ClassSession.objects.filter(
        starts_at__gte=timezone.now(),
        class_offering__status=ClassOffering.Status.PUBLISHED,
        class_offering__is_private=False,
    ).values_list("class_offering__class_record_id", flat=True)
    lines = []
    months: set[tuple[int, int]] = set()
    for record_id in sorted({r for r in ahead if r is not None}):
        try:
            months |= _refresh_class(record_id, month_wide=False)
        except Exception as error:  # noqa: BLE001  # one class's trouble must never stop the classes after it
            lines.append(f"class {record_id}: failed ({type(error).__name__}: {error})")
            logger.warning("class posts for class %s couldn't be refreshed: %s", record_id, type(error).__name__)
        else:
            lines.append(f"class {record_id}: refreshed")
    for year, month in sorted(months):
        try:
            outcome = build_newsletter(year, month)
        except Exception as error:  # noqa: BLE001  # nor one month's newsletter the months after it
            outcome = f"failed ({type(error).__name__}: {error})"
            logger.warning("the %d-%02d newsletter couldn't be built: %s", year, month, type(error).__name__)
        lines.append(f"newsletter {year}-{month:02d}: {outcome}")
    for year, month in sorted(months | class_posts.open_catalog_months()):
        try:
            outcome = class_posts.file_catalog(year, month)
        except Exception as error:  # noqa: BLE001  # nor one month's catalog the months after it
            outcome = f"failed ({type(error).__name__}: {error})"
            logger.warning("the %d-%02d catalog couldn't be redrawn: %s", year, month, type(error).__name__)
        lines.append(f"catalog {year}-{month:02d}: {outcome}")
    return lines
