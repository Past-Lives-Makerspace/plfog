"""Counting how far people get in the class sign-up form (#1937): what a visit is, and when a part counts.

One visitor, one class, counted once per part. The visitor's own session remembers, per class (all its
dates are one class), the day the visit opened the form and the furthest part it reached; what is stored
for good is a total per day (:class:`classes.models.CheckoutCount`), which names nobody. The rules:

- Every part of a visit counts on the day the visit opened, so a month's numbers never rise down the list.
- Reaching a part counts the parts before it that this visit had not reached.
- The browser reports the parts up to Pressed Next (``static/js/checkout_counts.js``), and Next itself only
  when the browser refused it. A Next that arrives, the payment page and a free sign-up are counted here.
- A paid sign-up counts when its payment confirms. The Checkout carries the visit's day
  (:func:`checkout_metadata`), so a sign-up staff confirm by hand, which has none, is not counted.
- A waitlist visit counts nothing: the register view never calls in here for one.

Counting never touches the sign-up: every function here logs its own failure and returns.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from functools import wraps
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone

from classes.models import CheckoutCount, ClassOffering, Registration

if TYPE_CHECKING:
    from django.forms import BaseForm
    from django.http import HttpRequest, HttpResponse

logger = logging.getLogger(__name__)

Part = CheckoutCount.Part
Reason = CheckoutCount.Reason

PARTS: tuple[Part, ...] = tuple(Part)
#: What the browser may report; the payment page and Signed up are the server's to know.
BROWSER_PARTS: tuple[Part, ...] = PARTS[: PARTS.index(Part.NEXT) + 1]

#: The session key holding ``{class id: {"day": ..., "part": ...}}``.
SESSION_KEY = "checkout_visits"
#: The Checkout metadata key carrying the day the visit opened the form.
METADATA_KEY = "checkout_day"

#: The reason a field gives when it refuses Next, by how its name starts (``seat-0-email``, ``custom_q_7``).
FIELD_REASONS: tuple[tuple[str, Reason], ...] = (
    ("first_name", Reason.NAME),
    ("last_name", Reason.NAME),
    ("email", Reason.EMAIL),
    ("price_option", Reason.OPTION),
    ("seat-", Reason.GUEST),
    ("custom_q_", Reason.QUESTION),
    ("discount_code", Reason.DISCOUNT),
    ("liability_signature", Reason.SIGNATURE),
    ("accepts_liability", Reason.AGREEMENT),
    ("accepts_model_release", Reason.PHOTO),
)
#: What the email field says of an address that is itself fine to read.
_EMAIL_TYPED_WRONG = frozenset({"required", "invalid"})


def _never_raises[**P](count: Callable[P, None]) -> Callable[P, None]:
    """Log and swallow whatever goes wrong while counting, so the sign-up beside it carries on."""

    @wraps(count)
    def counted(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            count(*args, **kwargs)
        except Exception:
            logger.exception("Could not count a step of a class sign-up.")

    return counted


class _Visit(NamedTuple):
    """One visitor's visit to one class's form: the day it opened, and the furthest part it reached."""

    day: date
    part: Part | None

    @property
    def steps_done(self) -> int:
        """How many parts the visit has reached."""
        return 0 if self.part is None else PARTS.index(self.part) + 1


def _visit(request: HttpRequest, offering: ClassOffering) -> _Visit:
    """This visitor's visit to the class, or one opening today."""
    kept = request.session.get(SESSION_KEY, {}).get(str(offering.class_record_id))
    if kept is None:
        return _Visit(timezone.localdate(), None)
    return _Visit(date.fromisoformat(kept["day"]), Part(kept["part"]))


def _keep(request: HttpRequest, offering: ClassOffering, visit: _Visit) -> None:
    """Remember ``visit`` on the visitor's session."""
    visits = request.session.get(SESSION_KEY, {})
    kept = {"day": visit.day.isoformat(), "part": str(visit.part)}
    request.session[SESSION_KEY] = {**visits, str(offering.class_record_id): kept}


@_never_raises
def reach(request: HttpRequest, offering: ClassOffering, part: Part, reasons: Iterable[Reason] = ()) -> None:
    """Count ``part`` for this visitor, with every part before it not counted yet, and why Next was refused.

    A part counts once a visit; a reason counts once each time Next is pressed.
    """
    visit = _visit(request, offering)
    reached = PARTS[visit.steps_done : PARTS.index(part) + 1]
    given = set(reasons)
    keys = [*reached, *(reason for reason in Reason if reason in given)]
    if not keys:
        return
    CheckoutCount.objects.add(visit.day, keys)
    if reached:
        _keep(request, offering, visit._replace(part=part))


@_never_raises
def report(request: HttpRequest, offering: ClassOffering, part: Part, reasons: Iterable[Reason]) -> None:
    """:func:`reach` for a report the browser sends beside the page, which may cross a sign-up on its way.

    Saving a session writes all of it, so an old copy saved late would undo what the sign-up wrote meanwhile
    (which registrations this browser made). The session row is locked, read again and saved before the
    lock goes. A visitor with no session yet has nothing to undo and is saved the ordinary way.
    """
    with transaction.atomic():
        key = request.session.session_key
        if key is None or not Session.objects.select_for_update().filter(session_key=key).exists():
            reach(request, offering, part, reasons)
            return
        request.session = latest = type(request.session)(key)
        reach(request, offering, part, reasons)
        if latest.modified:
            latest.save()
            latest.modified = False


@_never_raises
def press_next(request: HttpRequest, offering: ClassOffering, made_here: Iterable[int]) -> None:
    """Count a Next that reached the server.

    ``made_here`` are the registrations this browser made. One confirmed in this class means the visit's
    sign-up was counted when it was paid, so the visit is over and a second one counts nothing more.
    """
    visit = _visit(request, offering)
    runs = Registration.objects.filter(class_offering__class_record=offering.class_record_id)
    if visit.part != Part.SIGNED_UP and runs.filter(pk__in=made_here, status=Registration.Status.CONFIRMED).exists():
        _keep(request, offering, visit._replace(part=Part.SIGNED_UP))
        return
    reach(request, offering, Part.NEXT)


def reason_for_field(name: str) -> Reason:
    """The reason a field called ``name`` gives when it refuses Next."""
    return next((reason for start, reason in FIELD_REASONS if name.startswith(start)), Reason.OTHER)


def reasons_in(form: BaseForm) -> set[Reason]:
    """Why our own checks refused ``form``: an error's code when it is a reason, else its field's."""
    reasons = set()
    for field, errors in form.errors.as_data().items():
        for error in errors:
            if error.code in Reason.values:
                reasons.add(Reason(error.code))
            elif field == "email" and error.code not in _EMAIL_TYPED_WRONG:
                reasons.add(Reason.EMAIL_REFUSED)
            else:
                reasons.add(reason_for_field(field))
    return reasons


@_never_raises
def refuse(request: HttpRequest, offering: ClassOffering, form: BaseForm) -> None:
    """Count why the form came back instead of going on."""
    reach(request, offering, Part.NEXT, reasons_in(form))


@_never_raises
def refuse_if_sent_back(request: HttpRequest, offering: ClassOffering, response: HttpResponse) -> None:
    """Count a Next answered with the form again: the price, seats or credit had moved since it was drawn."""
    if urlsplit(response.get("Location", "")).path == request.path:
        reach(request, offering, Part.NEXT, [Reason.CHANGED])


def checkout_metadata(request: HttpRequest, offering: ClassOffering) -> dict[str, str]:
    """What the visit's Stripe Checkout carries so its payment counts as Signed up; nothing for a visit already counted."""
    try:
        visit = _visit(request, offering)
    except Exception:
        logger.exception("Could not read the visit of a class sign-up.")
        return {}
    if visit.part in (None, Part.SIGNED_UP):
        return {}
    return {METADATA_KEY: visit.day.isoformat()}


def count_paid(registration: Registration, session: Mapping[str, Any]) -> None:
    """Count a sign-up that came through the form, once its confirm commits.

    Called with the registration and its class locked, by whatever learned of the payment: the webhook, a
    delayed payment settling or the sweep. A group order is one sign-up, so only its first seat to confirm
    counts. Waiting for the commit keeps the total's row out of the payment's locks, and a payment that
    rolls back counts nothing.
    """
    day = (session.get("metadata") or {}).get(METADATA_KEY)
    if not day:
        return
    seats = Registration.objects.filter(stripe_session_id=session["id"], status=Registration.Status.CONFIRMED)
    if not seats.exclude(pk=registration.pk).exists():
        transaction.on_commit(lambda: _count_signed_up(day))


@_never_raises
def _count_signed_up(day: str) -> None:
    CheckoutCount.objects.add(date.fromisoformat(day), [Part.SIGNED_UP])
