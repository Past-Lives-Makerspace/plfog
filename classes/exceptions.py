"""Domain exceptions for the classes app."""

from __future__ import annotations


class RegistrationStateError(Exception):
    """Raised when a roster action is attempted against a registration in the wrong state.

    Views catch this and surface the message as an error toast (with a fresh row
    partial so stale rows self-heal) — never a 500. The message is member-staff
    facing plain language.
    """


class GiftRefusedError(Exception):
    """Raised when Gift a Class cannot seat the person (#1703).

    The class filled, closed, or that email already holds a seat in it. The message is
    plain language for the instructor or admin giving the seat; nothing was created.
    """

    def __init__(self, message: str, *, field: str) -> None:
        super().__init__(message)
        self.field = field
        """The Gift a Class form field the refusal belongs under: ``offering`` or ``email``."""


class PlacesTakenError(Exception):
    """Raised when a price option's places went to someone else while the form was open (#1842).

    The message is the sentence the Register page shows; nothing was created.
    """
