"""Post a test error alert through the error alert handler, to prove delivery on production (#1693).

It goes through the handler ``LOGGING`` installed, so it proves the wiring as well as the
webhook. The message carries the time, which makes its fingerprint new on every run: a test is
never held back by the 6 hour throttle.
"""

from __future__ import annotations

import logging
import sys
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.error_alerts import installed_handler
from core.events.discord import PostOutcome

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Post a test alert to the errors channel (ERROR_ALERTS_WEBHOOK_URL) through the error alert handler."

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.ERROR_ALERTS_WEBHOOK_URL:
            raise CommandError("ERROR_ALERTS_WEBHOOK_URL is blank, so error alerts are off.")
        handler = installed_handler()
        if handler is None:
            raise CommandError("The error alert handler is not on the root logger; check LOGGING in plfog/settings.py.")

        message = f"Test error alert from send_test_error_alert at {timezone.now():%Y-%m-%d %H:%M:%S} UTC"
        try:
            raise RuntimeError("This is a test; nothing is broken.")
        except RuntimeError:
            record = logger.makeRecord(logger.name, logging.ERROR, __file__, 0, message, (), sys.exc_info())

        outcome = handler.send_now(record)
        if outcome != PostOutcome.SENT:
            raise CommandError(f"The test alert was not sent: {outcome}.")
        self.stdout.write(self.style.SUCCESS("Sent a test alert to the errors channel."))
