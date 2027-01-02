"""Counting how far people get in the class sign-up form (#1937): what a visit is, and when a part counts.

A visit is one visitor's attempt at one sign-up for a class, all its dates together, and counts each part
once. The visitor's own session remembers, per class, the day the visit opened the form, the furthest part
it reached and the sign-ups it took to payment; what is stored for good is a total per day, for every class
together (:class:`classes.models.CheckoutCount`) and for each one (:class:`classes.models.ClassCheckoutCount`),
which names nobody. The rules:

- Every part of a visit counts on the day the visit opened, so a month's numbers never rise down the list.
- Reaching a part counts the parts before it that this visit had not reached.
- Opening or reloading the form never starts another visit. Pressing Next does, counted from Opened today,
  once a sign-up of the last visit was ever confirmed or has a Checkout on other dates
  (:meth:`_Visit.is_over`), so a second seat or a class taken again is an attempt of its own.
- The browser reports the parts up to Pressed Next (``static/js/checkout_counts.js``), and Next itself only
  when the browser refused it. A Next that arrives, the payment page and a free sign-up are counted here.
- A paid sign-up counts when its payment confirms. The Checkout carries the visit's day
  (:func:`checkout_metadata`), so a sign-up staff confirm by hand, which has none, is not counted.
- A crawler counts nothing (:func:`is_crawler`): the class pages are public, and one that runs a page's
  scripts reports it opened like a person's browser does.
- A waitlist visit counts nothing: the register view never calls in here for one.

Counting never touches the sign-up: every function here logs its own failure and returns.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from functools import wraps
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from classes.models import WENT_BACK_CANCEL_REASON, CheckoutCount, ClassOffering, Registration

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


#: How a crawler names itself in its user agent: its kind, or the "+http" address explaining it. Not a
#: Cubot, which is a make of phone.
_CRAWLER = re.compile(r"(?<!cu)bot|crawl|spider|indexer|externalhit|externalagent|\+https?:", re.IGNORECASE)


def is_crawler(request: HttpRequest) -> bool:
    """Whether the request says it comes from a crawler, like Meta's or Google's. One that hides is not caught."""
    return _CRAWLER.search(request.headers.get("User-Agent", "")) is not None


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
    """One sign-up attempt: the day it opened, the furthest part it reached and the sign-ups it took to payment."""

    day: date
    part: Part | None
    signups: tuple[int, ...] = ()

    @property
    def steps_done(self) -> int:
        """How many parts the visit has reached."""
        return 0 if self.part is None else PARTS.index(self.part) + 1

    def is_over(self, offering: ClassOffering) -> bool:
        """Whether a Next pressed for ``offering`` belongs to another attempt.

        It does once a sign-up of this visit was ever confirmed, whatever became of it since, or has a Checkout
        on other dates, which can still be paid: one the buyer went back from is closed. The same unpaid
        sign-up resumed, or an order started again on the same dates, goes on with this one.
        """
        if not self.signups:
            return False
        went_back = Q(cancellation_reason=WENT_BACK_CANCEL_REASON)
        elsewhere = ~Q(class_offering=offering) & ~Q(stripe_session_id="") & ~went_back
        made = Registration.objects.filter(pk__in=self.signups)
        return made.filter(Q(confirmed_at__isnull=False) | elsewhere).exists()


def _opening() -> _Visit:
    return _Visit(timezone.localdate(), None)


def _visit(request: HttpRequest, offering: ClassOffering) -> _Visit:
    """This visitor's visit to the class, or one opening today."""
    kept = request.session.get(SESSION_KEY, {}).get(str(offering.class_record_id))
    if kept is None:
        return _opening()
    return _Visit(date.fromisoformat(kept["day"]), Part(kept["part"]), tuple(kept["signups"]))


def _keep(request: HttpRequest, offering: ClassOffering, visit: _Visit) -> None:
    """Remember ``visit`` on the visitor's session."""
    visits = request.session.get(SESSION_KEY, {})
    kept = {"day": visit.day.isoformat(), "part": str(visit.part), "signups": list(visit.signups)}
    request.session[SESSION_KEY] = {**visits, str(offering.class_record_id): kept}


@_never_raises
def reach(
    request: HttpRequest,
    offering: ClassOffering,
    part: Part,
    reasons: Iterable[Reason] = (),
    *,
    signups: Iterable[Registration] = (),
) -> None:
    """Count ``part`` for this visit, with every part before it not counted yet, and why Next was refused.

    A part counts once a visit; a reason counts once each time Next is pressed. Pressing Next is also where a
    new visit starts, when the last one is over (:meth:`_Visit.is_over`). ``signups`` are the registrations
    this visit is taking to payment or confirming, which is how the next press knows.
    """
    visit = _visit(request, offering)
    if part == Part.NEXT and visit.is_over(offering):
        visit = _opening()
    reached = PARTS[visit.steps_done : PARTS.index(part) + 1]
    given = set(reasons)
    made = tuple(dict.fromkeys([*visit.signups, *(signup.pk for signup in signups)]))
    keys = [*reached, *(reason for reason in Reason if reason in given)]
    CheckoutCount.objects.add(visit.day, keys, offering.class_record_id)
    after = visit._replace(part=part if reached else visit.part, signups=made)
    if after != visit:
        _keep(request, offering, after)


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


@_never_raises
def count_paid(registration: Registration, session: Mapping[str, Any]) -> None:
    """Count a sign-up that came through the form, once its confirm commits.

    Called with the registration and its class locked, by whatever learned of the payment: the webhook, a
    delayed payment settling or the sweep. A group order is one sign-up, so only its first seat to confirm
    counts. Its own savepoint keeps a failure here out of the payment's transaction, and waiting for the
    commit keeps the total's row out of the payment's locks; a payment that rolls back counts nothing.
    """
    day = (session.get("metadata") or {}).get(METADATA_KEY)
    if not day:
        return
    with transaction.atomic():
        seats = Registration.objects.filter(stripe_session_id=session["id"], status=Registration.Status.CONFIRMED)
        is_first = not seats.exclude(pk=registration.pk).exists()
    if is_first:
        class_record_id = registration.class_offering.class_record_id
        transaction.on_commit(lambda: _count_signed_up(day, class_record_id))


@_never_raises
def _count_signed_up(day: str, class_record_id: int) -> None:
    CheckoutCount.objects.add(date.fromisoformat(day), [Part.SIGNED_UP], class_record_id)
