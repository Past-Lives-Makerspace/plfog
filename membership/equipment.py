"""Equipment reservation service — reserve, cancel notifications, the ``.ics`` builder.

Mirrors :mod:`membership.orientations`: fat-model guards live on the models
(:meth:`Equipment.ensure_reservable`, :meth:`EquipmentReservation.cancel`); this
module owns the transaction + lock choreography and the notification fan-out.
Every event goes through the spine (``emit()`` + seeded copy); the emit context
supplies every placeholder the copy uses. Equipment that needs approval (#748) makes
a request instead: the member hears it is in, the managers hear it needs them, and
the decision sends the confirmation or the decline.

Priced equipment (#749) copies the paid orientation flow by name: the reservation is held
``PENDING_PAYMENT`` under the equipment lock, Stripe Checkout opens, and money in hand
(the webhook, the return page, Pay now or the sweep) finalizes it exactly once into the
confirmed or awaiting approval row an unpriced booking would have been. Every decline and
cancel of a paid row refunds it in full (:func:`refund_if_paid`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import icalendar
from django.conf import settings
from django.core import signing
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from hours.follow import lock_person
from membership.space_open import CLOSED, SpaceUse

if TYPE_CHECKING:
    from datetime import datetime

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from billing.credit_spend import CreditSpend
    from billing.models import Credit, LateCancellationFee
    from membership.models import (
        Equipment,
        EquipmentReservation,
        EquipmentReservationMessage,
        Member,
    )

logger = logging.getLogger(__name__)

#: The Checkout ``metadata.kind`` the webhook handlers filter on (#749).
CHECKOUT_KIND = "equipment_reservation"
_CHECKOUT_SALT = "equipment-reservation-checkout"
_CHECKOUT_MAX_AGE = 30 * 24 * 3600  # 30 days, like the orientation token: outlives any session by a wide margin
_CHECKOUT_SESSION_LIFETIME = timedelta(hours=1)  # Stripe expires_at; abandoned checkouts die server side


def _absolute_url(path: str) -> str:
    """Turn a relative hub path into an absolute URL using the member-site base."""
    base = settings.MEMBER_BASE_URL.rstrip("/")
    return f"{base}{path}"


def _time_display(value: datetime) -> str:
    """A local wall-clock time like "2:00 PM"."""
    local = timezone.localtime(value)
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{hour}:{local.minute:02d} {suffix}"


def when_display(reservation: EquipmentReservation) -> str:
    """The reservation's span in member words, local time: "Saturday, September 12, 2:00 PM to 4:00 PM".

    A season reservation (#1095) reads its days instead: "The season, March 1 to December 15".
    """
    if reservation.is_season:
        from membership.models import season_dates_label

        return f"The season, {season_dates_label(*reservation.season_days(), long=True)}"
    local_start = timezone.localtime(reservation.starts_at)
    return f"{local_start:%A, %B} {local_start.day}, {_time_display(reservation.starts_at)} to {_time_display(reservation.ends_at)}"


def build_ics(reservation: EquipmentReservation, *, method: str, status: str) -> bytes:
    """Build a single-VEVENT iCalendar invite for an equipment reservation.

    Args:
        reservation: The reservation to describe.
        method: iCalendar METHOD — "REQUEST" for create/update, "CANCEL" to retract.
        status: VEVENT STATUS — "CONFIRMED" or "CANCELLED".

    Returns:
        The serialized iCalendar bytes (suitable as an email attachment).
    """
    equipment = reservation.equipment
    cal = icalendar.Calendar()
    cal.add("prodid", "-//Past Lives Makerspace//Equipment//EN")
    cal.add("version", "2.0")
    cal.add("method", method)
    event = icalendar.Event()
    event.add("uid", f"equipment-reservation-{reservation.pk}@pastlives")
    event.add("summary", f"{equipment.name} reservation — Past Lives Makerspace")
    if reservation.is_season:
        # A season (#1095) is all day events from its first day through its last, and leaves the calendar free.
        first_day, last_day = reservation.season_days()
        event.add("dtstart", first_day)
        event.add("dtend", last_day + timedelta(days=1))
        event.add("transp", "TRANSPARENT")
    else:
        event.add("dtstart", reservation.starts_at)
        event.add("dtend", reservation.ends_at)
    event.add("dtstamp", timezone.now())
    event.add("status", status)
    if equipment.location_note:
        event.add("location", equipment.location_note)
    description = f"Your {equipment.name} reservation at Past Lives Makerspace."
    if reservation.purpose:
        description += f" {reservation.purpose}"
    event.add("description", description)
    cal.add_component(event)
    return cal.to_ical()


def _placeholder_context(reservation: EquipmentReservation) -> dict[str, str]:
    """The merge-field values shared by every equipment reservation event's copy."""
    from membership.late_cancel import booking_sentence, policy_for

    equipment = reservation.equipment
    return {
        "member_name": reservation.member.display_name,
        "equipment_name": equipment.name,
        "reservation_when": when_display(reservation),
        "equipment_url": _absolute_url(reverse("hub_equipment_detail", args=[equipment.slug])),
        # The late fee sentence while one applies, "" otherwise (#456). A manager of this
        # equipment never pays it (#633), so their copy never mentions it.
        "cancellation_policy": (
            "" if reservation.member.can_manage_equipment(equipment) else booking_sentence(policy_for(reservation))
        ),
    }


#: The refusal when an item started charging between the page's read and the booking lock (#749).
PRICE_CHANGED_MESSAGE = "The price for this time just changed. Please pick your time again."
#: The refusal when the member's credit here was spent or taken back between the page's read and the lock (#787).
CREDIT_CHANGED_MESSAGE = "Your credit here just changed. Please pick your time again."


def _locked_credit_balance(locked: Equipment, member: Member) -> int:
    """The member's credit minutes on ``locked``, read under its row lock; 0 on anything not hourly (#787)."""
    from billing.models import Credit

    if not locked.is_hourly:
        return 0
    return Credit.objects.balance_for(member, locked)


def _ensure_credit_unchanged(locked: Equipment, duration_minutes: int, balance: int, shown: int) -> None:
    """Refuse when the locked ``balance`` covers a different part of this booking than the page's ``shown`` credit (#787).

    Raises:
        EquipmentError: With :attr:`CREDIT_CHANGED_MESSAGE`.
    """
    from membership.models import EquipmentError

    if locked.credit_applied_minutes(duration_minutes, balance) != locked.credit_applied_minutes(
        duration_minutes, shown
    ):
        raise EquipmentError(CREDIT_CHANGED_MESSAGE)


def _spend_credit(reservation: EquipmentReservation) -> None:
    """Write the negative SPENT line for the credit ``reservation`` used, inside the caller's lock (#787)."""
    from billing.models import Credit

    if not reservation.credit_minutes:
        return
    Credit.objects.create(
        unit=Credit.Unit.HOURS,
        equipment_id=reservation.equipment_id,
        member_id=reservation.member_id,
        amount=-reservation.credit_minutes,
        kind=Credit.Kind.SPENT,
        reservation=reservation,
    )


@dataclass(frozen=True)
class BookingQuote:
    """How one booking is paid (#1490 part 7): machine hours on the item first, then dollar credit, then the card.

    ``hours_cents`` is what the hours credit is worth at the item's rate, ``spend`` the dollar credit
    against what the hours leave (:func:`billing.credit_spend.plan_spend`, never a card part Stripe
    would refuse), and the card pays ``spend.card_cents``.
    """

    full_cents: int
    hours_minutes: int
    hours_cents: int
    spend: CreditSpend

    @property
    def dollars_cents(self) -> int:
        """The dollar credit that comes off."""
        return self.spend.credit_cents

    @property
    def card_cents(self) -> int:
        """What the card pays."""
        return self.spend.card_cents

    @property
    def price_cents(self) -> int:
        """What the booking costs in money: dollars plus card, after the hours. Its ``amount_paid_cents`` once paid."""
        return self.spend.price_cents


def quote_booking(
    equipment: Equipment, duration_minutes: int, entered_cents: int | None, *, hours_balance: int, dollar_balance: int
) -> BookingQuote:
    """Price a booking of ``duration_minutes`` with these balances: hours credit, then dollar credit, then card (#1490 part 7).

    ``hours_balance`` is 0 when the member unticked their hours (or has none), ``dollar_balance`` 0
    when they unticked their dollars. Pure: the roads call it again on balances read under their locks.

    Raises:
        EquipmentError: From :meth:`Equipment.checkout_amount_cents`, for a donation amount it refuses.
    """
    from billing.credit_spend import plan_spend

    full = equipment.checkout_amount_cents(duration_minutes, entered_cents)
    rest = equipment.checkout_amount_cents(duration_minutes, entered_cents, credit_minutes=hours_balance)
    return BookingQuote(
        full_cents=full,
        hours_minutes=equipment.credit_applied_minutes(duration_minutes, hours_balance),
        hours_cents=full - rest,
        spend=plan_spend(rest, dollar_balance),
    )


def _locked_quote(
    locked: Equipment,
    member: Member,
    duration_minutes: int,
    entered_cents: int | None,
    *,
    use_hours: bool,
    credit_expected: int,
    use_dollars: bool,
    dollars_expected: int,
) -> BookingQuote:
    """The booking's quote on balances read under the Equipment lock, then the member's (#787, #1490 part 7).

    Refuses with :attr:`CREDIT_CHANGED_MESSAGE` when the hours or the dollars it would use differ
    from what the page showed, so the member never pays a price they were not shown. Unticked
    credit counts as none, on the page and here alike.

    Raises:
        EquipmentError: With :attr:`CREDIT_CHANGED_MESSAGE`, or the price's own refusal.
    """
    from billing.credit_spend import locked_dollar_balance
    from membership.models import EquipmentError

    hours = _locked_credit_balance(locked, member) if use_hours else 0
    _ensure_credit_unchanged(locked, duration_minutes, hours, credit_expected if use_hours else 0)
    dollars = locked_dollar_balance(member.pk) if use_dollars else 0
    quote = quote_booking(locked, duration_minutes, entered_cents, hours_balance=hours, dollar_balance=dollars)
    if quote.dollars_cents != (dollars_expected if use_dollars else 0):
        raise EquipmentError(CREDIT_CHANGED_MESSAGE)
    return quote


def _lock_member_first(member: Member, *, use_dollars: bool) -> None:
    """Take the member's person lock before the Equipment row, for a booking that will read their dollar credit.

    :func:`_locked_quote` locks the member's row under the Equipment's. An orientation booking takes
    the member, then the equipment it uses (``membership.orientations._lock_people``, #1856), so one
    member doing both at once would otherwise wait on themselves crosswise. Without dollar credit
    the member's row is never locked here.
    """
    if use_dollars:
        lock_person(member.pk)


def _ends_at(locked: Equipment, starts_at: datetime, duration_minutes: int) -> datetime:
    """Where a booking that passed ``ensure_reservable`` ends: the season's own end on a season item (#1095).

    A season spans a clock change, and wall clock addition on a zoned start would land an hour off it.
    """
    if locked.has_season:
        return locked.season_span()[1]
    return starts_at + timedelta(minutes=duration_minutes)


def reserve(
    equipment: Equipment,
    member: Member,
    starts_at: datetime,
    duration_minutes: int,
    *,
    purpose: str = "",
    donation_cents: int | None = None,
    credit_expected: int = 0,
    use_hours: bool = True,
    use_dollars: bool = False,
    dollars_expected: int = 0,
    space: SpaceUse = CLOSED,
) -> EquipmentReservation:
    """Make a reservation, safely under concurrency: instant, or a request when the equipment needs approval.

    A room's Location is locked first of all (#1952), before the member and the item, as every save
    that takes a Location does. Everything re-validates INSIDE ``transaction.atomic()`` with
    ``select_for_update`` on the Equipment row — the same lock object every competing booking takes — so
    two members can never hold overlapping time. On instant equipment the row is
    CONFIRMED, the member gets the confirmation (with a calendar invite) and the
    managers get the awareness ping. On equipment that needs approval (#748) the row
    is PENDING_APPROVAL, holding its time; the member gets the "request in" email and
    the managers the "needs approval" one in place of the ping. A manager of the equipment
    never waits on their own approval: their booking confirms at once, the same test
    (:meth:`Member.can_manage_equipment`) that exempts them from the late fee.

    This is the free road only (#749). The price is re-run under the lock on the locked row:
    anything that would now charge (an hourly item, or a donation above $0) is refused, and a
    donation based item re-checks the member's ``donation_cents`` against its current rules, so
    a switch to a price or a minimum raised between the caller's read and this lock can never
    book for free. An hourly booking the member's credit covers in full is free (#787): the
    balance is read under the same lock, the booking stores the minutes it used, and the
    negative SPENT line is written in the same transaction, so two tabs spend it once.
    ``credit_expected`` is the credit balance the member's page showed: when the balance under
    the lock would apply a different number of minutes to this booking (another tab spent it,
    or a manager gave more since), the price the page showed is wrong, so it is refused.

    Dollar credit (#1490 part 7) covers what the hours leave when ``use_dollars``: a booking it
    covers in full is free here too, stores ``credit_cents`` and ``amount_paid_cents``, and its
    SPENT lines are written under the member's row lock, first taken before the equipment's
    (:func:`_lock_member_first`).
    ``dollars_expected`` is the dollar credit the page showed coming off.

    Raises:
        EquipmentError: Propagated from :meth:`Equipment.ensure_reservable` with the
            member-facing message when any check fails (including a lost race), the donation
            rule's own message (a minimum raised meanwhile), :attr:`CREDIT_CHANGED_MESSAGE` when
            the credit that covered it was spent meanwhile, or :attr:`PRICE_CHANGED_MESSAGE`
            when the item now charges.
    """
    from billing.credit_spend import spend_member_credit
    from membership.models import Equipment, EquipmentError, EquipmentReservation

    with transaction.atomic():
        equipment.lock_room()
        _lock_member_first(member, use_dollars=use_dollars)
        locked = Equipment.objects.select_for_update().get(pk=equipment.pk)
        # A donation item read as free sent no amount: the member never saw the amount box.
        if locked.is_donation and donation_cents is None:
            raise EquipmentError(PRICE_CHANGED_MESSAGE)
        quote = _locked_quote(
            locked,
            member,
            duration_minutes,
            donation_cents if locked.is_donation else None,
            use_hours=use_hours,
            credit_expected=credit_expected,
            use_dollars=use_dollars,
            dollars_expected=dollars_expected,
        )
        if quote.card_cents != 0:
            raise EquipmentError(PRICE_CHANGED_MESSAGE)
        locked.ensure_reservable(member, starts_at, duration_minutes)
        reservation = EquipmentReservation.objects.create(
            equipment=locked,
            member=member,
            starts_at=starts_at,
            ends_at=_ends_at(locked, starts_at, duration_minutes),
            purpose=purpose.strip(),
            space_open=space.open,
            space_note=space.note.strip(),
            status=(
                EquipmentReservation.Status.PENDING_APPROVAL
                if locked.requires_approval and not member.can_manage_equipment(locked)
                else EquipmentReservation.Status.CONFIRMED
            ),
            credit_minutes=quote.hours_minutes,
            credit_cents=quote.dollars_cents,
            amount_paid_cents=quote.dollars_cents,
            # ensure_reservable passed the season road (#1095): only the whole season gets this far.
            is_season=locked.has_season,
        )
        _spend_credit(reservation)
        spend_member_credit(reservation, member.pk, quote.dollars_cents)
    _log_made(reservation)
    if reservation.is_awaiting_approval:
        _notify_requested(reservation)
        _notify_needs_approval(reservation)
        return reservation
    _notify_confirmed(reservation)
    _notify_managers(reservation)
    return reservation


#: A block's reason is a short label on the day timeline ("Held · reason"), not a note (#657).
BLOCK_REASON_MAX_LENGTH = 80


def block_time(
    equipment: Equipment,
    actor: Member,
    starts_at: datetime,
    ends_at: datetime,
    *,
    reason: str,
    space: SpaceUse = CLOSED,
) -> EquipmentReservation:
    """Hold [starts_at, ends_at) on ``equipment`` for a manager, safely under concurrency (#657).

    Takes the same ``select_for_update`` lock on the Equipment row as :func:`reserve`, so a
    member booking and a manager block can never both win one interval. A block is an
    :class:`EquipmentReservation` of kind BLOCK held by ``actor``, with ``reason`` as its
    purpose. It sends nothing: no confirmation, no manager ping, no Discord post.

    Raises:
        EquipmentError: When the reason is blank or too long, or from
            :meth:`Equipment.ensure_blockable` when the span may not be held.
    """
    from membership.models import Equipment, EquipmentError, EquipmentReservation

    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise EquipmentError("Please give a reason members will see on the schedule.")
    if len(cleaned_reason) > BLOCK_REASON_MAX_LENGTH:
        raise EquipmentError(f"Keep the reason to {BLOCK_REASON_MAX_LENGTH} characters.")
    with transaction.atomic():
        equipment.lock_room()
        locked = Equipment.objects.select_for_update().get(pk=equipment.pk)
        locked.ensure_blockable(actor, starts_at, ends_at)
        return EquipmentReservation.objects.create(
            equipment=locked,
            member=actor,
            kind=EquipmentReservation.Kind.BLOCK,
            starts_at=starts_at,
            ends_at=ends_at,
            purpose=cleaned_reason,
            status=EquipmentReservation.Status.CONFIRMED,
            space_open=space.open,
            space_note=space.note.strip(),
        )


def _log_made(reservation: EquipmentReservation) -> None:
    """The Activity Feed row for a reservation just made (#1330): requested when it awaits approval, else confirmed.

    Called once the booking is real: at once for a free one, and for a paid one only when the
    money lands (:func:`finalize_paid_reservation`), never while it awaits payment.
    """
    from core.models import SiteActivity

    kind = (
        SiteActivity.Kind.RESERVATION_REQUESTED
        if reservation.is_awaiting_approval
        else SiteActivity.Kind.RESERVATION_CONFIRMED
    )
    reservation.log_activity(kind, actor=reservation.member.user)


def log_finished_reservations(*, now: datetime | None = None) -> int:
    """Log "Reservation happened" once for each confirmed reservation whose end has passed; return how many (#1330).

    The orientation sweep's twin (:func:`membership.orientations.auto_complete`), but it only
    logs: the row posts to the activity log. A manager's block, a cancelled, declined or unpaid
    reservation never happened.

    The floor is the reservation's own "Reservation confirmed" row: only a reservation the
    activity log saw confirmed is swept, so nothing that was confirmed before the log shipped is
    backfilled, and a sweep that missed hours (an outage) catches up on every one it missed.
    Once per reservation ever, enforced by the database (:func:`_log_happened_once`).
    """
    from django.contrib.contenttypes.models import ContentType

    from core.models import SiteActivity
    from membership.models import EquipmentReservation

    cutoff = now or timezone.now()
    reservation_ct = ContentType.objects.get_for_model(EquipmentReservation)
    rows = SiteActivity.objects.filter(target_ct=reservation_ct)
    confirmed = rows.filter(kind=SiteActivity.Kind.RESERVATION_CONFIRMED).values("target_id")
    happened = rows.filter(kind=SiteActivity.Kind.RESERVATION_HAPPENED).values("target_id")
    finished = (
        EquipmentReservation.objects.filter(
            kind=EquipmentReservation.Kind.RESERVATION,
            status=EquipmentReservation.Status.CONFIRMED,
            ends_at__lte=cutoff,
            pk__in=confirmed,
        )
        .exclude(pk__in=happened)
        .select_related("member", "equipment")
    )
    return sum(_log_happened_once(reservation) for reservation in finished)


def _log_happened_once(reservation: EquipmentReservation) -> bool:
    """Write ``reservation``'s "Reservation happened" row; ``False`` when one already exists.

    The row's unique constraint (``uq_siteact_res_happened``) decides, inside a savepoint, so a
    second sweep running at the same moment (Run now beside the tick) writes, and posts, nothing.
    """
    from django.db import IntegrityError

    from core.models import SiteActivity

    try:
        with transaction.atomic():
            reservation.log_activity(SiteActivity.Kind.RESERVATION_HAPPENED, actor=None)
    except IntegrityError:
        return False
    return True


def _notify_confirmed(reservation: EquipmentReservation, *, approved_by: Member | None = None) -> None:
    """Tell the member their reservation is set — forced email with the ``.ics`` attached.

    ``approved_by`` is the manager who approved a request (#748): the email then opens with
    "{manager} approved your reservation." An instant booking passes none, and its
    ``approval_line`` is "", so its email is word for word what it always was.
    """
    from core.events.emit import emit
    from core.events.registry import Channel

    member = reservation.member
    ics = ("reservation.ics", build_ics(reservation, method="REQUEST", status="CONFIRMED"), "text/calendar")
    # The trailing space joins the sentence to "Your reservation is set." in the copy.
    approval_line = f"{approved_by.display_name} approved your reservation. " if approved_by is not None else ""
    emit(
        "equipment.reservation_confirmed",
        actor=approved_by.user if approved_by is not None else member.user,
        target=reservation,
        context={"user": member.user, "approval_line": approval_line, **_placeholder_context(reservation)},
        url=reverse("hub_equipment_detail", args=[reservation.equipment.slug]),
        attachments={Channel.EMAIL: [ics]},
        period=f"reservation:{reservation.pk}:confirmed",
    )


def _notify_managers(reservation: EquipmentReservation, *, broadcast_only: bool = False) -> None:
    """Awareness ping to the equipment's managers — no approval exists, so email defaults off.

    Also the #reservations Discord broadcast: the event is pinned to the Site
    Settings ``discord_reservations_webhook_url`` (blank = silent no-op, never the
    central notify webhook). The context deliberately carries NO ``guild`` key —
    that is what keeps ``emit``'s guild dual-route dark, so a guild-owned tool's
    booking still posts to #reservations only, never the guild's own channel.

    ``broadcast_only`` is the approval of a request (#748): the booking feed hears it once the
    row is confirmed, but the managers are not pinged, since one of them just approved it.
    An empty ``recipient_user_ids`` empties the bell, push and email fan-out and leaves the
    Discord broadcast alone.
    """
    from core.events.emit import emit

    placeholders = _placeholder_context(reservation)
    emit(
        "equipment.reservation_made",
        actor=reservation.member.user,
        target=reservation,
        context={"equipment": reservation.equipment, **placeholders},
        # ABSOLUTE url, not reverse(): in copy mode this becomes the Discord embed's
        # url, and Discord rejects relative embed URLs with a silent-looking 400
        # (post_embed logs and returns False) — the channel would never hear a thing.
        url=placeholders["equipment_url"],
        period=f"reservation:{reservation.pk}:made",
        recipient_user_ids=set() if broadcast_only else None,
    )


def _manage_reservations_url(reservation: EquipmentReservation) -> str:
    """The absolute link to the equipment's Manage > Reservations tab, where a request is decided."""
    path = reverse("hub_equipment_manage", args=[reservation.equipment.slug])
    return _absolute_url(f"{path}?tab=reservations")


def _purpose_line(purpose: str) -> str:
    """The managers' email sentence naming the purpose, "" when none was given.

    Ends in a space so it runs into the next sentence, and never doubles a full stop the
    member already typed.
    """
    cleaned = purpose.strip()
    if not cleaned:
        return ""
    return f"Purpose: {cleaned.rstrip('.!?')}. "


def _notify_requested(reservation: EquipmentReservation) -> None:
    """Tell the member their request is in and the time is held (#748). Forced email, no invite yet."""
    from core.events.emit import emit

    member = reservation.member
    emit(
        "equipment.reservation_requested",
        actor=member.user,
        target=reservation,
        context={"user": member.user, **_placeholder_context(reservation)},
        url=reverse("hub_equipment_detail", args=[reservation.equipment.slug]),
        period=f"reservation:{reservation.pk}:requested",
    )


def _notify_needs_approval(reservation: EquipmentReservation) -> None:
    """Ask the equipment's managers to approve or decline a request (#748).

    The same audience as the awareness ping (``EQUIPMENT_MANAGERS``, as narrowed by #746),
    which it replaces for a request. No Discord: a request is not booked yet, so it is not
    news for the #reservations channel until it is approved (:func:`notify_approved`). The
    button opens Manage > Reservations.
    """
    from core.events.emit import emit

    placeholders = _placeholder_context(reservation)
    manage_url = _manage_reservations_url(reservation)
    emit(
        "equipment.reservation_needs_approval",
        actor=reservation.member.user,
        target=reservation,
        context={
            "equipment": reservation.equipment,
            "purpose_line": _purpose_line(reservation.purpose),
            "manage_url": manage_url,
            **placeholders,
            # Only managers hear this one, so it names the member as staff see them.
            "member_name": reservation.member.staff_label,
        },
        url=manage_url,
        period=f"reservation:{reservation.pk}:needs_approval",
    )


def notify_approved(reservation: EquipmentReservation, manager: Member) -> None:
    """A manager approved a request (#748): the member gets the confirmation, opening with who approved it.

    The #reservations booking feed hears it now, as it hears an instant booking, through the
    same ``equipment.reservation_made`` post; the managers get no ping. A request itself
    posts nothing there.
    """
    _notify_confirmed(reservation, approved_by=manager)
    _notify_managers(reservation, broadcast_only=True)


def notify_declined(reservation: EquipmentReservation, manager: Member) -> None:
    """Tell the member ``manager`` declined their request, with the reason and a way back to pick another time.

    A paid request's refund sentence (#749) rides ``refund_line``; "" for a free one.
    """
    from core.events.emit import emit

    member = reservation.member
    emit(
        "equipment.reservation_declined",
        actor=manager.user,
        target=reservation,
        context={
            "user": member.user,
            "manager_name": manager.display_name,
            "decline_reason": reservation.cancelled_reason,
            "refund_line": refund_line(reservation),
            **_placeholder_context(reservation),
        },
        url=reverse("hub_equipment_detail", args=[reservation.equipment.slug]),
        period=f"reservation:{reservation.pk}:declined",
    )


def notify_manager_cancelled(reservation: EquipmentReservation) -> None:
    """Tell the member a manager cancelled their reservation, carrying the required reason and any refund (#749)."""
    from core.events.emit import emit

    member = reservation.member
    actor = reservation.cancelled_by
    emit(
        "equipment.reservation_cancelled_by_manager",
        actor=actor.user if actor is not None else None,
        target=reservation,
        context={
            "user": member.user,
            "cancel_reason": reservation.cancelled_reason,
            "refund_line": refund_line(reservation),
            **_placeholder_context(reservation),
        },
        url=reverse("hub_equipment_detail", args=[reservation.equipment.slug]),
        period=f"reservation:{reservation.pk}:manager_cancelled",
    )


def notify_message_to_member(message: EquipmentReservationMessage) -> None:
    """A manager or an admin wrote on a reservation's thread: tell the member who booked.

    The button opens the Reservations page's Bookings tab with the thread open. The period is
    the message, so every message notifies once. The caller checks the member has an account.
    """
    from core.events.emit import emit

    reservation = message.reservation
    emit(
        "equipment.reservation_message_to_member",
        actor=message.author,
        target=reservation,
        context={
            "user": reservation.member.user,
            "author_name": message.author_name,
            "message_body": message.body,
            "reservation_url": _absolute_url(reservation.member_messages_url),
            **_placeholder_context(reservation),
        },
        url=reservation.member_messages_url,
        period=message.notice_period,
    )


def notify_message_to_managers(message: EquipmentReservationMessage, recipient_ids: set[int]) -> None:
    """The member wrote on their reservation's thread: tell ``recipient_ids`` (the managers minus the author).

    The event's ``equipment_managers`` resolver still runs from the context, then
    ``recipient_user_ids`` narrows it to exactly these people. The button opens the
    equipment's Manage > Reservations tab with the thread open.
    """
    from core.events.emit import emit

    reservation = message.reservation
    emit(
        "equipment.reservation_message_to_managers",
        actor=message.author,
        target=reservation,
        context={
            "equipment": reservation.equipment,
            "message_body": message.body,
            "reservation_url": _absolute_url(reservation.staff_messages_url),
            **_placeholder_context(reservation),
            # Only managers hear this one, so it names the member as staff see them.
            "member_name": reservation.member.staff_label,
        },
        url=reservation.staff_messages_url,
        period=message.notice_period,
        recipient_user_ids=recipient_ids,
    )


def notify_self_cancelled(reservation: EquipmentReservation, fee: LateCancellationFee | None) -> None:
    """Confirm to the member that they cancelled, naming the late fee and its Pay link when one applies (#456).

    ``late_fee_line`` is the whole fee sentence for the text body and the bell row, and
    ``late_fee_html`` the same sentence with a real link for the HTML body; both are ""
    when the cancel was free, so the copy needs no conditional and a free cancel's email
    says nothing about fees.
    """
    from billing.late_fees import pay_html, pay_line
    from core.events.emit import emit

    member = reservation.member
    emit(
        "equipment.reservation_cancelled",
        actor=member.user,
        target=reservation,
        context={
            "user": member.user,
            "late_fee_line": pay_line(fee) if fee is not None else "",
            "late_fee_html": pay_html(fee) if fee is not None else "",
            "refund_line": refund_line(reservation),
            **_placeholder_context(reservation),
        },
        url=reverse("hub_equipment_detail", args=[reservation.equipment.slug]),
        period=f"reservation:{reservation.pk}:self_cancelled",
    )


# ── Priced reservations (#749): Stripe Checkout orchestration, copied from the orientation flow ──


def make_checkout_token(reservation: EquipmentReservation) -> str:
    """Sign a token authorizing the Checkout return and cancelled pages for one reservation."""
    return signing.dumps({"reservation": reservation.pk}, salt=_CHECKOUT_SALT)


def read_checkout_token(token: str) -> EquipmentReservation:
    """Decode a checkout token to its reservation.

    Raises:
        signing.BadSignature: If the token is invalid or expired.
        EquipmentReservation.DoesNotExist: If the reservation no longer exists (a released hold).
    """
    from membership.models import EquipmentReservation

    data = signing.loads(token, salt=_CHECKOUT_SALT, max_age=_CHECKOUT_MAX_AGE)
    return EquipmentReservation.objects.select_related("equipment", "member").get(pk=data["reservation"])


def _checkout_urls(reservation: EquipmentReservation) -> tuple[str, str]:
    """The Checkout ``success_url`` and ``cancel_url`` for one hold."""
    token = make_checkout_token(reservation)
    slug = reservation.equipment.slug
    return (
        _absolute_url(reverse("hub_equipment_checkout_return", args=[slug, token])),
        _absolute_url(reverse("hub_equipment_checkout_cancelled", args=[slug, token])),
    )


def start_reservation_checkout(
    equipment: Equipment,
    member: Member,
    starts_at: datetime,
    duration_minutes: int,
    *,
    purpose: str = "",
    amount_cents: int | None = None,
    credit_expected: int = 0,
    use_hours: bool = True,
    use_dollars: bool = False,
    dollars_expected: int = 0,
    space: SpaceUse = CLOSED,
) -> str:
    """Hold the time ``PENDING_PAYMENT`` and open a Stripe Checkout for it; return the hosted Checkout URL.

    The charge is :meth:`Equipment.checkout_amount_cents`, read under the same
    ``select_for_update`` lock :func:`reserve` takes, after :meth:`Equipment.ensure_reservable`
    passes, so a lost race or a bad donation never reaches Stripe. On an hourly item the
    member's credit there covers what it can (#787): the hold stores the minutes it used and
    the negative SPENT line is written under the same lock, and the charge is the rate on the
    rest. The hold sends nothing: nothing has happened until the money lands
    (:func:`finalize_paid_reservation`). The lock covers only the guard and the hold, never the
    Stripe round trip. A Stripe failure deletes the hold, its spent credit with it, and re-raises.

    ``credit_expected`` is the credit balance the member's page showed (#787): when the balance
    under the lock would apply a different number of minutes (another tab spent it, or more was
    given since), the member is refused with :attr:`CREDIT_CHANGED_MESSAGE` rather than sent to a
    Checkout for a price the page never showed.

    Dollar credit (#1490 part 7) pays what the hours leave when ``use_dollars``, before the card:
    the hold stores ``credit_cents`` and its SPENT lines, written under the member's row lock, are
    a hold too. Releasing the hold deletes them with it, and Checkout charges only the card part.
    ``dollars_expected`` is the dollar credit the page showed coming off.

    Raises:
        EquipmentError: From the guards, the amount check, a credit that changed since the read,
            or when the amount comes to $0.
    """
    from billing import stripe_utils
    from billing.credit_spend import spend_member_credit
    from membership.models import Equipment, EquipmentError, EquipmentReservation

    with transaction.atomic():
        equipment.lock_room()
        _lock_member_first(member, use_dollars=use_dollars)
        locked = Equipment.objects.select_for_update().get(pk=equipment.pk)
        locked.ensure_reservable(member, starts_at, duration_minutes)
        quote = _locked_quote(
            locked,
            member,
            duration_minutes,
            amount_cents,
            use_hours=use_hours,
            credit_expected=credit_expected,
            use_dollars=use_dollars,
            dollars_expected=dollars_expected,
        )
        charge_cents = quote.card_cents
        if charge_cents <= 0:
            raise EquipmentError("Reserving this time doesn't charge anything.")
        # amount_paid_cents stays 0 until money is in hand; finalize stamps Stripe's amount_total.
        reservation = EquipmentReservation.objects.create(
            equipment=locked,
            member=member,
            starts_at=starts_at,
            ends_at=_ends_at(locked, starts_at, duration_minutes),
            purpose=purpose.strip(),
            space_open=space.open,
            space_note=space.note.strip(),
            status=EquipmentReservation.Status.PENDING_PAYMENT,
            credit_minutes=quote.hours_minutes,
            credit_cents=quote.dollars_cents,
            # ensure_reservable passed the season road (#1095): only the whole season gets this far.
            is_season=locked.has_season,
        )
        _spend_credit(reservation)
        spend_member_credit(reservation, member.pk, quote.dollars_cents)
    success_url, cancel_url = _checkout_urls(reservation)
    try:
        session = stripe_utils.create_checkout_session(
            amount_cents=charge_cents,
            product_name=f"{locked.name} reservation, {when_display(reservation)}",
            customer_email=member.primary_email,
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={"kind": CHECKOUT_KIND, "reservation_id": str(reservation.pk)},
            # Stripe replays the first answer for a key, so a retried start never mints a second session.
            idempotency_key=f"reservation-checkout-{reservation.pk}",
            expires_at=int((timezone.now() + _CHECKOUT_SESSION_LIFETIME).timestamp()),
        )
    except Exception:
        _delete_hold(reservation, expire_session=False)
        raise
    reservation.stripe_session_id = session["id"]
    reservation.save(update_fields=["stripe_session_id"])
    return session["url"]


def locked_reservation_queryset() -> QuerySet[EquipmentReservation]:
    """The row locked reservation queryset every finalize path reads through.

    ``of=("self",)`` locks only the reservation row: the atomic block writes its columns and
    nothing else, and it keeps the clause valid should a joined relation ever become nullable
    (Postgres refuses FOR UPDATE on the nullable side of an outer join).
    """
    from membership.models import EquipmentReservation

    return EquipmentReservation.objects.select_for_update(of=("self",)).select_related("equipment", "member").all()


def finalize_paid_reservation(
    reservation: EquipmentReservation, *, payment_intent: str, amount_total: int | None, session_id: str = ""
) -> str:
    """Flip a ``PENDING_PAYMENT`` hold to the row an unpriced booking would be, with its emails.

    THE single "money is in hand" transition: the webhook, the return page, Pay now and the
    sweep all funnel through here, and it is safe to race. The row is re-fetched under
    ``select_for_update`` and only a still unpaid hold flips, so it finalizes exactly once and
    can never revive a released hold. It lands CONFIRMED (the confirmation and the managers'
    ping with the #reservations post), or PENDING_APPROVAL when the equipment needs approval
    and the member does not manage it (the request emails, #748). ``amount_total`` is
    canonical; ``session_id`` backfills a hold whose session id never got saved.

    Returns:
        ``"finalized"`` when this call flipped the hold; ``"already"`` when the row is no longer
        awaiting payment; ``"gone"`` when the row no longer exists.
    """
    from membership.models import EquipmentReservation

    with transaction.atomic():
        locked = locked_reservation_queryset().filter(pk=reservation.pk).first()
        if locked is None:
            return "gone"
        if locked.status != EquipmentReservation.Status.PENDING_PAYMENT:
            return "already"
        needs_approval = locked.equipment.requires_approval and not locked.member.can_manage_equipment(locked.equipment)
        locked.status = (
            EquipmentReservation.Status.PENDING_APPROVAL if needs_approval else EquipmentReservation.Status.CONFIRMED
        )
        locked.stripe_payment_id = payment_intent
        if session_id and not locked.stripe_session_id:
            locked.stripe_session_id = session_id
        # Stripe's total is the card part and the hold's dollar credit paid the rest (#1490 part 7). With no
        # total the credit part is still counted, so it is always refundable.
        if amount_total is not None:
            locked.amount_paid_cents = amount_total + locked.credit_cents
        else:
            locked.amount_paid_cents = max(locked.amount_paid_cents, locked.credit_cents)
        locked.save(update_fields=["status", "stripe_payment_id", "stripe_session_id", "amount_paid_cents"])
    _log_made(locked)
    if needs_approval:
        _notify_requested(locked)
        _notify_needs_approval(locked)
    else:
        _notify_confirmed(locked)
        _notify_managers(locked)
    return "finalized"


def _expire_session_best_effort(reservation: EquipmentReservation) -> None:
    """Expire the hold's Checkout Session so an open Stripe tab can't pay a released hold. Best effort."""
    from billing import stripe_utils

    if not reservation.stripe_session_id:
        return
    try:
        stripe_utils.expire_checkout_session(session_id=reservation.stripe_session_id)
    except Exception:
        logger.info("Could not expire Checkout session for reservation hold %s (best effort).", reservation.pk)


def _delete_hold(reservation: EquipmentReservation, *, expire_session: bool = True) -> None:
    """Delete an unpaid hold, never CANCELLED: nothing was sent about it, so nothing should remember it.

    The delete is status guarded, so a row a concurrent webhook just finalized is never
    destroyed, and a row already gone is a quiet no-op. Deleting frees the time, and its
    SPENT credit lines, hours and dollars, cascade in the same delete, so the credit is the
    member's again (#787, #1490 part 7).
    """
    from membership.models import EquipmentReservation

    if expire_session:
        _expire_session_best_effort(reservation)
    EquipmentReservation.objects.filter(pk=reservation.pk, status=EquipmentReservation.Status.PENDING_PAYMENT).delete()


def release_hold_if_unpaid(reservation: EquipmentReservation) -> str:
    """Release an unpaid hold, but only after asking Stripe, since a paid one's webhook may lag.

    Returns ``"released"`` (unpaid: deleted, its session expired best effort), ``"paid"`` (kept
    and finalized, the sweep's recovery) or ``"unknown"`` (Stripe unreachable: kept). A hold
    with no session id (a crash between create and save) is released outright.
    """
    from billing import stripe_utils

    if not reservation.stripe_session_id:
        _delete_hold(reservation, expire_session=False)
        return "released"
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=reservation.stripe_session_id)
    except Exception:
        logger.exception("Could not verify Checkout session for reservation hold %s; keeping it.", reservation.pk)
        return "unknown"
    if session["payment_status"] == "paid":
        finalize_paid_reservation(
            reservation, payment_intent=session["payment_intent"], amount_total=session["amount_total"]
        )
        return "paid"
    _delete_hold(reservation)
    return "released"


def reconcile_landed_checkout(reservation: EquipmentReservation) -> str:
    """Ask Stripe and finalize a paid hold when the member lands on the return page.

    The webhook can lag, or never come where no endpoint is set up; this makes the return
    page show the confirmation on its first render.

    Returns:
        :func:`finalize_paid_reservation`'s outcome when Stripe says paid; ``"pending"`` when it
        is not paid yet (or there is no session to ask about); ``"unknown"`` when Stripe is
        unreachable.
    """
    from billing import stripe_utils

    if not reservation.stripe_session_id:
        return "pending"
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=reservation.stripe_session_id)
    except Exception:
        logger.exception("Landing reconcile: could not verify session for reservation hold %s.", reservation.pk)
        return "unknown"
    if session["payment_status"] != "paid":
        return "pending"
    return finalize_paid_reservation(
        reservation, payment_intent=session["payment_intent"], amount_total=session["amount_total"]
    )


def resume_checkout(reservation: EquipmentReservation) -> tuple[str, str]:
    """Pay now on an unpaid hold: the same live Checkout, never a dead one.

    Returns:
        ``("open", url)`` while the session is open; ``("paid", "")`` when it was already paid
        (finalized here); ``("released", "")`` when it expired (the hold is released and the
        member picks a time again); ``("unknown", "")`` when Stripe is unreachable.
    """
    from billing import stripe_utils

    if not reservation.stripe_session_id:
        _delete_hold(reservation, expire_session=False)
        return ("released", "")
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=reservation.stripe_session_id)
    except Exception:
        logger.exception("Pay now: could not retrieve Checkout session for reservation %s.", reservation.pk)
        return ("unknown", "")
    if session["payment_status"] == "paid":
        finalize_paid_reservation(
            reservation, payment_intent=session["payment_intent"], amount_total=session["amount_total"]
        )
        return ("paid", "")
    if session["status"] == "open" and session["url"]:
        return ("open", session["url"])
    _delete_hold(reservation, expire_session=False)
    return ("released", "")


def expire_payment_holds(*, now: datetime | None = None) -> tuple[int, int]:
    """Sweep unpaid holds older than two hours, asking Stripe first, never on age alone.

    For each: paid means finalize (the sweep IS the lost webhook recovery); unpaid or expired
    means release the hold and free its time; Stripe unreachable means skip and retry next
    tick. Idempotent.

    Returns:
        ``(released, recovered)`` counts.
    """
    from billing import stripe_utils
    from membership.models import EquipmentReservation

    cutoff = (now or timezone.now()) - EquipmentReservation.HOLD_SWEEP_AGE
    stale = EquipmentReservation.objects.filter(
        status=EquipmentReservation.Status.PENDING_PAYMENT, created_at__lt=cutoff
    ).select_related("equipment", "member")
    released = 0
    recovered = 0
    for reservation in stale:
        if not reservation.stripe_session_id:
            _delete_hold(reservation, expire_session=False)
            released += 1
            continue
        try:
            session = stripe_utils.retrieve_checkout_session(session_id=reservation.stripe_session_id)
        except Exception:
            logger.exception(
                "Hold sweep: could not verify session for reservation %s; retrying next tick.", reservation.pk
            )
            continue
        if session["payment_status"] == "paid":
            outcome = finalize_paid_reservation(
                reservation, payment_intent=session["payment_intent"], amount_total=session["amount_total"]
            )
            if outcome == "finalized":
                recovered += 1
        else:
            _delete_hold(reservation)
            released += 1
    return released, recovered


def refund_if_paid(reservation: EquipmentReservation, *, actor: User | None) -> str:
    """Refund a paid reservation in full on decline or cancel; flag, never block, on failure (#749).

    The state change is already saved when this runs. A refund Stripe refuses is logged and
    leaves the reservation at ``refund_state == "failed"`` for the Payments panel's Retry; the
    member's email still goes out. A free or already refunded row never touches the engine.

    Returns:
        ``"refunded"``, ``"failed"``, or ``""`` when there was nothing to refund.
    """
    from billing.exceptions import RefundError

    if reservation.amount_paid_cents <= 0 or reservation.refund_state != "none":
        return ""
    try:
        reservation.issue_refund(actor=actor)
    except RefundError:
        logger.exception(
            "Automatic refund failed for equipment reservation %s; flagged for retry in the Payments panel.",
            reservation.pk,
        )
        return "failed"
    return "refunded"


def refund_line(reservation: EquipmentReservation) -> str:
    """The emails' refund sentence for what :func:`refund_if_paid` just did, or "" when it did nothing.

    Ends in a space, like ``approval_line``, so it runs into whatever follows it in the copy.
    """
    if reservation.refund_outcome == "refunded" and reservation.credit_cents:
        # Each part goes back where it came from (#1490 part 7): credit at once, the card in days.
        from membership.models import money_display

        credit = f"Your {money_display(reservation.credit_cents)} credit is back on My Tab."
        card = reservation.card_paid_cents
        if not card:
            return f"{credit} "
        return f"{credit} Your {money_display(card)} has been refunded to your card. It can take 5 to 10 days to show. "
    if reservation.refund_outcome == "refunded":
        return f"Your {reservation.paid_display} has been refunded to your card. It can take 5 to 10 days to show. "
    if reservation.refund_outcome == "failed":
        return f"Your {reservation.paid_display} refund is being processed. "
    if reservation.refund_outcome == "kept":
        return f"{reservation.season_payment_kept_sentence} "
    return ""


# ── Hourly credit (#787): managers give it, bookings spend it, cancels give it back ──

#: The refusal for minutes off the half hour grid or outside half an hour to 100 hours.
CREDIT_STEP_MESSAGE = "Give credit in half hour steps, from half an hour to 100 hours."


def _ensure_can_credit(equipment: Equipment, actor: Member) -> None:
    """The gates every grant and take back share: an hourly item, and a manager of it.

    Raises:
        EquipmentError: With the member facing reason when either fails.
    """
    from membership.models import EquipmentError

    if not equipment.is_hourly:
        raise EquipmentError("Credit is only for items that charge by the hour.")
    if not actor.can_manage_equipment(equipment):
        raise EquipmentError("Only a manager of this equipment can give or take back credit.")


def _ensure_creditable_reservation(reservation: EquipmentReservation, equipment: Equipment, minutes: int) -> None:
    """The Credit Unused Time gates: a started, confirmed booking on this item with that much left to credit.

    Raises:
        EquipmentError: With the reason when the booking cannot take this credit.
    """
    from billing.models import Credit
    from membership.models import duration_label, EquipmentError, EquipmentReservation

    if (
        reservation.equipment_id != equipment.pk
        or reservation.is_block
        or reservation.status != EquipmentReservation.Status.CONFIRMED
    ):
        raise EquipmentError("Only a confirmed reservation can have its unused time credited.")
    if reservation.is_season:
        raise EquipmentError(EquipmentReservation.SEASON_NOT_CREDITABLE_MESSAGE)
    if reservation.starts_at > timezone.now():
        raise EquipmentError("This reservation hasn't started yet.")
    # The member already ended it early (#787): its unused time is credited, and its length is now what they used.
    if Credit.objects.hours().filter(reservation=reservation, kind=Credit.Kind.ENDED_EARLY).exists():
        raise EquipmentError("The member ended this reservation early, so its unused time is already credited.")
    left = reservation.duration_minutes - Credit.objects.credited_on(reservation)
    if minutes > left:
        if left <= 0:
            raise EquipmentError("All of this reservation's time is already credited.")
        raise EquipmentError(f"Only {duration_label(left)} of this reservation is left to credit.")


def grant_credit(
    equipment: Equipment,
    member: Member,
    actor: Member,
    minutes: int,
    *,
    note: str = "",
    reservation: EquipmentReservation | None = None,
) -> Credit:
    """Give ``member`` ``minutes`` of credit on ``equipment`` as ``actor``, a manager of it; the member is emailed.

    With ``reservation`` it is that booking's unused time (Credit Unused Time): the booking must
    be confirmed, started, on this item, and the credit can never add up past its length; the
    member is the booking's. Written under the Equipment row lock every spend takes.

    Raises:
        EquipmentError: When the item is not hourly, ``actor`` does not manage it, the minutes
            are off the half hour grid or outside half an hour to 100 hours, the note is too
            long, or the booking cannot take this credit.
    """
    from billing.models import Credit
    from membership.models import Equipment, EquipmentError, EquipmentReservation

    cleaned_note = note.strip()
    if minutes % Equipment.RESERVATION_SNAP_MINUTES or not 0 < minutes <= Credit.MAX_GRANT_MINUTES:
        raise EquipmentError(CREDIT_STEP_MESSAGE)
    if len(cleaned_note) > Credit.NOTE_MAX_LENGTH:
        raise EquipmentError(f"Keep the note to {Credit.NOTE_MAX_LENGTH} characters.")
    with transaction.atomic():
        locked = Equipment.objects.select_for_update().get(pk=equipment.pk)
        _ensure_can_credit(locked, actor)
        if reservation is not None:
            # Re-read under the Equipment lock a cancel or decline also takes, so a booking cancelled
            # in the same moment is never credited (#787).
            reservation = EquipmentReservation.objects.select_related("member").get(pk=reservation.pk)
            _ensure_creditable_reservation(reservation, locked, minutes)
            member = reservation.member
        credit = Credit.objects.create(
            unit=Credit.Unit.HOURS,
            equipment=locked,
            member=member,
            amount=minutes,
            kind=Credit.Kind.UNUSED if reservation is not None else Credit.Kind.GRANTED,
            reservation=reservation,
            granted_by=actor,
            note=cleaned_note,
        )
        # The Activity Feed row, which also posts to the activity log (#1490 part 3).
        from core.models import SiteActivity

        SiteActivity.log(SiteActivity.Kind.CREDIT_GIVEN, actor=actor.user, target=credit)
    _notify_credit_granted(credit, locked)
    return credit


def take_back_credit(equipment: Equipment, member: Member, actor: Member) -> int:
    """Zero ``member``'s credit on ``equipment`` as ``actor``, a manager of it; return the minutes taken back.

    One negative TAKEN_BACK line for the whole balance, read under the Equipment row lock. A
    partial take back is a fresh grant after this. Nobody is emailed.

    Raises:
        EquipmentError: From the shared gates, or when the member has no credit here.
    """
    from billing.models import Credit
    from membership.models import Equipment, EquipmentError

    with transaction.atomic():
        locked = Equipment.objects.select_for_update().get(pk=equipment.pk)
        _ensure_can_credit(locked, actor)
        balance = Credit.objects.balance_for(member, locked)
        if balance <= 0:
            raise EquipmentError(f"{member.staff_label} has no credit here.")
        Credit.objects.create(
            unit=Credit.Unit.HOURS,
            equipment=locked,
            member=member,
            amount=-balance,
            kind=Credit.Kind.TAKEN_BACK,
            granted_by=actor,
        )
    return balance


def _notify_credit_granted(credit: Credit, equipment: Equipment) -> None:
    """Tell the member a manager gave them hours credit on ``equipment`` (#787): bell on, email on, with a Book a Time button."""
    from core.events.emit import emit
    from membership.models import duration_label

    member = credit.member
    assert member is not None  # a manager's grant always names a member; only a gift certificate's code owns a line
    manager = credit.granted_by
    note = credit.note
    emit(
        "equipment.credit_granted",
        actor=manager.user if manager is not None else None,
        target=credit,
        context={
            "user": member.user,
            "member_name": member.display_name,
            "manager_name": manager.display_name if manager is not None else "A manager",
            "credit_hours": duration_label(credit.amount),
            "equipment_name": equipment.name,
            "equipment_url": _absolute_url(reverse("hub_equipment_detail", args=[equipment.slug])),
            # The manager's own words, guarded: "" when they left the note blank.
            "note_line": f"Their note: {note.rstrip('.!?')}." if note else "",
        },
        url=reverse("hub_equipment_detail", args=[equipment.slug]),
        period=f"credit:{credit.pk}:granted",
    )
