"""The seam other parts hang off a booking's life (#948).

:data:`tour_booking_changed` is sent once the transaction that booked, moved or cancelled a
:class:`~tours.models.TourBooking` has committed, never before, so a receiver never sees a
change that rolled back. Part 5 (#951) connects the guide's Google Calendar sync here; the
visitor and guide emails are sent by :mod:`tours.notify` directly, since the booking service
knows it wants them.

Arguments: ``booking`` (the saved row) and ``change``, one of :data:`BOOKED`, :data:`MOVED`,
:data:`CANCELLED`, or for a guide who confirms first (#1166) :data:`REQUESTED`, :data:`CONFIRMED`,
:data:`DECLINED`, :data:`LAPSED` and :data:`HANDED_OFF` (#1409), and for a No preference request (#1255) :data:`TAKEN`. A move also passes ``previous_guide`` and ``previous_starts_at``; a move to
another guide's tour (a visitor's, or an admin's reassignment, #949) has ``previous_guide`` apart
from ``booking.guide``. A change a Tour Guide or an admin made from the Tours page (#949) also
passes ``actor`` (the User) and ``staff_message``; receivers take ``**kwargs``.
"""

from __future__ import annotations

from django.dispatch import Signal

BOOKED = "booked"
MOVED = "moved"
CANCELLED = "cancelled"
#: A visitor asked for a tour of a guide who confirms first (#1166): it holds its seats, unconfirmed.
REQUESTED = "requested"
#: The guide (or an admin) confirmed a request: from here on it is a booked tour.
CONFIRMED = "confirmed"
#: The guide declined a request and no other guide could take it (#1510): it was cancelled, its seats free again.
DECLINED = "declined"
#: Nobody answered a request by its hand off moment, and no other guide was free then: it was cancelled.
LAPSED = "lapsed"
#: Nobody answered a request by its hand off moment (#1409), or its guide declined it (#1510): it went
#: to another guide free then, booked. Passes ``previous_guide``, the guide it left, and for a Decline
#: ``actor`` (who declined) with ``tell_visitor`` False.
HANDED_OFF = "handed_off"
#: Another guide confirmed a No preference request first (#1255): this guide's copy of it was cancelled.
TAKEN = "taken"

tour_booking_changed = Signal()
