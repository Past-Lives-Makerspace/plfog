"""The visitor's pages on tours.pastlives.space (#948): book a tour, and move or cancel it from the email.

Every view here answers only on the tours surface (``request.surface == "tours"``, set by
``core.middleware.SurfaceMiddleware`` for ``TOURS_HOSTS``) and 404s on every other host. The host's
root is :func:`book`. No login: the email links carry the booking's ``self_serve_token``, a random
unguessable string stored on the row, so a link works as long as the booking exists, and a
tampered or unknown token finds no row and lands on a friendly page. Reschedule and Cancel show
a page on GET and act only on POST, so an email client prefetching the link changes nothing; both
refuse a cancelled or started tour (no cutoff, #1739), on GET and POST alike.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import wraps
from typing import Any

import logging

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from core.abuse_limits import client_rate_key, record_keyed_attempt
from membership.models import Member
from tours.availability import OpenTour, open_tours
from tours.booking import (
    ACCEPTED,
    ALREADY_BOOKED_MESSAGE,
    ANSWER_FIELDS,
    KEPT,
    UNAVAILABLE,
    TourAlreadyBookedError,
    GONE_MESSAGE,
    TourBookingError,
    TourLockedError,
    Visitor,
    answer_tour_proposal,
    book_tour,
    cancel_tour_by_visitor,
    reschedule_tour,
)
from tours.forms import TourBookingForm
from tours.models import MAX_HORIZON_DAYS, MAX_SEATS, TOUR_ADDRESS, FacilityTourSettings, TourBooking, TourLapse
from tours.notify import guide_first_name, short_when, support_email, when_label
from tours.picker import build_picker, find_tour, guide_and_start

logger = logging.getLogger(__name__)

View = Callable[..., HttpResponse]

#: The booking POST's rate limit, keyed by ``core.abuse_limits.client_rate_key``: a cost ceiling per
#: address on an unauthenticated write that sends email, the guest RSVP's caps (a front desk's
#: shared wifi still fits a few families booking at once).
BOOKING_SCOPE = "tour_booking"
BOOKING_HOURLY_LIMIT = 10
BOOKING_DAILY_LIMIT = 30
RATE_LIMITED_MESSAGE = "Too many bookings from this connection. Try again in an hour."
#: The front desk kiosk's own booking limit (#950): cairn shares the makerspace's public address
#: with every phone on the Wi-Fi, so a kiosk (a request holding the kiosk cookie) never spends the
#: website's allowance, nor the website the kiosk's. The kiosk check in's caps.
KIOSK_BOOKING_SCOPE = "tour_kiosk_booking"
KIOSK_BOOKING_HOURLY_LIMIT = 60
KIOSK_BOOKING_DAILY_LIMIT = 300


def tours_surface_only(view: View) -> View:
    """404 a tour view anywhere but the tours host."""

    @wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if getattr(request, "surface", None) != "tours":
            raise Http404("Not available on this surface.")
        return view(request, *args, **kwargs)

    return wrapped


def all_open_tours(*, kiosk: bool = False, moving: TourBooking | None = None, email: str = "") -> list[OpenTour]:
    """Every tour visitors can book now (``open_tours`` clamps the range to the horizon and notice).

    A guide's Google Calendar busy times (#951) come from the cache the ``sync_tour_calendars`` job
    keeps: no visitor page or kiosk screen ever waits on Google. With the visitor's ``email`` known,
    the guides it is skipping (#1409, :class:`TourLapse`) are left out, as booking leaves them out.
    """
    now = timezone.now()
    today = timezone.localdate(now)
    skip = TourLapse.objects.guides_to_skip(email, now)
    # Each guide's own minimum notice (#1312) binds website bookings, never a kiosk walk in.
    return open_tours(
        today,
        today + timedelta(days=MAX_HORIZON_DAYS),
        guide_notice=not kiosk,
        moving=moving,
        now=now,
        skip_guides=skip,
    )


def _prefill(request: HttpRequest) -> dict[str, str]:
    """A signed in visitor's name and email."""
    user = request.user
    if not user.is_authenticated:
        return {}
    member: Member | None = getattr(user, "member", None)
    name = user.get_full_name().strip() or (member.greeting_name if member is not None else "")
    return {"name": name, "email": user.email}


def limit_party(form: TourBookingForm, room: int) -> None:
    """Offer 1 to ``room`` again on a re-shown form (a POST offered up to a full tour)."""
    form.fields["party_size"].choices = [  # type: ignore[attr-defined]
        (str(size), str(size)) for size in range(1, max(room, 1) + 1)
    ]


def booking_form(request: HttpRequest, chosen: OpenTour, *, kiosk: bool = False) -> Attempt:
    """The empty form for a picked time; the party size runs to the seats left on that tour."""
    form = TourBookingForm(
        initial={"tour": chosen.key, "party_size": "1", **({} if kiosk else _prefill(request))},
        max_party=chosen.seats_left,
        kiosk=kiosk,
    )
    return Attempt(form=form, chosen=chosen)


def render_page(request: HttpRequest, template: str, context: dict[str, Any], *, status: int = 200) -> HttpResponse:
    """Render a tours page with what every one of them shows."""
    return render(
        request,
        template,
        {"address": TOUR_ADDRESS, "support_email": support_email(), **context},
        status=status,
    )


@dataclass
class Attempt:
    """What a booking POST came to: the booking made, a page to send the visitor to, or what to show again."""

    booking: TourBooking | None = None
    redirect_to: str = ""
    already: bool = False
    error: str = ""
    form: TourBookingForm | None = None
    chosen: OpenTour | None = None


def _try_booking(request: HttpRequest, form: TourBookingForm, *, kiosk: bool) -> Attempt:
    """Book a valid form's tour: the booking on success, else the reason to show.

    At the kiosk (#950) the booking records ``kiosk`` as its source and never links to whoever
    might be signed in on the lobby screen. The key names a time; whoever holds it when the booking
    lands gives the tour (#1312, :func:`tours.booking.book_tour`).
    """
    data = form.cleaned_data
    target = guide_and_start(data["tour"])
    signed_in = request.user if request.user.is_authenticated and not kiosk else None
    answers: dict[str, Any] = {name: data[name] for name in ANSWER_FIELDS}
    answers.update(
        wants_studio=data["wants_studio"],
        studio_description=data["studio_description"],
        wants_newsletter=data["wants_newsletter"],
    )
    visitor = Visitor(data["name"], data["email"], data["phone"], data["party_size"], **answers)
    source = TourBooking.Source.KIOSK if kiosk else TourBooking.Source.WEBSITE
    try:
        if target is None:
            raise TourBookingError(GONE_MESSAGE)
        else:
            booking = book_tour(
                guide=target[0],
                starts_at=target[1],
                visitor=visitor,
                user=signed_in,
                source=source,
            )
    except TourAlreadyBookedError:
        return Attempt(already=True)
    except TourBookingError as exc:
        return Attempt(error=str(exc))
    return Attempt(booking=booking)


def post_booking(request: HttpRequest, tours: list[OpenTour], *, kiosk: bool = False) -> Attempt:
    """A booking POST, cheapest refusal first: the rate limit (one attempt per POST), the honeypot
    (a filled one is sent back to the page and books nothing), the form, then the booking.

    The kiosk (#950) books through here too, with ``kiosk`` set (only its views pass it, each behind
    the kiosk cookie), spending its own limit."""
    allowed, reason = record_keyed_attempt(
        KIOSK_BOOKING_SCOPE if kiosk else BOOKING_SCOPE,
        client_rate_key(request),
        hourly_limit=KIOSK_BOOKING_HOURLY_LIMIT if kiosk else BOOKING_HOURLY_LIMIT,
        daily_limit=KIOSK_BOOKING_DAILY_LIMIT if kiosk else BOOKING_DAILY_LIMIT,
    )
    if not allowed:
        logger.warning("Tour booking rate limited (%s)", reason)
        return Attempt(error=RATE_LIMITED_MESSAGE)
    posted = TourBookingForm(request.POST, max_party=MAX_SEATS, kiosk=kiosk)
    if posted.honeypot_tripped:
        return Attempt(redirect_to=request.path)
    if posted.is_valid():
        return _try_booking(request, posted, kiosk=kiosk)
    chosen = find_tour(tours, request.POST.get("tour", ""))
    if chosen is None:
        return Attempt(error=GONE_MESSAGE)
    limit_party(posted, chosen.seats_left)
    return Attempt(form=posted, chosen=chosen)


@tours_surface_only
def book(request: HttpRequest) -> HttpResponse:
    """The booking page (the host's root): the date strip, the day's times, and the form for the picked one.

    GET ``?date=YYYY-MM-DD`` picks a day and ``?tour=<key>`` a time, which opens the form. A POST
    books through :func:`tours.booking.book_tour` (:func:`post_booking`); a tour that filled up
    meanwhile shows the times again with why. While Tour Settings is not accepting bookings the
    page shows the closed message instead.
    """
    tour_settings = FacilityTourSettings.load()
    if not tour_settings.accepting_bookings:
        return render_page(request, "tours/public/closed.html", {"closed_message": tour_settings.closed_message})
    tours = all_open_tours()
    if request.method == "POST":
        attempt = post_booking(request, tours)
        if attempt.booking is not None:
            _remember_booking(request, attempt.booking)
            return redirect("tours_public:booked")
        if attempt.redirect_to:
            return redirect(attempt.redirect_to)
        if attempt.already:
            # Token free on purpose: the booking is the visitor's to open from their own email.
            return render_page(request, "tours/public/already.html", {"message": ALREADY_BOOKED_MESSAGE})
        if attempt.error:
            tours = all_open_tours(email=request.POST.get("email", ""))
    else:
        chosen = find_tour(tours, request.GET.get("tour", ""))
        attempt = Attempt() if chosen is None else booking_form(request, chosen)
    chosen = attempt.chosen if attempt.form is not None else None
    raw_day = f"{timezone.localdate(chosen.starts_at):%Y-%m-%d}" if chosen else request.GET.get("date", "")
    return render_page(
        request,
        "tours/public/book.html",
        {
            "picker": build_picker(tours, raw_day, join_first=True),
            "chosen": chosen,
            "form": attempt.form,
            "error": attempt.error,
            "page_url": request.path,
        },
    )


#: The bookings this browser made on the website, newest last, for the confirmation (``booked``).
_SESSION_BOOKED_KEY = "tours_booked_pks"
#: Those already reported to Meta as a Schedule, so a reload of the confirmation counts nothing twice.
_SESSION_META_SCHEDULED_KEY = "tours_meta_scheduled"
#: How many of each the session keeps.
_SESSION_BOOKED_LIMIT = 10


def _remember_booking(request: HttpRequest, booking: TourBooking) -> None:
    """Note on the session that this browser made ``booking``, for the confirmation page."""
    made = [pk for pk in request.session.get(_SESSION_BOOKED_KEY, []) if pk != booking.pk]
    request.session[_SESSION_BOOKED_KEY] = [*made, booking.pk][-_SESSION_BOOKED_LIMIT:]


def _meta_schedule_event(request: HttpRequest, booking: TourBooking) -> dict[str, Any] | None:
    """The Meta Pixel ``Schedule`` for ``booking``, the first time this browser's confirmation shows it.

    For ``includes/meta_pixel_event.html``. It names the tour and nothing about the visitor: no name,
    email, phone or party size. With the pixel off the session is left alone.
    """
    if not settings.META_PIXEL_ID:
        return None
    reported = list(request.session.get(_SESSION_META_SCHEDULED_KEY, []))
    if booking.pk in reported:
        return None
    request.session[_SESSION_META_SCHEDULED_KEY] = [*reported, booking.pk][-_SESSION_BOOKED_LIMIT:]
    return {"name": "Schedule", "data": {"content_name": "Facility Tour"}, "drop_params": []}


@tours_surface_only
def booked(request: HttpRequest) -> HttpResponse:
    """The confirmation right after booking: the newest booking this browser made, as the manage page shows it.

    Its address carries no token, unlike the booking's own page (``manage``, from the email), so the
    Meta Pixel can count the booking here (``Schedule``, once). A browser with no booking on its
    session, or whose booking is gone, is sent to the booking page.
    """
    made = request.session.get(_SESSION_BOOKED_KEY, [])
    booking = (
        TourBooking.objects.select_related("guide", "proposed_guide").filter(pk=made[-1]).first() if made else None
    )
    if booking is None:
        return redirect("/")
    return render_page(
        request,
        "tours/public/manage.html",
        {
            **_booking_context(booking),
            "refusal": _refusal(booking),
            "proposal_open": not booking.proposal_refusal(booking.proposal_key, timezone.now()),
            "proposal_closed": "",
            "picked": "accept",
            "just": "booked",
            "meta_pixel_event": _meta_schedule_event(request, booking),
        },
    )


def _booking(token: str) -> TourBooking | None:
    """The booking a self serve token names, or None for a tampered or unknown one."""
    return TourBooking.objects.select_related("guide", "proposed_guide").filter(self_serve_token=token).first()


def _invalid(request: HttpRequest) -> HttpResponse:
    return render_page(request, "tours/public/refused.html", {"reason": "invalid"}, status=404)


def _refusal(booking: TourBooking) -> str:
    """Why the visitor may not change this booking online right now, or "" (no cutoff, #1739)."""
    return booking.self_serve_refusal(timezone.now())


def _refused(request: HttpRequest, booking: TourBooking, reason: str) -> HttpResponse:
    return render_page(request, "tours/public/refused.html", {"reason": reason, **_booking_context(booking)})


def _booking_context(booking: TourBooking) -> dict[str, Any]:
    """What every page about one booking shows.

    A booking waiting on its Confirm First guide is booked to the visitor (#1510, Felix): no guide
    named, no confirm by time. Only a No preference request (#1255) still reads as a request
    (``waiting``), naming no guide until one confirms it.
    """
    waiting = booking.is_request and booking.is_shared_request
    context = {
        "booking": booking,
        "when": when_label(booking.starts_at),
        "guide_name": "" if booking.is_request or booking.is_shared_request else guide_first_name(booking.guide),
        "waiting": waiting,
        "status_label": TourBooking.Status.BOOKED.label
        if booking.is_request and not waiting
        else booking.get_status_display(),
    }
    if waiting:
        context["confirm_by"] = short_when(booking.confirm_by)
    if booking.proposed_starts_at is not None:
        # The open proposal (#1283): its time, and the guide's name only when it hands the tour to another guide.
        new_guide = booking.proposed_guide
        context.update(
            proposed_when=when_label(booking.proposed_starts_at),
            new_guide_name="" if booking.proposed_guide_id in (None, booking.guide_id) else guide_first_name(new_guide),
            proposal_key=booking.proposal_key,
        )
    return context


#: What lands on the manage page, by query flag: after booking, a move or cancel, and an answer to a proposed time (#1283).
MANAGE_FLAGS: tuple[str, ...] = ("booked", "moved", "cancelled", "kept", "unavailable")
#: The two answers to a proposed time (#1283), as the email links and the forms name them: accept or not.
ANSWERS: dict[str, bool] = {"accept": True, "keep": False}
#: Where each answer lands on the manage page.
_ANSWER_LANDINGS: dict[str, str] = {ACCEPTED: "moved", KEPT: "kept", UNAVAILABLE: "unavailable"}


@tours_surface_only
def manage(request: HttpRequest, token: str) -> HttpResponse:
    """The visitor's booking: when and where, and the Reschedule and Cancel buttons while they apply.

    The landing after a move (``?moved=1``) or a cancel (``?cancelled=1``). ``?booked=1`` still shows
    the confirmation, though booking now lands on :func:`booked`, which has no token in its address.

    While a guide's proposed new time is open (#1283) it shows that time with Accept New Time and
    Keep My Time, which POST here with the proposal's key. The email's two buttons open this page
    as ``?proposal=<key>&answer=accept|keep`` (the answer tapped comes first), so a mail scanner
    opening a link changes nothing. A link to a proposal that was answered, replaced, cancelled or
    has passed says the request is no longer open; an answer lands as ``?moved=1``, ``?kept=1`` or
    ``?unavailable=1`` (that tour filled up or closed since).
    """
    booking = _booking(token)
    if booking is None:
        return _invalid(request)
    asked = request.POST if request.method == "POST" else request.GET
    link_proposal, picked = asked.get("proposal", ""), asked.get("answer", "")
    proposal_closed = booking.proposal_refusal(link_proposal, timezone.now()) if link_proposal else ""
    if request.method == "POST" and link_proposal and not proposal_closed and picked in ANSWERS:
        result = answer_tour_proposal(booking, accept=ANSWERS[picked], proposal=link_proposal)
        if result in _ANSWER_LANDINGS:
            return redirect(f"{reverse('tours_public:manage', args=[token])}?{_ANSWER_LANDINGS[result]}=1")
        proposal_closed = result
        booking.refresh_from_db()
    return render_page(
        request,
        "tours/public/manage.html",
        {
            **_booking_context(booking),
            "refusal": _refusal(booking),
            "proposal_open": not booking.proposal_refusal(booking.proposal_key, timezone.now()),
            "proposal_closed": proposal_closed,
            "picked": "keep" if picked == "keep" else "accept",
            "just": next((flag for flag in MANAGE_FLAGS if flag in request.GET), ""),
        },
    )


@tours_surface_only
def reschedule(request: HttpRequest, token: str) -> HttpResponse:
    """Pick another time for the booking (the same date strip), then confirm it with a POST.

    While Tour Settings is not accepting bookings no time is offered and a POST moves nothing:
    the page shows the closed message, and the booking can still be cancelled. A Confirm First
    booking moves like any (#1510); only a No preference request (#1255) waits for a guide first.
    """
    booking = _booking(token)
    if booking is None:
        return _invalid(request)
    reason = _refusal(booking) or ("request" if booking.is_request and booking.is_shared_request else "")
    if reason:
        return _refused(request, booking, reason)
    tour_settings = FacilityTourSettings.load()
    if not tour_settings.accepting_bookings:
        return render_page(
            request,
            "tours/public/closed.html",
            {"closed_message": tour_settings.closed_message, **_booking_context(booking)},
        )
    error = ""
    if request.method == "POST":
        target = guide_and_start(request.POST.get("tour", ""))
        try:
            if target is None:
                raise TourBookingError(GONE_MESSAGE)
            reschedule_tour(booking, guide=target[0], starts_at=target[1])
        except TourLockedError as exc:
            return _refused(request, booking, exc.reason)
        except TourBookingError as exc:
            error = str(exc)
        else:
            return redirect(f"{reverse('tours_public:manage', args=[token])}?moved=1")
    tours = [
        tour
        # Their own booking claims nothing here (#1312), and their own start is never offered back.
        for tour in all_open_tours(moving=booking, email=booking.visitor_email)
        if tour.seats_left >= booking.party_size and tour.starts_at != booking.starts_at
    ]
    chosen = None if error else find_tour(tours, request.GET.get("tour", ""))
    raw_day = f"{timezone.localdate(chosen.starts_at):%Y-%m-%d}" if chosen else request.GET.get("date", "")
    return render_page(
        request,
        "tours/public/reschedule.html",
        {
            **_booking_context(booking),
            "picker": build_picker(tours, raw_day, join_first=True),
            "chosen": chosen,
            "chosen_when": when_label(chosen.starts_at) if chosen else "",
            "error": error,
            "page_url": request.path,
        },
    )


@tours_surface_only
def cancel(request: HttpRequest, token: str) -> HttpResponse:
    """Confirm (GET) and cancel (POST) the booking; a GET changes nothing."""
    booking = _booking(token)
    if booking is None:
        return _invalid(request)
    reason = _refusal(booking)
    if reason:
        return _refused(request, booking, reason)
    if request.method == "POST":
        try:
            cancel_tour_by_visitor(booking)
        except TourLockedError as exc:
            return _refused(request, booking, exc.reason)
        return redirect(f"{reverse('tours_public:manage', args=[token])}?cancelled=1")
    return render_page(request, "tours/public/cancel.html", _booking_context(booking))
