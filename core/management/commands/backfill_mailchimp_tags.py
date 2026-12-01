"""Write the Mailchimp exclusion tags once for contacts already in the audience (#1396)."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING, Any

from django.core.management.base import BaseCommand, CommandError

from core.integrations.mailchimp import MailchimpClient, TagWrite
from core.mailchimp_tags import EXCLUSION_TAGS, exclusion_backfill

if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    help = (
        "Add member, former-member, second-time-student and has-booked-tour in Mailchimp to every "
        "contact the portal knows who should carry them. Tags only: never a series start tag, never "
        "removes a tag, and never adds or resubscribes anyone (a contact not on the list is skipped). "
        "Safe to run again."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--dry-run", action="store_true", help="Count what would be written; send nothing.")

    def handle(self, *args: Any, **options: Any) -> None:
        backfill = exclusion_backfill()
        per_tag = Counter(tag for tags in backfill.values() for tag in tags)
        self.stdout.write(f"{len(backfill)} contact(s) carry at least one exclusion tag:")
        for tag in EXCLUSION_TAGS:
            self.stdout.write(f"  {tag}: {per_tag[tag]}")
        if options["dry_run"]:
            self.stdout.write("Dry run: nothing was sent to Mailchimp.")
            return
        client = MailchimpClient.from_site_config()
        if not client.enabled:
            raise CommandError("Mailchimp is not set up here, so nothing was sent.")
        results = Counter(
            client.update_member_tags(email, active=tags, inactive=[]) for email, tags in backfill.items()
        )
        self.stdout.write(
            f"Tagged {results[TagWrite.OK]}, not on the list {results[TagWrite.NOT_IN_AUDIENCE]}, "
            f"failed {results[TagWrite.FAILED]}."
        )
        if results[TagWrite.FAILED]:
            raise CommandError("Some writes failed (see the log). Run it again: tagging twice changes nothing.")
