"""Management command to give Financials from the server, whoever holds it now (#1892).

A holder can also give it on the member's Permissions tab. ``--by`` (an admin with a login
account) is named in the permission row (#1361).
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from membership import financials
from membership.management.by_option import add_by_argument, find_member, resolve_by


class Command(BaseCommand):
    """Give one member Financials."""

    help = "Give a member Financials."

    def add_arguments(self, parser: CommandParser) -> None:
        """Define the options."""
        parser.add_argument("--member", required=True, help="Email of the member to give Financials to.")
        add_by_argument(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        """Execute the command."""
        email: str = options["member"]
        _by_member, by = resolve_by(options["by"])
        member = find_member(email)
        if member is None:
            raise CommandError(f"No member found with email '{email}'.")
        try:
            financials.give_from_server(member, by=by)
        except financials.FinancialsGrantError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(self.style.SUCCESS(f"{member} now holds Financials."))
