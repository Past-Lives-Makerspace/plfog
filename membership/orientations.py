"""Orientation orchestration: iCal invites, transactional emails, activity + notifications.

The models hold state and guards; this module wires the side effects around each
lifecycle transition (book → confirm / decline / cancel). Every member-facing
email carries an ``.ics`` so Google/Outlook can track the appointment, and each
transition logs ``SiteActivity`` and fires an in-app notification.
"""

from __future__ import annotations

import dataclasses
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, cast

import icalendar
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.db.models import Q
from django.tasks import task
from django.templatetags.static import static
from django.urls import reverse
from django.utils import dateformat, timezone

from core.email import add_invite_parties, invite_mimetype
from core.events.discord import embed_color_from_hex
from core.events.emit import emit
from core.events.registry import Channel
from core.events.senders import email_shell_message, emit_with_email_shell
from core.events.templates import rendered_message
from core.models import SiteActivity
from core.urls_util import member_absolute_url
from core.tasks import enqueue_at_on_commit
from hours.follow import lock_person
from membership.orientation_copy import STANDARD_NONMEMBER_THANKYOU_BODY, STANDARD_THANKYOU_BODY
from membership.orientation_pricing import PriceTerms

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from billing.models import LateCancellationFee
    from core.events.channels import Message
    from core.models import EventDelivery

    from membership.models import (
        ChangeTarget,
        Equipment,
        Guild,
        Member,
        OrientationAvailability,
        OrientationAvailabilityBlock,
        OrientationBooking,
        OrientationBookingMessage,
        OrientationSlot,
        OrientationType,
    )

logger = logging.getLogger(__name__)

_ACTION_SALT = "orientation-action"
_ACTION_MAX_AGE = 90 * 24 * 3600  # 90 days — long enough to schedule, bounded for safety
_ACTIONS = frozenset({"confirm", "decline", "cancel", "accept_time", "keep_time", "confirm_change", "decline_change"})
#: Marks a link minted for the one person whose email carries it (#1127): a guild request's
#: per person send. Every other link carries no marker (see :func:`read_action_addressed`).
_ADDRESSED_VERSION = 2
#: The member's answers to a proposed new time (#853). Their links carry the proposal they answer.
PROPOSAL_ACTIONS = frozenset({"accept_time", "keep_time"})
#: An Orientor's answers to a member's change of time (#1738). Their links carry the change they answer.
CHANGE_ACTIONS = frozenset({"confirm_change", "decline_change"})

_CHECKOUT_SALT = "orientation-checkout"
_CHECKOUT_MAX_AGE = 30 * 24 * 3600  # 30 days — outlives any Checkout session by a wide margin
_CHECKOUT_SESSION_LIFETIME = timedelta(hours=1)  # Stripe expires_at; abandoned checkouts die server-side
_HOLD_SWEEP_AGE = timedelta(hours=2)  # strictly after session expiry, so the sweep never races a live checkout

#: What Checkout shows under the item and above the pay button: the card is held, not charged (#1128).
CHECKOUT_HOLD_NOTE = (
    "Your card is held, not charged, until an Orientor confirms your time. "
    "If the request is declined or cancelled first, the hold is released and you pay nothing."
)

#: Why the system declined a request, for the decline email (#1128): its card would not charge on
#: confirm, nobody confirmed it before the hold had to be released, or nobody confirmed it within
#: 72 hours or before its time (#1469).
DECLINE_CARD_FAILED = "card_failed"
DECLINE_HOLD_EXPIRED = "hold_expired"
DECLINE_NO_ANSWER = "no_answer"
# The activity row's note for the system's own declines, in the words the decline email uses.
_DECLINE_REASON_NOTES = {
    DECLINE_CARD_FAILED: "The card could not be charged when the request was confirmed.",
    DECLINE_HOLD_EXPIRED: "Nobody confirmed the request before the hold on the card ran out.",
    DECLINE_NO_ANSWER: "Nobody confirmed the request in time.",
}


def _absolute_url(path: str) -> str:
    """Turn a relative hub path into an absolute URL using the member-site base."""
    base = settings.MEMBER_BASE_URL.rstrip("/")
    return f"{base}{path}"


def make_action_token(
    booking: OrientationBooking,
    action: str,
    *,
    recipient: Member | None = None,
    proposal: str = "",
    addressed: bool = False,
) -> str:
    """Sign a no-login token authorizing one ``action`` on one ``booking`` (for email links).

    ``recipient`` stamps the link's addressee into the payload so a no-login
    decline/cancel can credit the person who clicked it (refund attribution).
    ``proposal`` stamps an Accept or Keep link with the proposal it answers
    (:attr:`OrientationBooking.proposal_key`), so a replaced proposal's links go stale.
    ``addressed`` marks a link minted for the one person whose email carries it
    (:func:`read_action_addressed`); only a request's per person send sets it.
    """
    payload: dict[str, Any] = {"booking": booking.pk, "action": action}
    if recipient is not None:
        payload["recipient"] = recipient.pk
        if addressed:
            payload["v"] = _ADDRESSED_VERSION
    if proposal:
        payload["proposal"] = proposal
    return signing.dumps(payload, salt=_ACTION_SALT)


def read_action_token(token: str) -> tuple[OrientationBooking, str, Member | None]:
    """Decode an action token to its (booking, action, recipient).

    ``recipient`` is the Member the link was addressed to, or ``None`` for
    payloads that predate the field (or whose member has since been deleted).

    Raises:
        signing.BadSignature: If the token is invalid, expired, or names an unknown action.
        OrientationBooking.DoesNotExist: If the booking no longer exists.
    """
    from membership.models import Member, OrientationBooking

    data = signing.loads(token, salt=_ACTION_SALT, max_age=_ACTION_MAX_AGE)
    action = data["action"]
    if action not in _ACTIONS:
        raise signing.BadSignature("unknown orientation action")
    booking = OrientationBooking.objects.select_related("slot", "guild", "member").get(pk=data["booking"])
    recipient = Member.objects.filter(pk=data["recipient"]).first() if "recipient" in data else None
    return booking, action, recipient


def read_action_proposal(token: str) -> str:
    """The proposal an Accept or Keep link answers (#853), or "" for any other action's link.

    Read after :func:`read_action_token` has vetted the token, so it only decodes.
    """
    data = signing.loads(token, salt=_ACTION_SALT, max_age=_ACTION_MAX_AGE)
    return str(data["proposal"]) if "proposal" in data else ""


def read_action_addressed(token: str) -> bool:
    """Whether a link was minted for the person it names, so whoever clicks it is that person (#1127).

    True only for a link minted for its one reader: a guild request's per person send
    (#1127). Any other link carries no marker: one from before #1127 (a shared slot's request
    went to many people stamped with the guild lead), or an equipment request's one send to
    every manager naming the slot's manager. Its recipient says nothing about who clicked. Read after :func:`read_action_token` has vetted the token, so it only decodes.
    """
    data = signing.loads(token, salt=_ACTION_SALT, max_age=_ACTION_MAX_AGE)
    return "recipient" in data and data.get("v") == _ADDRESSED_VERSION


def apply_token_action(
    booking: OrientationBooking,
    action: str,
    *,
    recipient: Member | None = None,
    proposal: str = "",
    addressed: bool = False,
) -> str:
    """Apply an email-link action, honoring valid state transitions.

    ``recipient`` (from the token payload) attributes side effects — a paid
    booking's automatic refund credits the person whose link was clicked;
    ``None`` leaves the refund initiator as "System". ``proposal`` is the proposal an
    Accept or Keep link answers (:func:`read_action_proposal`). ``addressed``
    (:func:`read_action_addressed`) says the recipient is who clicked: only then does a
    confirm name them to the guild lead.

    Returns a short status: "confirmed", "declined", "cancelled", "accepted", "kept",
    an Accept or Keep link's refusal from :func:`answer_proposal` ("stale", "passed",
    "unavailable"), a member change's answer from :func:`answer_member_change`
    ("change_confirmed", "change_declined", or the same refusals), "already" (when the booking was no longer in a state the action
    applies to), or for a confirm whose card hold would not charge (#1128) "card_failed"
    (declined, the member emailed) or "try_again" (Stripe unreachable, nothing changed).
    """
    from membership.models import HoldCaptureFailed, HoldCaptureUnavailable, OrientationBooking, OrientationError

    if action in PROPOSAL_ACTIONS:
        return answer_proposal(booking, accept=action == "accept_time", proposal=proposal)
    if action in CHANGE_ACTIONS:
        # Credit, as for a confirm: the link's addressee only while they still run this booking.
        runner = recipient if recipient is not None and booking.may_be_run_by(recipient) else None
        return answer_member_change(booking, confirm=action == "confirm_change", key=proposal, actor=runner)
    actor = recipient.user if recipient is not None else None
    statuses = OrientationBooking.Status
    if action == "cancel":
        if booking.status in (statuses.REQUESTED, statuses.CONFIRMED):
            # The member's own emailed link: a late cancel of a confirmed booking carries the fee.
            cancel_orientation(booking, actor_label=booking.member.staff_label, actor=actor, self_cancel=True)
            return "cancelled"
        return "already"
    if booking.status != statuses.REQUESTED:
        return "already"
    if action == "confirm":
        # Credit (and a paid booking's payout) goes to the link's addressee only while they
        # still run this booking; a link lives 90 days, and an old lead's must not be paid.
        # Otherwise the booking's own default applies, exactly as before.
        runner = recipient if recipient is not None and booking.may_be_run_by(recipient) else None
        try:
            confirm_orientation(booking, oriented_by=runner, confirmed_by=recipient if addressed else None)
        except HoldCaptureFailed:
            return "card_failed"
        except HoldCaptureUnavailable:
            return "try_again"
        except OrientationError:
            # A decline or cancel landed between the page and the click.
            return "already"
        return "confirmed"
    decline_orientation(booking, actor=actor)
    return "declined"


def _action_url(
    booking: OrientationBooking,
    action: str,
    *,
    recipient: Member | None = None,
    proposal: str = "",
    addressed: bool = False,
) -> str:
    return _absolute_url(
        reverse(
            "hub_orientation_action",
            args=[make_action_token(booking, action, recipient=recipient, proposal=proposal, addressed=addressed)],
        )
    )


def build_ics(booking: OrientationBooking, *, method: str, status: str) -> bytes:
    """Build a single-VEVENT iCalendar invite for an orientation booking.

    Args:
        booking: The orientation booking to describe.
        method: iCalendar METHOD — "REQUEST" for create/update, "CANCEL" to retract.
        status: VEVENT STATUS — "TENTATIVE", "CONFIRMED", or "CANCELLED".

    Returns:
        The serialized iCalendar bytes (suitable as an email attachment).
    """
    slot = booking.slot
    cal = icalendar.Calendar()
    cal.add("prodid", "-//Past Lives Makerspace//Orientations//EN")
    cal.add("version", "2.0")
    cal.add("method", method)
    event = icalendar.Event()
    event.add("uid", f"orientation-{booking.pk}@pastlives")
    event.add("summary", f"{booking.orientation_type.name} orientation — {booking.orientation_type.owner_name}")
    event.add("dtstart", slot.starts_at)
    event.add("dtend", slot.ends_at)
    event.add("dtstamp", timezone.now())
    if booking.last_moved_at is not None:
        # A moved booking (#853, and a member's own move, #1738) keeps its UID, so calendars
        # update the event in place; a later SEQUENCE is what tells them this copy supersedes
        # the one they hold.
        event.add("sequence", ics_sequence(booking.last_moved_at))
    event.add("status", status)
    # An invitation from us to the member at the address the email goes to, so their calendar
    # applies a move or a cancel (#1287).
    add_invite_parties(event, attendee_email=booking.member.primary_email, attendee_name=booking.member.greeting_name)
    if slot.location:
        event.add("location", slot.location)
    description = f"{booking.orientation_type.name} orientation for {booking.orientation_type.owner_name} at Past Lives Makerspace."
    label = slot.with_label
    if label:
        description += f" {label[0].upper()}{label[1:]}."
    event.add("description", description)
    cal.add_component(event)
    return cal.to_ical()


#: The SEQUENCE epoch: seconds counted from here stay inside iCalendar's signed 32 bit
#: INTEGER until 2094, and two moves a second apart still count up.
_ICS_SEQUENCE_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


def ics_sequence(moved_at: datetime) -> int:
    """The invite's SEQUENCE for a booking last moved at ``moved_at``: whole seconds since 2026."""
    return int((moved_at - _ICS_SEQUENCE_EPOCH).total_seconds())


def _context(booking: OrientationBooking, **extra: Any) -> dict[str, Any]:
    member = booking.member
    return {
        "booking": booking,
        "slot": booking.slot,
        "guild": booking.guild,
        "orientation_type": booking.orientation_type,
        "greeting_name": member.greeting_name,
        "owner_name": booking.orientation_type.owner_name,
        "owner_url": booking.orientation_type.owner_page_url(),
        "owner_page_label": "equipment page" if booking.orientation_type.is_equipment_owned else "guild page",
        "cancel_url": _action_url(booking, "cancel", recipient=member),
        # Change Time (#1738): the booking's card on its owner page, signed in, the picker open.
        "change_url": _absolute_url(booking.member_change_path),
        # The member's booking page, where they read and answer the booking's messages.
        "messages_url": _absolute_url(booking.member_messages_url),
        # Someone who cannot sign in (#1893) gets no link into the portal: only the signed, no login ones.
        "locked_out": member.is_locked_out,
        # The cancelled email's guarded fee block (#456): the row and its page, set by cancel_orientation.
        "late_fee": None,
        "late_fee_pay_url": "",
        **extra,
    }


def _emit_member_email(
    booking: OrientationBooking,
    *,
    action: str,
    subject: str,
    template: str,
    ics: tuple[str, bytes, str] | None,
    in_app_title: str = "",
    in_app_body: str = "",
    extra_context: dict[str, Any] | None = None,
) -> None:
    """Emit a member-facing orientation email (structural shell + optional ``.ics``).

    The email body is the existing ``membership/emails/<template>.{txt,html}`` shell,
    preserved verbatim; the ``.ics`` rides along as an attachment. The
    ``TransactionalEmailLog`` audit label is the event key (``orientation_update``) — one
    vocabulary, so the audit log joins to the event + its preferences (Phase 7). When
    ``in_app_title`` is set the member also gets an ``orientation_update`` bell row
    (confirm/decline/cancel); when it is empty (the request-received email) no in-app row
    is created — the member context is suppressed so the resolver finds nobody and only
    the explicit email goes out.

    ``action`` buckets the idempotency window per booking + lifecycle step, so a booking's
    request / confirm / decline / cancel emails are independent (each one sends once),
    while a re-run of the SAME step is deduped — replacing the old "send every time".
    """
    ctx = _context(booking, **(extra_context or {}))
    # Member in-app only fires for confirm/decline/cancel (in_app_title set). For the
    # request-received email, suppress the in-app by giving the resolver no member.
    resolver_context: dict[str, Any] = {"booking": booking} if in_app_title else {"member": None}
    emit_with_email_shell(
        "orientation_update",
        target=booking,
        context=resolver_context,
        subject=subject,
        text_template=f"membership/emails/{template}.txt",
        html_template=f"membership/emails/{template}.html",
        template_context=ctx,
        in_app_title=in_app_title,
        in_app_body=in_app_body,
        url=booking.orientation_type.owner_page_path(),
        attachments=[ics] if ics is not None else None,
        email_to=booking.member.primary_email,
        period=f"booking:{booking.pk}:{action}",
    )


def _ics(booking: OrientationBooking, *, method: str, status: str) -> tuple[str, bytes, str]:
    return ("orientation.ics", build_ics(booking, method=method, status=status), invite_mimetype(method))


def _fan_out_request(booking: OrientationBooking, *, actor: User | None = None) -> None:
    """The full request fan-out: member "request received" email (+ TENTATIVE ``.ics``),
    the ``ORIENTATION_REQUESTED`` activity row, and the lead/orientor request email + in-app.

    The row's actor is ``actor`` (a staffer seating the member by hand), else the member.

    Callable on an existing booking so the paid flow can fire it from the webhook —
    for a paid booking, emails only ever go out for money in hand. The ``emit``
    ``period`` dedupe (``booking:{pk}:request``) makes webhook re-delivery
    double-send-proof even beyond the status guard.
    """
    _emit_member_email(
        booking,
        action="request",
        subject=f"Orientation request received — {booking.orientation_type.owner_name}",
        template="orientation_request",
        ics=_ics(booking, method="REQUEST", status="TENTATIVE"),
    )
    SiteActivity.log(SiteActivity.Kind.ORIENTATION_REQUESTED, actor=actor or booking.member.user, target=booking)
    _emit_lead_request(booking)


def _lock_orientor(member_id: int | None) -> None:
    """Take the orientor's person lock (#1300, :func:`hours.follow.lock_person`) before a booking checks their time.

    The lock every tour booking of theirs and every save of their hours takes too, so an
    orientation and a tour racing for one person queue and the second sees the first. Taken
    before the equipment and window locks, in the order every path takes them. A shared slot
    has no orientor and locks nothing. Must run inside ``transaction.atomic()``.
    """
    if member_id is not None:
        lock_person(member_id)


def _lock_people(orienter_id: int | None, member: Member) -> None:
    """Take the orientor's person lock and the booking member's, the lower pk first (#1856).

    The member's makes their own bookings queue, so of two orientations booked at once the second
    sees the first and only one is their first orientation. Every road that holds two people's locks
    takes the lower pk first (the tour side is ``tours.availability._person_locked``, an hours row
    changing its person ``hours.follow.FollowsHours``), because the member may be an Orientor or a
    Tour Guide too: two people orienting each other never wait on each other crosswise.
    Must run inside ``transaction.atomic()``, before the equipment and window locks.
    """
    for person_id in sorted({pk for pk in (orienter_id, member.pk) if pk is not None}):
        lock_person(person_id)


def _lock_used_equipment(orientation_type: OrientationType) -> None:
    """Take the Equipment row lock on every item ``orientation_type`` uses, in pk order (#665).

    The same lock object ``reserve()`` (``membership/equipment.py``) takes, so a
    reservation and an orientation request racing for one span serialize on it and
    exactly one wins. ``uses_equipment`` always lists an equipment owned type's owner,
    so this covers both owners; pk order keeps two multi item bookings from deadlocking.
    A type that uses no equipment locks nothing. Must run inside ``transaction.atomic()``.
    """
    from membership.models import Equipment

    used = list(orientation_type.uses_equipment.values_list("pk", flat=True))
    list(Equipment.objects.select_for_update().filter(pk__in=used).order_by("pk"))


def _lock_slot(slot: OrientationSlot) -> OrientationSlot:
    """``slot`` re-read under its row lock, the last lock every seat taking path takes (#1738).

    A new booking, a checkout hold and a member's change of time all take it after the
    orientor and equipment locks, then check the seat on the locked row, so two of them racing
    for a last seat queue here and the second sees the first. ``of=("self",)``: the nullable
    guild join must stay outside FOR UPDATE on Postgres. Must run inside ``transaction.atomic()``.
    """
    from membership.models import OrientationSlot

    return (
        OrientationSlot.objects.select_for_update(of=("self",))
        .select_related("orientation_type", "guild", "orienter", "availability")
        .get(pk=slot.pk)
    )


def request_orientation(
    slot: OrientationSlot,
    member: Member,
    *,
    note: str = "",
    by_staff: bool = False,
    actor: User | None = None,
    quote: str = "",
    for_membership: bool = False,
) -> OrientationBooking:
    """Book a slot (REQUESTED) and fan out the request emails, activity, and orientor notification.

    A slot books under the row lock of every item its type uses (guard + create in
    one ``transaction.atomic()``), so it can never double book a machine against a
    reservation landing at the same moment, whoever owns the type (#665).

    ``by_staff=True`` is the dashboard's add-a-member path seating someone by hand; it
    licenses only the unpaid late fee guard (see :meth:`OrientationSlot.ensure_bookable_for`).
    ``actor`` is that staffer, whom the activity row names; by default the member asked.
    ``quote`` is the price the caller decided this booking is free at
    (:attr:`~membership.orientation_pricing.OrientationPrice.quote`), checked again on the
    locked slot (:meth:`OrientationSlot.book`), so a time that stopped being free meanwhile never
    books for nothing. ``for_membership`` is staff picking the person from the list in Add a Member:
    an upcoming member's membership then starts when this booking is marked oriented (#1895).

    Raises:
        OrientationError: Propagated from ``slot.book`` when the slot can't be booked, or its price changed.
    """
    from membership.memberships import tie_if_waiting

    with transaction.atomic():
        booking = _book_locked(slot, member, note=note, by_staff=by_staff, quote=quote)
        if for_membership:
            tie_if_waiting(booking)
    _fan_out_request(booking, actor=actor)
    return booking


def seat_by_staff(slot: OrientationSlot, member: Member) -> OrientationBooking:
    """Book ``member`` by hand inside the caller's transaction, telling nobody: :func:`announce_request` does, after it.

    Raises:
        OrientationError: Propagated from ``slot.book`` when the slot can't be booked.
    """
    return _book_locked(slot, member, by_staff=True)


def announce_request(booking: OrientationBooking, *, actor: User | None) -> None:
    """Send what any request sends for a booking :func:`seat_by_staff` made, once it has committed."""
    _fan_out_request(booking, actor=actor)


def _book_locked(
    slot: OrientationSlot, member: Member, *, note: str = "", by_staff: bool = False, quote: str = ""
) -> OrientationBooking:
    """Take every lock a booking needs, in order, and book ``slot``. Must run inside ``transaction.atomic()``."""
    _lock_people(slot.orienter_id, member)
    _lock_used_equipment(slot.orientation_type)
    return _lock_slot(slot).book(member, note=note, by_staff=by_staff, quote=quote)


@dataclass(frozen=True)
class EmailBooking:
    """What :func:`request_orientation_by_email` booked, and whether the person is new to us."""

    booking: OrientationBooking
    is_new_person: bool


def request_orientation_by_email(slot: OrientationSlot, *, name: str, email: str, actor: User) -> EmailBooking:
    """Staff seat someone by name and email who may not be a member (#1893), and email them as any request does.

    The email's own person is booked when it belongs to one, their status untouched; otherwise a
    guest account named ``name`` is made. The account and the booking commit together, so a time
    that cannot be booked leaves no account behind, and two staff adding one new email at once make
    one account: the second waits on the first's username, then finds that person.

    Raises:
        SuspendedPersonError: The email belongs to someone suspended.
        OrientationError: The time can't be booked, or no account could be found or made.
    """
    from core.services.guest_account import member_for_email
    from membership.models import Member, OrientationError, SuspendedPersonError

    with transaction.atomic():
        try:
            member, is_new_person = member_for_email(email, name=name)
        except ValueError as exc:
            raise OrientationError("We couldn't make an account for that email. Try a different one.") from exc
        if member.status == Member.Status.SUSPENDED:
            raise SuspendedPersonError(f"{member.staff_label} is suspended, so they can't be booked.")
        booking = _book_locked(slot, member, by_staff=True)
    _fan_out_request(booking, actor=actor)
    return EmailBooking(booking=booking, is_new_person=is_new_person)


def _ensure_custom_requestable(
    owner: Guild | Equipment, orientation_type: OrientationType, starts_at: datetime
) -> None:
    """Raise :class:`OrientationError` unless a custom request may target this owner + type at ``starts_at``.

    The owner's half of :attr:`OrientationType.allows_custom_requests` first (a guild's
    settings row, or the equipment's own switch, #733), so a refusal names the owner; then
    the type must be one of the owner's active types; then the time must clear the type's
    Booking notice (#766), refused here before any slot is written.
    """
    from membership.models import Equipment, GuildOrientationSettings, OrientationError

    if isinstance(owner, Equipment):
        if not owner.takes_custom_orientation_requests:
            raise OrientationError("This equipment isn't taking custom orientation requests right now.")
        owned = orientation_type.equipment_id == owner.pk
    else:
        settings_obj = GuildOrientationSettings.objects.filter(guild=owner).first()
        if settings_obj is None or not settings_obj.takes_custom_requests:
            raise OrientationError("This guild isn't taking custom orientation requests right now.")
        owned = orientation_type.guild_id == owner.pk
    if not owned or not orientation_type.is_active:
        raise OrientationError("That orientation isn't offered right now.")
    orientation_type.ensure_outside_booking_notice(starts_at)


def _create_custom_slot(
    orientation_type: OrientationType,
    starts_at: datetime,
    *,
    orienter: Member | None = None,
    location: str = "",
    terms: PriceTerms | None = None,
) -> OrientationSlot:
    """The one-off 1-seat CUSTOM slot a custom request books — sized by ITS type.

    The slot runs ``orientation_type.duration_minutes`` and sits at ``location``, else the
    type's ``default_location`` (issue #282: custom requests use the picked type's config).
    It carries the type's guild, which is empty for an equipment owned type, like every
    equipment slot. A custom request passes no ``orienter``, so it is a shared slot and the
    request reaches the owner's whole team; a guild move (#853) passes the booking's own
    orientor and place, so the moved orientation runs with the same person, and its price terms,
    so the member's own Change Time still offers the times that cost what they booked at (#1856).
    A custom request passes no ``terms``: the regular price, or a first orientation's. CUSTOM marks it
    as the booking's own (:attr:`OrientationSlot.OWN_SOURCES`), never part of the posted
    schedule.
    """
    from membership.models import OrientationSlot

    return OrientationSlot.objects.create(
        guild_id=orientation_type.guild_id,
        orientation_type=orientation_type,
        orienter=orienter,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=orientation_type.duration_minutes),
        seats=1,
        location=location or orientation_type.default_location,
        source=OrientationSlot.Source.CUSTOM,
        **(terms or PriceTerms()).fields(),
    )


def request_custom_orientation(
    owner: Guild | Equipment,
    member: Member,
    starts_at: datetime,
    *,
    orientation_type: OrientationType,
    note: str = "",
    quote: str = "",
) -> OrientationBooking:
    """Create a one-off MANUAL slot at ``starts_at`` and request it, reusing :func:`request_orientation`.

    Mirrors the hub custom-request views: a guild must have ``GuildOrientationSettings``
    that is both accepting bookings *and* allowing custom requests, equipment must take
    them (:attr:`Equipment.takes_custom_orientation_requests`, #733), and the picked
    ``orientation_type`` must be one of the owner's active types, else an
    :class:`~membership.models.OrientationError`. The slot ends the type's
    ``duration_minutes`` after the start, holds a single seat, and sits at the type's
    ``default_location``.

    Args:
        owner: The guild or equipment to orient for.
        member: The requesting member.
        starts_at: The proposed start, already in the future; one inside the type's Booking
            notice (#766) is refused before any slot is written.
        orientation_type: Which of the owner's orientations the member wants.
        note: Optional free-text note passed to the orientor.
        quote: The price the member was shown, checked as :func:`request_orientation` does.

    Returns:
        The created (REQUESTED) :class:`~membership.models.OrientationBooking`.

    Raises:
        OrientationError: If the owner isn't taking custom requests, the type isn't
            offered, the time is inside the Booking notice, or the booking fails. A booking
            failure deletes the orphan slot before re-raising, so a failed custom request
            never leaves a dangling slot.
    """
    from membership.models import OrientationError

    _ensure_custom_requestable(owner, orientation_type, starts_at)
    slot = _create_custom_slot(orientation_type, starts_at)
    try:
        return request_orientation(slot, member, note=note, quote=quote)
    except OrientationError:
        slot.delete()
        raise


def _carve_block_slot(
    block: OrientationAvailabilityBlock, orientation_type: OrientationType, starts_at: datetime, *, notice: bool = True
) -> OrientationSlot:
    """Lock the block row, recheck the interval, and carve out its 1-seat ``FROM_BLOCK`` slot.

    Must run inside ``transaction.atomic`` — ``select_for_update`` serializes
    concurrent bookings into the same block, and the recheck under the lock is what
    guarantees two members can't take one interval (the slot occupies its segment
    from the moment it exists, before its booking row lands). The segment costs what the
    window costs: it copies the locked window's price terms (#1856).

    Raises:
        OrientationError: Propagated from :meth:`OrientationAvailabilityBlock.ensure_start_valid`.
    """
    from membership.models import OrientationAvailabilityBlock, OrientationSlot

    locked = OrientationAvailabilityBlock.objects.select_for_update().get(pk=block.pk)
    locked.ensure_start_valid(orientation_type, starts_at, notice=notice)
    return OrientationSlot.objects.create(
        guild=locked.guild,
        orientation_type=orientation_type,
        orienter=locked.orienter,
        block=locked,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=orientation_type.duration_minutes),
        seats=1,
        location=locked.location or orientation_type.default_location,
        source=OrientationSlot.Source.FROM_BLOCK,
        **locked.terms.fields(),
    )


def request_block_orientation(
    block: OrientationAvailabilityBlock,
    member: Member,
    starts_at: datetime,
    *,
    orientation_type: OrientationType,
    note: str = "",
    quote: str = "",
) -> OrientationBooking:
    """Book ``starts_at`` inside an availability block (free types) — issue #283.

    Carves the 1-seat ``FROM_BLOCK`` slot and creates its booking in ONE transaction
    under a ``select_for_update`` lock on the block row, so a concurrent attempt at
    an overlapping interval waits, rechecks, and fails cleanly. The request fan-out
    (emails, activity, notifications) fires after commit, exactly like
    :func:`request_orientation`, whose ``quote`` check it shares.

    Raises:
        OrientationError: If the start is invalid (cancelled block, off-grid,
            doesn't fit, taken), the price changed, or the member fails the per-type booking guards.
            A guard failure rolls the carved slot back — no dangling slot.
    """
    with transaction.atomic():
        _lock_people(block.orienter_id, member)
        booking = _carve_block_slot(block, orientation_type, starts_at).book(member, note=note, quote=quote)
    _fan_out_request(booking)
    return booking


def start_block_orientation_checkout(
    block: OrientationAvailabilityBlock,
    member: Member,
    starts_at: datetime,
    *,
    orientation_type: OrientationType,
    note: str = "",
    amount_cents: int | None = None,
    quote: str = "",
) -> str:
    """Paid variant of :func:`request_block_orientation` — returns the Stripe Checkout URL.

    ``amount_cents`` is the member's amount on a sliding scale, passed with ``quote`` through to
    :func:`start_orientation_checkout` (a fixed price ignores it).

    The carve + the ``PENDING_PAYMENT`` hold + the Checkout Session all run inside
    the block-row lock: the hold is what occupies the segment, so it must exist
    before the lock releases. The Stripe call inside the lock is a deliberate
    tradeoff — contention is scoped to one block row, and a failure rolls back the
    slot and hold together (the delegate also expires its session best-effort).

    Raises:
        OrientationError: Propagated from the interval recheck or the booking guards.
    """
    with transaction.atomic():
        _lock_people(block.orienter_id, member)
        slot = _carve_block_slot(block, orientation_type, starts_at)
        return start_orientation_checkout(slot, member, note=note, amount_cents=amount_cents, quote=quote)


def parse_proposed_time(date_str: str, time_str: str) -> datetime:
    """Parse a member's proposed orientation ``date`` + ``time`` into a future, tz-aware datetime.

    ``date_str`` is ``YYYY-MM-DD``; ``time_str`` is 24h ``HH:MM`` or 12h ``h:mm am/pm``
    (spaces optional, case-insensitive). The result is interpreted in the site timezone.

    Raises:
        OrientationError: With member-friendly copy when either part is unreadable or the
            combined moment is not in the future.
    """
    from membership.models import OrientationError

    _UNREADABLE = "I couldn't read that time — use YYYY-MM-DD and HH:MM."
    try:
        day = datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise OrientationError(_UNREADABLE)
    cleaned = time_str.strip().lower().replace(" ", "")
    parsed_time = None
    for fmt in ("%H:%M", "%I:%M%p", "%I%p"):
        try:
            parsed_time = datetime.strptime(cleaned, fmt).time()
            break
        except ValueError:
            continue
    if parsed_time is None:
        raise OrientationError(_UNREADABLE)
    starts_at = timezone.make_aware(datetime.combine(day, parsed_time))
    if starts_at <= timezone.now():
        raise OrientationError("That time's already past — pick a future date and time.")
    return starts_at


# ── Paid orientations: Stripe Checkout orchestration ─────────────────────────


def make_checkout_token(booking: OrientationBooking) -> str:
    """Sign a token authorizing the Checkout return/cancelled pages for one booking."""
    return signing.dumps({"booking": booking.pk}, salt=_CHECKOUT_SALT)


def read_checkout_token(token: str) -> OrientationBooking:
    """Decode a checkout token to its booking.

    Raises:
        signing.BadSignature: If the token is invalid or expired.
        OrientationBooking.DoesNotExist: If the booking no longer exists.
    """
    from membership.models import OrientationBooking

    data = signing.loads(token, salt=_CHECKOUT_SALT, max_age=_CHECKOUT_MAX_AGE)
    return OrientationBooking.objects.select_related("slot", "guild", "member").get(pk=data["booking"])


def start_orientation_checkout(
    slot: OrientationSlot, member: Member, *, note: str = "", amount_cents: int | None = None, quote: str = ""
) -> str:
    """Open a Stripe Checkout for a paid guild's slot and return the hosted Checkout URL.

    The charge is the slot's own price (:meth:`OrientationType.price_at`), read on the locked
    slot and under the member's own lock: the fixed price, less a percent off time's discount or
    their first orientation discount, or on a sliding scale the member's ``amount_cents`` once it
    clears the floors (#636). It is checked here as well as in the view
    so no road reaches Stripe with an amount it refuses, and refused when it is no longer the
    ``quote`` the member was shown. The hold records the regular price and the discount (#1856).

    The Checkout holds the card rather than charging it (#1128): confirming the request
    charges it (:func:`confirm_orientation`), and declining, cancelling or six days with no
    answer releases it. The custom time and open window checkouts come through here too.

    Creates the seat-holding ``PENDING_PAYMENT`` booking first (no emails, no
    activity, no notifications — nothing has happened yet), then the Checkout
    Session. A Stripe API failure deletes the hold (and its orphan custom slot)
    and re-raises, mirroring the classes rollback.

    Raises:
        OrientationError: Propagated from the ``slot.book()`` guards — including
            the friendly "checkout in progress" duplicate at ``seat_holding()`` scope —
            and from the amount check, or when the price changed or the amount comes to $0.
    """
    from billing import stripe_utils
    from membership.models import OrientationBooking, OrientationError

    orientation_type = slot.orientation_type

    def create_hold() -> tuple[OrientationBooking, int]:
        locked = _lock_slot(slot)
        locked.ensure_bookable_for(member)
        price = locked.price_for(member)
        price.ensure_quoted(quote)
        charge = price.charge_cents(amount_cents)
        if charge <= 0:
            raise OrientationError("This orientation doesn't charge to book.")
        # amount_paid_cents stays 0 until money is actually in hand: the finalize step
        # records the card hold, and only confirming charges it. A provisional amount
        # here would make never-paid holds render as paid rows in staff surfaces.
        hold = OrientationBooking.objects.create(
            slot=slot,
            guild=slot.guild,
            member=member,
            status=OrientationBooking.Status.PENDING_PAYMENT,
            **price.booking_fields(),
        )
        # The note is the thread's first message; the request email carries it once paid.
        hold.write_message(author=member.user, body=note)
        return hold, charge

    # The Equipment row locks cover ONLY the guard and the hold: they are committed
    # before the Stripe round trip below, never held across it (a lock held over
    # a network call would stall every reservation on the tool).
    with transaction.atomic():
        _lock_people(slot.orienter_id, member)
        _lock_used_equipment(orientation_type)
        booking, charge_cents = create_hold()
    token = make_checkout_token(booking)
    metadata = {"kind": "orientation_booking", "booking_id": str(booking.pk)}
    try:
        session = stripe_utils.create_checkout_session(
            amount_cents=charge_cents,
            product_name=f"{orientation_type.name} orientation — {orientation_type.owner_name}",
            customer_email=member.primary_email,
            success_url=_absolute_url(reverse("hub_orientation_checkout_return", args=[token])),
            cancel_url=_absolute_url(reverse("hub_orientation_checkout_cancelled", args=[token])),
            metadata=metadata,
            # Stripe idempotency replays the original response, so this can never
            # revive an expired session — Resume mints fresh via re-booking instead.
            idempotency_key=f"orientation-checkout-{booking.pk}",
            expires_at=int((timezone.now() + _CHECKOUT_SESSION_LIFETIME).timestamp()),
            hold_only=True,
            hold_note=CHECKOUT_HOLD_NOTE,
        )
    except Exception:
        _delete_hold(booking)
        raise
    booking.stripe_session_id = session["id"]
    booking.save(update_fields=["stripe_session_id"])
    return session["url"]


def start_custom_orientation_checkout(
    owner: Guild | Equipment,
    member: Member,
    starts_at: datetime,
    *,
    orientation_type: OrientationType,
    note: str = "",
    amount_cents: int | None = None,
    quote: str = "",
) -> str:
    """Custom-time variant of :func:`start_orientation_checkout` — pay-to-book at the TYPE's price.

    ``amount_cents`` is a sliding scale type's member amount, passed with ``quote``, the price the
    member was shown, through to the delegate. Their first orientation discount applies here too.

    Creates the one-off 1-seat MANUAL slot (like :func:`request_custom_orientation`),
    then delegates. Any failure deletes the orphan slot (and the hold, handled by
    the delegate) before re-raising.

    Raises:
        OrientationError: If the owner isn't taking custom requests, the type isn't
            offered, the time is inside the Booking notice, or booking fails.
    """
    from membership.models import OrientationSlot

    _ensure_custom_requestable(owner, orientation_type, starts_at)
    slot = _create_custom_slot(orientation_type, starts_at)
    try:
        return start_orientation_checkout(slot, member, note=note, amount_cents=amount_cents, quote=quote)
    except Exception:
        # The delegate already deleted its hold; remove the orphan slot if it survived.
        if OrientationSlot.objects.filter(pk=slot.pk).exists() and not slot.bookings.exists():
            slot.delete()
        raise


def locked_booking_queryset() -> QuerySet[OrientationBooking]:
    """The row-locked booking queryset every finalize path reads through.

    Extracted so its shape is assertable: the ``of=("self",)`` is load bearing and a spec
    has to be able to reach it. Without it this statement is invalid SQL on Postgres --
    ``guild`` is nullable, so ``select_related`` reaches it through a LEFT OUTER JOIN, and
    Postgres refuses FOR UPDATE on the nullable side of an outer join. That took every
    paid-checkout path down for five days without CI noticing, because SQLite ignores FOR
    UPDATE entirely and never compiles the clause at all.

    Locking only the booking row is also correct on the merits: the atomic block writes
    booking columns and nothing else, and the joined rows are read, not written.
    """
    from membership.models import OrientationBooking

    return OrientationBooking.objects.select_for_update(of=("self",)).select_related("slot", "guild", "member").all()


@dataclass(frozen=True)
class LandedPayment:
    """What a finished orientation Checkout put in hand: a card hold (#1128), or a charge taken at once."""

    payment_intent: str
    amount_cents: int
    held: bool
    #: Stripe's deadline to charge a card hold, when its card gives one.
    capture_before: datetime | None = None


def landed_payment(session: dict[str, Any]) -> LandedPayment | None:
    """What a Checkout Session put in hand, read from its PaymentIntent; ``None`` when nothing has landed.

    Never decided on ``payment_status`` alone: a card hold (#1128) completes its session
    without being paid, while a checkout opened before #1128 charged at once. The PaymentIntent
    says which: ``requires_capture`` is a hold for ``amount_capturable``, ``succeeded`` a charge
    of ``amount_received``. Anything else (still open, failed, processing) has not landed.

    Raises:
        Exception: Any Stripe error reading the PaymentIntent; the caller treats Stripe as unreachable.
    """
    from billing import stripe_utils

    payment_intent = session.get("payment_intent") or ""
    if not payment_intent or (session.get("status") != "complete" and session.get("payment_status") != "paid"):
        return None
    intent = stripe_utils.retrieve_payment_intent(payment_intent_id=payment_intent)
    if intent["status"] == "requires_capture":
        deadline = intent["capture_before"]
        return LandedPayment(
            payment_intent=payment_intent,
            amount_cents=intent["amount_capturable"],
            held=True,
            capture_before=datetime.fromtimestamp(deadline, tz=UTC) if deadline is not None else None,
        )
    if intent["status"] == "succeeded":
        return LandedPayment(payment_intent=payment_intent, amount_cents=intent["amount_received"], held=False)
    return None


def finalize_landed(booking: OrientationBooking, landed: LandedPayment, *, session_id: str = "") -> str:
    """:func:`finalize_paid_booking` for what :func:`landed_payment` found."""
    return finalize_paid_booking(
        booking,
        payment_intent=landed.payment_intent,
        amount_total=landed.amount_cents,
        session_id=session_id,
        held=landed.held,
        capture_before=landed.capture_before,
    )


def finalize_paid_booking(
    booking: OrientationBooking,
    *,
    payment_intent: str,
    amount_total: int | None,
    session_id: str = "",
    held: bool = False,
    capture_before: datetime | None = None,
) -> str:
    """Flip a ``PENDING_PAYMENT`` hold to ``REQUESTED`` with the full request fan-out.

    THE single "money is in hand" transition — the webhook handler, the
    Stripe-verified release paths, Resume, and the sweep's lost-webhook recovery
    all funnel through here, and it is safe to race: the row is re-fetched under
    ``select_for_update`` and only a still-``PENDING_PAYMENT`` hold is flipped,
    so a sweep-vs-late-webhook race finalizes exactly once (one activity row,
    one fan-out) and can never resurrect a declined/cancelled/refunded booking.

    ``amount_total`` (from the session/webhook) is canonical; ``session_id``
    backfills a hold whose session id never got saved (crash mid-start).

    ``held`` (#1128) means the card was only held for ``amount_total``: it is recorded as
    ``authorized_cents``, never ``amount_paid_cents``, so no payout, report or refund counts
    it until confirming charges it. Without ``held`` the money was taken at once (a checkout
    opened before #1128) and lands in ``amount_paid_cents`` as before. ``capture_before`` is
    Stripe's deadline to charge the hold, which sets when an unconfirmed request is declined.

    A hold whose slot was cancelled while the member was paying is finalized and
    then immediately cancelled with the slot-cancelled fan-out (member email +
    automatic full refund) — money is recorded first so the refund has a real
    payment to anchor to, and the member gets exactly one email (no request
    fan-out for a booking that is dead on arrival).

    Returns:
        ``"finalized"`` — this call flipped the hold (fan-out fired);
        ``"cancelled_slot"`` — flipped, then auto-cancelled + refunded;
        ``"already"`` — the row is no longer ``PENDING_PAYMENT`` (someone else
        finalized it, or it was resolved); nothing changed;
        ``"gone"`` — the row no longer exists; nothing changed.
    """
    from membership.models import OrientationBooking

    with transaction.atomic():
        locked = locked_booking_queryset().filter(pk=booking.pk).first()
        if locked is None:
            return "gone"
        if locked.status != OrientationBooking.Status.PENDING_PAYMENT:
            return "already"
        locked.status = OrientationBooking.Status.REQUESTED
        locked.stripe_payment_id = payment_intent
        if session_id and not locked.stripe_session_id:
            locked.stripe_session_id = session_id
        if held:
            if amount_total is None:
                raise ValueError(f"A card hold for orientation booking {locked.pk} landed with no amount.")
            locked.record_hold(payment_intent=payment_intent, amount_cents=amount_total, capture_before=capture_before)
        elif amount_total is not None:
            locked.amount_paid_cents = amount_total
        locked.save(
            update_fields=[
                "status",
                "stripe_payment_id",
                "stripe_session_id",
                "amount_paid_cents",
                "authorized_cents",
                "authorized_at",
                "hold_release_by",
            ]
        )
        slot_cancelled = locked.slot.is_cancelled
    if slot_cancelled:
        # Fan-out outside the lock. The request fan-out is skipped on purpose —
        # the member gets one honest email: cancelled, with the refund promise
        # (or, for a card hold, the hold released).
        cancel_orientation(locked, actor_label="the guild", automatic=True)
        return "cancelled_slot"
    _fan_out_request(locked)
    return "finalized"


def _expire_session_best_effort(booking: OrientationBooking) -> None:
    """Expire the hold's Checkout Session so an open Stripe tab can't pay a dead booking.

    Best-effort by design: the session may already be expired or Stripe may be
    down — either way the release proceeds (the session's own ``expires_at`` and
    the webhook/sweep recovery paths are the backstop).
    """
    from billing import stripe_utils

    if not booking.stripe_session_id:
        return
    try:
        stripe_utils.expire_checkout_session(session_id=booking.stripe_session_id)
    except Exception:
        logger.info("Could not expire Checkout session for orientation hold %s (best effort).", booking.pk)


def _delete_hold(booking: OrientationBooking, *, expire_session: bool = True) -> None:
    """Delete a checkout hold — never CANCELLED: no fan-out ever fired, nothing should remember it.

    Expires the hold's Checkout Session first (best-effort) unless the caller
    knows it is already expired. The delete itself is status-guarded so a row a
    concurrent webhook just finalized is never destroyed (and a row already gone
    is a quiet no-op). A custom-request or block hold also deletes its orphan
    1-seat MANUAL / FROM_BLOCK slot — for a block, that is what frees the
    segment (a bookingless carved slot still occupies its span).
    """
    from membership.models import OrientationBooking

    if expire_session:
        _expire_session_best_effort(booking)
    slot = booking.slot
    deleted, _detail = OrientationBooking.objects.filter(
        pk=booking.pk, status=OrientationBooking.Status.PENDING_PAYMENT
    ).delete()
    if not deleted:
        return
    _tidy_left_slot(slot)


#: The cancel reason on a booking's own one-off that keeps booking history after its booking left.
_OWN_SLOT_REASON = "Made for one booking, which moved or let it go."


def _tidy_left_slot(slot: OrientationSlot) -> None:
    """Tidy a slot a booking just left: a released hold, or a booking the guild moved (#853).

    A posted time (a leader's one-off, or one generated from hours) is treated exactly as a
    decline treats it, :func:`recap_orphaned_slot`, and is never deleted. A slot that was the
    booking's own (:attr:`OrientationSlot.OWN_SOURCES`: a custom or moved time, a carved
    window segment) never reopens to other members once nothing holds a seat on it: with no
    booking row left it is deleted (for a segment, that frees the window), and with history
    rows left it is cancelled instead, since deleting would cascade that history away.
    """
    from membership.models import OrientationSlot

    if slot.source not in OrientationSlot.OWN_SOURCES:
        recap_orphaned_slot(slot)
        return
    if slot.bookings.seat_holding().exists():
        return
    if not slot.bookings.exists():
        slot.delete()
        return
    if not slot.is_cancelled:
        slot.mark_cancelled(reason=_OWN_SLOT_REASON)


# The cancel reason stamped on a generated slot its hours no longer justify (retirement
# of a slot with booking history, or the last seat freeing on an orphaned slot).
_RETIRED_SLOT_REASON = "The hours this time came from are no longer posted."


def recap_orphaned_slot(slot: OrientationSlot) -> None:
    """Re-cap a kept GENERATED slot whose rule is gone, paused or away after a seat on it frees.

    Away means the rule is kept while its orientor no longer runs the owner's orientations
    (#1857). Retirement capped the slot to its taken seats so it could take no new booking
    through the ``availability`` SET_NULL door, a paused rule or an away one; when a hold,
    booking, or request that counted toward that cap is released, cancelled, or
    declined, the freed seat must not reopen. With nothing seat-holding left the
    slot is cancelled outright (nothing remains to keep it for); otherwise it is
    capped again to what still holds a seat. A slot under a live rule, an already
    cancelled slot (a manager's reason must survive the fan-out), and any MANUAL /
    FROM_BLOCK slot are untouched. Runs at the end of every seat-freeing path.
    """
    from membership.models import OrientationSlot

    if slot.source != OrientationSlot.Source.GENERATED:
        return
    # The caller's slot may predate the retirement that SET_NULL'd its rule and capped
    # its seats (a booking made before the rule went); read the current row.
    slot.refresh_from_db()
    if slot.is_cancelled:
        return
    rule = slot.availability
    if rule is not None and rule.is_active and _orientor_is_current(rule, {}):
        return
    remaining = slot.bookings.seat_holding().count()
    if remaining == 0:
        # Detached as well as cancelled: a paused or away rule's kept slot must not own its
        # (rule, start) key as a dead row, or the time never comes back when the rule does.
        slot.mark_retired(reason=_RETIRED_SLOT_REASON)
    elif slot.seats != remaining:
        slot.seats = remaining
        slot.save(update_fields=["seats"])


def release_hold_if_unpaid(booking: OrientationBooking) -> str:
    """Release a ``PENDING_PAYMENT`` hold — but only after verifying with Stripe.

    A hold can be paid-but-webhook-lagged, and deleting it would eat the member's
    money (or strand a card hold, #1128). Returns ``"released"`` (nothing landed:
    hold deleted, session expired best-effort, orphan custom slot too), ``"paid"`` or
    ``"held"`` (the checkout landed as a charge or a card hold: kept and flipped to
    REQUESTED with the full fan-out, the same recovery as the sweep), or ``"unknown"``
    (Stripe unreachable — hold kept). A hold with no stored session id (crash between
    session create and save) is released outright — there is nothing to verify or pay.
    """
    from billing import stripe_utils

    if not booking.stripe_session_id:
        _delete_hold(booking, expire_session=False)
        return "released"
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=booking.stripe_session_id)
        landed = landed_payment(session)
    except Exception:
        logger.exception("Could not verify Checkout session for orientation hold %s; keeping it.", booking.pk)
        return "unknown"
    if landed is not None:
        finalize_landed(booking, landed)
        return "held" if landed.held else "paid"
    _delete_hold(booking)
    return "released"


def reconcile_landed_checkout(booking: OrientationBooking) -> str:
    """Verify-and-finalize a ``PENDING_PAYMENT`` hold when the member lands on the success page.

    The webhook is the primary finalize path, but it can lag — and on
    environments with no Stripe webhook endpoint it never arrives, stranding the
    member on the "Finalizing Your Payment" spinner forever. The success_url
    landing asks Stripe directly and funnels a landed session (a charge, or a card
    hold, #1128) through :func:`finalize_paid_booking` (idempotent and race-safe
    against the webhook), so the confirmation renders immediately.

    Returns ``finalize_paid_booking``'s outcome (``"finalized"`` /
    ``"cancelled_slot"`` / ``"already"`` / ``"gone"``) when the checkout landed,
    ``"pending"`` when nothing has landed yet (or there is no session id to
    check — crash mid-start; the sweep owns that hold), or ``"unknown"`` when
    Stripe is unreachable (the poll retries).
    """
    from billing import stripe_utils

    if not booking.stripe_session_id:
        return "pending"
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=booking.stripe_session_id)
        landed = landed_payment(session)
    except Exception:
        logger.exception("Landing reconcile: could not verify session for orientation hold %s.", booking.pk)
        return "unknown"
    if landed is None:
        return "pending"
    return finalize_landed(booking, landed)


def expire_payment_holds(*, now: datetime | None = None) -> tuple[int, int]:
    """Sweep abandoned checkout holds — Stripe-verified, never on age alone.

    For each ``PENDING_PAYMENT`` booking older than two hours (strictly after the
    one-hour session expiry, so a live checkout is never raced), retrieve its
    Checkout Session and act on Stripe's answer: landed (a charge, or a card hold,
    #1128) → flip to REQUESTED with the full fan-out (**the sweep IS the lost-webhook
    recovery path**); expired or unpaid → delete the hold and its orphan custom slot;
    Stripe unreachable → skip this tick and log, the next tick retries. Idempotent.

    Returns:
        ``(released, recovered)`` counts.
    """
    from billing import stripe_utils
    from membership.models import OrientationBooking

    cutoff = (now or timezone.now()) - _HOLD_SWEEP_AGE
    stale = OrientationBooking.objects.filter(
        status=OrientationBooking.Status.PENDING_PAYMENT, requested_at__lt=cutoff
    ).select_related("slot", "guild", "member")
    released = 0
    recovered = 0
    for booking in stale:
        if not booking.stripe_session_id:
            # Crash between session create and save: no session ever attached, so
            # there is nothing to verify — a blind delete is safe and frees the
            # otherwise forever-stranded seat.
            _delete_hold(booking, expire_session=False)
            released += 1
            continue
        try:
            session = stripe_utils.retrieve_checkout_session(session_id=booking.stripe_session_id)
            landed = landed_payment(session)
        except Exception:
            logger.exception("Hold sweep: could not verify session for booking %s; retrying next tick.", booking.pk)
            continue
        if landed is not None:
            outcome = finalize_landed(booking, landed)
            if outcome in ("finalized", "cancelled_slot"):
                recovered += 1
            # "already"/"gone": a concurrent webhook or release won the race —
            # nothing changed here, so nothing to count.
        else:
            _delete_hold(booking)
            released += 1
    return released, recovered


def _refund_if_paid(booking: OrientationBooking, *, actor: User | None) -> None:
    """Auto-refund a paid booking in full on decline/cancel — flag, don't block, on failure.

    A refund API failure never blocks the decline/cancel: the state change is
    already saved, the member email still goes out ("your refund is being
    processed"), and the booking lands at ``refund_state == "failed"`` with the
    Payments panel's loud Retry action — a member is never silently unrefunded.
    Free bookings and already-refunded bookings never touch the engine.
    """
    from billing.exceptions import RefundError

    if booking.amount_paid_cents <= 0 or booking.refund_state != "none":
        return
    try:
        booking.issue_refund(actor=actor)
    except RefundError:
        logger.exception(
            "Automatic refund failed for orientation booking %s; flagged for retry in the Payments panel.",
            booking.pk,
        )


# ── Card holds (#1128): charged on confirm, released otherwise ────────────────

#: The booking columns a charge or a release writes, re-read onto the caller's instance.
_HOLD_FIELDS = ["amount_paid_cents", "paid_at", "hold_released_at"]


def _read_intent(payment_intent: str) -> dict[str, Any] | None:
    """The PaymentIntent as Stripe has it now, or ``None`` when Stripe cannot be reached."""
    from billing import stripe_utils

    try:
        return stripe_utils.retrieve_payment_intent(payment_intent_id=payment_intent)
    except Exception:
        logger.exception("Could not read PaymentIntent %s.", payment_intent)
        return None


def _charge_hold(locked: OrientationBooking) -> None:
    """Charge the row-locked booking's card hold and record the money, or raise.

    Runs inside the transaction that confirms the booking, so a refusal confirms nothing.
    After a failed capture call the PaymentIntent is read back: already charged (a reply
    lost on the way) counts as charged; still held, or unreadable, means Stripe did not
    answer, so nothing changes; anything else (released on Stripe's 7 day limit, the card
    refused) is a definite no.

    Raises:
        HoldCaptureUnavailable: Stripe could not be reached; try again.
        HoldCaptureFailed: Stripe answered that the hold cannot be charged; decline the request.
    """
    from billing import stripe_utils
    from membership.models import HoldCaptureFailed, HoldCaptureUnavailable

    try:
        intent = stripe_utils.capture_payment_intent(payment_intent_id=locked.stripe_payment_id)
    except Exception:
        logger.exception("Could not charge the card hold of orientation booking %s.", locked.pk)
        read = _read_intent(locked.stripe_payment_id)
        if read is None or read["status"] == "requires_capture":
            raise HoldCaptureUnavailable from None
        intent = read
    if intent["status"] != "succeeded":
        raise HoldCaptureFailed
    locked.record_capture(intent["amount_received"])


def _confirm_charging_hold(booking: OrientationBooking, *, oriented_by: Member | None) -> None:
    """``booking.confirm()``, charging its card hold first when it holds one (#1128).

    Every confirm decides on the booking's row lock, so a decline, a cancel or another confirm
    that landed first (a second tab, a double POST) is refused, and a request is confirmed and
    logged once (#1330). A held card is charged first, in the same transaction, and the request
    is confirmed only once the charge succeeds. A charge Stripe refuses declines the request
    (:data:`DECLINE_CARD_FAILED`) and re-raises for the person confirming; an unreachable Stripe
    changes nothing. A checkout hold is refused by ``confirm()`` itself, as before.

    Raises:
        OrientationError: The request was already answered, or it is a checkout hold.
        HoldCaptureFailed: The card would not charge; the request is now declined.
        HoldCaptureUnavailable: Stripe could not be reached; nothing changed.
    """
    from membership.models import HoldCaptureFailed, OrientationBooking, OrientationError

    answered = (
        OrientationBooking.Status.CONFIRMED,
        OrientationBooking.Status.DECLINED,
        OrientationBooking.Status.CANCELLED,
    )
    try:
        with transaction.atomic():
            locked = _locked_booking(booking)
            if locked.status in answered:
                raise OrientationError("This request was already answered.")
            if locked.hold_is_open:
                _charge_hold(locked)
            locked.confirm(oriented_by=oriented_by)
    except HoldCaptureFailed:
        _decline_unconfirmed(booking, reason=DECLINE_CARD_FAILED)
        raise
    booking.refresh_from_db()


#: What a release attempt learned from Stripe: the hold is gone (released, or charged and left for
#: the caller's refund), Stripe still holds it uncharged, or Stripe could not be read at all.
RELEASED, STILL_HELD, UNKNOWN = "released", "still_held", "unknown"


def _release_locked_hold(locked: OrientationBooking) -> str:
    """Release the row-locked booking's card hold: :data:`RELEASED`, :data:`STILL_HELD` or :data:`UNKNOWN`.

    After a failed cancel call the PaymentIntent is read back: already released counts as
    released, and already charged (a capture whose reply never landed) is recorded as money
    in hand and counts as released too, since the caller's refund gives it back.
    """
    from billing import stripe_utils

    intent: dict[str, Any] | None
    try:
        intent = stripe_utils.cancel_payment_intent(payment_intent_id=locked.stripe_payment_id)
    except Exception:
        logger.exception("Could not release the card hold of orientation booking %s.", locked.pk)
        intent = _read_intent(locked.stripe_payment_id)
    if intent is None:
        return UNKNOWN
    if intent["status"] == "canceled":
        locked.record_hold_released()
        return RELEASED
    if intent["status"] == "succeeded":
        locked.record_capture(intent["amount_received"])
        return RELEASED
    return STILL_HELD


def _release_hold(booking: OrientationBooking) -> bool:
    """Release ``booking``'s uncharged card hold under its row lock; flag, don't block, on failure.

    Callers go through :func:`_give_money_back`, which refunds anything this finds already
    charged. The release never undoes the decline or cancel that asked for it. When Stripe
    will not release it, the Billing Administrators are told once and
    :func:`release_unconfirmed_holds` tries again every 15 minutes; Stripe also releases a
    hold itself once its capture deadline passes. ``booking`` is refreshed with what was written.

    Returns:
        ``False`` only when the hold may still be open.
    """
    with transaction.atomic():
        locked = _locked_booking(booking)
        outcome = _release_locked_hold(locked) if locked.hold_is_open else RELEASED
    booking.refresh_from_db(fields=_HOLD_FIELDS)
    if outcome != RELEASED:
        _alert_hold_not_released(booking, stripe_answered=outcome == STILL_HELD)
    return outcome == RELEASED


def _alert_hold_not_released(booking: OrientationBooking, *, stripe_answered: bool) -> None:
    """Email the Billing Administrators that a declined or cancelled request may still hold a card.

    ``stripe_answered`` says Stripe read the hold back as still uncharged, so the member was not
    charged; otherwise Stripe could not be read and the email says to check the payment there.
    Sent through the orientation money alert (``membership.orientation_orphan_payment``, email
    forced), once per booking.
    """
    from core.events.senders import emit_flat_email
    from membership.webhook_handlers import _flat_html

    what = (
        "was not released when the request was {status}. They were not charged."
        if stripe_answered
        else "may not have been released when the request was {status}: Stripe could not be reached to check it. "
        "Check the payment in Stripe; if it was charged, the app refunds it on its next try."
    ).format(status=booking.get_status_display().lower())
    body = (
        f"The card hold on {booking.member.staff_label}'s {booking.orientation_type.owner_name} orientation "
        f"request (${booking.authorized_cents / 100:.2f}) {what}\n\n"
        "The app tries again every 15 minutes, and Stripe releases a hold on its own once its capture "
        "deadline passes. To release it now, cancel the payment in the Stripe dashboard.\n\n"
        f"Stripe payment: https://dashboard.stripe.com/payments/{booking.stripe_payment_id}\n"
        f"Booking: {_absolute_url(reverse('hub_orientation_respond', args=[booking.pk]))}"
    )
    emit_flat_email(
        "membership.orientation_orphan_payment",
        subject="An orientation card hold was not released",
        text_body=body,
        html_body=_flat_html(body),
        period=f"orientation-hold:{booking.pk}:release",
    )


def _give_money_back(booking: OrientationBooking, *, actor: User | None) -> bool:
    """On decline or cancel: release an uncharged card hold (#1128), and refund whatever was charged.

    The refund runs after the release, so a capture the release discovers (a charge whose reply
    was lost) is refunded on every road: a decline, a cancel and the sweep's retry alike.

    Returns:
        ``False`` only when an uncharged hold may still be open.
    """
    released = _release_hold(booking) if booking.hold_is_open else True
    _refund_if_paid(booking, actor=actor)
    return released


def _decline_unconfirmed(booking: OrientationBooking, *, reason: str) -> bool:
    """Decline a request the system gives up on: its card would not charge, or nobody confirmed it in time.

    Decides on the row lock, so a confirm that landed first stands and nothing is declined.
    ``reason`` (:data:`DECLINE_CARD_FAILED`, :data:`DECLINE_HOLD_EXPIRED`, :data:`DECLINE_NO_ANSWER`)
    words the email.

    Returns:
        Whether the request was declined.
    """
    from membership.models import OrientationBooking

    with transaction.atomic():
        locked = _locked_booking(booking)
        if locked.status != OrientationBooking.Status.REQUESTED:
            return False
        locked.decline()
    _after_decline(locked, actor=None, reason=reason)
    return True


def release_unconfirmed_holds(*, now: datetime | None = None) -> tuple[int, int]:
    """The unanswered request sweep (#1128, #1469), every 15 minutes. Returns ``(declined, released)``.

    Every request still unconfirmed at its :attr:`~membership.models.OrientationBooking.unanswered_deadline`
    (72 hours after it was made, its slot's start, or its card hold's deadline, whichever comes
    first) is declined, free or paid: any hold is released and the member is emailed why
    (:data:`DECLINE_HOLD_EXPIRED` when the hold's deadline came first, else :data:`DECLINE_NO_ANSWER`).
    Then every declined or cancelled booking whose hold Stripe did not release earlier gets its
    money back again, refunding a charge the retry finds.
    """
    from membership.models import OrientationBooking

    statuses = OrientationBooking.Status
    now = now or timezone.now()
    declined = 0
    # The rule is the model's, read per row: only a handful of requests are ever open at once.
    for booking in OrientationBooking.objects.filter(status=statuses.REQUESTED).select_related(
        "slot", "guild", "member"
    ):
        deadline = booking.unanswered_deadline
        if deadline <= now:
            reason = DECLINE_HOLD_EXPIRED if deadline == booking.hold_deadline else DECLINE_NO_ANSWER
            declined += _decline_unconfirmed(booking, reason=reason)
    open_holds = OrientationBooking.objects.filter(
        authorized_cents__gt=0, amount_paid_cents=0, hold_released_at__isnull=True
    ).select_related("slot", "guild", "member")
    released = sum(
        _give_money_back(booking, actor=None)
        for booking in open_holds.filter(status__in=[statuses.DECLINED, statuses.CANCELLED])
    )
    return declined, released


#: A page's memo of orientation request audiences, keyed by :func:`_audience_key`.
AudienceCache = dict[tuple[str, int | None, int | None], frozenset[int]]


def _audience_key(booking: OrientationBooking) -> tuple[str, int | None, int | None]:
    """What the ``orientation_requested`` audience depends on: the owner, and a personal slot's orientor."""
    if booking.orientation_type.is_equipment_owned:
        return ("equipment", booking.orientation_type.equipment_id, booking.slot.orienter_id)
    return ("guild", booking.guild_id, booking.slot.orienter_id)


def orientor_audience(booking: OrientationBooking, cache: AudienceCache | None = None) -> frozenset[int]:
    """The accounts the ``orientation_requested`` resolver reaches for ``booking``.

    ``cache`` is a page's memo: every booking with the same owner (and the same personal
    slot orientor) shares one lookup, so a page listing many bookings pays once per owner,
    not once per booking.
    """
    from core.events.resolvers import guild_orienters_or_equipment_managers

    key = _audience_key(booking)
    if cache is not None and key in cache:
        return cache[key]
    audience = frozenset(
        user.pk for user, _reason in guild_orienters_or_equipment_managers(request_resolver_context(booking))
    )
    if cache is not None:
        cache[key] = audience
    return audience


def request_resolver_context(booking: OrientationBooking, *, slot: OrientationSlot | None = None) -> dict[str, Any]:
    """The ``orientation_requested`` resolver context, keyed by the booking's owner type.

    Public because a member's message on the booking reaches the same audience
    (:meth:`membership.models.OrientationBookingMessage.orientor_user_ids`).

    Equipment-owned routes via the composed resolver's equipment leg
    (:func:`core.events.resolvers.guild_orienters_or_equipment_managers`);
    guild-owned keeps the guild + slot keys so personal-slot narrowing survives. ``slot`` is the
    time the audience is for when it is not the booking's own: a member's change asks the
    people who run the new time (#1738).
    """
    asked_for = slot if slot is not None else booking.slot
    if booking.orientation_type.is_equipment_owned:
        return {"equipment": booking.orientation_type.equipment, "slot": asked_for}
    return {"guild": booking.guild, "slot": asked_for}


class _Confirmer(Enum):
    """``confirm_orientation``'s ``confirmed_by`` default: whoever ran it also confirmed it."""

    SAME_AS_RUNNER = "same_as_runner"


@dataclass(frozen=True)
class _RequestNotice:
    """What one request notice asks the Orientors to answer (#1738).

    A new request (the default), a request the member moved to another time (its own
    ``period``, so the new time's people hear it), or a confirmed booking's change of time:
    ``slot`` is the time asked for, ``moving_from`` the time it leaves, and the Confirm and
    Decline links carry ``key``, the change they answer.
    """

    period: str
    slot: OrientationSlot
    confirm_action: str = "confirm"
    decline_action: str = "decline"
    key: str = ""
    moving_from: OrientationSlot | None = None
    new_request: bool = True


def _new_request(booking: OrientationBooking) -> _RequestNotice:
    """The notice of a new request for the booking's own time: one per booking, whoever it reaches."""
    return _RequestNotice(period=f"booking:{booking.pk}:request", slot=booking.slot)


def _emit_lead_request(booking: OrientationBooking, notice: _RequestNotice | None = None) -> None:
    """Tell the request's audience a member asked for an orientation: email + bell (Decision 7).

    One audience for every channel, the ``orientation_requested`` resolver
    (:func:`core.events.resolvers.guild_orienters_or_equipment_managers`): a guild's
    personal slot reaches the Orientor booked, a shared slot every Orientor (the lead
    when there are none), and equipment its managers. The email is forced (#1127) and goes
    to each person's notification address. The activity row is logged by the caller.

    A guild's request goes out once per person, each email's Confirm and Decline links
    minted for its reader (#1127): an email-link confirm credits, and names to the guild
    lead, the Orientor who clicked, and an email-link decline credits them with a paid
    booking's refund. Every send shares one period, which the delivery ledger keys per
    person, so a re-run still sends nobody anything twice. No send logs the event's own
    activity row: the caller logs the request's row, with its member and booking. Equipment
    keeps one send to every manager whose links name the slot's manager, or nobody, unaddressed.

    The guild lead and Co-Leads get a line in the next morning's staff digest too
    (:func:`_queue_lead_digest_line`, #1299), for a new request only.

    ``notice`` is what is asked (:class:`_RequestNotice`); by default a new request for the
    booking's own time. A moved request or a member's change of time reaches the people who
    run the time it asks for.
    """
    from core.events.resolvers import guild_orienters_or_equipment_managers
    from membership.models import Member

    notice = notice or _new_request(booking)
    context = request_resolver_context(booking, slot=notice.slot)
    user_ids = [user.pk for user, _reason in guild_orienters_or_equipment_managers(context)]
    members = {member.user_id: member for member in Member.objects.filter(user_id__in=user_ids)}
    if notice.new_request:
        _queue_lead_digest_line(booking, [members[user_id] for user_id in user_ids if user_id in members])
    if booking.orientation_type.is_equipment_owned:
        # Managers confirm explicitly, so a shared slot's email-link decline is unattributed;
        # make_action_token accepts recipient=None.
        responder = notice.slot.orienter if notice.slot.orienter_id is not None else None
        _send_request(booking, notice, responder=responder, recipient_user_ids=None, addressed=False)
        return
    for user_id in user_ids:
        _send_request(booking, notice, responder=members[user_id], recipient_user_ids={user_id}, addressed=True)


def _send_request(
    booking: OrientationBooking,
    notice: _RequestNotice,
    *,
    responder: Member | None,
    recipient_user_ids: set[int] | None,
    addressed: bool,
) -> None:
    """One request send: the email and bell, its Confirm and Decline links naming ``responder``.

    ``addressed`` marks the links as minted for their one reader. No activity row: the
    caller (:func:`_fan_out_request`) logs the request's own row with its member and booking.
    A member's change of time (``notice.moving_from``) says so in the subject, the bell and
    the email, which shows both times.
    """
    owner_name = booking.orientation_type.owner_name
    name = booking.member.staff_label
    ctx = _context(
        booking,
        slot=notice.slot,
        moving_from=notice.moving_from,
        # The member's newest message: the request's note, shown as the email's Note line.
        member_message=booking.latest_message(from_staff=False),
        respond_url=_absolute_url(reverse("hub_orientation_respond", args=[booking.pk])),
        confirm_url=_action_url(
            booking, notice.confirm_action, recipient=responder, proposal=notice.key, addressed=addressed
        ),
        decline_url=_action_url(
            booking, notice.decline_action, recipient=responder, proposal=notice.key, addressed=addressed
        ),
    )
    if notice.moving_from is None:
        subject = f"New orientation request — {owner_name}"
        title = "New orientation request"
        body = f"{name} requested an orientation for {owner_name}."
    else:
        subject = f"Orientation time change request — {owner_name}"
        title = "Orientation time change request"
        body = (
            f"{name} asked to move their {owner_name} orientation from "
            f"{_when(notice.moving_from.starts_at)} to {_when(notice.slot.starts_at)}."
        )
    emit_with_email_shell(
        "orientation_requested",
        context=request_resolver_context(booking, slot=notice.slot),
        subject=subject,
        text_template="membership/emails/orientation_lead_request.txt",
        html_template="membership/emails/orientation_lead_request.html",
        template_context=ctx,
        in_app_title=title,
        in_app_body=body,
        url=reverse("hub_orientation_respond", args=[booking.pk]),
        period=notice.period,
        recipient_user_ids=recipient_user_ids,
        log_activity=False,
    )


def _owning_guild(booking: OrientationBooking) -> Guild | None:
    """The guild whose lead hears about ``booking``: its own guild, or the guild that owns its equipment."""
    orientation_type = booking.orientation_type
    if orientation_type.is_equipment_owned:
        return cast("Equipment", orientation_type.equipment).guild
    return booking.guild


def _queue_lead_digest_line(booking: OrientationBooking, asked: Sequence[Member]) -> None:
    """Queue the guild lead's and Co-Leads' morning digest line for a new request (#1299).

    ``orientation.waiting_to_lead`` is a digest event, so nothing is sent now: each person
    gets the line in every 8 AM Pacific staff digest until the request is answered or its
    time passes (#1467). Equipment with no owning guild has no lead to tell. ``asked`` are the
    people the request went to; the row keeps only that sentence, and
    :func:`waiting_digest_bodies` writes the rest of the line at each send.
    """
    from core.events.registry import ORIENTATION_WAITING_TO_LEAD
    from membership.models import join_names

    guild = _owning_guild(booking)
    if guild is None:
        return
    names = [person.staff_label for person in asked]
    if names:
        verb = "was" if len(names) == 1 else "were"
        asked_line = f"{join_names(names)} {verb} asked to respond."
    else:
        asked_line = "Nobody could be asked to respond."
    emit(
        ORIENTATION_WAITING_TO_LEAD,
        target=booking,
        context={"guild": guild},
        title=f"Orientation request waiting: {booking.member.staff_label}, {booking.orientation_type.name}",
        body=asked_line,
        url=_absolute_url(reverse("hub_orientation_respond", args=[booking.pk])),
        period=f"booking:{booking.pk}:waiting",
        log_activity=False,
    )


def waiting_digest_bodies(rows: Sequence[EventDelivery], now: datetime) -> dict[int, str]:
    """Each waiting request digest row's line as of ``now``, by row pk (#1467). One query.

    "For {slot}. Requested 18 hours ago. {who was asked} Auto-declines in 14 hours. Act now!"
    (#1469): every request has a deadline, counted down at send time. The digest's still-open
    check has already dropped any row whose booking is no longer pending, so every booking is found.
    """
    from membership.models import OrientationBooking

    booking_pks = {int(row.request_ref.removeprefix("booking:")) for row in rows}
    bookings = OrientationBooking.objects.select_related("slot").in_bulk(booking_pks)
    bodies: dict[int, str] = {}
    for row in rows:
        booking = bookings[int(row.request_ref.removeprefix("booking:"))]
        bodies[row.pk] = " ".join(
            [
                f"For {_when(booking.slot.starts_at)}.",
                f"Requested {_waited(now - booking.requested_at)}.",
                row.body,
                f"Auto-declines {_left(booking.unanswered_deadline - now)}. Act now!",
            ]
        )
    return bodies


def _waited(waited: timedelta) -> str:
    """How long a request has waited: "1 hour ago", "18 hours ago", then days from 48 hours."""
    hours = max(1, int(waited.total_seconds() // 3600))
    if hours < 48:
        return f"{hours} hour ago" if hours == 1 else f"{hours} hours ago"
    return f"{hours // 24} days ago"


def _left(left: timedelta) -> str:
    """How long until a request auto-declines: "in 14 hours", then days from 48 hours (#1469).

    Under an hour, or past a deadline the next sweep has not reached yet, says "within the hour".
    """
    hours = int(left.total_seconds() // 3600)
    if hours < 1:
        return "within the hour"
    if hours < 48:
        return "in 1 hour" if hours == 1 else f"in {hours} hours"
    return f"in {hours // 24} days"


@task
def send_waiting_requests(member_id: int, guild_id: int | None = None, equipment_id: int | None = None) -> None:
    """Send a new Orientor or item manager the requests already waiting for them (#1299).

    Enqueued on commit when someone becomes an Orientor of ``guild_id`` (added, or retitled)
    or a manager of ``equipment_id``. Each waiting request of that guild or item whose request
    audience now takes in the member (a shared slot or a proposed time; never a personal slot
    booked with another Orientor) goes to them alone, by the normal request email and bell with
    Confirm and Decline links minted as the first send minted them. Safe to run twice: the
    request's shared period (``booking:<pk>:request``) is keyed per person on the delivery
    ledger, so nobody is sent one request twice, however often they are retitled.
    """
    from membership.models import Member, OrientationBooking

    member = Member.objects.select_related("user").get(pk=member_id)
    if member.user_id is None:
        return
    owner = Q(guild_id=guild_id) if guild_id is not None else Q(orientation_type__equipment_id=equipment_id)
    waiting = (
        OrientationBooking.objects.pending()
        .filter(owner)
        .exclude(member=member)
        .select_related("member", "guild", "slot__orienter", "orientation_type__guild", "orientation_type__equipment")
    )
    cache: AudienceCache = {}
    for booking in waiting:
        if member.user_id not in orientor_audience(booking, cache):
            continue
        if booking.orientation_type.is_equipment_owned:
            responder = booking.slot.orienter if booking.slot.orienter_id is not None else None
            _send_request(
                booking,
                _new_request(booking),
                responder=responder,
                recipient_user_ids={member.user_id},
                addressed=False,
            )
        else:
            _send_request(
                booking, _new_request(booking), responder=member, recipient_user_ids={member.user_id}, addressed=True
            )


@dataclass(frozen=True)
class WaitingRequest:
    """One waiting orientation request as Home lists it (#1299), with the people it was sent to."""

    booking: OrientationBooking
    notified: tuple[str, ...]
    now: datetime

    @property
    def requested_ago(self) -> str:
        """When it was asked for, by local day: "today", "yesterday" or "3 days ago"."""
        days = (timezone.localdate(self.now) - timezone.localtime(self.booking.requested_at).date()).days
        if days <= 0:
            return "today"
        if days == 1:
            return "yesterday"
        return f"{days} days ago"

    @property
    def notified_sentence(self) -> str:
        """The Guild Activity tip: who was asked, and that the reader need not act."""
        from membership.models import join_names

        if not self.notified:
            asked = "Nobody could be notified yet."
        else:
            verb = "was" if len(self.notified) == 1 else "were"
            asked = f"{join_names(self.notified)} {verb} notified and should respond."
        return f"{asked} This is here so you can see it; you don't need to act."


@dataclass(frozen=True)
class HomeOrientationRequests:
    """Home's waiting orientation requests (#1299), split by whether they wait on the viewer."""

    on_you: list[WaitingRequest]
    in_your_guilds: list[WaitingRequest]


def home_orientation_requests(member: Member, now: datetime) -> HomeOrientationRequests:
    """The waiting requests ``member`` sees on Home (#1299), in three queries whatever their number.

    A request waits while it is requested and its time has not passed
    (:meth:`OrientationBookingQuerySet.pending`). One sent to ``member`` (a row of theirs on
    the delivery ledger under its request period) is ``on_you``, for Needs Attention. One
    in a guild they lead or staff, on an item they manage or on an item their guild owns, and
    not sent to them, is ``in_your_guilds``, for the Guild Activity card. Never both. Each
    carries the names of the people it was sent to, soonest first.
    """
    from django.db.models import CharField, Exists, OuterRef, Value
    from django.db.models.functions import Cast, Concat

    from core.models import EventDelivery
    from membership.models import EquipmentStaffMembership, Guild, Member, OrientationBooking

    staff_guilds = Guild.objects.filter(Q(guild_lead=member) | Q(staff_memberships__member=member)).values("pk")
    managed = EquipmentStaffMembership.objects.filter(member=member).values("equipment_id")
    in_scope = (
        Q(guild__in=staff_guilds)
        | Q(orientation_type__equipment__in=managed)
        | Q(orientation_type__equipment__guild__in=staff_guilds)
    )
    viewer_rows = EventDelivery.objects.filter(
        event_key="orientation_requested", target_ref=f"user:{member.user_id}", period=OuterRef("request_period")
    )
    bookings = list(
        OrientationBooking.objects.pending(now)
        .exclude(member=member)
        .annotate(
            request_period=Concat(
                Value("booking:"), Cast("pk", CharField()), Value(":request"), output_field=CharField()
            ),
            sent_to_viewer=Exists(viewer_rows),
        )
        .filter(in_scope | Q(sent_to_viewer=True))
        .select_related("member", "slot", "orientation_type")
        .order_by("slot__starts_at", "pk")
    )
    if not bookings:
        return HomeOrientationRequests(on_you=[], in_your_guilds=[])
    sent: dict[str, set[int]] = defaultdict(set)
    for period, target_ref in EventDelivery.objects.filter(
        event_key="orientation_requested",
        period__in=[f"booking:{booking.pk}:request" for booking in bookings],
        target_ref__startswith="user:",
    ).values_list("period", "target_ref"):
        sent[period].add(int(target_ref.removeprefix("user:")))
    user_ids = set().union(*sent.values())
    names = {person.user_id: person.staff_label for person in Member.objects.filter(user_id__in=user_ids)}
    on_you: list[WaitingRequest] = []
    in_your_guilds: list[WaitingRequest] = []
    for booking in bookings:
        asked = sent[f"booking:{booking.pk}:request"]
        notified = tuple(sorted(names[user_id] for user_id in asked if user_id in names))
        row = WaitingRequest(booking=booking, notified=notified, now=now)
        (on_you if member.user_id in asked else in_your_guilds).append(row)
    return HomeOrientationRequests(on_you=on_you, in_your_guilds=in_your_guilds)


def confirm_orientation(
    booking: OrientationBooking,
    *,
    oriented_by: Member | None = None,
    confirmed_by: Member | None | Literal[_Confirmer.SAME_AS_RUNNER] = _Confirmer.SAME_AS_RUNNER,
) -> None:
    """Confirm a request: update state, email the member a CONFIRMED invite, log + notify.

    ``oriented_by`` credits the actual runner (Decision 7); the view passes the acting member.
    When omitted the booking model still defaults to the slot's orientor, then the guild lead.
    ``confirmed_by`` is who confirmed it, for the guild lead's notice
    (:func:`_tell_lead_of_confirmation`): by default the ``oriented_by`` passed in; an email
    link passes its addressee, or ``None`` when nobody knows who clicked.

    A paid request's card hold is charged first (#1128, :func:`_confirm_charging_hold`), and
    nothing below runs unless the charge went through.

    Raises:
        OrientationError: A held request was already answered.
        HoldCaptureFailed: The card would not charge; the request is now declined.
        HoldCaptureUnavailable: Stripe could not be reached; nothing changed.
    """
    from membership.late_cancel import booking_sentence, policy_for

    _confirm_charging_hold(booking, oriented_by=oriented_by)
    actor = booking.oriented_by.user if booking.oriented_by is not None else None
    SiteActivity.log(SiteActivity.Kind.ORIENTATION_CONFIRMED, actor=actor, target=booking)
    _emit_member_email(
        booking,
        action="confirm",
        subject=f"Orientation confirmed — {booking.orientation_type.owner_name}",
        template="orientation_confirmed",
        # The confirmed email's guarded policy line; "" when no late fee applies (#456).
        extra_context={"cancellation_policy": booking_sentence(policy_for(booking), no_show=True)},
        ics=_ics(booking, method="REQUEST", status="CONFIRMED"),
        in_app_title="Orientation confirmed",
        in_app_body=f"Your orientation for {booking.orientation_type.owner_name} is confirmed.",
    )
    confirmer = oriented_by if confirmed_by is _Confirmer.SAME_AS_RUNNER else confirmed_by
    _tell_lead_of_confirmation(booking, confirmer=confirmer)


def _tell_lead_of_confirmation(booking: OrientationBooking, *, confirmer: Member | None) -> None:
    """Email and bell the guild lead and every Co-Lead who is orienting whom, for what, when (#1127, #1134).

    They no longer get the requests, so this is how they hear the outcome. Guild owned only
    (equipment keeps its own routing). Never to whoever runs it (``oriented_by``) or confirmed
    it: they did it. The booking credits a personal slot's Orientor while they still run this
    guild's orientations, whoever confirmed (:meth:`OrientationBooking._runner_for`), so the
    email names ``oriented_by``, else the confirmer, else "Someone" (nobody credited, nobody
    known to have clicked).

    One send per person (the ``guild_lead_and_co_leads`` audience), so each greets its reader
    by name; the shared period sends each person once per booking, whichever way it was
    confirmed.
    """
    from core.events.registry import ORIENTATION_CONFIRMED_TO_LEAD
    from core.events.resolvers import guild_lead_and_co_leads

    if booking.orientation_type.is_equipment_owned:
        return
    guild = cast("Guild", booking.guild)
    runner = booking.oriented_by
    did_it = {person.user_id for person in (runner, confirmer) if person is not None}
    readers = [user for user, _reason in guild_lead_and_co_leads({"guild": guild}) if user.pk not in did_it]
    if not readers:
        return
    named = runner or confirmer
    context = {
        "guild": guild,
        "orientor_name": named.staff_label if named is not None else "Someone",
        "member_name": booking.member.staff_label,
        "orientation_name": booking.orientation_type.name,
        "owner_name": booking.orientation_type.owner_name,
        "starts_at": _when(booking.slot.starts_at),
        "booking_url": _absolute_url(reverse("hub_orientation_respond", args=[booking.pk])),
    }
    for user in readers:
        emit(
            ORIENTATION_CONFIRMED_TO_LEAD,
            actor=confirmer.user if confirmer is not None else None,
            target=booking,
            context={**context, "greeting_name": user.member.greeting_name},
            url=reverse("hub_orientation_respond", args=[booking.pk]),
            period=f"booking:{booking.pk}:confirmed_lead",
            recipient_user_ids={user.pk},
        )


def decline_orientation(booking: OrientationBooking, *, note: str = "", actor: User | None = None) -> None:
    """Decline a request: update state, give the money back, email the member, log + notify.

    The money: an uncharged card hold is released (#1128), a paid booking refunded in full.
    ``actor`` attributes the automatic refund (the acting user for authenticated
    declines; the token recipient's user for email-link declines; ``None`` = System).
    A ``note`` is posted on the booking's thread as ``actor``'s message in the same
    transaction, and the decline email carries it: one notice, never a second one.
    """
    with transaction.atomic():
        booking.decline()
        decline_message = booking.write_message(author=actor, body=note)
    _after_decline(booking, actor=actor, decline_message=decline_message)


def _after_decline(
    booking: OrientationBooking,
    *,
    actor: User | None,
    decline_message: OrientationBookingMessage | None = None,
    reason: str = "",
) -> None:
    """Everything a decline does once its state is saved: money, activity, the member email, the slot.

    ``reason`` is the system's own decline (:func:`_decline_unconfirmed`), which the email explains.
    """
    _give_money_back(booking, actor=actor)
    # Who declined, and why: the decliner's note, or for the system's own decline its reason.
    payload: dict[str, Any] = {"automatic": True, "note": _DECLINE_REASON_NOTES[reason]} if reason else {}
    if decline_message is not None:
        payload["note"] = decline_message.body
    SiteActivity.log(SiteActivity.Kind.ORIENTATION_DECLINED, actor=actor, target=booking, payload=payload)
    _emit_member_email(
        booking,
        action="decline",
        subject=f"About your orientation request — {booking.orientation_type.owner_name}",
        template="orientation_declined",
        extra_context={"decline_message": decline_message, "decline_reason": reason},
        # The request email put a tentative invite on the member's calendar; this takes it off (#1287).
        ics=_ics(booking, method="CANCEL", status="CANCELLED"),
        in_app_title="Orientation not confirmed",
        in_app_body=f"Your orientation request for {booking.orientation_type.owner_name} couldn't be confirmed.",
    )
    # A freed seat on a slot whose hours are gone or paused must not reopen to members.
    recap_orphaned_slot(booking.slot)


def cancel_orientation(
    booking: OrientationBooking,
    *,
    actor_label: str,
    actor: User | None = None,
    self_cancel: bool = False,
    note: str = "",
    automatic: bool = False,
) -> LateCancellationFee | None:
    """Cancel a booking: update state, give the money back, email the member, notify, log.

    Member cancels, lead cancels, slot cancels, and no-login token cancels all route
    through here — so every cancellation path refunds a paid booking automatically, and
    releases a request's uncharged card hold (#1128) with no refund at all.

    ``self_cancel`` marks the member cancelling their own booking (the hub button and
    their emailed link). Only that path can carry a late cancellation fee (#456), and only
    for a CONFIRMED booking: cancelling a request the lead never confirmed is free, and a
    lead, a slot cancel, a decline and a manager never charge. The fee is written in the
    same transaction as the cancel. A paid booking still refunds in full through
    :func:`_refund_if_paid`; the fee is separate and never netted against it.

    The activity row names ``actor``, carries ``note`` (a slot cancel's reason), and is marked
    ``automatic`` when no person cancelled (a payment that landed on an already cancelled slot).

    Returns:
        The :class:`~billing.models.LateCancellationFee` a late self cancel created (or the
        booking already carried), else ``None``; the view sends the member to pay it.
    """
    from billing.late_fees import charge_if_late, pay_url
    from membership.models import OrientationBooking

    can_charge = self_cancel and booking.status == OrientationBooking.Status.CONFIRMED
    fee: LateCancellationFee | None = None
    with transaction.atomic():
        booking.cancel()
        if can_charge:
            fee = charge_if_late(booking)
    _give_money_back(booking, actor=actor)
    payload: dict[str, Any] = {"note": note} if note else {}
    if automatic:
        payload["automatic"] = True
    SiteActivity.log(SiteActivity.Kind.ORIENTATION_CANCELLED, actor=actor, target=booking, payload=payload)
    _emit_member_email(
        booking,
        action="cancel",
        subject=f"Orientation cancelled — {booking.orientation_type.owner_name}",
        template="orientation_cancelled",
        ics=_ics(booking, method="CANCEL", status="CANCELLED"),
        in_app_title="Orientation cancelled",
        in_app_body=f"The orientation for {booking.orientation_type.owner_name} was cancelled.",
        extra_context={"late_fee": fee, "late_fee_pay_url": pay_url(fee) if fee is not None else ""},
    )
    # Bell (and push / Discord per switch) that a booking was cancelled, to the same
    # audience the request reached (the orientation_requested resolver: a guild's
    # Orientors, a personal slot's orientor, or the equipment's managers). No email: the
    # row's Email switch is about requests, and since #524 it defaults ON, so letting this
    # ping email would start a new bare cancel email to every leader who never touched
    # the page.
    emit(
        "orientation_requested",
        context=request_resolver_context(booking),
        title="Orientation cancelled",
        body=f"{actor_label} cancelled the orientation for {booking.orientation_type.owner_name}.",
        url=reverse("hub_orientation_respond", args=[booking.pk]),
        period=f"booking:{booking.pk}:cancel",
        suppress_email=True,
        # Only the audience is the request's: the cancel's own row is ORIENTATION_CANCELLED above.
        log_activity=False,
    )
    # Member self-cancel, lead cancel, and token cancel all land here: a freed seat on a
    # slot whose hours are gone or paused must not reopen. A slot cancel (cancel_slot)
    # has already marked the slot, so the recap leaves its reason alone.
    recap_orphaned_slot(booking.slot)
    return fee


# ── Moving a booking to another time (#853) ──────────────────────────────────


def _when(moment: datetime) -> str:
    """A member facing local time, e.g. "Saturday, March 7 at 2:00 PM"."""
    local = timezone.localtime(moment)
    return f"{dateformat.format(local, 'l, F j')} at {dateformat.time_format(local, 'g:i A')}"


def _ensure_move_target(orientation_type: OrientationType, starts_at: datetime, *, leaving: OrientationSlot) -> None:
    """Raise :class:`OrientationError` unless a booking may move from ``leaving`` to ``starts_at``.

    The time must be ahead of now, and no reservation or block may hold any item the type
    uses across the orientation's length there (the same rule that hides a reserved slot,
    #665), and the orientor it keeps must be free then (#1300, :func:`hours.busy.is_busy`; the
    slot it leaves never counts). The leader's own call stands in for the Booking notice and
    the owner's switches. Runs under :func:`_lock_orientor` and :func:`_lock_used_equipment`, so a
    booking or reservation landing at the same moment waits.
    """
    from hours.busy import is_busy
    from membership.models import BUSY_MESSAGE, EquipmentReservation, OrientationError

    if starts_at <= timezone.now():
        raise OrientationError("That time has already passed. Pick a future date and time.")
    ends_at = starts_at + timedelta(minutes=orientation_type.duration_minutes)
    if EquipmentReservation.objects.over_orientation(orientation_type, starts_at, ends_at).exists():
        raise OrientationError("The equipment this orientation uses is reserved then. Pick another time.")
    if leaving.orienter_id is not None and is_busy(leaving.orienter_id, starts_at, ends_at, except_slot=leaving.pk):
        raise OrientationError(BUSY_MESSAGE)


def _locked_booking(booking: OrientationBooking) -> OrientationBooking:
    """``booking`` re-read under its row lock (:func:`locked_booking_queryset`).

    Every move, proposal and answer decides on this row, never on the caller's instance,
    which may be stale: a cancel or another answer that committed first is seen here, and a
    racing one waits for this transaction. Must run inside ``transaction.atomic()``.
    """
    return locked_booking_queryset().get(pk=booking.pk)


def _move_locked(
    locked: OrientationBooking, starts_at: datetime, *, oriented_by: Member | None
) -> tuple[datetime, bool]:
    """Move the row-locked booking onto a fresh one-off at ``starts_at``.

    Returns the old start, and whether the move confirmed a request (the guild lead is told
    once the caller's transaction commits, :func:`_tell_lead_of_confirmation`).

    Runs inside the caller's transaction, after :func:`_locked_booking`. The slot is the
    custom request's one-off (:func:`_create_custom_slot`), sized by the type's length, with
    the old slot's orientor and place. The guard, the slot, the move and the tidy of the slot
    it left (:func:`_tidy_left_slot`) share one savepoint under the equipment locks, so a
    refusal writes nothing and nobody can book a freed seat before the tidy decides on it.
    A paid booking keeps its payment. A request's card hold (#1128) is charged last inside
    the savepoint, since the move confirms it: a charge that fails undoes the move.

    Raises:
        OrientationError: The booking cannot move, the time is past, the equipment is reserved
            or the orientor is busy then.
        HoldCaptureFailed: The request's card would not charge; nothing moved.
        HoldCaptureUnavailable: Stripe could not be reached; nothing moved.
    """
    from membership.models import OrientationBooking

    locked.ensure_movable()
    old_slot = locked.slot
    was_request = locked.status == OrientationBooking.Status.REQUESTED
    orientation_type = locked.orientation_type
    with transaction.atomic():
        _lock_orientor(old_slot.orienter_id)
        _lock_used_equipment(orientation_type)
        _ensure_move_target(orientation_type, starts_at, leaving=old_slot)
        slot = _create_custom_slot(
            orientation_type,
            starts_at,
            orienter=old_slot.orienter,
            location=old_slot.location,
            terms=old_slot.terms,
        )
        locked.move_to(slot, oriented_by=oriented_by)
        _tidy_left_slot(old_slot)
        if was_request and locked.hold_is_open:
            _charge_hold(locked)
    if was_request:
        actor = locked.oriented_by.user if locked.oriented_by is not None else None
        SiteActivity.log(SiteActivity.Kind.ORIENTATION_CONFIRMED, actor=actor, target=locked)
    return old_slot.starts_at, was_request


def _emit_moved(
    booking: OrientationBooking,
    old_starts_at: datetime,
    *,
    message: OrientationBookingMessage | None = None,
    charged_now: bool = False,
) -> None:
    """Email the member that their orientation moved: old and new time, an updated invite, the cancel link.

    ``message`` is the leader's message posted with the move, shown in the email. ``charged_now``
    says the move confirmed a request and charged its card hold (#1128), which the email tells.
    """
    owner_name = booking.orientation_type.owner_name
    _emit_member_email(
        booking,
        # One send per move: the new slot is new every time.
        action=f"move:{booking.slot_id}",
        subject=f"Your {owner_name} orientation has a new time",
        template="orientation_moved",
        extra_context={"old_starts_at": old_starts_at, "move_message": message, "charged_now": charged_now},
        ics=_ics(booking, method="REQUEST", status="CONFIRMED"),
        in_app_title="Your orientation moved",
        in_app_body=f"Your orientation for {owner_name} is now {_when(booking.slot.starts_at)}.",
    )


def move_orientation(
    booking: OrientationBooking, starts_at: datetime, *, actor: Member | None, message: str = ""
) -> OrientationBooking:
    """Move It Now: put ``booking`` at ``starts_at``, confirmed, and email the member.

    Decides on the row-locked booking, so a cancel that landed first is refused, and the
    email goes out only once the move has committed. The payment stays with the booking:
    nothing is refunded, and a later cancel by the member never carries a late fee
    (:attr:`OrientationBooking.moved_by_guild`). Moving a request confirms it, so its card
    hold (#1128) is charged; a card that will not charge declines the request instead. A
    ``message`` is posted on the booking's thread as the leader's in the same transaction
    and rides in the moved email.

    Returns:
        The moved booking, as saved.

    Raises:
        OrientationError: The booking cannot move, the time is past or the equipment is reserved.
        HoldCaptureFailed: The request's card would not charge; it is now declined.
        HoldCaptureUnavailable: Stripe could not be reached; nothing changed.
    """
    from membership.models import HoldCaptureFailed

    try:
        with transaction.atomic():
            locked = _locked_booking(booking)
            held = locked.hold_is_open
            old_starts_at, confirmed = _move_locked(locked, starts_at, oriented_by=actor)
            written = locked.write_message(author=_user_of(actor), body=message)
    except HoldCaptureFailed:
        _decline_unconfirmed(booking, reason=DECLINE_CARD_FAILED)
        raise
    _emit_moved(locked, old_starts_at, message=written, charged_now=held)
    if confirmed:
        _tell_lead_of_confirmation(locked, confirmer=actor)
    return locked


def _user_of(member: Member | None) -> User | None:
    """The account a leader's message is written as, or ``None`` (it then signs as the guild)."""
    return member.user if member is not None else None


def propose_orientation_time(
    booking: OrientationBooking, starts_at: datetime, *, actor: Member | None, message: str = ""
) -> OrientationBooking:
    """Ask the Member First: record ``starts_at`` as a proposal and email the member Accept and Keep.

    The booking keeps its time and status until the member answers; a new proposal replaces
    an open one (and its links go stale). Decides on the row-locked booking, so a booking
    cancelled first gets no proposal and no email. The email links work without signing in,
    and the member's booking card shows the same two buttons, beside the booking's messages,
    where the member can also answer in words. A ``message`` is posted on the thread as the
    leader's in the same transaction and rides in the proposal email: one notice.

    Returns:
        The booking with its proposal, as saved.

    Raises:
        OrientationError: The booking cannot move, the time is past, the equipment is reserved
            or the orientor is busy then.
    """
    with transaction.atomic():
        locked = _locked_booking(booking)
        locked.ensure_movable()
        _lock_used_equipment(locked.orientation_type)
        _ensure_move_target(locked.orientation_type, starts_at, leaving=locked.slot)
        locked.propose_time(starts_at, proposed_by=actor)
        written = locked.write_message(author=_user_of(actor), body=message)
    member = locked.member
    key = locked.proposal_key
    owner_name = locked.orientation_type.owner_name
    _emit_member_email(
        locked,
        action=f"propose:{key}",
        subject=f"A new time for your {owner_name} orientation",
        template="orientation_time_proposed",
        extra_context={
            "proposed_starts_at": starts_at,
            "proposal_message": written,
            "accept_url": _action_url(locked, "accept_time", recipient=member, proposal=key),
            "keep_url": _action_url(locked, "keep_time", recipient=member, proposal=key),
        },
        ics=None,
        in_app_title="A new time for your orientation",
        in_app_body=(
            f"{owner_name} asked to move your orientation to {_when(starts_at)}. "
            "Accept the new time or keep your current one."
        ),
    )
    return locked


def _tell_leaders_of_answer(booking: OrientationBooking, key: str, *, accepted: bool) -> None:
    """Bell the leaders who got the original request with the member's answer to a proposal.

    The same audience as the request (the ``orientation_requested`` resolver) and, like the
    cancel ping, no email: that row's Email switch is about new requests.
    """
    name = booking.member.staff_label
    owner_name = booking.orientation_type.owner_name
    if accepted:
        title = "New orientation time accepted"
        body = f"{name} accepted the new time for their {owner_name} orientation: {_when(booking.slot.starts_at)}."
    else:
        title = "Orientation time kept"
        body = f"{name} kept their current time for their {owner_name} orientation."
    emit(
        "orientation_requested",
        context=request_resolver_context(booking),
        title=title,
        body=body,
        url=reverse("hub_orientation_respond", args=[booking.pk]),
        period=f"booking:{booking.pk}:proposal:{key}:answer",
        suppress_email=True,
        log_activity=False,  # an answer to a proposed time is not a new request
    )


def proposal_verdict(booking: OrientationBooking, proposal: str) -> str:
    """Whether an answer drawn for ``proposal`` may still act on ``booking``: "" when it may.

    Otherwise ``"already"`` (the booking is no longer live), ``"stale"`` (that proposal was
    answered or replaced, or none was named) or ``"passed"`` (its time came and went
    unanswered). The one rule for the answer itself, on the locked row, and for the
    no-login page before the click (:func:`proposal_link_verdict`).
    """
    from membership.models import OrientationBooking

    if booking.status not in (OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED):
        return "already"
    if not proposal or proposal != booking.proposal_key:
        return "stale"
    if booking.proposal_has_passed:
        return "passed"
    return ""


def proposal_link_verdict(booking: OrientationBooking, action: str, proposal: str) -> str:
    """What the no-login page says before the click: "" for a live link or any other action's link.

    An Accept or Keep link answers a proposal; a change's Confirm or Decline (#1738) answers the
    change its ``proposal`` key names.
    """
    if action in CHANGE_ACTIONS:
        return change_verdict(booking, proposal)
    if action not in PROPOSAL_ACTIONS:
        return ""
    return proposal_verdict(booking, proposal)


def answer_proposal(booking: OrientationBooking, *, accept: bool, proposal: str) -> str:
    """Answer the proposal named by ``proposal`` (an emailed link or the booking card's buttons).

    Accept moves and confirms the booking as Move It Now does; Keep clears the proposal. Both
    decide on the row-locked booking (:func:`proposal_verdict`), so a second answer, a cancel
    or a newer proposal that landed first wins and this one changes nothing. The member's
    email and the leaders' bell go out once the answer has committed.

    Returns:
        ``"accepted"`` or ``"kept"``; a :func:`proposal_verdict` refusal (``"already"``,
        ``"stale"``, ``"passed"``); ``"unavailable"`` when the time can no longer be had
        (the equipment was reserved since, or the orientation already happened); or, when
        accepting confirms a request whose card hold will not charge (#1128), ``"card_failed"``
        (the request is declined and the member emailed) or ``"try_again"`` (Stripe
        unreachable, nothing changed).
    """
    from membership.models import HoldCaptureFailed, HoldCaptureUnavailable, OrientationError

    old_starts_at: datetime | None = None
    confirmed = False
    proposer: Member | None = None
    try:
        with transaction.atomic():
            locked = _locked_booking(booking)
            verdict = proposal_verdict(locked, proposal)
            if verdict:
                return verdict
            key = locked.proposal_key
            held = locked.hold_is_open
            if accept:
                # The move clears the proposal, so who proposed it is read first: they confirmed it.
                proposer = locked.proposed_by
                try:
                    old_starts_at, confirmed = _move_locked(
                        locked, cast(datetime, locked.proposed_starts_at), oriented_by=proposer
                    )
                except (HoldCaptureFailed, HoldCaptureUnavailable):
                    raise
                except OrientationError:
                    return "unavailable"
            else:
                locked.clear_proposal()
    except HoldCaptureFailed:
        _decline_unconfirmed(booking, reason=DECLINE_CARD_FAILED)
        return "card_failed"
    except HoldCaptureUnavailable:
        return "try_again"
    if old_starts_at is not None:
        _emit_moved(locked, old_starts_at, charged_now=held)
    if confirmed:
        _tell_lead_of_confirmation(locked, confirmer=proposer)
    _tell_leaders_of_answer(locked, key, accepted=accept)
    return "accepted" if accept else "kept"


# ── A member changing their own time (#1738) ─────────────────────────────────


@dataclass(frozen=True)
class ChangeOption:
    """One time the Change Time picker offers: its form value, when, with whom, and what taking it takes."""

    value: str
    target: ChangeTarget
    ends_at: datetime
    with_label: str


def change_options(booking: OrientationBooking) -> list[ChangeOption]:
    """The open times a member may change ``booking`` to, soonest first (:func:`open_change_times`)."""
    return open_change_times(booking)[0]


def open_change_times(booking: OrientationBooking) -> tuple[list[ChangeOption], bool]:
    """The open times a member may change ``booking`` to, soonest first, and whether price left any out.

    The times the owner page offers a new booking of the same type: posted times with a free
    seat (``bookable()``, then the type's Booking notice, :meth:`OrientationType.offerable_slots`)
    and, for a guild's type, every start inside its open windows
    (:meth:`OrientationAvailabilityBlock.valid_starts_for`). The booking's own time is left out,
    and so is any time that costs differently (:meth:`OrientationBooking.costs_the_same_at`),
    which the second answer reports so an empty picker can say why.
    A fixed number of queries: the slots, the windows and their free time.
    """
    from membership.models import ChangeTarget, OrientationAvailabilityBlock, OrientationSlot

    orientation_type = booking.orientation_type
    current = booking.slot.starts_at
    slots = (
        OrientationSlot.objects.bookable()
        .filter(orientation_type=orientation_type)
        .with_seat_holding_count()  # is_full reads the annotation: no COUNT per row
        .select_related("orientation_type", "orienter")
        .order_by("starts_at")
    )
    open_slots = [
        slot
        for slot in orientation_type.offerable_slots([slot for slot in slots if not slot.is_full])
        if slot.starts_at != current
    ]
    same_price = [slot for slot in open_slots if booking.costs_the_same_at(slot)]
    others_cost_differently = len(same_price) < len(open_slots)
    options = [
        ChangeOption(
            value=f"slot:{slot.pk}",
            target=ChangeTarget(starts_at=slot.starts_at, slot=slot),
            ends_at=slot.ends_at,
            with_label=slot.with_label,
        )
        for slot in same_price
    ]
    if orientation_type.guild_id is not None:
        blocks = list(
            OrientationAvailabilityBlock.objects.offered()
            .filter(guild_id=orientation_type.guild_id)
            .select_related("orienter", "guild", "orientation_type")
            .order_by("starts_at")
        )
        free_by_block = OrientationAvailabilityBlock.free_intervals_by_block(blocks)
        length = timedelta(minutes=orientation_type.duration_minutes)
        for block in blocks:
            starts = block.valid_starts_for(orientation_type, free=free_by_block[block.pk])
            starts = [start for start in starts if start != current]
            if starts and not booking.costs_the_same_at(block):
                others_cost_differently = True
                continue
            for start in starts:
                options.append(
                    ChangeOption(
                        value=f"block:{block.pk}:{start.isoformat()}",
                        target=ChangeTarget(starts_at=start, block=block),
                        ends_at=start + length,
                        with_label=f"with {block.orienter.display_name}",
                    )
                )
    return sorted(options, key=lambda option: (option.target.starts_at, option.value)), others_cost_differently


#: Refusing a member's move to a time that costs differently (#1856): no money moves with a change.
DIFFERENT_PRICE_MESSAGE = "That time has a different price. Pick another one, or write to the Orientors."


def _ensure_change_target(locked: OrientationBooking, target: ChangeTarget) -> None:
    """Raise :class:`OrientationError` unless ``target`` is a time ``locked`` may change to right now.

    The check a confirmed booking's change is recorded under: the time is this booking's type,
    is not its own time, costs the same, and has a seat (a posted slot, :meth:`OrientationSlot.ensure_seat_open`)
    or a free start (a window, :meth:`OrientationAvailabilityBlock.ensure_start_valid`). Nothing
    is reserved; :func:`_take_change_target` checks again under the locks when it is taken.
    """
    from membership.models import OrientationError

    if target.starts_at == locked.slot.starts_at:
        raise OrientationError("That's already your time. Pick another one.")
    if target.block is not None:
        target.block.ensure_start_valid(locked.orientation_type, target.starts_at)
        if not locked.costs_the_same_at(target.block):
            raise OrientationError(DIFFERENT_PRICE_MESSAGE)
        return
    slot = cast("OrientationSlot", target.slot)
    if slot.orientation_type_id != locked.orientation_type_id:
        raise OrientationError("That time is for a different orientation.")
    if not locked.costs_the_same_at(slot):
        raise OrientationError(DIFFERENT_PRICE_MESSAGE)
    slot.ensure_seat_open()


def _take_change_target(
    locked: OrientationBooking, target: ChangeTarget, *, confirming: bool = False
) -> OrientationSlot:
    """Take a seat at ``target`` for ``locked``: the posted slot re-read under its row lock, or a carved window segment.

    The locks every booking path takes, in their order: the orientor (:func:`_lock_orientor`),
    the equipment the type uses (:func:`_lock_used_equipment`), then the slot row or the window
    (:func:`_carve_block_slot`). Under them the seat is checked again, so two members racing for
    a last seat queue on the slot row and the second is refused. Must run inside a savepoint the
    caller opens, so a refusal leaves no carved slot behind. ``confirming`` is an Orientor's
    Confirm of a change already asked: the Booking notice was checked when the member asked, so
    it is not checked again (the time may have come inside it since).

    Raises:
        OrientationError: The time is gone, full, busy, priced differently or no longer this booking's to take.
    """
    from membership.models import OrientationError, OrientationSlot

    orientation_type = locked.orientation_type
    if target.block is not None:
        _lock_orientor(target.block.orienter_id)
        _lock_used_equipment(orientation_type)
        slot = _carve_block_slot(target.block, orientation_type, target.starts_at, notice=not confirming)
    else:
        posted = cast(OrientationSlot, target.slot)
        _lock_orientor(posted.orienter_id)
        _lock_used_equipment(orientation_type)
        slot = _lock_slot(posted)
        if slot.orientation_type_id != orientation_type.pk:
            raise OrientationError("That time is for a different orientation.")
    if slot.starts_at == locked.slot.starts_at:
        raise OrientationError("That's already your time. Pick another one.")
    if not locked.costs_the_same_at(slot):
        raise OrientationError(DIFFERENT_PRICE_MESSAGE)
    slot.ensure_seat_open(by_staff=confirming)
    return slot


def _asked_slot(booking: OrientationBooking, target: ChangeTarget) -> OrientationSlot:
    """The time a change asks for, as a slot: the posted one, or an unsaved one inside the window.

    Never saved. It names the time, the place and the orientor for the request notice and its
    audience (a window's own orientor, like the segment a booking would carve there).
    """
    from membership.models import OrientationSlot

    if target.slot is not None:
        return target.slot
    block = cast("OrientationAvailabilityBlock", target.block)
    orientation_type = booking.orientation_type
    return OrientationSlot(
        guild=block.guild,
        orientation_type=orientation_type,
        orienter=block.orienter,
        block=block,
        starts_at=target.starts_at,
        ends_at=target.starts_at + timedelta(minutes=orientation_type.duration_minutes),
        seats=1,
        location=block.location or orientation_type.default_location,
        source=OrientationSlot.Source.FROM_BLOCK,
    )


def change_orientation_time(booking: OrientationBooking, target: ChangeTarget) -> OrientationBooking:
    """The member's Change Time: move a request now, or ask the Orientors to move a confirmed booking.

    Decides on the row-locked booking, any time before it starts
    (:meth:`OrientationBooking.ensure_member_changeable`). A request moves at once to
    ``target`` and stays a request, its payment or card hold with it; the new time's people get
    the request notice a new booking gets, and the old time's people a bell that it moved. A
    confirmed booking keeps its time: the change is recorded, the people who run the new time get
    Confirm and Decline, and it closes by itself once its time passes
    (:func:`close_passed_change`). A second change replaces the first. Nothing is refunded or
    charged, and the booking never counts as moved by the guild.

    Returns:
        The booking as saved.

    Raises:
        OrientationError: A booking that can no longer change, or a time that is gone, full or busy.
    """
    from membership.models import OrientationBooking

    old_slot: OrientationSlot | None = None
    with transaction.atomic():
        locked = _locked_booking(booking)
        locked.ensure_member_changeable()
        if locked.status == OrientationBooking.Status.REQUESTED:
            old_slot = locked.slot
            with transaction.atomic():
                slot = _take_change_target(locked, target)
                locked.change_to(slot)
                _tidy_left_slot(old_slot)
        else:
            _ensure_change_target(locked, target)
            locked.record_change(target)
            # Closed at its own time, or at the booking's own start when that comes first.
            closes_at = min(target.starts_at, locked.slot.starts_at)
            enqueue_at_on_commit(close_passed_change, closes_at, locked.pk, locked.change_key)
    if old_slot is not None:
        _tell_of_moved_request(locked, old_slot)
    else:
        key = locked.change_key
        _emit_lead_request(
            locked,
            _RequestNotice(
                period=f"booking:{locked.pk}:change:{key}",
                slot=_asked_slot(locked, target),
                confirm_action="confirm_change",
                decline_action="decline_change",
                key=key,
                moving_from=locked.slot,
                new_request=False,
            ),
        )
    return locked


def _tell_of_moved_request(booking: OrientationBooking, old_slot: OrientationSlot) -> None:
    """A request moved by its member: they get the request email again, the new time's people the request, the old time's a bell.

    The member's email is the request-received one for the new time, with its tentative invite
    under the booking's own UID at a later SEQUENCE (:func:`build_ics`), so their calendar moves
    the old tentative event rather than keeping it beside the new one.

    The new time's notice is the one a new booking sends, on its own period so the people who
    already heard of this booking still hear of the new time. The old time's people get only a
    bell, like a cancel: it no longer needs them.
    """
    _emit_member_email(
        booking,
        action=f"request:{booking.slot_id}",
        subject=f"Orientation request received — {booking.orientation_type.owner_name}",
        template="orientation_request",
        ics=_ics(booking, method="REQUEST", status="TENTATIVE"),
    )
    _emit_lead_request(
        booking,
        _RequestNotice(period=f"booking:{booking.pk}:request:{booking.slot_id}", slot=booking.slot, new_request=False),
    )
    emit(
        "orientation_requested",
        context=request_resolver_context(booking, slot=old_slot),
        title="Orientation request moved",
        body=(
            f"{booking.member.staff_label} moved their {booking.orientation_type.owner_name} orientation request "
            f"from {_when(old_slot.starts_at)} to {_when(booking.slot.starts_at)}."
        ),
        url=reverse("hub_orientation_respond", args=[booking.pk]),
        period=f"booking:{booking.pk}:moved_from:{old_slot.pk}",
        suppress_email=True,
        log_activity=False,
    )


def withdraw_member_change(booking: OrientationBooking) -> bool:
    """Keep My Current Time: drop the member's open change. False when none was open any more."""
    with transaction.atomic():
        locked = _locked_booking(booking)
        if locked.change_requested_at is None:
            return False
        locked.clear_change()
    return True


def change_verdict(booking: OrientationBooking, key: str) -> str:
    """Whether an answer drawn for change ``key`` may still act on ``booking``: "" when it may.

    Otherwise ``"already"`` (the booking is no longer live), ``"stale"`` (that change was
    answered, withdrawn or replaced, or none was named) or ``"passed"`` (its time, or the
    booking's own, came first; an answer then closes it and tells the member).
    The one rule for the answer on the locked row and for the no-login page before the click.
    """
    from membership.models import OrientationBooking

    if booking.status not in (OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED):
        return "already"
    if not key or key != booking.change_key:
        return "stale"
    if not booking.has_open_change:
        return "passed"
    return ""


def answer_member_change(booking: OrientationBooking, *, confirm: bool, key: str, actor: Member | None = None) -> str:
    """An Orientor's Confirm or Decline of the member's change ``key`` (the request page or an emailed link).

    Confirm takes a seat at the new time under the locks (:func:`_take_change_target`) and moves
    the booking there, still confirmed, credited to whoever runs the new time; the member gets
    the moved email with a new invite. Decline, or a time that can no longer be had, drops the
    change and leaves the booking where it was; the member is told. Both decide on the
    row-locked booking (:func:`change_verdict`), so a second answer, a withdrawal or a newer
    change that landed first wins and this one changes nothing. No money moves.

    Returns:
        ``"change_confirmed"``, ``"change_declined"``, ``"unavailable"`` (the time filled up or
        went away: declined for it), ``"passed"`` (closed, nothing moved), or a
        :func:`change_verdict` refusal (``"already"``, ``"stale"``).
    """
    from membership.models import OrientationError

    outcome = ""
    old_starts_at: datetime | None = None
    with transaction.atomic():
        locked = _locked_booking(booking)
        verdict = change_verdict(locked, key)
        if verdict and verdict != "passed":
            return verdict
        asked_at = cast(datetime, locked.change_starts_at)
        target = locked.change_target
        if verdict == "passed":
            # Its time, or the booking's own, came first: close it and do nothing else.
            locked.clear_change()
            outcome = "passed"
        elif not confirm:
            locked.clear_change()
            outcome = "change_declined"
        elif target is None:
            locked.clear_change()
            outcome = "unavailable"
        else:
            old_slot = locked.slot
            try:
                with transaction.atomic():
                    slot = _take_change_target(locked, target, confirming=True)
                    locked.change_to(slot, oriented_by=actor)
                    _tidy_left_slot(old_slot)
                old_starts_at = old_slot.starts_at
                outcome = "change_confirmed"
            except OrientationError:
                locked.clear_change()
                outcome = "unavailable"
    if old_starts_at is not None:
        _emit_moved(locked, old_starts_at)
    else:
        _emit_change_not_made(locked, asked_at, reason=_NOT_MADE_REASONS[outcome])
    return outcome


@task
def close_passed_change(booking_id: int, key: str) -> None:
    """Close a member's change nobody answered before its time (#1738), and tell the member.

    Enqueued for the change's own start, or the booking's own when that comes first, when it is
    recorded. Safe to run twice and harmless
    after an answer: it acts only while that same change is still recorded and its time has come.
    """
    from membership.models import OrientationBooking

    booking = OrientationBooking.objects.filter(pk=booking_id).first()
    if booking is None:
        return
    with transaction.atomic():
        locked = _locked_booking(booking)
        if change_verdict(locked, key) != "passed":
            return
        asked_at = cast(datetime, locked.change_starts_at)
        locked.clear_change()
    _emit_change_not_made(locked, asked_at, reason="passed")


#: Which sentence tells the member why each answer left their change unmade.
_NOT_MADE_REASONS = {"change_declined": "declined", "unavailable": "full", "passed": "passed"}

#: Why a member's change did not happen, in the member's words (#1738).
_CHANGE_NOT_MADE = {
    "declined": "The Orientors couldn't make the new time work.",
    "full": "That time filled up or is no longer open.",
    "passed": "Nobody confirmed the new time in time.",
}


def _emit_change_not_made(booking: OrientationBooking, asked_at: datetime, *, reason: str) -> None:
    """Email and bell the member that their change of time did not happen; their booking stays where it was."""
    from membership.models import moment_key

    owner_name = booking.orientation_type.owner_name
    because = _CHANGE_NOT_MADE[reason]
    _emit_member_email(
        booking,
        action=f"change_not_made:{moment_key(asked_at)}:{reason}",
        subject=f"Your {owner_name} orientation keeps its time",
        template="orientation_change_not_made",
        extra_context={"asked_starts_at": asked_at, "because": because},
        ics=None,
        in_app_title="Your orientation keeps its time",
        in_app_body=(
            f"Your orientation for {owner_name} didn't move to {_when(asked_at)}. {because} "
            f"It stays on {_when(booking.slot.starts_at)}."
        ),
    )


def cancel_slot(slot: OrientationSlot, *, reason: str = "", actor: User | None = None) -> None:
    """Cancel a slot and run the full cancel fan-out for each of its active bookings.

    ``PENDING_PAYMENT`` checkout holds on the slot are released too, through the
    Stripe-verified release path: an unpaid hold has its session expired
    (best-effort, so an open Checkout tab can't pay for a cancelled slot) and its
    row deleted — no fan-out ever fired for it, so nothing should remember it.
    A hold Stripe reports as already paid routes into the finalize path, which
    sees the cancelled slot and auto-cancels + refunds with one honest email.

    ``actor`` is the person cancelling, whom each booking's activity row names with ``reason``
    as its note.
    """
    from membership.models import OrientationBooking

    active = list(slot.bookings.active())
    holds = list(slot.bookings.filter(status=OrientationBooking.Status.PENDING_PAYMENT))
    slot.mark_cancelled(reason=reason)
    for hold in holds:
        release_hold_if_unpaid(hold)
    for booking in active:
        cancel_orientation(booking, actor_label="the guild", actor=actor, note=reason)


def cancel_times(
    guild: Guild, slot_pks: Sequence[int], window_pks: Sequence[int], *, actor: User | None = None
) -> tuple[int, int]:
    """Cancel several of ``guild``'s Upcoming Times at once (#574).

    Only times the card lists are eligible: upcoming, uncancelled, this guild's, and
    never a slot carved out of a live window (``FROM_BLOCK`` under an uncancelled block),
    which is a booked segment under that window rather than a row of its own. A pk that
    is not eligible (foreign, unknown, past, already cancelled, a carved segment) is
    skipped. Each fixed slot goes through :func:`cancel_slot` (booked members emailed,
    checkout holds released); each open window through
    :meth:`OrientationAvailabilityBlock.cancel` (its booked segments stay).

    No transaction wraps the loop: ``cancel_slot`` talks to Stripe for held checkouts
    and must not run inside an outer atomic block.

    Returns:
        ``(cancelled, emailed)``: the number of times cancelled, and the number of active
        bookings on the cancelled slots, counted before the cancel so it is the number
        of members who were emailed.
    """
    from membership.models import OrientationSlot

    slots = list(
        guild.orientation_slots.upcoming()
        .exclude(source=OrientationSlot.Source.FROM_BLOCK, block__is_cancelled=False)
        .filter(pk__in=slot_pks)
        .with_active_booking_count()
    )
    windows = list(guild.orientation_blocks.upcoming().filter(pk__in=window_pks))
    emailed = 0
    for slot in slots:
        emailed += slot.active_booking_count
        cancel_slot(slot, actor=actor)
    for window in windows:
        window.cancel()
    return len(slots) + len(windows), emailed


def complete_orientation(booking: OrientationBooking) -> None:
    """Mark a booking complete, send its follow-up email, and log activity."""
    booking.mark_completed()
    SiteActivity.log(SiteActivity.Kind.ORIENTATION_COMPLETED, actor=None, target=booking)
    send_thankyou_email(booking)
    if booking.member.is_nonmember:
        # "New member" would be untrue of a visitor (#1893).
        return
    _welcome_to_guild(booking)


@dataclass(frozen=True)
class Marking:
    """What :func:`mark_oriented` did."""

    #: False when somebody had marked it already, so this press changed nothing.
    is_new: bool
    #: Whether it started the member's membership (#1895).
    started_membership: bool = False
    #: Why the membership waiting on it could not start, or "".
    refusal: str = ""


def mark_oriented(booking: OrientationBooking, *, by: User) -> Marking:
    """A person's Mark Oriented: the member is oriented and, when an admin set it so, becomes a member (#1895).

    The one road that starts a membership from an orientation; the nightly :func:`auto_complete` leaves such a
    booking alone, and a record or a bill has no booking to wait on. Both happen in one transaction under the
    booking's lock, so two presses start one membership and a press that lost to a cancel does nothing. Should the
    membership refuse to start, they are oriented all the same. The follow-up email goes after, so someone who just
    became a member gets a member's, and the guild's welcome that the nightly job would have posted.

    Raises:
        OrientationError: The booking is not confirmed, or still holds an uncharged card.
    """
    from membership import memberships
    from membership.models import OrientationBooking, OrientationError, OrientationStart

    refusal = ""
    with transaction.atomic():
        # Locked with no join: PostgreSQL finds no row at all when a move changed its slot while this waited.
        locked = OrientationBooking.objects.select_for_update().get(pk=booking.pk)
        if locked.is_completed:
            return Marking(is_new=False)
        if locked.status != locked.Status.CONFIRMED:
            # Only a confirmed booking happened (#1128): a request may still hold an uncharged card,
            # and the sweep would release it, orienting the member for free. A bill is confirmed.
            raise OrientationError("Only a confirmed orientation can be marked oriented. Confirm it first.")
        locked.mark_completed()
        try:
            started = memberships.start_oriented(locked, by=by)
        except memberships.MembershipError as exc:
            started, refusal = None, str(exc)
            OrientationStart.objects.filter(booking=locked).delete()
    if started is not None:
        locked.member = started
    send_thankyou_email(locked)
    if started is not None:
        _welcome_to_guild(locked)
    return Marking(is_new=True, started_membership=started is not None, refusal=refusal)


def _welcome_to_guild(booking: OrientationBooking) -> None:
    """Post the guild's Discord welcome for a member who was just oriented, once per booking."""
    # Warm welcome to the guild's members — always fires (no opt-out), Discord only (no bell,
    # no email). A guild-scoped Discord event dual-routes: the central notify webhook AND the
    # guild's own; both post the one welcome embed built here.
    context: dict[str, Any] = {
        # resolver key (guild_members) + _guild_broadcast destination; None for an
        # equipment-owned booking, which resolves to nobody and skips the guild webhook —
        # the central one still posts (the guild-welcome moment has no equipment
        # equivalent in v1).
        "guild": booking.guild,
        "member_name": booking.member.display_name,
        **_welcome_names(booking.member),
        "guild_name": booking.orientation_type.owner_name,
        "guild_url": booking.orientation_type.owner_page_url(),
    }
    emit(
        "orientation.completed",
        actor=None,  # system event; the member is the subject, not the actor
        target=booking,
        context=context,
        messages={Channel.DISCORD: guild_welcome_discord_message(booking, context)},
        period=f"booking:{booking.pk}:completed",
    )


def send_thankyou_email(booking: OrientationBooking) -> None:
    """Email the member the follow-up (thank-you) email for a completed booking, once.

    The one send path (#1813): the nightly :func:`complete_orientation` sweep and Mark
    Oriented on the Bookings tab both call it. :meth:`OrientationType.thankyou_email`
    resolves the subject and body and the guild's switch. A bill (#1111) stays silent, and
    the ``booking:<pk>:thankyou`` period keeps a second call (an undo and re-mark, or the
    sweep after a hand mark) from sending again.
    """
    if booking.is_bill:
        return
    email = booking.orientation_type.thankyou_email()
    if email is None:
        return
    subject, body = email
    if booking.member.is_nonmember and body == STANDARD_THANKYOU_BODY:
        body = STANDARD_NONMEMBER_THANKYOU_BODY
    # Email-only thank-you (no in-app pair today) → suppress the in-app by giving the
    # registrant resolver no member; the email goes to the explicit member address.
    emit_with_email_shell(
        "orientation_update",
        target=booking,
        context={"member": None},
        subject=subject,
        text_template="membership/emails/orientation_thankyou.txt",
        html_template="membership/emails/orientation_thankyou.html",
        template_context=_context(booking, body=body),
        email_to=booking.member.primary_email,
        period=f"booking:{booking.pk}:thankyou",
    )


def locked_out_message_email(message: OrientationBookingMessage) -> dict[Channel, Message]:
    """The email of a staff message to someone who cannot sign in (#1893): its words, and no link into the portal.

    Sent in place of the ``orientation.message_to_member`` copy, whose one button opens the
    booking. A booking still ahead carries the no login cancel link.
    """
    from core.events.registry import ORIENTATION_MESSAGE_TO_MEMBER

    booking = message.booking
    can_cancel = (
        booking.status in (booking.Status.REQUESTED, booking.Status.CONFIRMED)
        and booking.slot.starts_at > timezone.now()
    )
    email = email_shell_message(
        event_key=ORIENTATION_MESSAGE_TO_MEMBER,
        subject=f"A message about your {booking.orientation_type.owner_name} orientation",
        text_template="membership/emails/orientation_staff_note.txt",
        html_template="membership/emails/orientation_staff_note.html",
        template_context=_context(booking, staff_message=message, can_cancel=can_cancel),
    )
    return {Channel.EMAIL: email}


def mark_no_show(booking: OrientationBooking, *, actor: User) -> LateCancellationFee | None:
    """Mark that the member never came (#1680): NO_SHOW, not oriented, the late fee, one email.

    Under the row lock the booking becomes a no-show (:meth:`OrientationBooking.mark_no_show`,
    which refuses a second mark) and, when a fee applies, its late cancellation fee is written
    at the owner's current amount (:func:`billing.late_fees.charge_no_show`), all in one
    transaction. Then the activity row and the member's one email and bell, with the fee and
    its Pay link when one was charged. A fee the booking already carried and was waived (an
    earlier no-show undone) is not charged again and goes unmentioned.

    Returns:
        The unpaid or paid fee the booking carries, else ``None``.

    Raises:
        OrientationError: When the booking cannot be marked (already a no-show, not confirmed,
            not started, a bill, or an open card hold).
    """
    from billing.late_fees import charge_no_show, pay_url
    from billing.models import LateCancellationFee

    with transaction.atomic():
        locked = _locked_booking(booking)
        locked.mark_no_show()
        fee = charge_no_show(locked)
    if fee is not None and fee.status == LateCancellationFee.Status.WAIVED:
        fee = None
    booking.refresh_from_db()
    SiteActivity.log(SiteActivity.Kind.ORIENTATION_NO_SHOW, actor=actor, target=booking)
    owner_name = booking.orientation_type.owner_name
    _emit_member_email(
        booking,
        action="no_show",
        subject=f"You missed your orientation for {owner_name}",
        template="orientation_no_show",
        ics=None,
        in_app_title="Orientation missed",
        in_app_body=f"You were marked as missing your orientation for {owner_name}.",
        extra_context={"late_fee": fee, "late_fee_pay_url": pay_url(fee) if fee is not None else ""},
    )
    return fee


def undo_no_show(booking: OrientationBooking, *, actor: User) -> None:
    """Put a no-show back to confirmed and not completed, and waive its fee if still unpaid (#1680).

    A paid fee stays (Refund Late Fee gives it back). Nothing is emailed: the waive is silent.

    Raises:
        OrientationError: When the booking is not a no-show, or the member booked this orientation again.
    """
    from billing.late_fees import waive
    from billing.models import LateCancellationFee

    with transaction.atomic():
        locked = _locked_booking(booking)
        locked.undo_no_show()
        fee = LateCancellationFee.objects.filter(
            orientation_booking=locked, status=LateCancellationFee.Status.UNPAID
        ).first()
        if fee is not None:
            waive(fee, actor=actor, reason="The no-show was undone.", notify=False)
    booking.refresh_from_db()


def _welcome_names(member: Member) -> dict[str, str]:
    """The names the guild welcome greets ``member`` by (#1326).

    ``first_name`` is the first word of their greeting name, else their display name, else
    "Someone new", so the description never opens on a blank. ``comma_first_name`` is that first
    word after a comma (", Jay"), or blank when there is none, so the title reads
    "Welcome to the Metalworkers Guild!" rather than "…Guild, !".

    Args:
        member: The newcomer.

    Returns:
        The ``first_name`` and ``comma_first_name`` copy context.
    """
    first_word = member.greeting_name.split(" ")[0]
    return {
        "first_name": first_word or member.display_name or "Someone new",
        "comma_first_name": f", {first_word}" if first_word else "",
    }


def guild_welcome_discord_message(booking: OrientationBooking, context: dict[str, Any]) -> Message:
    """The Discord welcome for a finished orientation, dressed as the guild's own card (#1326).

    The words come from the catalogue copy (``orientation.completed``, so an admin edit still
    wins); the embed adds the guild's calendar color, its color logo as the thumbnail and footer
    icon, and the newcomer's display name and profile photo as the author. An equipment-owned
    booking has no guild, so it keeps the default color and shows no logo; a guild with no logo,
    or a blank or malformed color, does the same for that part. The title is plain text: the
    guild link is the named link at the end of the description.

    Args:
        booking: The booking just completed.
        context: The welcome's copy context (``first_name``, ``guild_name``, ``guild_url``…).

    Returns:
        The DISCORD-channel :class:`Message` for :func:`core.events.emit.emit`'s ``messages``.
    """
    guild = booking.guild
    member = booking.member
    logo_url = ""
    color = None
    if guild is not None:
        color = embed_color_from_hex(guild.calendar_color)
        prefix = guild.logo_prefix
        if prefix is not None:
            logo_url = member_absolute_url(static(f"img/guild_logos/png/{prefix}_color.png"))
    photo_url = member_absolute_url(member.display_photo.url) if member.display_photo else ""
    return dataclasses.replace(
        rendered_message("orientation.completed", Channel.DISCORD, context),
        discord_color=color,
        discord_thumbnail_url=logo_url,
        discord_author_name=member.display_name,
        discord_author_icon_url=photo_url,
        discord_footer_text=f"{booking.orientation_type.owner_name} · New member",
        discord_footer_icon_url=logo_url,
    )


def auto_complete(*, now: datetime | None = None) -> int:
    """Complete confirmed orientations whose slot has ended. Returns the count completed.

    A bill (#1111) is never completed here: it was recorded as completed, and one a lead undid
    stays undone until they mark it again, silently, rather than getting a thank-you and a Discord post.
    A confirmed booking still holding an uncharged card (#1128; only a confirm racing the deploy
    can leave one) is skipped: ``mark_completed`` refuses it, and it must not stall the rows after it.
    A booking a membership waits on (#1895) is never completed here: time passing does not say they came, and
    only a person's :func:`mark_oriented` or :func:`mark_no_show` settles it.
    """
    from membership.models import OrientationBooking, OrientationStart

    cutoff = now or timezone.now()
    pending = (
        OrientationBooking.objects.filter(
            status=OrientationBooking.Status.CONFIRMED,
            is_completed=False,
            slot__ends_at__lt=cutoff,
            billed_at__isnull=True,
        )
        .exclude(authorized_cents__gt=0, amount_paid_cents=0, hold_released_at__isnull=True)
        .exclude(membership_start__in=OrientationStart.objects.waiting())
        .select_related("slot", "guild", "member", "oriented_by")
    )
    count = 0
    for booking in pending:
        complete_orientation(booking)
        count += 1
    return count


def _horizon_spans(
    rule: OrientationAvailability, *, today: date, window_weeks: int, days_off: Collection[date] = ()
) -> list[tuple[datetime, datetime]]:
    """Every ``(start, end)`` span ``rule`` yields across the rolling window, in order.

    ``days_off`` are the rule's orientor's days off (#767): a day in it yields nothing, however
    far ahead it sits. A shared rule has no orientor and is handed none.
    """
    spans: list[tuple[datetime, datetime]] = []
    for offset in range(window_weeks * 7):
        day = today + timedelta(days=offset)
        if not rule.occurs_on(day) or day in days_off:
            continue
        spans.extend(rule.carve_spans(day))
    return spans


def _days_off_by_orienter(*, today: date, window_weeks: int) -> dict[int, set[date]]:
    """Every orientor's days off inside the horizon, loaded once per run so no rule costs a query (#767).

    Read from the one Days Off every kind shares (#1300, ``hours.DayOff``), so a tour day off
    is an orientation day off too.
    """
    from hours.models import DayOff

    by_orienter: dict[int, set[date]] = defaultdict(set)
    last = today + timedelta(days=window_weeks * 7)
    for member_id, starts_on, ends_on in DayOff.objects.filter(starts_on__lte=last, ends_on__gte=today).values_list(
        "member_id", "starts_on", "ends_on"
    ):
        day = max(starts_on, today)
        while day <= min(ends_on, last):
            by_orienter[member_id].add(day)
            day += timedelta(days=1)
    return by_orienter


def _occupied_spans(equipment: Equipment, *, reference: datetime) -> list[tuple[int | None, datetime, datetime]]:
    """Every uncancelled, still-ahead slot on this equipment's owned types, as ``(rule id, start, end)``.

    Loaded ONCE per equipment per generation run — the slot-layer overlap check is
    list math over this, never a query per candidate.
    """
    from membership.models import OrientationSlot

    return list(
        OrientationSlot.objects.filter(
            orientation_type__equipment=equipment, is_cancelled=False, ends_at__gt=reference
        ).values_list("availability_id", "starts_at", "ends_at")
    )


def _overlaps_other_slot(
    occupied: list[tuple[int | None, datetime, datetime]], *, rule_id: int, start: datetime, end: datetime
) -> bool:
    """True when ``[start, end)`` overlaps any occupied span other than this rule's own slot at ``start``."""
    return any(
        slot_start < end and slot_end > start and not (rule_pk == rule_id and slot_start == start)
        for rule_pk, slot_start, slot_end in occupied
    )


def _owner_accepting(rule: OrientationAvailability) -> bool:
    """Whether the row's owner takes bookings now: the type's gate, or the guild's for an Any orientation row.

    An open row with no type (any of the guild's orientations) has no type to ask, so
    it reads the guild's settings gate directly and needs at least one active type to
    offer; the constraint guarantees such a row is guild owned.
    """
    from membership.models import GuildOrientationSettings

    if rule.orientation_type is not None:
        return rule.orientation_type.is_accepting
    guild = cast("Guild", rule.guild)
    settings_obj = GuildOrientationSettings.objects.filter(guild=guild).first()
    return settings_obj is not None and settings_obj.is_accepting and guild.orientation_types.active().exists()


def _orientor_ids_for(
    item: OrientationAvailability | OrientationSlot | OrientationAvailabilityBlock,
    cache: dict[tuple[str, int], set[int]],
) -> set[int]:
    """Who runs orientations now for the guild or tool that owns ``item`` (#1129), read once per owner.

    The one predicate, ``Guild.orientor_ids`` or ``Equipment.orientor_ids``: an Active
    member who is the guild's lead or staff, or one of the tool's Orientors. ``cache``
    lives for one run, so six personal rules on one owner cost one lookup, not six. A
    guild owned row, slot or window has ``guild`` set; an equipment owned one reaches its
    tool through its type.
    """
    if item.guild_id is not None:
        key = ("guild", item.guild_id)
        if key not in cache:
            cache[key] = cast("Guild", item.guild).orientor_ids()
        return cache[key]
    equipment = cast("Equipment", cast("OrientationType", item.orientation_type).equipment)
    key = ("equipment", equipment.pk)
    if key not in cache:
        cache[key] = equipment.orientor_ids()
    return cache[key]


def _orientor_is_current(rule: OrientationAvailability, orientors: dict[tuple[str, int], set[int]]) -> bool:
    """Whether the row is shared, or its orientor runs its owner's orientations now (:func:`_orientor_ids_for`)."""
    return rule.orienter_id is None or rule.orienter_id in _orientor_ids_for(rule, orientors)


def _rule_generates(rule: OrientationAvailability, *, orientors: dict[tuple[str, int], set[int]]) -> bool:
    """The per-rule gate: an accepting owner, and a personal rule's orientor still current.

    A personal rule whose orientor left the guild's leadership, stopped running the tool's
    orientations, or stopped being an Active member is kept (#1857) but must never materialize
    slots until they are back. ``orientors`` is the run's :func:`_orientor_ids_for` cache.
    """
    return _owner_accepting(rule) and _orientor_is_current(rule, orientors)


def _follow_terms(
    rule: OrientationAvailability,
    kept: Sequence[OrientationSlot | OrientationAvailabilityBlock],
    rows: QuerySet[Any],
) -> None:
    """Put the row's price terms on its future generated times, booked or not (#1856).

    ``kept`` are the times of ``rows`` still for the row's orientation, already read, so a row whose
    times agree writes nothing. Bookings and open checkouts keep what they were quoted: the
    booking holds its own numbers.
    """
    if any(time.terms != rule.terms for time in kept):
        rows.filter(orientation_type_id=rule.orientation_type_id).update(**rule.terms.fields())


def _retire_other_orientations(rule: OrientationAvailability, slots: Sequence[OrientationSlot]) -> None:
    """Retire ``slots``, generated while the row was for another orientation, so its times now can take their place.

    :func:`_retire_slots` as for a time off the grid. One holding a seat is also detached from the
    row, whose (row, start) key it would otherwise keep: it stays the member's, capped, and closes
    when its last seat frees (:func:`recap_orphaned_slot`) instead of going back on sale, unless the
    row turns back first (:func:`_take_back_detached`).
    """
    _retire_slots(slots)
    held = [slot.pk for slot in slots if slot.seat_holding_count]
    if held:
        rule.slots.filter(pk__in=held).update(availability=None)


def _detached_times(*, guild: Guild | None, equipment: Equipment | None) -> list[OrientationSlot]:
    """Every future generated time no row owns any more and nobody cancelled, oldest first, read once per run.

    Kept for the seats held on them when their row was deleted or turned to another orientation.
    They carry the seat count :func:`_reseat` reads. ``guild`` or ``equipment`` narrows them as the run is.
    """
    from membership.models import OrientationSlot

    detached = OrientationSlot.objects.filter(
        availability=None,
        source=OrientationSlot.Source.GENERATED,
        is_cancelled=False,
        starts_at__gte=timezone.now(),
    )
    if guild is not None:
        detached = detached.filter(guild=guild)
    if equipment is not None:
        detached = detached.filter(orientation_type__equipment=equipment)
    return list(detached.with_seat_holding_count().order_by("pk"))


def _take_back_detached(
    rule: OrientationAvailability, grid: set[tuple[datetime, datetime]], detached: list[OrientationSlot]
) -> list[OrientationSlot]:
    """Put the row's kept times back on it when it is for their orientation again, in place of a second time there.

    A row turned from one orientation to another and back would otherwise leave its booked time
    capped and alone, beside a new one its orientor is too busy to give. A detached time no longer
    names its row, so the match is everything else: the same orientation, guild and orientor, on the
    row's grid by start and end, and only at a start the row has no time of its own at, cancelled ones
    included. A deleted row's kept time matches too when the same hours are set again: it is the
    same person giving the same orientation then, so its seats are this row's. Of two at one start
    the older is taken.

    ``detached`` is the run's :func:`_detached_times`; the times taken leave it, so no other row takes them.
    """
    from membership.models import OrientationSlot

    matching = [
        slot
        for slot in detached
        if (slot.orientation_type_id, slot.guild_id, slot.orienter_id)
        == (rule.orientation_type_id, rule.guild_id, rule.orienter_id)
        and (slot.starts_at, slot.ends_at) in grid
    ]
    if not matching:
        return []
    starts = [slot.starts_at for slot in matching]
    taken = set(rule.slots.filter(starts_at__in=starts).values_list("starts_at", flat=True))
    back: dict[datetime, OrientationSlot] = {}
    for slot in matching:
        if slot.starts_at not in taken:
            back.setdefault(slot.starts_at, slot)
    # Asked again here: a last seat freed since the run read the list closes its time, which stays closed.
    still_kept = OrientationSlot.objects.filter(availability=None, is_cancelled=False)
    still_kept.filter(pk__in=[slot.pk for slot in back.values()]).update(availability=rule)
    for slot in back.values():
        detached.remove(slot)
    return list(back.values())


def _retire_off_grid(
    rule: OrientationAvailability, spans: list[tuple[datetime, datetime]], *, detached: list[OrientationSlot]
) -> None:
    """Off-grid cleanup: retire the rule's future generated slots whose TIME or ORIENTATION is no longer its own.

    A kept old-grid slot whose booking was since cancelled must not linger and
    block the new grid. Booked off-grid slots survive (capped) exactly as in a
    delete or pause. Slots still on the time grid instead follow the rule's seat
    count (a seats edit is not a re-grid): open ones take it, booked ones keep at
    least their taken seats. Runs for every rule BEFORE any carving so the
    per-equipment occupied set is loaded clean.
    """
    grid = set(spans)
    found = list(_retire_candidates(rule))
    _retire_other_orientations(rule, [slot for slot in found if slot.orientation_type_id != rule.orientation_type_id])
    candidates = [slot for slot in found if slot.orientation_type_id == rule.orientation_type_id]
    candidates += _take_back_detached(rule, grid, detached)
    _follow_terms(rule, candidates, _future_generated(rule))
    _retire_slots([slot for slot in candidates if (slot.starts_at, slot.ends_at) not in grid])
    _reseat([slot for slot in candidates if (slot.starts_at, slot.ends_at) in grid], seats=rule.seats)


def _materialize(
    rule: OrientationAvailability,
    spans: list[tuple[datetime, datetime]],
    *,
    reference: datetime,
    occupied: list[tuple[int | None, datetime, datetime]] | None,
) -> int:
    """Create the rule's missing future slots from ``spans``; returns how many were created.

    ``occupied`` (equipment rules only) is the tool's live overlap set: a candidate
    overlapping any other slot on it is skipped, and each created slot joins it so
    later rules in the same run see it. ``None`` (guild rules) skips the check.
    """
    from membership.models import OrientationSlot

    created = 0
    for start_dt, end_dt in spans:
        if start_dt <= reference:
            continue
        if occupied is not None and _overlaps_other_slot(occupied, rule_id=rule.pk, start=start_dt, end=end_dt):
            continue
        _slot, was_created = OrientationSlot.objects.get_or_create(
            availability=rule,
            starts_at=start_dt,
            defaults={
                "guild": rule.guild,
                # The rule's type rides onto every slot it materializes (issue #282). A fixed
                # row always has one; only an open row may leave it empty.
                "orientation_type": cast("OrientationType", rule.orientation_type),
                "orienter": rule.orienter,
                "ends_at": end_dt,
                "seats": rule.seats,
                "location": rule.location or cast("OrientationType", rule.orientation_type).default_location,
                "source": OrientationSlot.Source.GENERATED,
                **rule.terms.fields(),
            },
        )
        if was_created:
            created += 1
            if occupied is not None:
                occupied.append((rule.pk, start_dt, end_dt))
    return created


def _materialize_windows(
    rule: OrientationAvailability, spans: list[tuple[datetime, datetime]], *, reference: datetime
) -> int:
    """Create an open row's missing future windows from ``spans``; returns how many were created.

    One :class:`OrientationAvailabilityBlock` per occurrence, keyed by row and start
    like a slot (``uq_orientblock_rule_start``), so a rerun creates nothing. The window
    carries the row's orientor, its type (or none, for any orientation), its location and its price terms.
    """
    from membership.models import OrientationAvailabilityBlock

    created = 0
    for start_dt, end_dt in spans:
        if start_dt <= reference:
            continue
        _window, was_created = OrientationAvailabilityBlock.objects.get_or_create(
            availability=rule,
            starts_at=start_dt,
            defaults={
                # The constraint makes an open row guild owned and personal, so both are set.
                "guild": cast("Guild", rule.guild),
                "orienter": cast("Member", rule.orienter),
                "orientation_type": rule.orientation_type,
                "ends_at": end_dt,
                "location": rule.location,
                **rule.terms.fields(),
            },
        )
        if was_created:
            created += 1
    return created


def _future_generated_windows(rule: OrientationAvailability) -> Any:
    """The row's uncancelled windows that have not started yet, the only windows retirement may touch."""
    return rule.windows.filter(starts_at__gte=timezone.now(), is_cancelled=False)


def _retire_windows(windows: Any) -> tuple[int, int]:
    """Retire the windows in ``windows``; keep, cancelled and detached, the ones with a booked segment.

    A window nobody booked into is deleted. One with a live segment (a seat holding
    booking on a carved slot) is retired instead, so no new booking lands in it while
    the segment stays on the member's own slot and booking.

    Returns:
        ``(open_windows_removed, kept_with_bookings)``.
    """
    removed = kept = 0
    for window in windows:
        if window.booked_segments().exists():
            window.mark_retired()
            kept += 1
        else:
            window.delete()
            removed += 1
    return removed, kept


def _retire_off_grid_windows(rule: OrientationAvailability, spans: list[tuple[datetime, datetime]]) -> None:
    """The window twin of :func:`_retire_off_grid`: retire future windows off the row's grid or for another orientation.

    Any orientation is an orientation of its own here: a row changed to or from it starts afresh.
    """
    grid = set(spans)
    kept: list[OrientationAvailabilityBlock] = []
    gone: list[OrientationAvailabilityBlock] = []
    for window in _future_generated_windows(rule):
        ours = window.orientation_type_id == rule.orientation_type_id and (window.starts_at, window.ends_at) in grid
        (kept if ours else gone).append(window)
    _retire_windows(gone)
    _follow_terms(rule, kept, _future_generated_windows(rule))


def generate_slots(
    *,
    guild: Guild | None = None,
    equipment: Equipment | None = None,
    window_weeks: int = 8,
    now: datetime | None = None,
) -> int:
    """Materialize bookable slots from active recurring rules across a rolling window.

    Idempotent (a slot is keyed by its rule + start time), and skips owners that
    aren't currently accepting bookings (``OrientationType.is_accepting``: the guild
    settings gate, or active + open equipment). Returns the number of slots created.
    Pass ``guild`` or ``equipment`` to materialize just one owner's rules (e.g. right
    after an editor save); neither means everything, as the nightly job runs it.

    Equipment rules are carved by their slot length (``carve_spans``) and the
    machine is the scarce resource: before carving, each rule's future open
    generated slots that fell off its current grid are retired, and a candidate that
    would overlap any other uncancelled slot on the tool (a booked slot kept from an
    old grid, a one time slot, a sibling type's slot) is skipped. The overlap set is
    loaded once per equipment per run. Guild rules keep their one-slot-per-window
    shape and generate over each other as before, and since #373 they retire their
    own off-grid open slots the same way, so a rule edited to a sparser cadence does
    not leave its off-grid slots bookable (booked ones stay, capped, as on a delete).

    A row set to any time in the window (issue #532) materializes one open window
    (:class:`OrientationAvailabilityBlock`) per occurrence instead of slots, keyed by
    row and start the same way, and retires its off-grid future windows the same way
    (a window with a booked segment is cancelled and detached, not deleted). The
    count returned includes windows.

    Raises:
        ValueError: If both ``guild`` and ``equipment`` are given.
    """
    from membership.models import OrientationAvailability

    if guild is not None and equipment is not None:
        raise ValueError("Pass guild or equipment, not both.")
    reference = now or timezone.now()
    today = timezone.localdate()
    # A rule whose orientation type was deactivated stops generating (existing slots
    # are handled by the bookable() type-active filter, not deleted). An Any
    # orientation open row has no type; _owner_accepting reads its guild instead.
    rules = (
        OrientationAvailability.objects.filter(is_active=True)
        .filter(Q(orientation_type__isnull=True) | Q(orientation_type__is_active=True))
        .select_related("guild", "orientation_type", "orientation_type__equipment")
    )
    if guild is not None:
        rules = rules.filter(guild=guild)
    if equipment is not None:
        rules = rules.filter(orientation_type__equipment=equipment)
    orientors: dict[tuple[str, int], set[int]] = {}
    days_off_by_orienter = _days_off_by_orienter(today=today, window_weeks=window_weeks)
    eligible = [
        (
            rule,
            _horizon_spans(
                rule,
                today=today,
                window_weeks=window_weeks,
                days_off=days_off_by_orienter[rule.orienter_id] if rule.orienter_id is not None else (),
            ),
        )
        for rule in rules
        if _rule_generates(rule, orientors=orientors)
    ]
    detached = _detached_times(guild=guild, equipment=equipment)
    for rule, spans in eligible:
        if rule.is_open:
            _retire_off_grid_windows(rule, spans)
        else:
            _retire_off_grid(rule, spans, detached=detached)
    occupied_by_equipment: dict[int, list[tuple[int | None, datetime, datetime]]] = {}
    created = 0
    for rule, spans in eligible:
        if rule.is_open:
            created += _materialize_windows(rule, spans, reference=reference)
            continue
        occupied: list[tuple[int | None, datetime, datetime]] | None = None
        orientation_type = cast("OrientationType", rule.orientation_type)
        equipment_id = orientation_type.equipment_id
        if equipment_id is not None:
            if equipment_id not in occupied_by_equipment:
                occupied_by_equipment[equipment_id] = _occupied_spans(
                    cast("Equipment", orientation_type.equipment), reference=reference
                )
            occupied = occupied_by_equipment[equipment_id]
        created += _materialize(rule, spans, reference=reference, occupied=occupied)
    return created


def _future_generated(rule: OrientationAvailability) -> Any:
    """The rule's uncancelled GENERATED slots that have not started yet — the only slots retirement may touch.

    A manager-cancelled slot stays cancelled: it is neither deleted nor re-seated,
    and generation finds it on the grid and leaves it alone.
    """
    from membership.models import OrientationSlot

    return rule.slots.filter(starts_at__gte=timezone.now(), source=OrientationSlot.Source.GENERATED, is_cancelled=False)


def _retire_candidates(rule: OrientationAvailability) -> Any:
    """The retirement candidates with both counts retirement decides on, in one query."""
    return _future_generated(rule).with_seat_holding_count().with_booking_history_count()


def _retire_slots(slots: Any) -> tuple[int, int]:
    """Retire the open slots in ``slots``; cap and keep the ones holding a seat.

    ``slots`` carry ``seat_holding_count`` and ``booking_history_count``. An open
    slot with no booking rows at all is deleted; an open slot with booking history
    (a declined, cancelled, or refunded booking) is cancelled instead, because
    ``OrientationBooking.slot`` cascades and deleting it would erase that history.
    Both count as removed for the member-facing message. A kept slot is capped to
    its taken seats so the ``availability`` SET_NULL door (or a paused rule) can
    never let a 1 of 4 booked slot take three more bookings.

    Returns:
        ``(open_slots_removed, kept_with_bookings)``.
    """
    removed = kept = 0
    for slot in slots:
        if slot.seat_holding_count:
            kept += 1
            if slot.seats != slot.seat_holding_count:
                slot.seats = slot.seat_holding_count
                slot.save(update_fields=["seats"])
        elif slot.booking_history_count:
            # Cancelled AND detached from the rule: the row keeps its history, and the
            # time regenerates fresh when the rule is live again instead of staying a
            # permanent hole at its (rule, start) key.
            slot.mark_retired(reason=_RETIRED_SLOT_REASON)
            removed += 1
        else:
            slot.delete()
            removed += 1
    return removed, kept


def _reseat(slots: Any, *, seats: int) -> None:
    """Follow a seat count onto ``slots`` (annotated with ``seat_holding_count``): never below the seats taken."""
    for slot in slots:
        wanted = max(seats, slot.seat_holding_count)
        if slot.seats != wanted:
            slot.seats = wanted
            slot.save(update_fields=["seats"])


def reseat_slots(rule: OrientationAvailability) -> None:
    """Apply a seats-only edit to the rule's future open generated slots without a re-grid.

    Open slots take the rule's new count; booked ones take ``max(new, taken)`` so a
    raise reaches already-booked days and a lower never drops below what is held. An
    open row has no seats to follow, so it is left alone.
    """
    if rule.is_open:
        return
    _reseat(_future_generated(rule).with_seat_holding_count(), seats=rule.seats)


def retire_open_slots(rule: OrientationAvailability) -> tuple[int, int]:
    """Retire a rule's future open generated slots WITHOUT deleting the rule.

    Future uncancelled GENERATED slots holding no seat-holding booking are removed
    (deleted, or cancelled when they carry booking history); slots someone already
    booked survive, capped to their taken seats. Past, cancelled, and MANUAL slots
    are never touched. Used by delete (via :func:`retire_rule`), by a pause (Active
    toggled off), by a re-grid (slot length or break changed) and when the orientor stops
    running these orientations (:func:`retire_orienter`, :func:`retire_stale_orientor_hours`),
    which leaves ``is_active`` alone so the row comes back as it was.

    The keep/remove guard runs at ``bookings.seat_holding()`` scope — an
    ``active()``-only test would cascade a live paid ``PENDING_PAYMENT`` hold away
    with the slot, eating a checkout mid-payment.

    An open row retires its future windows the same way (:func:`_retire_windows`): a
    window nobody booked into is deleted, one with a booked segment is cancelled and
    detached, and the counts read the same for the success message.

    Returns:
        ``(open_slots_removed, kept_with_bookings)`` for the success message.
    """
    if rule.is_open:
        return _retire_windows(_future_generated_windows(rule))
    return _retire_slots(_retire_candidates(rule))


def retire_rule(rule: OrientationAvailability) -> tuple[int, int]:
    """Delete a recurring rule AND its future open generated slots — the honest delete path.

    Only for hours someone deletes (My Hours, the shared hours editors); an orientor who
    leaves keeps their rows (#1857).

    :func:`retire_open_slots` then ``rule.delete()``: kept booked slots survive
    (keeping their ``orienter``; ``availability`` goes SET_NULL) to be handled
    individually via the Upcoming Slots card. Replaces the old silent slot-stranding.

    Returns:
        ``(open_slots_removed, kept_with_bookings)`` for the success message.
    """
    removed, kept = retire_open_slots(rule)
    rule.delete()
    return removed, kept


def retire_orienter(guild: Guild, member: Member) -> tuple[int, int]:
    """Remove the open times of ``member``'s personal rules in ``guild`` (they left its leadership).

    Runs :func:`retire_open_slots` over each of their rules in this guild only, so the hours
    rows stay, offering nothing, for :func:`resume_orienter` to bring back (#1857). Other
    guilds' rules are untouched. Their booked future slots stay theirs (the ex-staffer may still
    honor them, or a lead cancels each from the Upcoming Slots card).

    Returns:
        ``(open_slots_removed, booked_future_slots_remaining)`` — the second number
        feeds the staff-remove flash message.
    """
    from membership.models import OrientationAvailability, OrientationBooking, OrientationSlot

    removed = 0
    for rule in OrientationAvailability.objects.filter(guild=guild, orienter=member):
        rule_removed, _kept = retire_open_slots(rule)
        removed += rule_removed
    booked_remaining = (
        OrientationSlot.objects.filter(
            guild=guild,
            orienter=member,
            is_cancelled=False,
            starts_at__gte=timezone.now(),
            bookings__status__in=[OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED],
        )
        .distinct()
        .count()
    )
    return removed, booked_remaining


def resume_orienter(guild: Guild, member: Member) -> None:
    """Offer ``member``'s kept hours again now that they are back on ``guild``'s staff (#1857).

    The way back from :func:`retire_orienter`: generates the guild when they have active hours
    in it, and each of the guild's tools they have active hours on (its staff run those too).
    Paused rows stay paused. Someone who is not an Active member is still not an orientor, so
    nothing is generated for them.
    """
    from membership.models import Equipment, OrientationAvailability

    if OrientationAvailability.objects.filter(guild=guild, orienter=member, is_active=True).exists():
        generate_slots(guild=guild)
    tools = Equipment.objects.filter(
        guild=guild, owned_orientation_types__rules__orienter=member, owned_orientation_types__rules__is_active=True
    )
    for equipment in tools.distinct():
        generate_slots(equipment=equipment)


def resume_equipment_orienter(equipment: Equipment, member: Member) -> None:
    """Offer ``member``'s kept hours on ``equipment`` again (#1857), the equipment twin of :func:`resume_orienter`."""
    from membership.models import OrientationAvailability

    if OrientationAvailability.objects.for_equipment(equipment).filter(orienter=member, is_active=True).exists():
        generate_slots(equipment=equipment)


def retire_equipment_orienter(equipment: Equipment, member: Member) -> tuple[int, int]:
    """Remove the open times of ``member``'s personal rules on ``equipment`` (they no longer manage it).

    The equipment twin of :func:`retire_orienter`: runs :func:`retire_open_slots` over each
    of their rules on this tool only, keeping the rows. Their booked future slots stay theirs (the
    former manager may still honor them, or a manager cancels each from the
    Upcoming Slots card).

    Returns:
        ``(open_slots_removed, booked_future_slots_remaining)`` — the second number
        feeds the staff-remove flash message.
    """
    from membership.models import OrientationAvailability, OrientationBooking, OrientationSlot

    removed = 0
    for rule in OrientationAvailability.objects.for_equipment(equipment).filter(orienter=member):
        rule_removed, _kept = retire_open_slots(rule)
        removed += rule_removed
    booked_remaining = (
        OrientationSlot.objects.filter(
            orientation_type__equipment=equipment,
            orienter=member,
            is_cancelled=False,
            starts_at__gte=timezone.now(),
            bookings__status__in=[OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED],
        )
        .distinct()
        .count()
    )
    return removed, booked_remaining


@dataclass(frozen=True)
class StaleOrientorSweep:
    """What :func:`retire_stale_orientor_hours` retired (#1129)."""

    #: Recurring hours rows whose open times were removed on this run. The rows stay (#1857), so one
    #: already emptied on an earlier run is not counted again.
    rules: int
    #: Open future times (generated or posted slots, open windows) removed.
    times: int
    #: Future times kept because they hold a live request, checkout or confirmed booking.
    kept: int


def retire_stale_orientor_hours(*, member: Member | None = None) -> StaleOrientorSweep:
    """Remove every open future time whose orientor no longer runs its owner's orientations, keeping their hours rows.

    Stale means outside the one predicate (:func:`_orientor_ids_for`): no longer an Active
    member, or no longer the guild's lead or staff (the tool's Orientors, for equipment). It
    catches every way someone stops: a lead replaced or cleared and not kept on as staff
    (the nightly job; ``bookable`` hides those times at once), a membership lapsing or
    suspended (after the status change commits), a staff row removed in Django admin. Each stale row goes through
    :func:`retire_open_slots`: its open times go and the row stays, so generation offers it again
    once its orientor is back (#1857). A stale posted time
    (MANUAL), an orphaned generated time (its row deleted while it held a booking that has
    since ended) or a one off window no row owns goes through the same retirement as a rule's
    own times: deleted when untouched, cancelled when it carries booking history, kept
    (capped to the seats taken) when it holds a live booking, so a lead can still move or
    cancel it. A booking's own times (CUSTOM, FROM_BLOCK) are never touched, and no booking
    or payment row is deleted.

    Args:
        member: Sweep only this person's hours (their status change); None
            sweeps everyone, as the daily job does.

    Returns:
        The counts, for the job's log line.
    """
    from membership.models import OrientationAvailability, OrientationAvailabilityBlock, OrientationSlot

    now = timezone.now()
    rules = OrientationAvailability.objects.filter(orienter__isnull=False).select_related(
        "guild", "orientation_type__equipment"
    )
    slots = (
        OrientationSlot.objects.filter(orienter__isnull=False, is_cancelled=False, starts_at__gte=now)
        # A posted time, or a generated one left behind with no row (its rule deleted while it
        # held a booking that has since ended): neither has a rule whose retirement covers it.
        .filter(
            Q(source=OrientationSlot.Source.MANUAL)
            | Q(source=OrientationSlot.Source.GENERATED, availability__isnull=True)
        )
        .select_related("guild", "orientation_type__equipment")
        .with_seat_holding_count()
        .with_booking_history_count()
    )
    windows = OrientationAvailabilityBlock.objects.filter(
        availability__isnull=True, is_cancelled=False, starts_at__gte=now
    ).select_related("guild")
    if member is not None:
        rules = rules.filter(orienter=member)
        slots = slots.filter(orienter=member)
        windows = windows.filter(orienter=member)
    orientors: dict[tuple[str, int], set[int]] = {}
    rules_emptied = removed = kept = 0
    with transaction.atomic():
        stale_slots = [slot for slot in slots if slot.orienter_id not in _orientor_ids_for(slot, orientors)]
        for rule in rules:
            if _orientor_is_current(rule, orientors):
                continue
            rule_removed, rule_kept = retire_open_slots(rule)
            if rule_removed:
                rules_emptied += 1
            removed += rule_removed
            kept += rule_kept
        slots_removed, slots_kept = _retire_slots(stale_slots)
        windows_removed, windows_kept = _retire_windows(
            [window for window in windows if window.orienter_id not in _orientor_ids_for(window, orientors)]
        )
    return StaleOrientorSweep(
        rules=rules_emptied, times=removed + slots_removed + windows_removed, kept=kept + slots_kept + windows_kept
    )


def member_joined_guild(guild: Guild, member: Member) -> None:
    """Fan out when a member joins a guild: lead notification + activity (no email).

    A plain :func:`emit` handles both: the ``GUILD_JOINED`` activity row and the
    lead-only in-app ``guild_joined`` notification (resolver ``guild_lead`` —
    preserving the lead-only audience). ``guild_joined`` declares no email channel
    (``core/triggers.py``: ``no_email=True``), so no email is sent — the old
    guild welcome email was removed with its dead "Join This Guild" trigger.
    """
    emit(
        "guild_joined",
        actor=member.user,
        target=guild,
        context={"guild": guild},
        title="New follower",
        body=f"{member.staff_label} now follows {guild.name}.",
        url=reverse("hub_guild_detail", args=[guild.slug]),
        period=f"guild:{guild.pk}:join:{member.pk}",
    )


def _guild_welcome_context(guild: Guild, greeting_name: str, body: str) -> dict[str, Any]:
    """Build the render context for the guild welcome email shell.

    The editable ``body`` is the lead's note (or the standard default). The rest of the
    email is personalized per guild so it reads cleanly in every state:

    - ``leadership``: the guild's lead plus staff, deduped (``Guild.leadership_members``),
      so the member meets who runs the guild. Empty list ⇒ the section is omitted.
    - ``studio_hours``: the guild's standing open-studio blocks (may be empty ⇒ omitted).
    - ``classes_url``: absolute link to this guild's public class catalog.
    - ``orientations_open``: True only when the guild has an orientation-settings row that is
      currently accepting bookings, so the "Book an orientation" line appears only when it works.

    ``help_url`` points at the member-facing guilds guide (the lead-authoring "your guild page"
    article is a different, guild_lead-audience page).
    """
    from membership.models import GuildOrientationSettings

    settings_obj = GuildOrientationSettings.objects.filter(guild=guild).first()
    orientations_open = settings_obj is not None and settings_obj.is_accepting
    return {
        "guild": guild,
        "greeting_name": greeting_name,
        "body": body,
        "guild_url": _absolute_url(reverse("hub_guild_detail", args=[guild.slug])),
        "banner_url": _absolute_url(guild.banner_image.url) if guild.banner_image else "",
        "help_url": _absolute_url(reverse("hub_help_article", args=["guilds", "guilds-and-guild-pages"])),
        "leadership": guild.leadership_members(),
        "studio_hours": guild.studio_hours_display(),
        "classes_url": _absolute_url(guild.classes_link().url),
        "orientations_open": orientations_open,
    }


def send_guild_welcome(guild: Guild, member: Member) -> None:
    """Send a member the guild's welcome email once, on a deliberate join (idempotent).

    Fired ONLY on a deliberate join: the hero "Join This Guild" button with the welcome
    box checked, or the Discord ``/join-guild`` command. It is deliberately NOT called
    from :meth:`Member.subscribe_to_guild` / :func:`member_joined_guild`, so the
    first-login interest picker and the Settings notification toggle subscribe silently.

    Transactional, addressed with an explicit ``email_to`` (bypasses preferences — the
    member just asked to join). Deduped once per (member, guild) forever via the ``period``
    key, so a leave-then-rejoin months later never re-welcomes. Gated first on the
    site-wide ``SiteConfiguration.guild_welcome_email_enabled`` switch (off → nothing
    sends, from any caller; per-guild settings persist and take effect again when it is
    turned back on), then on the guild's ``welcome_email_enabled``; a guild with no
    settings row sends nothing.
    """
    from core.models import SiteConfiguration

    if not SiteConfiguration.load().guild_welcome_email_enabled:
        return
    from membership.models import GuildOrientationSettings

    settings_obj = GuildOrientationSettings.objects.filter(guild=guild).first()
    if settings_obj is None or not settings_obj.welcome_email_ready:
        return
    emit_with_email_shell(
        "guild_welcome",
        target=guild,
        context={"member": None},  # resolver finds nobody → email-only, no in-app/push dup
        subject=settings_obj.welcome_email_subject_resolved,
        text_template="membership/emails/guild_welcome.txt",
        html_template="membership/emails/guild_welcome.html",
        template_context=_guild_welcome_context(guild, member.greeting_name, settings_obj.welcome_email_body_resolved),
        email_to=member.primary_email,
        email_trigger_kind="guild_welcome",
        period=f"guild:{guild.pk}:welcome:{member.pk}",
    )


def send_guild_welcome_test(guild: Guild, member: Member) -> None:
    """Send the guild's welcome email to a lead's own inbox as a proof (always sends).

    Powers the "Send test to me" button on the Welcome Email editor tab. Unlike the
    member-facing send it ignores the enabled gate (a lead may proof a draft before turning
    it on) and uses a per-instant idempotency bucket so repeated proofs all go out.
    """
    from membership.models import GuildOrientationSettings

    settings_obj, _created = GuildOrientationSettings.objects.get_or_create(guild=guild)
    stamp = timezone.now().strftime("%Y%m%d%H%M%S%f")
    emit_with_email_shell(
        "guild_welcome",
        target=guild,
        context={"member": None},
        subject=settings_obj.welcome_email_subject_resolved,
        text_template="membership/emails/guild_welcome.txt",
        html_template="membership/emails/guild_welcome.html",
        template_context=_guild_welcome_context(guild, member.greeting_name, settings_obj.welcome_email_body_resolved),
        email_to=member.primary_email,
        email_trigger_kind="guild_welcome",
        period=f"guild:{guild.pk}:welcome:test:{member.pk}:{stamp}",
    )


# ── People going (#1473) ──
# The guild page's Orientations tab lists times people already booked, with seats left, first and
# says how many are going; its Overview card points at the soonest of them. A count only, never who.


def mark_going(slots: Collection[OrientationSlot], *, show_going: bool) -> None:
    """Set each slot's ``going``: its requested + confirmed bookings, or 0.

    0 while the guild's ``show_going`` is off and on a full time. A checkout in progress
    (``PENDING_PAYMENT``) holds a seat, so it counts toward full, but it is nobody going yet.
    Reads the ``with_active_booking_count()`` and ``with_seat_holding_count()`` annotations, so
    a page of slots costs no query per row.

    Args:
        slots: Slots loaded with both annotations.
        show_going: The guild's :attr:`GuildOrientationSettings.show_going`.
    """
    for slot in slots:
        slot.going = slot.active_booking_count if show_going and not slot.is_full else 0


def going_first(slots: Collection[OrientationSlot]) -> list[OrientationSlot]:
    """``slots`` with the times people are going to first, soonest first, then the rest in date order."""
    return sorted(slots, key=lambda slot: (slot.going == 0, slot.starts_at))


def soonest_going(slots: Collection[OrientationSlot]) -> OrientationSlot | None:
    """The soonest slot people are going to among ``slots`` (marked by :func:`mark_going`), or None."""
    return min((slot for slot in slots if slot.going), key=lambda slot: slot.starts_at, default=None)
