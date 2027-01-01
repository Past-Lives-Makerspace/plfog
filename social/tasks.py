"""Retired background work of the Social Media tab (#1946).

The portal drew class posts, catalogs and newsletters here until it stopped drawing pictures. Each task is
kept, doing nothing, only so one the last release queued finishes instead of failing on a missing import.
Delete them in a later release.
"""

from __future__ import annotations

from django.tasks import task


@task
def refresh_class_posts(record_id: int) -> None:
    """Retired (#1946): a class save queued this to redraw the class's posts."""


@task
def redraw_post(submission_id: int) -> None:
    """Retired (#1946): the auto poster queued this to redraw a post it let go."""


@task
def refresh_all_class_posts() -> None:
    """Retired (#1946): the daily ``refresh_class_posts`` job queued this."""


@task
def build_month(kind: str, year: int, month: int) -> None:
    """Retired (#1946): the Newsletter tab's Build button queued this."""


@task
def redraw_class_months() -> None:
    """Retired (#1865): each class save used to queue this to redraw every month."""
