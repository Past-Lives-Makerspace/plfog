"""Background work for the Social Media tab: keeping each class's post in step with its class (Morlock, 2026-12-05)."""

from __future__ import annotations

import logging

from django.tasks import task

logger = logging.getLogger(__name__)


@task
def refresh_class_posts(record_id: int) -> None:
    """Build, update or take down the class's post for every month it has runs in (``social.class_posts``).

    Safe to run twice: a second run finds the post the first one filed and updates it in place.
    """
    from social import uploads
    from social.class_posts import file_catalog, file_class_post, months_for
    from social.newsletter import build as build_newsletter

    if not uploads.is_configured():
        return
    for year, month in sorted(months_for(record_id)):
        outcome = file_class_post(record_id, year, month)
        logger.info("class post %s %d-%02d: %s", record_id, year, month, outcome)
        logger.info("catalog %d-%02d: %s", year, month, file_catalog(year, month))
        logger.info("newsletter %d-%02d: %s", year, month, build_newsletter(year, month))
