"""A class's dates and its Location, as the one clash check wants them (#1952, ``membership.services.room_clashes``).

A class takes its Location when it goes live, and a class in review is held to the same answer: a draft saves
over a clash, while submitting, approving and publishing it are refused. Editing a class in review or live
checks only the dates, or the Location, that the edit changes. A flexible class and a "pick your date" window
(a session longer than ``LONGEST_CLASS_SESSION``) take no Location.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from classes.models import ClassOffering, ClassSession
from membership.services.location_activity import LONGEST_CLASS_SESSION, ActivityKind, Owner, Span
from membership.services.room_clashes import RoomCheck, RoomTakenError, check_room, taking_room

if TYPE_CHECKING:
    from django.forms import BaseFormSet


@dataclass(frozen=True)
class ClassRoomClaim:
    """The dates a save wants a Location for, beside the ones the class holds there already."""

    offering_id: int
    location_id: int | None
    spans: tuple[Span, ...]
    held: frozenset[Span] = frozenset()
    is_draft: bool = False

    @property
    def _owner(self) -> Owner:
        return Owner(ActivityKind.CLASS, self.offering_id)

    def check(self) -> RoomCheck:
        """What is there on the newly taken dates."""
        return check_room(
            self.location_id,
            self.spans,
            owner=self._owner,
            held=self.held,
            dates=len(self.spans),
            is_draft=self.is_draft,
        )

    def taking(self) -> AbstractContextManager[RoomCheck]:
        """Run the body's save only if the dates are still free, under the floor's lock; see :func:`taking_room`."""
        return taking_room(self.location_id, self.spans, owner=self._owner, held=self.held, dates=len(self.spans))


def spans_of(dates: Iterable[tuple[datetime, datetime]]) -> tuple[Span, ...]:
    """The dates that take a room: every one but a "pick your date" window."""
    return tuple(
        Span.of(starts, ends).to_the_minute() for starts, ends in dates if ends - starts <= LONGEST_CLASS_SESSION
    )


def saved_spans(offering_id: int) -> tuple[Span, ...]:
    """The saved dates of a class."""
    sessions = ClassSession.objects.filter(class_offering_id=offering_id)
    return spans_of(sessions.values_list("starts_at", "ends_at"))


def posted_spans(formset: BaseFormSet[Any]) -> tuple[Span, ...]:
    """The dates a valid scheduler post keeps."""
    rows = [form.cleaned_data for form in formset.forms if form.cleaned_data and not form.cleaned_data["DELETE"]]
    return spans_of((row["starts_at"], row["ends_at"]) for row in rows)


def whole_claim(offering: ClassOffering) -> ClassRoomClaim:
    """Every saved date of a class, for submitting, approving and publishing it."""
    spans = () if offering.is_flexible or offering.area_id is None else saved_spans(offering.pk)
    is_draft = offering.status == ClassOffering.Status.DRAFT
    return ClassRoomClaim(offering.pk, offering.area_id, spans, is_draft=is_draft)


def edit_claim(
    offering: ClassOffering, formset: BaseFormSet[Any] | None, *, going_live: bool = False
) -> ClassRoomClaim:
    """What saving ``offering``, carrying the posted Location and model, with the posted dates would newly take.

    Args:
        offering: The form's instance once it is valid; unsaved for a new class.
        formset: The valid dates posted with it, or None when the save leaves the saved dates alone.
        going_live: The same request publishes it. Otherwise only a class in review or live takes anything.
    """
    nothing = ClassRoomClaim(offering.pk or 0, None, ())
    takes = going_live or offering.status in (ClassOffering.Status.PENDING, ClassOffering.Status.PUBLISHED)
    if not takes or offering.is_flexible or offering.area_id is None:
        return nothing
    if offering.pk is None:
        return ClassRoomClaim(0, offering.area_id, posted_spans(formset) if formset is not None else (), is_draft=True)
    saved = saved_spans(offering.pk)
    same_place = ClassOffering.objects.filter(pk=offering.pk, area_id=offering.area_id).exists()
    return ClassRoomClaim(
        offering.pk,
        offering.area_id,
        saved if formset is None else posted_spans(formset),
        held=frozenset(saved) if same_place and not going_live else frozenset(),
    )


def ensure_room_free(offering: ClassOffering) -> None:
    """Refuse a class whose Location is taken on any of its dates.

    Raises:
        RoomTakenError: Something closes the space then.
    """
    check = whole_claim(offering).check()
    if check.refuses:
        raise RoomTakenError(check)
