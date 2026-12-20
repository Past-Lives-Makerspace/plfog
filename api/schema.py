"""How every ``/api/v1/`` operation describes itself in the OpenAPI schema (#1791).

Each operation gets a one line summary and a description that opens with its auth, in one of
the three phrases below, so a frontend developer reading ``/api/v1/docs/`` knows before they
call it whether it needs no token, any member's token or an admin token. A spec walks the
schema and fails on an operation that names none of them.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from drf_spectacular.utils import extend_schema

F = TypeVar("F", bound=Callable[..., Any])

#: Open to anyone, with or without a token.
NO_AUTH = "none."
#: Any signed in member's token (``IsAuthenticated``, or a read under ``IsFogAdminOrReadOnly``).
MEMBER_TOKEN = "any member's token."
#: A token whose member has the admin role, or a superuser's (``IsFogAdmin``).
ADMIN_TOKEN = "an admin token."

AUTH_LEVELS = (NO_AUTH, MEMBER_TOKEN, ADMIN_TOKEN)


def operation(summary: str, auth: str, detail: str = "", **kwargs: Any) -> Callable[[F], F]:
    """``extend_schema`` with the summary, the auth line and any ``detail`` below it."""
    description = f"Auth: {auth}"
    if detail:
        description = f"{description}\n\n{detail}"
    return extend_schema(summary=summary, description=description, **kwargs)
