"""Publish the Content Calendar's posts to Instagram as their day and time arrive (#1545, ``social.autopost``),
then file any post made outside the portal onto the calendar (#1605, ``social.instagram_sync``).

Publishing is switched off by default (``SocialSettings.auto_publish``; Morlock, 2026-12-19: posts go out from
Meta Business Suite and the portal is the calendar). Filing posts made outside the portal runs either way.

Run every 15 minutes by ``run_scheduled_tasks`` (registered in ``core/scheduled_jobs.py``); safe to
run again or alongside another run, because each post is claimed before anything goes to Meta.
"""

from __future__ import annotations

import logging
from typing import Any

from django.core.management.base import BaseCommand

from social import autopost, instagram_sync

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Publish scheduled Content Calendar posts to Instagram, then file posts made outside the portal."

    def handle(self, *args: Any, **options: Any) -> None:
        for line in autopost.run():
            self.stdout.write(f"  {line}")
        try:
            synced = instagram_sync.run()
        except Exception:
            # Instagram unreachable for the post list must not fail the publishing job; next run tries again.
            logger.exception("Couldn't read Instagram's recent posts for the Content Calendar")
            synced = ["Couldn't read Instagram's recent posts; trying again next run."]
        for line in synced:
            self.stdout.write(f"  {line}")
