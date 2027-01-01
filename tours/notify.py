"""The facility tour emails and notices (#948): the visitor's, with a calendar invite, and the guide's.

Every send goes through the notification spine with its email rendered from a structural shell
in ``templates/tours/emails/`` (:func:`core.events.senders.emit_with_email_shell`):

- ``tour.visitor_update``: the visitor's confirmation, moved, cancelled and reminder emails, by
  address (``email_to``) since a visitor usually has no account. Each carries an ``.ics`` with
  the booking's stable UID and its SEQUENCE, and the Reschedule and Cancel links.
- ``tour.booked``: the guide's "New tour booked" (email, bell and push), or for a guide who confirms
  first (#1166) "New tour request" with Confirm and Decline.
- ``tour.visitor_changed``: the guide hears every move and cancel a visitor makes, and every cancel a
  staff member other than themselves makes (#949).
- A guide's or admin's reschedule asks the visitor first (#1283): ``tour.visitor_update`` carries
  the proposal with Accept New Time and Keep My Time (:func:`send_proposal_email`), and the answer
  reaches the guide, the proposed guide and the proposer by ``tour.visitor_changed``
  (:func:`tell_guides_of_answer`).
- ``tour.trade``: a trade between guides (#1308): offered to you, a guide asked to take your tour, or
  your offer or ask was answered or withdrawn (:func:`tell_trade`). Once one is accepted the visitor
  gets ``tour.visitor_update``'s new guide email (:func:`send_new_guide_email`), an FYI only.
- ``tour.checked_in``: the visitor checked in at the front desk kiosk (#950), email, bell and push
  ("Your 4:00 tour is here"; email since #1362).
- ``tour.note_added``: a note on a booking (#1274), a bell to the tour's guide and the note's
  other writers; a note sent to the visitor is ``tour.visitor_update`` ("A message about your tour").

A staff cancel (#949) passes ``actor`` (the User who acted) and ``staff_message``: the
visitor's email carries the message, and the guide is told unless they are ``actor``, with copy
naming who acted. Every guide link opens the Tours page's Upcoming tab.

The reminder goes on the morning run of the tour's own day (#1722; it went the morning before the
24 hour mark until then), from :func:`tour_reminder_occurrences` and the ``send_daily_reminders`` job,
once per start. A tour booked after that morning's run gets none by itself: a guide sends it from an
Upcoming tour's menu (:func:`send_reminder`) on the same ``EventDelivery`` slot, so a tour reminded by
hand is not reminded again.

The Tour Follow Up email (#1345, Morlock's words) is one message with the guest and Tour Settings'
Also send to address both on the To line, so the guest's Reply All reaches Sushuma. ``emit``'s
``email_to`` sends each address its own copy, so it goes through :func:`core.email.send` directly
(Felix approved, 2026-11-26): from the Past tab (:func:`send_follow_up`) or by itself after the
tour (:func:`send_due_follow_ups`, the ``send_tour_follow_ups`` job). The booking's follow up
columns are its record and its dedupe.

Sorry we missed you! (#1596) goes to a visitor marked No show, once, 24 hours after the tour ends
(:func:`send_missed_you`, queued by :func:`tours.booking.mark_tour_outcome`). Like the follow up it
goes through :func:`core.email.send` directly, audited as ``tour.missed_you``; the booking's
``missed_you_sent_at`` is its record and its dedupe.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import icalendar
from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format

from core.email import add_invite_parties, invite_mimetype
from core.email import send as send_email
from core.events.channels import Message
from core.events.emit import emit
from core.events.registry import Channel
from core.events.scheduler import ScheduledOccurrence
from core.events.scheduling import local_noon
from core.events.senders import email_shell_message, emit_with_email_shell
from core.models import EventDelivery
from tours import signals
from tours.models import (
    TOUR_ADDRESS,
    FacilityTourSettings,
    TourBooking,
    TourBookingNote,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from membership.models import Member

logger = logging.getLogger(__name__)

VISITOR_EVENT = "tour.visitor_update"
GUIDE_BOOKED_EVENT = "tour.booked"
GUIDE_CHANGED_EVENT = "tour.visitor_changed"
GUIDE_CHECKED_IN_EVENT = "tour.checked_in"
NOTE_ADDED_EVENT = "tour.note_added"
GUIDE_TRADE_EVENT = "tour.trade"
#: The Tour Follow Up email's audit label in the Email Log (#1345).
FOLLOW_UP_TRIGGER = "tour.follow_up"
#: The Email Log's trigger for Sorry we missed you! (#1596).
MISSED_YOU_TRIGGER = "tour.missed_you"
#: The subject of Sorry we missed you! (#1596), Felix's words.
MISSED_YOU_SUBJECT = "Sorry we missed you!"
#: Where the follow up's newsletter button goes (Morlock: the site's footer signup, not /news).
NEWSLETTER_URL = "https://www.pastlives.space/#footer-sections"


class FollowUpNotSentError(Exception):
    """The Tour Follow Up email did not go out (#1345); nothing is recorded on the booking."""


class MissedYouNotSentError(Exception):
    """Sorry we missed you! did not go out (#1596); the claim was handed back."""


class FollowUpAlreadySentError(Exception):
    """A first Send Follow Up found the follow up already sent or claimed (#1345); nothing was sent again."""


class ReminderAlreadySentError(Exception):
    """A first Send Reminder found this start's reminder already sent (#1722); nothing was sent again."""


class ReminderNotSentError(Exception):
    """The reminder sent by hand did not go out (#1722); its slot was handed back, so it can go again."""


def tours_url(path: str) -> str:
    """An absolute link on the tours site (``TOURS_BASE_URL``), for emails."""
    return f"{settings.TOURS_BASE_URL.rstrip('/')}{path}"


def visitor_links(booking: TourBooking) -> dict[str, str]:
    """The visitor's absolute links: the booking page, Reschedule, Cancel, and booking another tour."""
    token = booking.self_serve_token
    return {
        "manage_url": tours_url(reverse("tours_public:manage", args=[token])),
        "reschedule_url": tours_url(reverse("tours_public:reschedule", args=[token])),
        "cancel_url": tours_url(reverse("tours_public:cancel", args=[token])),
        "book_url": tours_url("/"),
    }


def when_label(moment: datetime) -> str:
    """``Tuesday, November 3 at 4:00 PM``, in the makerspace's time."""
    local = timezone.localtime(moment)
    return f"{local:%A, %B} {local.day} at {local:%-I:%M %p}"


def short_when(moment: datetime) -> str:
    """``Tue, Nov 3 at 4:00 PM``, for subjects and bell rows."""
    local = timezone.localtime(moment)
    return f"{local:%a, %b} {local.day} at {local:%-I:%M %p}"


def guide_first_name(guide: Member | None) -> str:
    """The first word of the guide's name, or "" with no guide."""
    if guide is None:
        return ""
    name = guide.greeting_name.strip()
    return name.split()[0] if name else ""


#: Who acted, when the account carries no name and no email.
UNNAMED_STAFF = "Past Lives staff"


def person_name(user: User) -> str:
    """Who acted, as guides read it: the member's name, else the account's, else its email, never empty."""
    member: Member | None = getattr(user, "member", None)
    if member is not None and member.staff_label.strip():
        return member.staff_label.strip()
    return user.get_full_name().strip() or user.email.strip() or UNNAMED_STAFF


def first_name(user: User) -> str:
    """The first word of the member's (else the account's) name, or "Past Lives staff" when it has none."""
    member: Member | None = getattr(user, "member", None)
    name = member.greeting_name if member is not None else user.get_full_name()
    return (name.split() or [UNNAMED_STAFF])[0] if name.strip() else UNNAMED_STAFF


#: The heading over a declining guide's message to the visitor (#1510), who never knew the guide's name.
DECLINE_NOTE_LABEL = "A note from your tour guide"


def note_label(actor: User | None) -> str:
    """The heading over a staff member's note in the visitor's email: ``A note from Gina``.

    Their first name when the member or account has one, else ``A note from Past Lives`` (never
    an email address, never an empty name). Empty with no actor, where no note is shown.
    """
    if actor is None:
        return ""
    member: Member | None = getattr(actor, "member", None)
    name = member.greeting_name if member is not None else actor.get_full_name()
    first = (name.split() or [""])[0]
    return f"A note from {first or 'Past Lives'}"


def request_anchor(booking: TourBooking) -> str:
    """The id of the booking's row on the Upcoming tab, which a request's links scroll to (#1166)."""
    return f"tour-booking-{booking.pk}"


def request_url(booking: TourBooking) -> str:
    """The booking's row on the Upcoming tab, absolute: where a guide confirms or declines a request."""
    return f"{tours_page_url()}#{request_anchor(booking)}"


def tours_page_url() -> str:
    """The Tours page's Upcoming tab, absolute, for the guide's emails."""
    return f"{settings.MEMBER_BASE_URL.rstrip('/')}{reverse('tours:upcoming')}"


def _people(booking: TourBooking) -> str:
    """``1 person`` or ``3 people``."""
    return "1 person" if booking.party_size == 1 else f"{booking.party_size} people"


def build_ics(booking: TourBooking, *, cancelled: bool = False) -> bytes:
    """A single event calendar invite for the booking, like ``membership.orientations.build_ics``.

    The UID is the booking's for its whole life (:attr:`TourBooking.ics_uid`) and SEQUENCE is
    :attr:`TourBooking.sequence`, which every move and cancel raises, so a calendar that holds
    the event updates it in place rather than adding a second one.

    Args:
        booking: the booking to describe.
        cancelled: write a ``METHOD:CANCEL`` / ``STATUS:CANCELLED`` retraction.

    Returns:
        The serialized iCalendar bytes.
    """
    cal = icalendar.Calendar()
    cal.add("prodid", "-//Past Lives Makerspace//Tours//EN")
    cal.add("version", "2.0")
    cal.add("method", "CANCEL" if cancelled else "REQUEST")
    event = icalendar.Event()
    event.add("uid", booking.ics_uid)
    event.add("summary", "Past Lives Makerspace tour")
    # In UTC, so every calendar reads the same instant without needing a time zone block.
    event.add("dtstart", booking.starts_at.astimezone(UTC))
    event.add("dtend", booking.ends_at.astimezone(UTC))
    event.add("dtstamp", timezone.now())
    event.add("sequence", booking.sequence)
    event.add("status", "CANCELLED" if cancelled else "CONFIRMED")
    # An invitation from us to the visitor, so their calendar applies a move or a cancel (#1287).
    add_invite_parties(event, attendee_email=booking.visitor_email, attendee_name=booking.visitor_name)
    event.add("location", TOUR_ADDRESS)
    event.add(
        "description",
        f"A tour of Past Lives Makerspace for {_people(booking)}. "
        f"To reschedule or cancel: {visitor_links(booking)['manage_url']}",
    )
    cal.add_component(event)
    return bytes(cal.to_ical())


def _ics_attachment(booking: TourBooking, *, cancelled: bool = False) -> tuple[str, bytes, str]:
    return (
        "tour.ics",
        build_ics(booking, cancelled=cancelled),
        invite_mimetype("CANCEL" if cancelled else "REQUEST"),
    )


def support_email() -> str:
    """Where visitors write when they cannot change a tour online (Site Settings' support email)."""
    from core.models import SiteConfiguration

    return SiteConfiguration.load().org_support_email or "info@pastlives.space"


def proposal_links(booking: TourBooking) -> dict[str, str]:
    """The open proposal's Accept and Keep links (#1283), absolute; each carries the proposal's key."""
    url = (
        f"{tours_url(reverse('tours_public:manage', args=[booking.self_serve_token]))}?proposal={booking.proposal_key}"
    )
    return {"accept_url": f"{url}&answer=accept", "keep_url": f"{url}&answer=keep"}


def visitor_context(booking: TourBooking, **extra: Any) -> dict[str, Any]:
    """What every visitor email renders against.

    No guide is named while the booking waits on a Confirm First guide (#1510, Felix: the visitor
    sees a booked tour), nor for a No preference request (#1255) until one confirms it.
    """
    unnamed = booking.is_request or booking.is_shared_request
    return {
        "booking": booking,
        "greeting_name": _cased(booking.visitor_first_name),
        "when": when_label(booking.starts_at),
        "address": TOUR_ADDRESS,
        "guide_name": "" if unnamed else guide_first_name(booking.guide),
        "support_email": support_email(),
        **visitor_links(booking),
        **extra,
    }


#: The visitor's emails: template name and subject, by what happened.
_VISITOR_EMAILS: dict[str, tuple[str, str]] = {
    signals.BOOKED: ("visitor_confirmed", "Your Past Lives tour is booked: {when}"),
    signals.MOVED: ("visitor_moved", "Your Past Lives tour moved to {when}"),
    signals.CANCELLED: ("visitor_cancelled", "Your Past Lives tour on {when} is cancelled"),
    # A Confirm First booking (#1510) is booked to the visitor; their move onto one is a move.
    signals.REQUESTED: ("visitor_confirmed", "Your Past Lives tour is booked: {when}"),
    # Only a No preference request (#1255) still tells its visitor of the confirm.
    signals.CONFIRMED: ("visitor_confirmed", "Your Past Lives tour is confirmed: {when}"),
    signals.DECLINED: ("visitor_declined", "Your Past Lives tour on {when} is cancelled"),
    signals.LAPSED: ("visitor_lapsed", "Your Past Lives tour on {when} is cancelled"),
}
#: The visitor's emails whose invite takes the tour off their calendar.
_CANCELS: frozenset[str] = frozenset({signals.CANCELLED, signals.DECLINED, signals.LAPSED})


def send_visitor_email(
    booking: TourBooking,
    change: str,
    *,
    was_request: bool = False,
    previous_when: str = "",
    **extra: Any,
) -> None:
    """Email the visitor that their tour was booked, confirmed, moved, declined, lapsed or cancelled.

    Each carries the calendar invite, a cancel for a cancel, decline or lapse (#1510: a Confirm
    First booking sends the invite when it is made). Only a No preference request (#1255) never held
    one, so its emails carry none. ``was_request``: the booking was still waiting on its guide when
    it ended, so no guide is named. A request made by the visitor's move (``previous_when`` set) is
    the moved email.
    """
    template, subject = _VISITOR_EMAILS[signals.MOVED if previous_when else change]
    invite = not booking.is_shared_request
    attachments: list[tuple[str, str | bytes, str]] = (
        [_ics_attachment(booking, cancelled=change in _CANCELS)] if invite else []
    )
    if was_request:
        # Cancelled while it still waited on its guide: the visitor never knew who that was.
        extra["guide_name"] = ""
    emit_with_email_shell(
        VISITOR_EVENT,
        target=booking,
        context={"user": None},
        subject=subject.format(when=short_when(booking.starts_at)),
        text_template=f"tours/emails/{template}.txt",
        html_template=f"tours/emails/{template}.html",
        template_context=visitor_context(booking, invite=invite, previous_when=previous_when, **extra),
        attachments=attachments,
        email_to=booking.visitor_email,
        period=f"tour:{booking.pk}:{change}:{booking.sequence}",
        recipient_user_ids=set(),
    )


def send_proposal_email(booking: TourBooking, *, actor: User, staff_message: str = "") -> None:
    """Ask the visitor to accept or keep their time against the booking's open proposal (#1283).

    No calendar invite: nothing moves until they accept, and then the moved email carries it.
    The period names the proposal, so a replacement sends again and a retry never does.
    """
    proposed_starts_at = booking.proposed_starts_at
    assert proposed_starts_at is not None, "send_proposal_email needs an open proposal"
    proposed_guide = booking.proposed_guide
    emit_with_email_shell(
        VISITOR_EVENT,
        target=booking,
        context={"user": None},
        subject=f"Can your Past Lives tour move to {short_when(proposed_starts_at)}?",
        text_template="tours/emails/visitor_new_time.txt",
        html_template="tours/emails/visitor_new_time.html",
        template_context=visitor_context(
            booking,
            proposed_when=when_label(proposed_starts_at),
            new_guide_name=""
            if booking.proposed_guide_id in (None, booking.guide_id)
            else guide_first_name(proposed_guide),
            staff_message=staff_message,
            note_label=note_label(actor),
            **proposal_links(booking),
        ),
        attachments=[],
        email_to=booking.visitor_email,
        period=f"tour:{booking.pk}:proposal:{booking.proposal_key}",
        recipient_user_ids=set(),
    )


def _answer_audience(*people: Member | None) -> list[Member]:
    """Each member once, in order, skipping the empty ones."""
    seen: dict[int, Member] = {}
    for person in people:
        if person is not None:
            seen.setdefault(person.pk, person)
    return list(seen.values())


def tell_guides_of_answer(
    booking: TourBooking,
    answer: str,
    *,
    proposal: str,
    previous_guide: Member | None,
    previous_starts_at: datetime,
    proposed_guide: Member,
    proposed_starts_at: datetime,
    proposer: User | None,
) -> None:
    """Tell the guide, the proposed guide and whoever proposed it how the visitor answered (#1283).

    ``answer`` is ``"accepted"`` (the booking moved), ``"kept"`` or ``"unavailable"`` (they
    accepted, but that tour filled up or closed since, so they keep their time). By email and bell,
    as every other booking change reaches a guide (``tour.visitor_changed``). The proposed guide is
    always told, so someone always hears.
    """
    old_when, new_when = short_when(previous_starts_at), short_when(proposed_starts_at)
    if answer == "accepted":
        title, subject = "New tour time accepted", f"New tour time accepted: {new_when}"
        body = f"{booking.visitor_name} accepted the new time: their tour moved from {old_when} to {new_when}."
    elif answer == "kept":
        title, subject = "Tour time kept", f"Tour time kept: {old_when}"
        body = f"{booking.visitor_name} kept their tour on {old_when} and turned down {new_when}."
    else:
        title, subject = "New tour time no longer open", f"New tour time no longer open: {new_when}"
        body = (
            f"{booking.visitor_name} accepted {new_when}, but it had filled up or closed, "
            f"so their tour stays on {old_when}."
        )
    proposer_member: Member | None = getattr(proposer, "member", None)
    for guide in _answer_audience(previous_guide, proposed_guide, proposer_member):
        emit_with_email_shell(
            GUIDE_CHANGED_EVENT,
            target=booking,
            context={"guide": guide},
            subject=subject,
            text_template="tours/emails/guide_changed.txt",
            html_template="tours/emails/guide_changed.html",
            template_context=guide_context(
                booking,
                change=answer,
                previous_when=when_label(previous_starts_at),
                proposed_when=when_label(proposed_starts_at),
            ),
            in_app_title=title,
            in_app_body=body,
            url=f"{reverse('tours:upcoming')}#{request_anchor(booking)}",
            period=f"tour:{booking.pk}:proposal:{proposal}:{answer}:{guide.pk}",
        )


def guide_context(booking: TourBooking, **extra: Any) -> dict[str, Any]:
    """What the guide's emails render against."""
    return {
        "booking": booking,
        "when": when_label(booking.starts_at),
        "people": _people(booking),
        "tours_page_url": tours_page_url(),
        "confirm_by": short_when(booking.confirm_by),
        **extra,
    }


def shared_with_label(names: tuple[str, ...]) -> str:
    """``Alex``, ``Alex and Sam``, or ``Alex, Sam and Jo``: the other guides a shared request went to (#1255)."""
    if len(names) < 2:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def tell_guide_booked(booking: TourBooking, guide: Member | None, *, shared_with: tuple[str, ...] = ()) -> None:
    """Tell ``guide`` (or the admins when there is none) a tour of theirs was booked, or requested (#1166).

    A request's email offers Confirm and Decline, each opening the request on the Upcoming tab: a link in an
    email never acts on its own, since mail scanners open links. ``shared_with`` names the other
    guides a No preference request (#1255) also went to: whoever confirms first gets it.
    """
    when = short_when(booking.starts_at)
    others = shared_with_label(shared_with)
    if booking.is_request:
        title, subject = "New tour request", f"Tour request to confirm: {when}"
        body = f"{booking.visitor_name}, {_people(booking)}, {when}. Confirm by {short_when(booking.confirm_by)}."
        if others:
            body += f" Also sent to {others}: whoever confirms first gets it."
    else:
        title, subject = "New tour booked", f"New tour booked: {when}"
        body = f"{booking.visitor_name}, {_people(booking)}, {when}."
    emit_with_email_shell(
        GUIDE_BOOKED_EVENT,
        target=booking,
        context={"guide": guide},
        subject=subject,
        text_template="tours/emails/guide_booked.txt",
        html_template="tours/emails/guide_booked.html",
        template_context=guide_context(booking, request_url=request_url(booking), shared_with=others),
        in_app_title=title,
        in_app_body=body,
        url=f"{reverse('tours:upcoming')}#{request_anchor(booking)}",
        period=f"tour:{booking.pk}:booked:{guide.pk if guide else 0}:{booking.sequence}",
    )


def tell_guide_changed(
    booking: TourBooking,
    guide: Member | None,
    change: str,
    *,
    previous_starts_at: datetime | None = None,
    actor_name: str = "",
    staff_message: str = "",
    taken_by: Member | None = None,
) -> None:
    """Tell ``guide`` the tour was moved (from ``previous_starts_at``) or cancelled.

    For a No preference request (#1255) another guide confirmed first, ``taken_by`` is that guide.

    By the visitor, or with ``actor_name`` by a staff member (#949), whose ``staff_message`` to the
    visitor the guide sees too.
    """
    when = short_when(previous_starts_at or booking.starts_at)
    stays_with_guide = guide is not None and booking.guide_id == guide.pk
    who = actor_name or booking.visitor_name
    whose = f"{booking.visitor_name}'s" if actor_name else "their"
    if change == signals.TAKEN:
        title, subject = "Tour request taken", f"Tour request taken: {when}"
        body = f"{guide_first_name(taken_by)} confirmed {booking.visitor_name}'s request for {when}, so it is off your list."
    elif change == signals.HANDED_OFF:
        title, subject = "Tour request handed off", f"Tour request handed off: {when}"
        new_guide = guide_first_name(booking.guide)
        body = f"{booking.visitor_name}'s request for {when} was not confirmed in time, so it went to {new_guide}."
    elif change == signals.LAPSED:
        title, subject = "Tour request lapsed", f"Tour request lapsed: {when}"
        body = f"{booking.visitor_name}'s request for {when} was not confirmed in time, so it was cancelled."
    elif change == signals.CANCELLED:
        title, body = "Tour cancelled", f"{who} cancelled {whose} tour on {when}."
        subject = f"Tour cancelled: {when}"
    else:
        new_when = short_when(booking.starts_at)
        title, subject = "Tour moved", f"Tour moved: {when} to {new_when}"
        body = f"{who} moved {whose} tour on {when} to {new_when}."
    emit_with_email_shell(
        GUIDE_CHANGED_EVENT,
        target=booking,
        context={"guide": guide},
        subject=subject,
        text_template="tours/emails/guide_changed.txt",
        html_template="tours/emails/guide_changed.html",
        template_context=guide_context(
            booking,
            change=change,
            previous_when=when_label(previous_starts_at) if previous_starts_at else "",
            stays_with_guide=stays_with_guide,
            actor_name=actor_name,
            staff_message=staff_message,
            taken_by_name=guide_first_name(taken_by) if taken_by is not None else "",
            new_guide_name=guide_first_name(booking.guide),
        ),
        in_app_title=title,
        in_app_body=body,
        url=reverse("tours:upcoming"),
        period=f"tour:{booking.pk}:{change}:{guide.pk if guide else 0}:{booking.sequence}",
    )


def announce(
    booking: TourBooking,
    change: str,
    *,
    previous_guide: Member | None = None,
    previous_starts_at: datetime | None = None,
    actor: User | None = None,
    staff_message: str = "",
    was_request: bool = False,
    tell_visitor: bool = True,
    shared_with: tuple[str, ...] = (),
    taken_by: Member | None = None,
    answered_proposal: bool = False,
) -> None:
    """Every email and notice for a booking just booked, moved or cancelled (after commit).

    A move the visitor made by accepting a proposed time (``answered_proposal``, #1283) sends only
    the visitor's moved email here; :func:`tell_guides_of_answer` tells the guides.

    A visitor's move to another guide's tour tells the old guide it moved away and the new guide
    it was booked; a move within one guide's tours tells that guide once. A staff cancel
    (``actor``, #949) tells the tour's guide unless they made it.

    A request (#1166) tells the guide as a booking does, with Confirm and Decline; the visitor gets
    the booked email with the invite and no guide named (#1510). Its confirm and decline are the
    guide's (or an admin's) own answer and tell only the visitor, and a confirm not even them.

    A No preference request (#1255) has one row per guide: the visitor hears once (``tell_visitor``
    on the row carrying their link), each guide on their own row; ``shared_with`` names the other
    guides on a new request, and ``taken_by`` the guide who confirmed it first.

    A request handed to another guide at its confirm by time (#1409) tells the visitor their new
    guide with the updated invite, tells the new guide "New tour booked", and tells ``previous_guide``
    it was handed off. One handed on by a Decline (#1510, ``actor``) tells the new guide alone.
    """
    if change == signals.HANDED_OFF:
        _announce_hand_off(booking, previous_guide, by_decline=actor is not None, tell_visitor=tell_visitor)
        return
    if tell_visitor:
        send_visitor_email(
            booking,
            change,
            was_request=was_request,
            previous_when=when_label(previous_starts_at) if previous_starts_at else "",
            staff_message=staff_message,
            by_staff=actor is not None,
            # The guide is named nowhere while the visitor held it as booked (#1510).
            note_label=DECLINE_NOTE_LABEL if change == signals.DECLINED else note_label(actor),
        )
    if answered_proposal or change in (signals.CONFIRMED, signals.DECLINED):
        return
    if change in (signals.LAPSED, signals.TAKEN):
        tell_guide_changed(booking, booking.guide, change, taken_by=taken_by)
        return
    if actor is not None:
        _tell_guide_staff_cancelled(booking, actor, staff_message)
        return
    if change in (signals.BOOKED, signals.REQUESTED):
        # A visitor's move onto a Confirm First guide's tour is a request (#1408): the guide it left hears it moved.
        if previous_guide is not None and previous_guide.pk != booking.guide_id:
            tell_guide_changed(booking, previous_guide, signals.MOVED, previous_starts_at=previous_starts_at)
        tell_guide_booked(booking, booking.guide, shared_with=shared_with)
        return
    if change == signals.CANCELLED:
        tell_guide_changed(booking, booking.guide, change)
        return
    tell_guide_changed(booking, previous_guide, change, previous_starts_at=previous_starts_at)
    if previous_guide is None or booking.guide_id != previous_guide.pk:
        tell_guide_booked(booking, booking.guide)


def _announce_hand_off(
    booking: TourBooking, previous_guide: Member | None, *, by_decline: bool, tell_visitor: bool
) -> None:
    """A request went to another free guide (#1409, #1510): the new guide hears "New tour booked".

    At its confirm by time the visitor gets their new guide with the updated invite and the guide who
    let it lapse is told; a Decline's hand off (``by_decline``) tells neither.
    """
    if tell_visitor:
        send_new_guide_email(booking, key=f"handed_off:{booking.sequence}", invite=True)
    tell_guide_booked(booking, booking.guide)
    if not by_decline:
        tell_guide_changed(booking, previous_guide, signals.HANDED_OFF)


def _tell_guide_staff_cancelled(booking: TourBooking, actor: User, staff_message: str) -> None:
    """Tell the tour's guide a staff member cancelled it (#949), unless that guide cancelled it.

    A staff reschedule asks the visitor first (#1283) and never moves a tour here, so a cancel is
    the one staff change that reaches this point. A tour with no guide tells nobody: the staff
    member who acted is the one looking after it.
    """
    guide = booking.guide
    if guide is not None and guide.user_id != actor.pk:
        tell_guide_changed(
            booking, guide, signals.CANCELLED, actor_name=person_name(actor), staff_message=staff_message
        )


@dataclass(frozen=True)
class TradeNotice:
    """One notice about a trade between guides (#1308), drawn when it happened and sent after commit."""

    booking: TourBooking
    #: ``offered``, ``take_asked``, ``accepted``, ``approved``, ``declined``, ``take_declined`` or ``withdrawn``.
    change: str
    #: The first name of the guide (or admin) who acted.
    actor_name: str
    note: str
    at: datetime


#: Each trade notice's bell title and body (``{actor}``, ``{visitor}``, ``{when}``), and whether it also emails.
_TRADE_COPY: dict[str, tuple[str, str, bool]] = {
    "offered": ("Tour trade offered", "{actor} wants to trade you {visitor}'s tour on {when}.", True),
    "take_asked": ("Tour take asked", "{actor} asked to take {visitor}'s tour on {when} from you.", True),
    "accepted": ("Tour trade accepted", "{actor} accepted {visitor}'s tour on {when}. It is theirs now.", False),
    "approved": ("Tour is yours", "{actor} approved: {visitor}'s tour on {when} is yours now.", False),
    "declined": ("Tour trade declined", "{actor} declined {visitor}'s tour on {when}, so it is still yours.", True),
    "take_declined": ("Tour take declined", "{actor} is keeping {visitor}'s tour on {when}.", True),
    "withdrawn": ("Tour trade withdrawn", "{actor} withdrew the trade of {visitor}'s tour on {when}.", False),
}


def tell_trade(notice: TradeNotice, to: Member) -> None:
    """Tell ``to`` about a trade between guides (#1308): a bell and push, and an email for an offer, an ask or a decline.

    Every link opens the tour's row on the Upcoming tab, where the buttons are: a link in an email
    never acts on its own, since mail scanners open links.
    """
    booking = notice.booking
    title, template, emails = _TRADE_COPY[notice.change]
    when = short_when(booking.starts_at)
    summary = template.format(actor=notice.actor_name, visitor=booking.visitor_name, when=when)
    body = f'{summary} "{notice.note}"' if notice.note else summary
    url = f"{reverse('tours:upcoming')}#{request_anchor(booking)}"
    stamp = (notice.at - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
    period = f"tour:{booking.pk}:trade:{notice.change}:{stamp}:{to.pk}"
    if not emails:
        emit(
            GUIDE_TRADE_EVENT,
            target=booking,
            context={"guide": to},
            title=title,
            body=body,
            url=url,
            period=period,
            suppress_email=True,
        )
        return
    emit_with_email_shell(
        GUIDE_TRADE_EVENT,
        target=booking,
        context={"guide": to},
        subject=f"{title}: {when}",
        text_template="tours/emails/guide_trade.txt",
        html_template="tours/emails/guide_trade.html",
        template_context=guide_context(
            booking,
            change=notice.change,
            title=title,
            summary=summary,
            note=notice.note,
            actor_name=notice.actor_name,
            request_url=request_url(booking),
        ),
        in_app_title=title,
        in_app_body=body,
        url=url,
        period=period,
    )


def send_new_guide_email(booking: TourBooking, *, key: str, invite: bool = False) -> None:
    """Tell the visitor who their guide is now: an FYI, never a question.

    After a trade was accepted (#1308), or a request handed to a free guide at its confirm by time
    (#1409, #1510: the visitor already held it as booked). Same time and the Reschedule and Cancel
    links. A trade sends no calendar invite, since the invite names no guide and nothing on it
    changed; a hand off sends the updated one (``invite``), since the new guide's tour may end at
    another time. The guide's first name only, as in every visitor email. ``key`` names the change
    (the trade, or the hand off's SEQUENCE), so each one tells the visitor once.
    """
    name = guide_first_name(booking.guide)
    attachments: list[tuple[str, str | bytes, str]] = [_ics_attachment(booking)] if invite else []
    emit_with_email_shell(
        VISITOR_EVENT,
        target=booking,
        context={"user": None},
        subject=f"Your Past Lives tour guide is now {name}" if name else "Your Past Lives tour has a new guide",
        text_template="tours/emails/visitor_new_guide.txt",
        html_template="tours/emails/visitor_new_guide.html",
        template_context=visitor_context(booking, invite=invite),
        attachments=attachments,
        email_to=booking.visitor_email,
        period=f"tour:{booking.pk}:new_guide:{key}",
        recipient_user_ids=set(),
    )


def tell_guide_checked_in(booking: TourBooking) -> None:
    """Tell the tour's guide (or the admins when it has none) that the visitor is at the front desk (#950).

    Email, bell and push (email since #1362, feedback request 44), "Your 4:00 tour is here", or for the
    admins of a tour with no guide "A 4:00 tour is here (no guide)". The email names the visitor, the
    party and the time and opens the tour's row on Upcoming. The period is the booking, so a second
    check in never sends twice.
    """
    local = timezone.localtime(booking.starts_at)
    title = f"Your {local:%-I:%M} tour is here" if booking.guide else f"A {local:%-I:%M} tour is here (no guide)"
    emit_with_email_shell(
        GUIDE_CHECKED_IN_EVENT,
        target=booking,
        context={"guide": booking.guide},
        subject=title,
        text_template="tours/emails/guide_checked_in.txt",
        html_template="tours/emails/guide_checked_in.html",
        template_context=guide_context(booking, title=title, request_url=request_url(booking)),
        in_app_title=title,
        in_app_body=f"{booking.visitor_name}, {_people(booking)}, checked in at the front desk.",
        url=reverse("tours:upcoming"),
        period=f"tour:{booking.pk}:checked_in",
    )


def notes_url(booking: TourBooking) -> str:
    """The booking's row on its tab with its Notes open (#1274), relative, for the bell."""
    return f"{reverse(booking.table_url_name(timezone.now()))}?notes={booking.pk}#{request_anchor(booking)}"


def send_visitor_note(note: TourBookingNote) -> None:
    """Email the visitor a note a Tour Guide or an admin wrote on their booking (#1274).

    "A message about your Past Lives tour", in the visitor shell, with the note under "A note from
    <first name>", the tour's facts and, while the tour is booked and has not started, the
    Reschedule and Cancel links. No calendar invite: nothing about the tour changed. Once per note.
    """
    booking = note.booking
    # A Confirm First booking still waiting (#1510) is booked to the visitor, and names no guide.
    can_change = booking.status in TourBooking.UPCOMING and booking.starts_at > timezone.now()
    label = "A note from Past Lives" if booking.is_request else note_label(note.author)
    emit_with_email_shell(
        VISITOR_EVENT,
        target=booking,
        context={"user": None},
        subject=f"A message about your Past Lives tour on {short_when(booking.starts_at)}",
        text_template="tours/emails/visitor_note.txt",
        html_template="tours/emails/visitor_note.html",
        template_context=visitor_context(booking, staff_message=note.body, note_label=label, can_change=can_change),
        email_to=booking.visitor_email,
        period=f"tour:{booking.pk}:note:{note.pk}",
        recipient_user_ids=set(),
    )


def tell_staff_note(note: TourBookingNote, recipient_ids: set[int]) -> None:
    """Bell the staff a note reaches (:meth:`TourBookingNote.staff_user_ids`) about a new note (#1274).

    "Note on Sam's tour", with the writer's name and the note's words, linking the booking's
    Notes. The period is the note's own (``NOTICE_PERIOD``), so an edit or a delete rewrites the bell.
    """
    booking = note.booking
    writer = person_name(note.author) if note.author is not None else UNNAMED_STAFF
    emit(
        NOTE_ADDED_EVENT,
        target=booking,
        context={"guide": booking.guide},
        title=f"Note on {booking.visitor_first_name}'s tour, {short_when(booking.starts_at)}",
        body=f"{writer}: {note.body}",
        url=notes_url(booking),
        period=note.notice_period,
        recipient_user_ids=recipient_ids,
    )


def reminder_period(booking: TourBooking) -> str:
    """The reminder's ``EventDelivery`` slot: one per booking and start, shared by the automatic send and Send Reminder.

    The start is written in UTC whatever zone the booking holds it in, so a booking fresh from a form
    and the same booking read back from the database take the same slot.
    """
    return f"tour:{booking.pk}:reminder:{booking.starts_at.astimezone(UTC):%Y%m%dT%H%MZ}"


def tour_day_label(starts_at: datetime, now: datetime) -> str:
    """The reminder's "your tour is ..." (#1722): "today", "tomorrow", else "on Tue, Jan 8", in local days."""
    day, today = timezone.localdate(starts_at), timezone.localdate(now)
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    return f"on {date_format(day, 'D, M j')}"


def build_reminder_occurrence(booking: TourBooking, *, now: datetime) -> ScheduledOccurrence:
    """The visitor's reminder as a scheduled occurrence sent around ``now``, due at local noon of the tour's day.

    Noon of the day (:func:`core.events.scheduling.local_noon`) puts it in that day's morning run, never
    the day before (#1722). Keyed on the booking and its start (:func:`reminder_period`), so it goes once
    per start: a moved tour gets a reminder for its new time, and a re-run never sends a second. ``now``
    is when it goes, so it says "today", "tomorrow" or the day (:func:`tour_day_label`).
    """
    message: Message = email_shell_message(
        event_key=VISITOR_EVENT,
        subject=f"Reminder: your Past Lives tour is {short_when(booking.starts_at)}",
        text_template="tours/emails/visitor_reminder.txt",
        html_template="tours/emails/visitor_reminder.html",
        template_context=visitor_context(booking, tour_day=tour_day_label(booking.starts_at, now)),
    )
    return ScheduledOccurrence(
        event_key=VISITOR_EVENT,
        anchor=booking.starts_at,
        offset=local_noon(timezone.localdate(booking.starts_at)) - booking.starts_at,
        context={"user": None},
        period=reminder_period(booking),
        target=booking,
        messages={Channel.EMAIL: message},
        attachments={Channel.EMAIL: [_ics_attachment(booking)]},
        email_to=booking.visitor_email,
    )


def reminders_sent(bookings: list[TourBooking]) -> dict[int, datetime]:
    """When each booking's reminder for its current start first went (#1722), by booking pk, in one query.

    A booking missing from the result has had no reminder for its start, by hand or automatically.
    """
    periods = {reminder_period(booking): booking.pk for booking in bookings}
    if not periods:
        return {}
    sent: dict[int, datetime] = {}
    rows = EventDelivery.objects.filter(
        event_key=VISITOR_EVENT, channel=Channel.EMAIL.value, period__in=list(periods)
    ).values_list("period", "created_at")
    for period, created_at in rows:
        pk = periods[period]
        if pk not in sent or created_at < sent[pk]:
            sent[pk] = created_at
    return sent


def send_reminder(booking: TourBooking, *, again: bool = False) -> None:
    """Send the visitor's reminder now, from an Upcoming tour's menu (#1722).

    A first send takes the same ``EventDelivery`` slot as the automatic reminder, so a double click, a
    stale page or a send racing the morning run sends once, and the morning run skips a tour reminded by
    hand. Only Send Reminder Again, behind its confirm, passes ``again``: it sends on a slot of its own.

    Raises:
        ReminderAlreadySentError: A first send found this start's reminder already sent; nothing went.
        ReminderNotSentError: It did not go out; the slot was handed back.
    """
    occurrence = build_reminder_occurrence(booking, now=timezone.now())
    if again:
        occurrence = dataclasses.replace(
            occurrence, period=f"{occurrence.period}:again:{timezone.now():%Y%m%dT%H%M%S%f}"
        )
    result = occurrence.fire()
    if result.delivery_count:
        return
    if result.skipped_duplicates:
        raise ReminderAlreadySentError
    raise ReminderNotSentError


def tour_reminder_occurrences(start: datetime, end: datetime) -> Iterator[ScheduledOccurrence]:
    """The tour reminders a morning run owns (a daily reminder source): booked tours in its batch,
    ``[start, end)``, which :func:`core.events.scheduler.run_daily` sends when their day is the run's own.
    Cancelled tours are never candidates."""
    bookings = TourBooking.objects.filter(
        status=TourBooking.Status.BOOKED,
        starts_at__gte=start,
        starts_at__lt=end,
    ).select_related("guide")
    for booking in bookings:
        yield build_reminder_occurrence(booking, now=start)


def follow_up_signer(booking: TourBooking, sender: Member | None) -> tuple[str, str]:
    """Who signs the Tour Follow Up email (#1345): the tour's guide, else whoever sends it, else Past Lives.

    Returns:
        The name and the portal email under it; the email is blank for Past Lives or a member with none.
    """
    person = booking.guide if booking.guide is not None else sender
    if person is None:
        return "Past Lives", ""
    return person.display_name, person.primary_email


def _cased(name: str) -> str:
    """A word booked all lowercase ("bob") is capitalised; one with its own capitals ("deAndre") stays as typed."""
    return " ".join(word[0].upper() + word[1:] if word.islower() else word for word in name.split())


def follow_up_subject(booking: TourBooking) -> str:
    """``Tour Follow Up - <visitor full name>`` (Morlock), a lowercase booking capitalised."""
    return f"Tour Follow Up - {_cased(booking.visitor_name)}"


def follow_up_recipients(booking: TourBooking) -> list[str]:
    """The guest, then Tour Settings' Also send to address, both for the one To line (#1345)."""
    also = FacilityTourSettings.load().follow_up_also_to.strip()
    recipients = [booking.visitor_email]
    if also and also.lower() != booking.visitor_email.lower():
        recipients.append(also)
    return recipients


def follow_up_context(booking: TourBooking, sender: Member | None) -> dict[str, Any]:
    """What the Tour Follow Up email renders against: only the greeting and the sign-off change."""
    signer_name, signer_email = follow_up_signer(booking, sender)
    return {
        "greeting_name": _cased(booking.visitor_first_name),
        "signer_name": signer_name,
        "signer_email": signer_email,
        "newsletter_url": NEWSLETTER_URL,
    }


def _deliver_follow_up(booking: TourBooking, sender: Member | None) -> None:
    """Send the Tour Follow Up email once, every recipient on the To line.

    Raises:
        FollowUpNotSentError: The send failed (logged in the Email Log as failed).
    """
    message = email_shell_message(
        event_key=FOLLOW_UP_TRIGGER,
        subject=follow_up_subject(booking),
        text_template="tours/emails/visitor_follow_up.txt",
        html_template="tours/emails/visitor_follow_up.html",
        template_context=follow_up_context(booking, sender),
    )
    log = send_email(
        to=follow_up_recipients(booking),
        subject=message.title,
        trigger_kind=FOLLOW_UP_TRIGGER,
        text_body=message.body,
        html_body=message.html_body,
        best_effort=True,
    )
    if log.status != log.Status.SENT:
        raise FollowUpNotSentError(log.error_message or log.status)


def send_follow_up(booking: TourBooking, *, sender: Member, again: bool = False) -> None:
    """Send the Tour Follow Up email from the Past tab (#1345) and record who sent it and when.

    A first send claims the tour first (:meth:`TourBooking.claim_follow_up`), so a double click, a
    stale page or a click racing the automatic send sends once. Only Send Follow Up Again, behind its
    confirm, passes ``again``: it sends, then records, leaving the earlier record if the send fails.

    Raises:
        FollowUpAlreadySentError: A first send found it already sent; nothing went.
        FollowUpNotSentError: It did not go out; the claim is handed back and the row stays as it was.
    """
    at = timezone.now()
    if again:
        _deliver_follow_up(booking, sender)
        booking.record_follow_up(sender, at)
        return
    if not booking.claim_follow_up(at, sender):
        booking.refresh_from_db()
        raise FollowUpAlreadySentError(booking.follow_up_day)
    _send_claimed(booking, sender, at)
    booking.clear_follow_up_failure()


def _send_claimed(booking: TourBooking, sender: Member | None, at: datetime) -> None:
    """Send a claimed follow up; on any failure hand the claim back, so the row stays unsent, and re-raise."""
    try:
        _deliver_follow_up(booking, sender)
    except BaseException:
        booking.release_follow_up(at)
        raise


def send_due_follow_ups(now: datetime) -> int:
    """Send every automatic Tour Follow Up email owed by now (#1345); idle while Tour Settings leaves it off.

    Catch-up, not a window: a tour is owed once its end plus the hours has passed, and only tours
    that ended after automatic sending was turned on (``follow_up_auto_since``) are, so a missed
    tick sends them on the next and turning it on never reaches tours that finished before. Each
    is claimed first, so a re-run or a racing tick sends nothing new, and a send that fails hands
    its claim back and marks the tour failed (``follow_up_failed_at``): it is never tried again, and the
    Past row asks a guide to send it by hand.

    Returns:
        How many went out.
    """
    tour_settings = FacilityTourSettings.load()
    after, since = tour_settings.follow_up_delay, tour_settings.follow_up_auto_since
    if after is None or since is None:
        return 0
    sent = 0
    due = TourBooking.objects.follow_ups_due(now, after, since).select_related("guide__user")
    for booking in due:
        if not booking.claim_follow_up(now, None):
            continue
        try:
            _deliver_follow_up(booking, None)
        except FollowUpNotSentError:
            # Tried once, never again: a provider that took it and timed out must not send a copy every tick.
            booking.fail_follow_up(now)
            logger.warning("Tour follow up for booking %s did not send; a guide sends it by hand.", booking.pk)
            continue
        except BaseException:
            booking.release_follow_up(now)
            raise
        sent += 1
    return sent


def send_missed_you(booking_id: int, *, now: datetime | None = None) -> bool:
    """Send Sorry we missed you! to a visitor marked No show (#1596), once; the ``send_missed_you_email`` task.

    Claimed first (:meth:`TourBooking.claim_missed_you`), which re-reads the row: a booking gone,
    switched back to Attended, with no email, from before :data:`tours.models.MISSED_YOU_SINCE`, or
    already sent gets nothing, so a second queued run sends nothing more. The tour emails' layout,
    Book Another Time to the booking page; logged in the Email Log as ``tour.missed_you``.

    Returns:
        Whether it went out now.

    Raises:
        MissedYouNotSentError: The send failed; the claim is handed back so a new No show mark may send it.
    """
    booking = TourBooking.objects.filter(pk=booking_id).select_related("guide").first()
    at = now or timezone.now()
    if booking is None or not booking.claim_missed_you(at):
        return False
    try:
        message = email_shell_message(
            event_key=MISSED_YOU_TRIGGER,
            subject=MISSED_YOU_SUBJECT,
            text_template="tours/emails/visitor_missed_you.txt",
            html_template="tours/emails/visitor_missed_you.html",
            template_context=visitor_context(booking),
        )
        log = send_email(
            to=booking.visitor_email,
            subject=message.title,
            trigger_kind=MISSED_YOU_TRIGGER,
            text_body=message.body,
            html_body=message.html_body,
            best_effort=True,
        )
    except BaseException:
        booking.release_missed_you(at)
        raise
    if log.status != log.Status.SENT:
        booking.release_missed_you(at)
        raise MissedYouNotSentError(log.error_message or log.status)
    return True
