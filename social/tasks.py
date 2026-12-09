"""Background work for the Social Media tab: keeping each class's post in step with its class (Morlock, 2026-12-05)."""

from __future__ import annotations

import logging

from django.tasks import task

logger = logging.getLogger(__name__)


@task
def refresh_class_posts(record_id: int) -> None:
    """Build, update or take down the class's post for every month it has runs in (``social.class_posts``),
    then every month's catalog that could have changed: this class's months and every open catalog.

    Each month's catalog is redrawn once a run. Safe to run twice: a second run finds the post the first one
    filed and updates it in place. A post the auto poster is publishing is left for the next run.
    """
    from social import uploads
    from social.class_posts import file_catalog, file_class_post, months_for, open_catalog_months
    from social.newsletter import build as build_newsletter

    if not uploads.is_configured():
        return
    record_months = months_for(record_id)
    for year, month in sorted(record_months):
        outcome = file_class_post(record_id, year, month)
        logger.info("class post %s %d-%02d: %s", record_id, year, month, outcome)
        logger.info("newsletter %d-%02d: %s", year, month, build_newsletter(year, month))
    # Every open catalog too, not only this class's months: a run deleted or moved leaves a month this class
    # no longer names, and its catalog (perhaps stuck on render_error) must still be redrawn (#1551).
    for year, month in sorted(record_months | open_catalog_months()):
        logger.info("catalog %d-%02d: %s", year, month, file_catalog(year, month))
