"""Management command to set a member's FOG role.

Goes through :meth:`Member.set_fog_role`, the logged path: ``--by`` (a fog admin with a login
account) is checked and named in the permission row when Admin turns on or off (#1361).
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from membership.management.by_option import add_by_argument, resolve_by
from membership.models import Member


class Command(BaseCommand):
    """Set the fog_role for a member identified by email."""

    help = "Set a member's FOG role (member, admin)."

    def add_arguments(self, parser: CommandParser) -> None:
        """Define positional arguments."""
        parser.add_argument("email", type=str, help="Email address of the member.")
        parser.add_argument(
            "role",
            type=str,
            choices=[c.value for c in Member.FogRole],
            help="FOG role to assign.",
        )
        add_by_argument(parser)

    def handle(self, *args: Any, **options: Any) -> None:
        """Execute the command."""
        email: str = options["email"]
        role: str = options["role"]
        by_member, _by = resolve_by(options["by"])

        try:
            member = Member.objects.get(_pre_signup_email=email)
        except Member.DoesNotExist:
            raise CommandError(f"No member found with email '{email}'.")

        old_role = member.get_fog_role_display()
        try:
            # Also syncs is_staff and takes the Admin badge back on a demotion (#1167).
            member.set_fog_role(role, changed_by=by_member)
        except PermissionError as error:
            raise CommandError(f"--by {options['by']}: {error}") from error

        new_role = member.get_fog_role_display()
        self.stdout.write(f"{member} — fog_role changed from '{old_role}' to '{new_role}'.")
