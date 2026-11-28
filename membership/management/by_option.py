"""The ``--by <email>`` option the permission commands share (#1361).

A command that turns a permission on or off writes a permission row, and that row names a person,
never "System". ``--by`` is the admin running the command: a member found by email (a linked
address or the pre-signup one) who has a login account.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.management.base import CommandError, CommandParser

from membership.models import Member

if TYPE_CHECKING:
    from django.contrib.auth.models import User

BY_HELP = "Email of the admin making the change, named in the activity log."


def add_by_argument(parser: CommandParser, *, required: bool = True) -> None:
    """Add the ``--by`` option to a command's parser, required unless the command decides itself."""
    parser.add_argument("--by", required=required, help=BY_HELP)


def find_member(email: str) -> Member | None:
    """The member with this email: a linked account's address first, then a pre-signup one."""
    return (
        Member.objects.filter(user__email__iexact=email).first()
        or Member.objects.filter(_pre_signup_email__iexact=email).first()
    )


def resolve_by(email: str) -> tuple[Member, User]:
    """The member ``--by`` names and their login account.

    Raises:
        CommandError: Nobody has that email, or they have no login account to credit.
    """
    member = find_member(email)
    if member is None:
        raise CommandError(f"No member found with email '{email}'.")
    if member.user is None:
        raise CommandError(f"{email} has no login account, so the change cannot be credited to them.")
    return member, member.user
