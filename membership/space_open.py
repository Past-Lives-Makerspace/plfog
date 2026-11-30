"""Whether a booking leaves its space open to other members while it runs (#512 part 4).

Events, classes, orientation slots and equipment reservations each carry ``space_open`` and an
optional one line ``space_note``. The calendar draws a door on an open item and a line under it;
the guild page's room light reads them: green while nothing is on, yellow while everything on
leaves the space open, red while one thing on closes it. Seats are never read.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.db import models

#: The checkbox's label, the same on every form that sets it.
SPACE_OPEN_LABEL = "Space is still open to others while this takes place"

#: What an open booking reads on the calendar list and on its page.
SPACE_OPEN_LINE = "Space still open to others"

#: A note is one line.
SPACE_NOTE_MAX_LENGTH = 140


def space_open_field(*, default: bool) -> models.BooleanField:
    """The ``space_open`` column: on for events and classes, off for orientations and reservations."""
    return models.BooleanField(
        default=default,
        # The database fills it too, so a release still serving during the deploy can insert a row (STANDARDS §10).
        db_default=default,
        verbose_name=SPACE_OPEN_LABEL,
        help_text=(
            "On: other members can still use the space while this runs, and the guild page's light "
            "shows yellow. Off: the space is closed to others, and the light shows red."
        ),
    )


def space_note_field() -> models.CharField:
    """The optional one line ``space_note`` shown under the open line ("Front tables only")."""
    return models.CharField(
        max_length=SPACE_NOTE_MAX_LENGTH,
        blank=True,
        default="",
        db_default="",
        verbose_name="Note about the space",
        help_text="Optional, one line: what is still free or what is taken, e.g. Both presses are free.",
    )


@dataclass(frozen=True)
class SpaceUse:
    """What a booking made in code says about its space: open or closed, and the note.

    A reservation, a checkout hold and a manager's hold are made by service functions rather
    than a ModelForm save, so their form hands one of these through.
    """

    open: bool = False
    note: str = ""


#: A booking that closes its space and says nothing more: a reservation's default.
CLOSED = SpaceUse()
