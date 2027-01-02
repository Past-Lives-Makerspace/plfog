"""Equipment directory views (equipment-reservations spec §6/§7 — PR 1 + PR 2).

The member-facing Equipment index and detail pages (with the schedule + Book a
Time flow), the admin-gated add form, and the manage panel (Details, Staff,
Hours & Limits, Reservations). All views are thin per CLAUDE.md: parse request →
permission guard → form/model/service call → toast, redirect, or render.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any, cast
from urllib.parse import quote

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db.models import Prefetch, Q
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from hub.calendar_pages import calendar_nav_params, reservations_calendar_context
from hub.forms import (
    ApprovedReserverAddForm,
    EquipmentAgreementForm,
    EquipmentBlockForm,
    EquipmentCreditForm,
    EquipmentCreditUnusedForm,
    EquipmentForm,
    EquipmentHoursWindowFormSet,
    EquipmentManagerCancelForm,
    EquipmentOrientationAvailabilityFormSet,
    EquipmentOrientationRequestsForm,
    EquipmentOrientationSlotForm,
    SpaceUseFields,
    EquipmentOrientationTypeFormSet,
    EquipmentReservationForm,
    EquipmentReserveAccessForm,
    EquipmentSettingsForm,
    EquipmentStaffAddForm,
    OrientationCustomRequestForm,
)
from hub.permission_setup_views import page_setups
from hub.toast import trigger_toast
from hub.view_as import ViewAs
from hub.reservation_bookings import attach_make_event, reservation_bookings_context
from hub.views import (
    _apply_hours_formset,
    _custom_request_forms,
    _get_hub_context,
    _get_member,
    _hours_save_message,
    _orientation_return,
    _personal_hours_prefix,
    _safe_next,
    _send_custom_request,
    attach_blocking_reservations,
)
from membership import equipment as equipment_service
from core.htmx import wants_fragment
from billing.models import Credit
from membership.models import (
    AdminCapability,
    Equipment,
    EquipmentAgreementAcceptance,
    EquipmentError,
    EquipmentQuerySet,
    EquipmentReservation,
    EquipmentStaffMembership,
    Guild,
    Member,
    duration_label,
    money_display,
)
from membership.permissions import (
    can_approve_reservers,
    can_create_equipment,
    can_manage_equipment,
    can_reserve_equipment,
    creatable_equipment_kinds,
    reservable_equipment_ids,
)
from membership.services.room_clashes import RoomClash

logger = logging.getLogger("hub")

#: The panes ``?view=`` may open on the Reservations page; anything else opens List.
PANES = ("calendar", "bookings")

#: How many recent sessions the manage page's Reservations tab lists (#1096).
MANAGE_SESSIONS_SHOWN = 10

#: The Reservations page Calendar pane's localStorage salt in the shared calendar shell.
CALENDAR_KEY = "reservations"


def _equipment_queryset() -> EquipmentQuerySet:
    """The base queryset every equipment view reads — FKs prefetched, no per-row queries.

    The unlocking rows arrive with their types and the types' owners (the rows' manager joins
    them), so the ways to qualify (#747) cost one prefetch query for any number of cards.
    """
    return Equipment.objects.select_related("guild", "space").prefetch_related(
        "owned_orientation_types", "unlocking_orientation_rows"
    )


def _require_can_manage(request: HttpRequest, equipment: Equipment) -> HttpResponse | None:
    """Return a 403 response if the user cannot manage ``equipment``, else None."""
    if not can_manage_equipment(request, equipment):
        return HttpResponse("Forbidden", status=403)
    return None


def _member_oriented_type_ids(member: Member | None) -> set[int]:
    """The member's completed orientation-type pks, in a fixed number of queries.

    The bulk input to :meth:`Equipment.access_state` so the index page never runs
    per-card access queries. Completed types come from the one resolver, so a
    hand-entered record (issue #465) opens a gate here exactly as a completed booking
    does. An empty set for an unlinked viewer — every card then reads "Membership
    inactive", which is the honest state.
    """
    if member is None:
        return set()
    return member.completed_orientation_type_ids()


def _orientation_busy_items(equipment: Equipment, day_start: datetime, day_end: datetime) -> list[dict[str, Any]]:
    """The day's seat-holding orientation slots as busy timeline items labeled "Orientation · Sam R."."""
    from membership.models import OrientationBooking, OrientationSlot

    seat_holding = (
        OrientationBooking.objects.filter(
            status__in=[
                OrientationBooking.Status.PENDING_PAYMENT,
                OrientationBooking.Status.REQUESTED,
                OrientationBooking.Status.CONFIRMED,
            ]
        )
        .select_related("member")
        .order_by("pk")  # booking order, so the label reads the same on every render
    )
    slots = (
        OrientationSlot.objects.holding_seats_on(equipment, day_start, day_end)
        .prefetch_related(Prefetch("bookings", queryset=seat_holding, to_attr="seat_holders"))
        .order_by("starts_at")
    )
    items: list[dict[str, Any]] = []
    for slot in slots:
        names = ", ".join(booking.member.short_name for booking in slot.seat_holders)
        items.append(
            {
                "kind": "orientation",
                "starts_at": slot.starts_at,
                "ends_at": slot.ends_at,
                "label": f"Orientation · {names}",
                "reservation": None,
                "pending": False,
            }
        )
    return items


def _room_busy_items(equipment: Equipment, day: date) -> list[dict[str, Any]]:
    """What else takes a whole location that day (#1952) as busy timeline items: "Figure Drawing · Class"."""
    return [
        {
            "kind": "room",
            "starts_at": clash.activity.starts_at,
            "ends_at": clash.activity.ends_at,
            "label": f"{clash.name} · {clash.what}",
            "reservation": None,
            "pending": False,
        }
        for clash in equipment.room_uses_on(day)
        if clash.activity.closes_space
    ]


def _day_timeline(equipment: Equipment, selected_day: date) -> list[dict[str, Any]]:
    """The selected day's ordered free/busy segments for the timeline list.

    Each open window is split around the day's busy items: confirmed reservations
    (reserver name + purpose are shown to every logged-in member, the locked
    privacy decision), managers' blocks ("Held · reason", #657), booked
    orientation slots ("Orientation · Sam R.", the same visibility norm) and, in a room,
    the classes, events and other bookings that close it (#1952). Busy
    segments carry ``kind`` so the template can tell them apart; a request awaiting
    approval (#748) is a reservation that also carries ``pending``; one awaiting payment (#749)
    carries ``pending`` and ``held`` too, and reads only "Held".
    """
    day_start = timezone.make_aware(datetime.combine(selected_day, time.min))
    day_end = day_start + timedelta(days=1)
    busy_list: list[dict[str, Any]] = [
        {
            "kind": "block" if reservation.is_block else "reservation",
            "starts_at": reservation.starts_at,
            "ends_at": reservation.ends_at,
            "label": f"Held · {reservation.purpose}" if reservation.is_block else "",
            "reservation": None if reservation.is_block else reservation,
            "pending": reservation.is_awaiting_approval or reservation.is_awaiting_payment,
            "held": reservation.is_awaiting_payment,
        }
        for reservation in EquipmentReservation.objects.overlapping(equipment, day_start, day_end).select_related(
            "member"
        )
    ]
    busy_list.extend(_orientation_busy_items(equipment, day_start, day_end))
    busy_list.extend(_room_busy_items(equipment, selected_day))
    busy_list.sort(key=lambda item: item["starts_at"])
    timeline: list[dict[str, Any]] = []
    for window_start, window_end in equipment.open_intervals_for_day(selected_day):
        cursor = window_start
        for item in busy_list:
            if item["ends_at"] <= cursor or item["starts_at"] >= window_end:
                continue
            if item["starts_at"] > cursor:
                timeline.append({"is_free": True, "starts_at": cursor, "ends_at": item["starts_at"]})
            # Clamp to the cursor and the window: a legacy overlap (a reservation and a
            # booked orientation from before the guards) renders as consecutive segments,
            # and one that straddles closing time draws nothing rather than an inverted row.
            segment_start = max(item["starts_at"], cursor)
            segment_end = min(item["ends_at"], window_end)
            cursor = max(cursor, item["ends_at"])
            if segment_start >= segment_end:
                continue
            timeline.append(
                {
                    "is_free": False,
                    "kind": item["kind"],
                    "starts_at": segment_start,
                    "ends_at": segment_end,
                    "reservation": item["reservation"],
                    "label": item["label"],
                    "pending": item["pending"],
                    "held": item.get("held", False),
                }
            )
        if cursor < window_end:
            timeline.append({"is_free": True, "starts_at": cursor, "ends_at": window_end})
    if selected_day == timezone.localdate():
        timeline = _clip_free_segments_to_now(timeline)
    return timeline


def _clip_free_segments_to_now(timeline: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Today's already-elapsed open time is not "Open" — clip free segments to now.

    Matches the start select, which never offers past starts. Past busy segments
    keep their label; who had the tool is honest history.
    """
    now = timezone.now()
    clipped: list[dict[str, Any]] = []
    for segment in timeline:
        if segment["is_free"]:
            if segment["ends_at"] <= now:
                continue
            if segment["starts_at"] < now:
                segment = {**segment, "starts_at": now}
        clipped.append(segment)
    return clipped


def _clock_label(value: datetime) -> str:
    """A local wall clock time like "2:00 PM", the way the schedule's selects read."""
    local = timezone.localtime(value)
    return f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def _duration_option(
    equipment: Equipment, start: datetime, minutes: int, *, credit_minutes: int = 0, dollar_balance: int = 0
) -> dict[str, Any]:
    """One Duration option for the Book a Time form: minutes, label, the span it books and its total (#749).

    ``total`` is "" unless the equipment charges by the hour; it comes from
    :meth:`Equipment.charge_cents_for`, the same method the checkout charges with. With the
    member's ``credit_minutes`` balance here (#787) and ``dollar_balance`` of dollar credit (#1490
    part 7), ``credit`` names what they cover ("2 hours of credit"), ``pay`` is what is still
    charged, and ``covered`` is True when nothing is, all with both credit boxes ticked. ``bill``
    is the confirm's bill (:func:`_booking_bill`), or absent when no credit applies.
    """
    end = start + timedelta(minutes=minutes)
    cents = equipment.charge_cents_for(minutes)
    option: dict[str, Any] = {
        "v": minutes,
        "label": duration_label(minutes),
        "span": f"{_clock_label(start)} to {_clock_label(end)}",
        "total": money_display(cents) if cents else "",
    }
    bill = _booking_bill(equipment, minutes, hours_balance=credit_minutes, dollar_balance=dollar_balance)
    if bill is not None:
        both = bill["11"]
        parts = [f"{duration_label(bill['hours']['minutes'])} of credit"] if bill["hours"] else []
        if both["dollars_cents"]:
            parts.append(f"{both['dollars']} credit")
        option.update(
            credit=" and ".join(parts),
            pay=money_display(both["card_cents"]) if both["card_cents"] else "",
            covered=both["card_cents"] == 0,
            bill=bill,
        )
    return option


def _booking_bill(
    equipment: Equipment, minutes: int, *, hours_balance: int, dollar_balance: int
) -> dict[str, Any] | None:
    """The booking confirm's bill for one hourly option (#1490 part 7, mockups/credit-discover.html), or None.

    Machine hours come off first, then dollar credit, then the card pays the rest. Every way the
    member can tick the two boxes is priced here by :func:`membership.equipment.quote_booking`, so
    the browser only picks one: keys ``"11"``, ``"10"``, ``"01"`` and ``"00"`` are (hours ticked,
    dollars ticked). None when the item is not hourly or neither credit applies to this length.
    """
    from billing.models import dollars_label, hours_label

    full = equipment.charge_cents_for(minutes)
    applied = equipment.credit_applied_minutes(minutes, hours_balance)
    if not full or not (applied or dollar_balance):
        return None
    bill: dict[str, Any] = {
        "rate": f"{hours_label(minutes)} × {dollars_label(equipment.hourly_rate_cents)}",
        "full": dollars_label(full),
        "hours": None,
    }
    for use_hours in (True, False):
        for use_dollars in (True, False):
            quote = equipment_service.quote_booking(
                equipment,
                minutes,
                None,
                hours_balance=hours_balance if use_hours else 0,
                dollar_balance=dollar_balance if use_dollars else 0,
            )
            if use_hours and applied and bill["hours"] is None:
                bill["hours"] = {
                    "minutes": quote.hours_minutes,
                    "label": hours_label(quote.hours_minutes),
                    "amount": f"−{dollars_label(quote.hours_cents)}",
                }
            bill[f"{int(use_hours)}{int(use_dollars)}"] = {
                "dollars_cents": quote.dollars_cents,
                "dollars": dollars_label(quote.dollars_cents),
                "card_cents": quote.card_cents,
                "card": dollars_label(quote.card_cents),
            }
    return bill


def _schedule_context(
    equipment: Equipment,
    member: Member | None,
    *,
    may_reserve: bool,
    week_offset: int = 0,
    selected_day: date | None = None,
    manages: bool = False,
) -> dict[str, Any]:
    """Everything the schedule partial renders: the week strip, the day timeline,
    the Book a Time selects, and the member's + everyone's reservation lists.

    ``week_offset`` pages the 7-day strip (0 = today first) within the booking
    horizon. ``selected_day`` defaults to the first bookable day on the strip.
    All wall-clock math is local (Portland) time.
    """
    today = timezone.localdate()
    horizon = today + timedelta(days=equipment.max_advance_days)
    max_offset = max((horizon - today).days // 7, 0)
    week_offset = max(0, min(week_offset, max_offset))
    strip_start = today + timedelta(days=7 * week_offset)
    active_weekdays = {rule.weekday for rule in equipment.hours_rules.active()}
    days: list[dict[str, Any]] = []
    for i in range(7):
        day = strip_start + timedelta(days=i)
        disabled = not equipment.is_within_horizon(day) or day.weekday() not in active_weekdays
        days.append({"date": day, "disabled": disabled})
    if selected_day is None or not equipment.is_within_horizon(selected_day):
        selected_day = next((entry["date"] for entry in days if not entry["disabled"]), None)
    for entry in days:
        entry["selected"] = entry["date"] == selected_day

    timeline: list[dict[str, Any]] = []
    shared_uses: list[RoomClash] = []
    starts: list[Any] = []
    durations_data: dict[str, list[dict[str, Any]]] = {}
    # The member's hourly credit here (#787); free and donation items show none.
    credit_minutes = Credit.objects.balance_for(member, equipment) if member is not None and equipment.is_hourly else 0
    # The member's dollar credit (#1490 part 7): it pays what the hours leave on any item that charges.
    dollar_balance = Credit.objects.dollar_balance(member) if member is not None and equipment.is_priced else 0
    if selected_day is not None:
        timeline = _day_timeline(equipment, selected_day)
        shared_uses = [clash for clash in equipment.room_uses_on(selected_day) if not clash.activity.closes_space]
        starts = equipment.free_starts_for_day(selected_day)
        # Each option carries its span and, on hourly equipment, its total (#749), both worked out here
        # by the model, so the live Total line and the confirm summary never do arithmetic in the browser.
        durations_data = {
            start.isoformat(): [
                _duration_option(
                    equipment, start, minutes, credit_minutes=credit_minutes, dollar_balance=dollar_balance
                )
                for minutes in equipment.durations_for(start)
            ]
            for start in starts
        }

    from billing.fines import unpaid_fine_for
    from billing.late_fees import unpaid_fee_for
    from membership.late_cancel import booking_sentence, cancel_sentence, policy_for_equipment

    policy = policy_for_equipment(equipment)
    # Who Can Reserve (#1952), as the request reads it: a preview as someone it leaves out gets no form either.
    blockers = equipment.booking_blockers(member) if may_reserve else [equipment.who_can_reserve_line]
    my_reservations: list[EquipmentReservation] = []
    unpaid_late_fee = unpaid_fine = None
    # A manager of this equipment never pays a late fee on it (#633), so no fee copy shows them. Role based,
    # like the exemption in EquipmentReservation.cancel(), not the preview aware ``manages``.
    fee_exempt = member is not None and member.can_manage_equipment(equipment)
    needs_approval = equipment.requires_approval and not fee_exempt
    if member is not None:
        now = timezone.now()
        my_reservations = list(
            equipment.reservations.reservations()
            .filter(member=member, ends_at__gt=now)
            .exclude(status=EquipmentReservation.Status.CANCELLED, cancelled_by=member)
            .select_related("cancelled_by")  # a declined row names the manager (#748)
            .prefetch_related("refunds")  # a paid row's refund line (#749)
            .with_credited_unused()  # a credited row offers no Cancel (#787)
            .with_unread_messages_for(member.user)  # the Messages link's New pill
            .order_by("starts_at")
        )
        for reservation in my_reservations:
            # End Early (#787): the hours it would credit, only while the row offers it.
            if reservation.can_end_early(member, now=now, credited_minutes=reservation.credited_unused_minutes):
                reservation.end_early_hours = duration_label(reservation.end_early_minutes(now))
            # Sessions (#1096): Start Session, then Stop Session with the hours it would credit.
            reservation.attach_session_offer(member, now=now, credited_minutes=reservation.credited_unused_minutes)
            # The cancel modal's fee line, only while a cancel right now would be late (#456). A request
            # awaiting approval was never booked, so cancelling it never costs anything (#748), and an
            # unpaid hold (#749) is released, not cancelled.
            charges = not fee_exempt and reservation.status == EquipmentReservation.Status.CONFIRMED
            reservation.late_cancel_warning = (
                cancel_sentence(policy) if charges and policy.is_late(reservation.starts_at, now=now) else ""
            )
        unpaid_late_fee = unpaid_fee_for(member)
        unpaid_fine = unpaid_fine_for(member, equipment.guild_id)
    late_cancel_sentence = "" if fee_exempt else booking_sentence(policy)
    return {
        # The Book a Time form's space still open checkbox and note (#512 part 4), house components.
        "space_fields": SpaceUseFields(auto_id="id_reserve_%s"),
        **_season_context(equipment, blockers, my_reservations, needs_approval, late_cancel_sentence),
        "equipment": equipment,
        "week_offset": week_offset,
        # String forms for template |add composition (the self-cancel hx-vals JSON).
        "week_offset_str": str(week_offset),
        "selected_day_str": selected_day.isoformat() if selected_day is not None else "",
        "has_prev_week": week_offset > 0,
        "has_next_week": week_offset < max_offset,
        "days": days,
        "selected_day": selected_day,
        "timeline": timeline,
        # What is in a room that day and leaves it open to others (#1952): a warning, never taken time.
        "shared_uses": shared_uses,
        "starts": starts,
        "durations_data": durations_data,
        "can_book": not blockers and bool(starts),
        "blockers": blockers,
        # The agree prompt sits where Book a Time would (#734); free when no agreement is set.
        "awaits_agreement": may_reserve and equipment.awaits_agreement_from(member),
        "has_hours": bool(active_weekdays),
        # The timeline's legend line renders only where an orientation could ever show.
        "has_orientations": equipment.owned_orientation_types.active().exists(),
        "my_reservations": my_reservations,
        # Members' bookings only; a manager's block shows on the timeline as held time instead (#657).
        "upcoming_reservations": list(equipment.reservations.upcoming().reservations().select_related("member")[:20]),
        "manages": manages,
        # Book a Time asks for a request rather than a booking while the equipment needs approval (#748).
        # A manager of this equipment books instantly (reserve() skips the wait for them), so their copy says so.
        "needs_approval": needs_approval,
        # Pricing (#749): the chip beside Book a Time, the terms line under it, and the button's words.
        "price_chip": equipment.price_chip,
        "booking_terms": equipment.booking_terms(needs_approval=needs_approval),
        "reserve_label": "Reserve and Pay" if equipment.is_hourly else "Reserve",
        # The line under the price chip while the member has credit here (#787); the options carry what it covers.
        "credit_minutes": credit_minutes,
        # A donation item's confirm takes dollar credit off the amount typed there (#1490 part 7).
        "dollar_balance_cents": dollar_balance,
        "credit_line": f"You have {duration_label(credit_minutes)} of credit here." if credit_minutes else "",
        # Under the Book a Time form and appended to its Reserve prompt; "" when no fee applies.
        "late_cancel_sentence": late_cancel_sentence,
        # The block until paid (#456): the requirements banner shows it with a Pay button.
        "unpaid_late_fee": unpaid_late_fee,
        # The viewer's own unpaid fine from this equipment's guild (#1676), under it with a link to the fine.
        "unpaid_fine": unpaid_fine,
    }


def _season_refund_terms(equipment: Equipment, *, needs_approval: bool) -> str:
    """What a paid season refunds (Felix, #1095): a decline, and a cancel before the season starts; nothing after.

    Once the season has started already, a cancel refunds nothing from the first day, so only
    the decline is promised.
    """
    started = equipment.season_span()[0] <= timezone.now()
    declined = "If a manager declines, you get an automatic full refund. " if needs_approval else ""
    if started:
        return f"{declined}The season has started, so if you cancel, your payment isn't refunded."
    return (
        f"{declined}If you cancel before the season starts, you get an automatic full refund. "
        "Once it has started, a cancel isn't refunded."
    )


def _season_confirm_message(equipment: Equipment, *, needs_approval: bool, late_cancel_sentence: str) -> str:
    """The Reserve This Season confirm's words (#1095): the item and its dates, then what pressing it does."""
    lead = f"The {equipment.name}, {equipment.season_label}."
    if equipment.is_donation and needs_approval:
        rest = (
            "You choose what you pay. Any amount above $0 goes through our secure checkout. Then a manager approves "
            "your reservation; until they do, the season is held for you. "
            + _season_refund_terms(equipment, needs_approval=True)
        )
    elif equipment.is_donation:
        rest = (
            "You choose what you pay. Any amount above $0 goes through our secure checkout, and your reservation "
            "confirms when it is paid. " + _season_refund_terms(equipment, needs_approval=False)
        )
    elif needs_approval:
        rest = "A manager approves each reservation. We hold the season for you and email you when they decide."
    else:
        rest = "Your reservation confirms right away. If plans change, cancel and the season opens for the next person."
    return " ".join(part for part in (lead, rest, "" if needs_approval else late_cancel_sentence) if part)


def _season_context(
    equipment: Equipment,
    blockers: list[str],
    my_reservations: list[EquipmentReservation],
    needs_approval: bool,
    late_cancel_sentence: str,
) -> dict[str, Any]:
    """The season card's context (#1095): where the season stands, whether this member may reserve it, the confirm.

    Empty values for an item without a season, so the template's ``has_season`` alone decides.
    """
    if not equipment.has_season:
        return {"has_season": False}
    state = equipment.season_state()
    season_starts_at, season_ends_at = equipment.season_span()
    rest_starts_at = max(season_starts_at, timezone.now())
    # After a manager changed the dates, the member's own row can still hold part of this season (#1095).
    own_rows = [
        reservation
        for reservation in my_reservations
        if reservation.is_season
        and reservation.status in EquipmentReservation.HOLDING_STATUSES
        and reservation.starts_at < season_ends_at
        and reservation.ends_at > rest_starts_at
    ]
    return {
        "has_season": True,
        "season_state": state.value,
        "season_line": f"{state.label}, {equipment.season_label}",
        "season_starts_at": season_starts_at.isoformat(),
        "season_minutes": equipment.season_minutes,
        "can_reserve_season": state == Equipment.SeasonState.OPEN and not blockers,
        # The member's own season row sits under Your Reservations Here; the card says it is theirs.
        "holds_season": any(reservation.holds_current_season() for reservation in my_reservations),
        # Their row overlapping a season whose dates moved: theirs, by its own dates, never "someone".
        "own_season_label": next(
            (reservation.season_label for reservation in own_rows if not reservation.holds_current_season()), ""
        ),
        # The terms line for a paid season: Felix's refund rule, not the time slot's "Cancel and you get a full refund".
        "season_terms": (
            f"You pay when you reserve. {_season_refund_terms(equipment, needs_approval=needs_approval)}"
            if equipment.is_priced
            else equipment.booking_terms(needs_approval=needs_approval)
        ),
        "season_confirm_message": _season_confirm_message(
            equipment, needs_approval=needs_approval, late_cancel_sentence=late_cancel_sentence
        ),
    }


def _attach_running_orientations(equipment_list: Sequence[Equipment], *, now: datetime) -> None:
    """Give every card its ``current_orientation_slots`` (booked orientations running now) in two queries.

    A slot counts on every card its type lists in "Equipment it uses" (#658), so one
    orientation on the press and the lathe shows both cards reserved.
    """
    from membership.models import OrientationSlot

    card_pks = [equipment.pk for equipment in equipment_list]
    running = (
        OrientationSlot.objects.holding_seats()
        .filter(orientation_type__uses_equipment__in=card_pks, starts_at__lt=now, ends_at__gt=now)
        .select_related("orientation_type")
        .prefetch_related(
            Prefetch(
                "orientation_type__uses_equipment",
                queryset=Equipment.objects.filter(pk__in=card_pks).only("pk"),
                to_attr="listed_cards",
            )
        )
    )
    by_equipment: dict[int, list[Any]] = {pk: [] for pk in card_pks}
    for slot in running:
        for listed in slot.orientation_type.listed_cards:
            by_equipment[listed.pk].append(slot)
    for equipment in equipment_list:
        equipment.current_orientation_slots = by_equipment[equipment.pk]


def _attach_season_holds(equipment_list: Sequence[Equipment], *, now: datetime) -> None:
    """Give every season card its ``season_holds`` (held rows not over yet) in one query, none without a season (#1095).

    :meth:`Equipment.season_state` reads them, so the card line costs no query per card, and a
    grid with no season item runs nothing extra.
    """
    season_cards = [equipment for equipment in equipment_list if equipment.has_season]
    if not season_cards:
        return
    by_equipment: dict[int, list[EquipmentReservation]] = {equipment.pk: [] for equipment in season_cards}
    for row in EquipmentReservation.objects.holding().filter(equipment__in=season_cards, ends_at__gt=now):
        by_equipment[row.equipment_id].append(row)
    for equipment in season_cards:
        equipment.season_holds = by_equipment[equipment.pk]


def reservation_cards(
    member: Member | None, queryset: EquipmentQuerySet, *, request: HttpRequest | None = None
) -> list[dict[str, Any]]:
    """The card dicts ``hub/partials/equipment_cards.html`` renders: the one definition of a card (#502).

    The Reservations page and the guild page's Reservations tab both build their grid here,
    so a card cannot read differently on the two. ``queryset`` is the caller's filtered
    :func:`_equipment_queryset`; this adds everything the partial reads, in a fixed number of
    queries however many cards there are: the locked card's link annotation, the staff behind
    the Staff line (#615), the hours and the right now reservations behind the availability
    line, the running orientations, the member's access sets and one fee lookup. An empty
    grid costs only its own read.

    Args:
        member: The viewer, or ``None`` for an unlinked account (every card then reads
            "Membership inactive").
        queryset: The items to show, in display order.
        request: The page's request, so Who Can Reserve (#1952) honors ``view_as``; without it the member's
            own roles answer.

    Returns:
        One ``{"equipment", "access_state", "availability"}`` dict per item.
    """
    from billing.fines import unpaid_fines_of
    from billing.late_fees import unpaid_fee_for

    now = timezone.now()
    equipment_list = list(
        queryset.with_unlocking_orientations_listed()
        .with_staff()
        .prefetch_related(
            "hours_rules",
            Prefetch(
                "reservations",
                # In use now: confirmed rows only, like Equipment.availability_line (#748).
                queryset=EquipmentReservation.objects.confirmed().filter(starts_at__lte=now, ends_at__gt=now),
                to_attr="current_reservations",
            ),
        )
    )
    if not equipment_list:
        return []
    _attach_running_orientations(equipment_list, now=now)
    _attach_season_holds(equipment_list, now=now)
    oriented_ids = _member_oriented_type_ids(member)
    # The block until paid (#456) is a per-member state: one lookup for the whole grid.
    has_unpaid_fee = member is not None and unpaid_fee_for(member) is not None
    # So is owing a guild a fine (#1676), which closes only that guild's equipment.
    fined_guild_ids = set() if member is None else {cast(int, fine.guild_id) for fine in unpaid_fines_of(member)}
    # The member's usage agreement versions (#734): one read, and none when no card carries an agreement.
    accepted_agreements = (
        EquipmentAgreementAcceptance.objects.pairs_for(member)
        if member is not None and any(equipment.has_usage_agreement for equipment in equipment_list)
        else set()
    )
    # Who Can Reserve (#1952): one read for the grid, and none while every item is open to every member.
    reservable: set[int] = set()
    if request is not None:
        reservable = reservable_equipment_ids(request, equipment_list)
    elif member is not None:
        reservable = member.reservable_equipment_ids(equipment_list)
    return [
        {
            "equipment": equipment,
            "access_state": equipment.access_state(
                member,
                oriented_type_ids=oriented_ids,
                has_unpaid_fee=has_unpaid_fee,
                fined_guild_ids=fined_guild_ids,
                accepted_agreements=accepted_agreements,
                may_reserve=equipment.pk in reservable,
            ),
            "availability": equipment.availability_line(),
        }
        for equipment in equipment_list
    ]


def equipment_old_address(request: HttpRequest, rest: str = "") -> HttpResponse:
    """An address under ``/equipment/``, moved for good to the same one under ``/reservations/``.

    The query string goes along. A POST (a form loaded before the move, sent after it) goes on as a 308, which
    keeps the method and the body; a 301 would turn it into an empty GET.
    """
    query = request.META.get("QUERY_STRING", "")
    target = f"{reverse('hub_equipment_index')}{quote(rest)}"
    return HttpResponsePermanentRedirect(
        target + (f"?{query}" if query else ""), preserve_request=request.method == "POST"
    )


@login_required
def hub_equipment_index(request: HttpRequest) -> HttpResponse:
    """The Equipment directory — card grid with guild/kind/search filters and access badges.

    ``?view=calendar`` opens the Calendar pane, the only time this view builds the calendar;
    otherwise the pane fetches it from :func:`hub_equipment_calendar_events` when the member
    first switches to it, so the List view costs no calendar queries. ``?view=bookings`` opens
    the Bookings pane (#627) the same way, built only then and otherwise fetched from
    :func:`hub_equipment_bookings`.
    """
    from billing import payouts
    from hub.reserve_guide import shows_button

    member = _get_member(request)
    pane = request.GET.get("view", "")
    if pane not in PANES:
        pane = "list"
    base = _equipment_queryset().active()
    guild_filter = request.GET.get("guild", "")
    kind_filter = request.GET.get("kind", "")
    query = request.GET.get("q", "").strip()
    filtered = base
    if guild_filter == "standalone":
        filtered = filtered.standalone()
    elif guild_filter:
        filtered = filtered.filter(guild__slug=guild_filter)
    if kind_filter in Equipment.Kind.values:
        filtered = filtered.filter(kind=kind_filter)
    if query:
        filtered = filtered.filter(name__icontains=query)
    cards = reservation_cards(member, filtered, request=request)
    return render(
        request,
        "hub/equipment_index.html",
        {
            **_get_hub_context(request),
            # The payouts nudge (#749): the priced items this member is picked to be paid for, while unconnected.
            "payouts_nudge_items": payouts.reservation_nudge_items(member) if member is not None else [],
            "cards": cards,
            "filter_guilds": Guild.objects.filter(equipment__is_active=True).distinct().order_by("name"),
            "has_standalone": base.standalone().exists(),
            "has_any_equipment": base.exists(),
            "guild_filter": guild_filter,
            "kind_filter": kind_filter,
            "query": query,
            "is_filtered": bool(guild_filter or kind_filter or query),
            "can_create": can_create_equipment(request),
            "shows_guide": shows_button(request),
            "pane": pane,
            "calendar": reservations_calendar_context() if pane == "calendar" else None,
            "calendar_key": CALENDAR_KEY,
            # The Bookings pane's own keys, merged in only when it opens (#627).
            **(reservation_bookings_context(request) if pane == "bookings" else {}),
            **page_setups(request, AdminCapability.Capability.EQUIPMENT, AdminCapability.Capability.SPACE_MANAGER),
        },
    )


@login_required
def hub_equipment_bookings(request: HttpRequest) -> HttpResponse:
    """HTMX partial: the Reservations page's Bookings pane alone (#627), honouring the page's query string.

    The page's Bookings tab loads it the first time a member opens the tab from List or
    Calendar, and the pane reloads its table from it after a late fee refund (``refund-done``).
    """
    return render(request, "hub/partials/reservation_bookings_pane.html", reservation_bookings_context(request))


@login_required
def hub_equipment_calendar_events(request: HttpRequest) -> HttpResponse:
    """HTMX partial: the Reservations calendar's grid and list, for its Week and Month navigation.

    ``?shell=1`` returns the whole calendar (view toggle and legend too), which the page's
    Calendar pane loads the first time a member opens it.
    """
    week_offset, month_offset, event_page = calendar_nav_params(request)
    cal = reservations_calendar_context(week_offset=week_offset, month_offset=month_offset, event_page=event_page)
    if request.GET.get("shell"):
        return render(request, "hub/partials/guild_calendar_app.html", {"cal": cal, "cal_key": CALENDAR_KEY})
    return render(request, "hub/partials/calendar_content.html", cal)


def _form_scope(request: HttpRequest, equipment: Equipment | None = None) -> dict[str, Any]:
    """The ``kinds`` and ``guilds`` kwargs an :class:`EquipmentForm` gets for this request (#502).

    Empty (the full pickers, today's rules) for anyone who may create a tool: full admins,
    EQUIPMENT holders, and, through the manage panel, guild leads and per item managers,
    whose list is empty. A Space Manager's list has no TOOL in it, so they get their kinds
    plus the item's current kind (a tool they manage through a guild still validates) in
    ``Equipment.Kind`` order, and the guilds they lead or staff plus the item's current
    guild, so they cannot file a space under a guild they are not part of and hand its
    management to that guild's staff. Standalone always stays available.
    """
    kinds = creatable_equipment_kinds(request)
    if not kinds or Equipment.Kind.TOOL in kinds:
        return {}
    # A narrowed list only ever comes from the SPACE_MANAGER capability, which lives on the
    # request's linked member, so there is one here.
    member = cast(Member, _get_member(request))
    allowed = set(kinds)
    guild_filter = Q(pk__in=member.staffed_guilds.values("pk"))
    if equipment is not None:
        allowed.add(equipment.kind)
        guild_filter |= Q(pk=equipment.guild_id)
    return {
        "kinds": [value for value in Equipment.Kind.values if value in allowed],
        "guilds": Guild.objects.filter(guild_filter),
    }


@login_required
def hub_equipment_add(request: HttpRequest) -> HttpResponse:
    """The create form, gated on the kinds this request may create (#502).

    Full admins and EQUIPMENT holders create every kind; a Space Manager creates rooms and
    spaces only, under the guilds they lead or staff or standalone, and the form itself
    narrows the pickers and refuses the rest (:func:`_form_scope`). A creator who could
    not otherwise manage what they just made (a Space Manager has no site tier) gets an
    ``EquipmentStaffMembership`` row so the manage page opens for them.
    """
    if not creatable_equipment_kinds(request):
        return HttpResponse("Forbidden", status=403)
    form = EquipmentForm(request.POST or None, request.FILES or None, **_form_scope(request))
    if request.method == "POST" and form.is_valid():
        creator = _get_member(request)
        form.instance.added_by = creator
        equipment = form.save()
        if creator is not None and not can_manage_equipment(request, equipment):
            EquipmentStaffMembership.objects.create(equipment=equipment, member=creator, granted_by=creator)
        messages.success(request, "Equipment added.")
        return redirect("hub_equipment_detail", slug=equipment.slug)
    return render(request, "hub/equipment_add.html", {**_get_hub_context(request), "form": form})


def _equipment_orientation_sections(equipment: Equipment, member: Member | None) -> list[dict[str, Any]]:
    """The equipment page's renderable orientation sections (shared builder underneath).

    Renderable = the equipment's active owned types ∪ any inactive type the member
    still holds a live booking or checkout hold on — retiring a type mid-flow must
    never make a member's Cancel / Resume payment controls vanish (they render the
    state block only; ``bookable()`` already keeps inactive types slot-free).
    """
    from hub.views import _orientation_sections, offer_first_discount
    from membership.models import OrientationSlot

    # Active types first in the owner's order, then any retired one the member is holding
    # (the same pinning rule as the Orientations page, OrientationTypeQuerySet.held_condition).
    types = list(
        equipment.owned_orientation_types.active_or_held_by(member).order_by("-is_active", "sort_order", "name")
    )
    if not types:
        return []
    slots = (
        OrientationSlot.objects.bookable()
        .filter(orientation_type__in=types)
        .with_seat_holding_count()  # is_full reads the annotation: no COUNT per row
        .select_related("orientation_type", "orienter")
        .order_by("starts_at")
    )
    slots_by_type: dict[int, list[Any]] = {}
    for slot in slots:
        # "with Dana" on a manager's personal slot; empty for a shared slot.
        slot.with_display = slot.with_label
        slots_by_type.setdefault(slot.orientation_type_id, []).append(slot)
    # No cap: the guild list's five per page pager bounds the view.
    sections = _orientation_sections(types, member, slots_by_type, slot_cap=None)
    for section in sections:
        # Propose a time (#733): an open section whose every posted time is taken, or that has none.
        open_for_type = not (section["is_oriented"] or section["booking"] or section["hold"])
        no_open_time = all(slot.is_full for slot in section["slots"])
        section["custom_form"], section["custom_amount_form"] = (
            _custom_request_forms(section["type"]) if open_for_type and no_open_time else (None, None)
        )
        offer_first_discount(
            section,
            [slot for slot in section["slots"] if not slot.is_full],
            takes_custom=section["custom_form"] is not None,
        )
    return sections


@login_required
@require_POST
def hub_equipment_orientation_request_custom(request: HttpRequest, slug: str) -> HttpResponse:
    """POST-only — a member proposes their own time for one of the equipment's orientations (#733).

    The guilds' custom request road for an equipment owner: refused unless the equipment
    takes custom requests (:attr:`Equipment.takes_custom_orientation_requests`), so a
    crafted post with the switch off books nothing. The one seat request goes to the
    equipment's managers to confirm, a priced type pays first, and a donation type asks
    for its amount, all through the shared tail (``hub.views._send_custom_request``).
    """
    equipment = get_object_or_404(Equipment.objects.select_related("guild"), slug=slug)
    member = _get_member(request)
    if member is None:
        messages.error(request, "You need a member profile to request an orientation.")
        return _orientation_return(request, equipment)
    if not equipment.takes_custom_orientation_requests:
        messages.error(request, "This equipment isn't taking custom orientation requests right now.")
        return _orientation_return(request, equipment)
    form = OrientationCustomRequestForm(request.POST, equipment=equipment)
    if not form.is_valid():
        messages.error(request, "Pick one of this equipment's orientations and a valid future time.")
        return _orientation_return(request, equipment)
    return _send_custom_request(
        request,
        equipment,
        member,
        form,
        sent_message="Your orientation request was sent. A manager will confirm a time.",
    )


@login_required
def hub_equipment_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """The equipment mini-page — hero, requirements banner, Orientation section, schedule, Staff, About.

    ``?day=YYYY-MM-DD`` opens the schedule on that day (the Reservations calendar links here
    that way), with the week strip paged to show it.
    """
    equipment = get_object_or_404(_equipment_queryset().with_staff(), slug=slug)
    manages = can_manage_equipment(request, equipment)
    if not equipment.is_active and not manages:
        raise Http404("This equipment has been retired.")
    member = _get_member(request)
    day = _parse_day(request.GET.get("day", ""))
    may_reserve = can_reserve_equipment(request, equipment)
    schedule = _schedule_context(
        equipment,
        member,
        week_offset=_strip_week_of(day),
        selected_day=day,
        manages=manages,
        may_reserve=may_reserve,
    )
    schedule["offers_make_event"] = attach_make_event(request, schedule["my_reservations"])
    # The schedule builder already looked the fee up once; the banner state reads the same answer.
    fined = schedule["unpaid_fine"]
    access_state = equipment.access_state(
        member,
        has_unpaid_fee=schedule["unpaid_late_fee"] is not None,
        fined_guild_ids=set() if fined is None else {fined.guild_id},
        may_reserve=may_reserve,
    )
    # One row per unlocking orientation (#656): its live booking, Book link or paused note, way by way (#747).
    orientation_unlock_ways = (
        equipment.orientation_unlock_ways(member)
        if member is not None and access_state == Equipment.AccessState.NEEDS_ORIENTATION
        else []
    )
    unlock_ways = [[unlock.orientation_type for unlock in way] for way in orientation_unlock_ways]
    return render(
        request,
        "hub/equipment_detail.html",
        {
            **_get_hub_context(request),
            **schedule,
            "equipment": equipment,
            "access_state": access_state,
            "orientation_unlocks": [unlock for way in orientation_unlock_ways for unlock in way],
            "orientation_unlock_ways": orientation_unlock_ways,
            # The grouped sentence (#747) only when a way needs several orientations; otherwise today's copy.
            "orientation_requirement_sentence": (
                equipment.requirement_sentence(unlock_ways) if Equipment.ways_are_grouped(unlock_ways) else ""
            ),
            "orientation_sections": _equipment_orientation_sections(equipment, member),
            "can_manage": manages,
            # The agree modal's form (#734), carrying the version this page shows.
            "agreement_form": EquipmentAgreementForm(initial={"fingerprint": equipment.usage_agreement_fingerprint})
            if schedule["awaits_agreement"]
            else None,
        },
    )


def _client_ip(request: HttpRequest) -> str:
    """The IP an agreement is recorded from, read the way :meth:`Member.accept_member_agreement` reads it."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR", "")


@login_required
@require_POST
def hub_equipment_agree(request: HttpRequest, slug: str) -> HttpResponse:
    """POST-only: the member agrees to the equipment's usage agreement (#734), then lands back on its page.

    The posted ``fingerprint`` is the version the member's modal showed; a stale one
    (the agreement changed while they read it) records nothing and says so. A double
    submit records once. Retired equipment 404s for non-managers, like reserving.
    """
    equipment = get_object_or_404(Equipment, slug=slug)
    _require_visible(request, equipment)
    detail_url = reverse("hub_equipment_detail", args=[equipment.slug])
    member = _get_member(request)
    if member is None:
        messages.error(request, "You need a member profile to agree to the usage agreement.")
        return redirect(detail_url)
    form = EquipmentAgreementForm(request.POST)
    if not form.is_valid():
        # The first error of any field: a crafted fingerprint can fail where "agree" passed.
        messages.error(request, str(next(iter(form.errors.values()))[0]))
        return redirect(detail_url)
    try:
        equipment.record_agreement(
            member,
            fingerprint=form.cleaned_data["fingerprint"],
            ip_address=_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    except EquipmentError as exc:
        messages.error(request, str(exc))
        return redirect(detail_url)
    messages.success(request, "Thanks for agreeing. You can reserve a time now.")
    return redirect(f"{detail_url}#equipment-schedule")


def _parse_week_value(raw: str) -> int:
    """A week strip offset from a raw param, defaulting to 0; garbage is 0 (the strip clamps anyway)."""
    return int(raw) if raw.lstrip("-").isdigit() else 0


def _parse_week(request: HttpRequest) -> int:
    """The ?week= strip offset from the query string."""
    return _parse_week_value(request.GET.get("week", "0"))


def _parse_day(raw: str) -> date | None:
    """An ISO ?day= value, or None for absent/garbage (the context picks a default)."""
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _strip_week_of(day: date | None) -> int:
    """The week strip page that shows ``day``: 0 for no day or a past one (the strip clamps past the horizon)."""
    if day is None:
        return 0
    return max((day - timezone.localdate()).days // 7, 0)


def _render_schedule(
    request: HttpRequest,
    equipment: Equipment,
    *,
    week_offset: int = 0,
    selected_day: date | None = None,
) -> HttpResponse:
    """Render the HTMX-swapped schedule partial for the current member."""
    member = _get_member(request)
    manages = can_manage_equipment(request, equipment)
    context = _schedule_context(
        equipment,
        member,
        week_offset=week_offset,
        selected_day=selected_day,
        manages=manages,
        may_reserve=can_reserve_equipment(request, equipment),
    )
    context["offers_make_event"] = attach_make_event(request, context["my_reservations"])
    return render(request, "hub/partials/equipment_schedule.html", context)


def _require_visible(request: HttpRequest, equipment: Equipment) -> None:
    """Raise Http404 when retired equipment is fetched by a non-manager.

    Mirrors the detail page's gate on the schedule/reserve endpoints, so a crafted
    request can neither read a retired tool's roster nor book it.
    """
    if not equipment.is_active and not can_manage_equipment(request, equipment):
        raise Http404("This equipment has been retired.")


@login_required
def hub_equipment_schedule(request: HttpRequest, slug: str) -> HttpResponse:
    """GET — the schedule partial (week strip + day timeline + booking form), HTMX-swapped."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    _require_visible(request, equipment)
    return _render_schedule(
        request,
        equipment,
        week_offset=_parse_week(request),
        selected_day=_parse_day(request.GET.get("day", "")),
    )


@login_required
@require_POST
def hub_equipment_reserve(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — make an instant reservation; re-render the schedule partial with a toast.

    A lost race (or any engine guard) comes back as the friendly error toast plus a
    refreshed start list — the member never sees a dead page, and the strip stays on
    the week they were looking at.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    _require_visible(request, equipment)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    week_offset = _parse_week_value(request.POST.get("week", "0"))
    selected_day = _parse_day(request.POST.get("day", ""))
    if not can_reserve_equipment(request, equipment):
        # Who Can Reserve (#1952), for a preview; the engine refuses the member's own crafted POST the same way.
        response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
        trigger_toast(response, equipment.who_can_reserve_line, "error")
        return response
    form = EquipmentReservationForm(request.POST)
    if not form.is_valid():
        response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
        trigger_toast(response, "Please pick one of the listed times.", "error")
        return response
    starts_at = form.cleaned_data["starts_at"]
    duration = form.cleaned_data["duration_minutes"]
    try:
        # Priced equipment (#749): anything above $0 holds the time and goes to Stripe Checkout. The road follows
        # the credit the page showed (#787); both roads re-read the balance under the equipment lock and refuse
        # when it no longer covers what the page said, so the member never pays a price they were not shown.
        entered = form.amount_cents() if equipment.is_donation else None
        credit = form.cleaned_data["credit_shown"]
        # Dollar credit (#1490 part 7) pays what the hours leave, when ticked; the road follows what the page showed.
        paying = form.credit_choice()
        rest = equipment.checkout_amount_cents(duration, entered, credit_minutes=credit if paying.use_hours else 0)
        if rest - paying.dollars_expected > 0:
            checkout_url = equipment_service.start_reservation_checkout(
                equipment,
                member,
                starts_at,
                duration,
                purpose=form.cleaned_data["purpose"],
                amount_cents=entered,
                credit_expected=credit,
                use_hours=paying.use_hours,
                use_dollars=paying.use_dollars,
                dollars_expected=paying.dollars_expected,
                space=form.space(),
            )
            return _to_checkout(request, equipment, checkout_url, week_offset=week_offset, selected_day=selected_day)
        # The free road: an explicit $0 donation, or nothing for a free item; reserve() re-checks under its lock.
        reservation = equipment_service.reserve(
            equipment,
            member,
            starts_at,
            duration,
            purpose=form.cleaned_data["purpose"],
            donation_cents=entered,
            credit_expected=credit,
            use_hours=paying.use_hours,
            use_dollars=paying.use_dollars,
            dollars_expected=paying.dollars_expected,
            space=form.space(),
        )
    except EquipmentError as exc:
        response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
        trigger_toast(response, str(exc), "error")
        return response
    except Exception:
        logger.exception("Reservation checkout failed for equipment %s.", equipment.pk)
        response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
        trigger_toast(response, "We couldn't start the payment checkout. Please try again in a minute.", "error")
        return response
    local_start = timezone.localtime(reservation.starts_at)
    response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=local_start.date())
    if reservation.is_awaiting_approval:
        trigger_toast(response, "Request sent. We'll email you when a manager decides.", "success")
        return response
    if reservation.is_season:
        trigger_toast(response, f"Reserved for the season, {reservation.season_label}.", "success")
        return response
    trigger_toast(response, f"Reserved. See you {local_start:%A}.", "success")
    return response


def _to_checkout(
    request: HttpRequest, equipment: Equipment, checkout_url: str, *, week_offset: int, selected_day: date | None
) -> HttpResponse:
    """Send the member to Stripe Checkout (#749), like the late fee pay path.

    The Book a Time form posts through htmx, and an XHR cannot follow a cross origin 302, so an
    htmx caller gets the refreshed schedule (showing the hold) with the redirect in
    ``HX-Redirect``; a plain POST gets the 302. This view is POST only, so the header alone
    decides it (a history restore is a GET).
    """
    if request.headers.get("HX-Request") != "true":
        return redirect(checkout_url)
    response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
    response["HX-Redirect"] = checkout_url
    return response


#: What the member hears when their Cancel on an unpaid hold asked Stripe first (#749).
_HOLD_RELEASE_MESSAGES = {
    "released": ("success", "Cancelled. You were not charged."),
    "paid": (
        "info",
        "Your payment already went through, so your reservation is in. Cancel it again for an automatic full refund.",
    ),
    "unknown": ("error", "We couldn't check your payment just now. Try again in a minute."),
}


#: The "paid" message when the paid hold landed as a request on equipment that needs approval (#748).
_HOLD_PAID_REQUEST_MESSAGE = (
    "info",
    "Your payment already went through, so your request is with a manager. We'll email you when they decide.",
)


def _hold_release_message(reservation: EquipmentReservation) -> tuple[str, str]:
    """Ask Stripe and release the member's unpaid hold; return the ``(level, text)`` that says what happened.

    A hold that turns out to be paid is finalized, and the words follow where it landed:
    booked, or waiting for a manager on equipment that needs approval.
    """
    outcome = equipment_service.release_hold_if_unpaid(reservation)
    if outcome == "paid":
        status = EquipmentReservation.objects.values_list("status", flat=True).get(pk=reservation.pk)
        if status == EquipmentReservation.Status.PENDING_APPROVAL:
            return _HOLD_PAID_REQUEST_MESSAGE
    return _HOLD_RELEASE_MESSAGES[outcome]


def _refund_sentence(reservation: EquipmentReservation) -> str:
    """What a cancel's message adds about the automatic refund (#749), with a leading space, or ""."""
    if reservation.refund_outcome == "refunded" and reservation.credit_cents:
        # Each part goes back where it came from (#1490 part 7): credit at once, the card in days.
        credit = f" Your {money_display(reservation.credit_cents)} credit is back on My Tab."
        card = reservation.card_paid_cents
        return f"{credit} Your {money_display(card)} is being refunded to your card." if card else credit
    if reservation.refund_outcome == "refunded":
        return f" Your {reservation.paid_display} is being refunded to your card."
    if reservation.refund_outcome == "failed":
        return f" Your {reservation.paid_display} refund is being processed."
    if reservation.refund_outcome == "kept":
        return f" {reservation.season_payment_kept_sentence}"
    return ""


#: The decline and manager cancel messages' tail when a paid row's refund failed (#749).
_REFUND_FAILED_TAIL = " The refund didn't go through; it is flagged for the Billing Administrators."


@login_required
@require_POST
def hub_equipment_reservation_cancel(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — cancel a reservation: the member's own (no reason), or a manager's (reason required).

    The manage-tab variant is marked by its ``reason`` field: a manager posting it
    takes the manager path even for THEIR OWN row (reason honored, in-progress
    allowed, redirect back to the tab). Deliberately no retired-equipment 404 here —
    a member must always be able to back out of a retired tool's reservation.

    The Reservations page's Bookings tab (#627) posts a ``next``. On the self route that
    makes the answer a full page (a message, then ``next``; a late cancel goes straight to
    Stripe Checkout, which is why that form is unboosted) instead of the schedule partial;
    on the manager route it replaces the manage tab as the landing. Gates unchanged.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    reservation = get_object_or_404(EquipmentReservation, pk=pk, equipment=equipment)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    manager_route = "reason" in request.POST and can_manage_equipment(request, equipment)
    if reservation.member_id == member.pk and reservation.is_awaiting_payment:
        return _release_own_hold(request, equipment, reservation)
    if reservation.member_id == member.pk and not manager_route:
        if "next" in request.POST:
            # A posted next that is not safe still gets a page back, the Bookings tab, never the schedule fragment.
            next_url = _safe_next(request, "") or f"{reverse('hub_equipment_index')}?view=bookings"
            return _self_cancel_to_page(request, reservation, member, next_url)
        return _self_cancel_on_schedule(request, equipment, reservation, member)
    if not can_manage_equipment(request, equipment):
        return HttpResponse("Forbidden", status=403)
    form = EquipmentManagerCancelForm(request.POST)
    back = _safe_next(request, f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=reservations")
    if not form.is_valid():
        messages.error(request, "Please tell the member why.")
        return redirect(back)
    try:
        reservation.cancel(member, reason=form.cleaned_data["reason"], as_manager=True)
    except EquipmentError as exc:
        messages.error(request, str(exc))
        return redirect(back)
    messages.success(request, _manager_cancel_message(reservation, member))
    return redirect(back)


@login_required
@require_POST
def hub_equipment_reservation_end_early(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — the member ends their own in progress booking now and keeps the unused time as credit (#787).

    From the schedule it answers the refreshed partial with a toast; from the Bookings tab (a
    posted ``next``) a message and that page. Every gate is :meth:`EquipmentReservation.end_early`'s,
    so a crafted POST from anyone else, early, or with the switch off is refused with its reason.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    reservation = get_object_or_404(EquipmentReservation, pk=pk, equipment=equipment)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    try:
        minutes = reservation.end_early(member)
    except EquipmentError as exc:
        level, text = "error", str(exc)
    else:
        level, text = "success", f"Ended. {duration_label(minutes)} of credit added."
    if "next" in request.POST:
        getattr(messages, level)(request, text)
        return redirect(_safe_next(request, f"{reverse('hub_equipment_index')}?view=bookings"))
    response = _render_schedule(
        request,
        equipment,
        week_offset=_parse_week_value(request.POST.get("week", "0")),
        selected_day=_parse_day(request.POST.get("day", "")),
    )
    trigger_toast(response, text, level)
    return response


def _self_cancel_on_schedule(
    request: HttpRequest, equipment: Equipment, reservation: EquipmentReservation, member: Member
) -> HttpResponse:
    """A member's own cancel from the schedule: the refreshed partial and a toast, or Stripe for a late fee (#456).

    A paid row's toast names its automatic refund (#749).
    """
    week_offset = _parse_week_value(request.POST.get("week", "0"))
    selected_day = _parse_day(request.POST.get("day", ""))
    try:
        fee = reservation.cancel(member)
    except EquipmentError as exc:
        response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
        trigger_toast(response, str(exc), "error")
        return response
    response = _render_schedule(request, equipment, week_offset=week_offset, selected_day=selected_day)
    if fee is None:
        trigger_toast(response, f"Reservation cancelled.{_refund_sentence(reservation)}", "success")
        return response
    # A late cancel (#456): straight to Stripe Checkout. The modal posts through htmx, and
    # an XHR cannot follow a cross-origin 302, so the redirect rides the HX-Redirect header.
    from billing import late_fees

    try:
        checkout_url = late_fees.start_fee_checkout(fee)
    except Exception:
        logger.exception("Late fee checkout failed for reservation %s.", reservation.pk)
        trigger_toast(
            response,
            "Reservation cancelled. A late cancellation fee applies; use the Pay button to pay it.",
            "info",
        )
        return response
    response["HX-Redirect"] = checkout_url
    return response


def _manager_cancel_message(reservation: EquipmentReservation, manager: Member) -> str:
    """The manager cancel's message: who was told, and what happened to a paid row's refund (#749).

    A manager cancelling their own row emails nobody, so there is nobody to have told.
    """
    own_row = reservation.member_id == manager.pk
    if reservation.refund_outcome == "refunded":
        return (
            "Reservation cancelled. Your payment is being refunded."
            if own_row
            else ("Reservation cancelled. The member has been told and refunded.")
        )
    told = "" if own_row else " The member has been told."
    if reservation.refund_outcome == "failed":
        told += _REFUND_FAILED_TAIL
    if reservation.refund_outcome == "kept":
        # A paid season cancelled after it started (#1095): nothing refunds on its own.
        told += " The season had started, so the payment isn't refunded. An admin can refund it from Payments."
    return f"Reservation cancelled.{told}"


def _release_own_hold(request: HttpRequest, equipment: Equipment, reservation: EquipmentReservation) -> HttpResponse:
    """The member's Cancel on their own unpaid hold (#749): ask Stripe, then release it or keep a paid one.

    From the schedule it answers with the refreshed partial and a toast; with a posted
    ``next`` (the Bookings tab) with a message and a redirect there.
    """
    level, text = _hold_release_message(reservation)
    if "next" in request.POST:
        messages.add_message(request, getattr(messages, level.upper()), text)
        return redirect(_safe_next(request, "") or f"{reverse('hub_equipment_index')}?view=bookings")
    response = _render_schedule(
        request,
        equipment,
        week_offset=_parse_week_value(request.POST.get("week", "0")),
        selected_day=_parse_day(request.POST.get("day", "")),
    )
    trigger_toast(response, text, level)
    return response


def _self_cancel_to_page(
    request: HttpRequest, reservation: EquipmentReservation, member: Member, next_url: str
) -> HttpResponse:
    """A member's own cancel from the Bookings tab (#627): a Django message, then ``next``.

    A late cancel creates the fee as it does from the schedule and sends the member straight
    to Stripe Checkout; the tab's form is unboosted, so the browser follows that redirect.
    """
    from billing import late_fees

    try:
        fee = reservation.cancel(member)
    except EquipmentError as exc:
        messages.error(request, str(exc))
        return redirect(next_url)
    if fee is None:
        messages.success(request, f"Reservation cancelled.{_refund_sentence(reservation)}")
        return redirect(next_url)
    try:
        checkout_url = late_fees.start_fee_checkout(fee)
    except Exception:
        logger.exception("Late fee checkout failed for reservation %s.", reservation.pk)
        messages.info(request, "Reservation cancelled. A late cancellation fee applies; use the Pay button to pay it.")
        return redirect(next_url)
    return redirect(checkout_url)


@login_required
@require_POST
def hub_equipment_hours_save(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — save the whole Hours & Limits tab: the hours formset plus closure + limits.

    One Save for the tab (FRONTEND rule 21); a per-row Delete flips its hidden DELETE
    and resubmits this same form, so closure and limit edits are never lost.
    """
    from membership import orientations

    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    # Read BEFORE the settings form binds: its validation writes the posted value onto
    # this same instance, so a later read could never see the flip.
    was_closed = equipment.is_closed
    hours_formset = EquipmentHoursWindowFormSet(request.POST, initial=equipment.hours_windows(), prefix="hours")
    settings_form = EquipmentSettingsForm(request.POST, instance=equipment)
    if hours_formset.is_valid() and settings_form.is_valid():
        equipment.apply_hours_windows(
            [form.cleaned_data for form in hours_formset if form.cleaned_data and not form.cleaned_data.get("DELETE")]
        )
        settings_form.save()
        if was_closed and not equipment.is_closed:
            # A reopened tool must not sit orientation-empty until the nightly job.
            orientations.generate_slots(equipment=equipment)
        messages.success(request, "Saved.")
        return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=hours")
    return _render_manage(
        request,
        equipment,
        hours_formset=hours_formset,
        settings_form=settings_form,
        active_tab="hours",
    )


def _orientation_tab_context(request: HttpRequest, equipment: Equipment) -> dict[str, Any]:
    """The Orientation tab's lists: pending requests, the Orientation Schedule overview, shared rows, slots.

    The guild Orientations tab's shape, per manager: one overview group per
    ``orienter_members()`` entry with their personal rules, a Former Managers group
    for orphan rules, the shared (orientor-less) rules, and the flat upcoming slot
    list with attendee sub-rows. ``can_edit_others_hours`` gates the whole-schedule
    view and the Runs with picker; a plain manager sees only their own group.
    """
    from hours.days_off import days_off_by_member
    from membership.models import OrientationAvailability, OrientationBooking, OrientationSlot
    from membership.permissions import can_edit_equipment_orienter_hours

    viewer = _get_member(request)
    can_edit_others_hours = can_edit_equipment_orienter_hours(request, equipment, None)
    managers = equipment.orienter_members()
    manager_ids = {member.pk for member in managers}
    rules_by_orienter: dict[int, list[Any]] = {}
    orphan_orienters: dict[int, Any] = {}
    personal_rules = (
        OrientationAvailability.objects.for_equipment(equipment)
        .exclude(orienter=None)
        .select_related("orienter", "orientation_type")
    )
    for rule in personal_rules:
        orienter_id = rule.orienter_id
        assert orienter_id is not None  # guaranteed by the exclude(orienter=None) filter
        rules_by_orienter.setdefault(orienter_id, []).append(rule)
        if orienter_id not in manager_ids:
            orphan_orienters[orienter_id] = rule.orienter
    orienter_overview = [(member, rules_by_orienter.get(member.pk, [])) for member in managers]
    former_managers_overview = sorted(
        ((member, rules_by_orienter[pk]) for pk, member in orphan_orienters.items()),
        key=lambda pair: pair[0].staff_label.lower(),
    )
    shared_rules = list(
        OrientationAvailability.objects.for_equipment(equipment).guild_level().select_related("orientation_type")
    )
    pending_requests = list(
        OrientationBooking.objects.pending()
        .filter(orientation_type__equipment=equipment)
        .select_related("member", "slot", "orientation_type")
        .order_by("slot__starts_at")
    )
    upcoming_slots = list(
        OrientationSlot.objects.filter(orientation_type__equipment=equipment)
        .upcoming()
        .with_active_booking_count()
        .with_pending_hold_count()
        .select_related("orientation_type", "orienter")
        .order_by("starts_at")
    )
    attendees_by_slot: dict[int, list[Any]] = {}
    attendee_rows = (
        OrientationBooking.objects.filter(
            slot__in=[slot.pk for slot in upcoming_slots],
            status__in=[OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED],
        )
        .select_related("member")
        .order_by("requested_at")
    )
    for booking in attendee_rows:
        attendees_by_slot.setdefault(booking.slot_id, []).append(booking)
    for slot in upcoming_slots:
        slot.attendee_bookings = attendees_by_slot.get(slot.pk, [])
    # A manager may post a slot over an existing reservation (they might mean to
    # bump it); such a slot renders muted with "Blocked by ..." and never reaches
    # members (bookable() hides it) until the reservation is cancelled.
    attach_blocking_reservations(upcoming_slots)
    return {
        "orientation_pending_requests": pending_requests,
        "orientation_upcoming_slots": upcoming_slots,
        "orienter_overview": orienter_overview,
        # Each person's upcoming days off (#767), the "Off Nov 26, Dec 25." line under their rules.
        "days_off_by_member": days_off_by_member(managers),
        "former_managers_overview": former_managers_overview,
        "shared_rules": shared_rules,
        "can_edit_others_hours": can_edit_others_hours,
        # Edit Hours on another manager's row opens their My Hours: admins only (#1300, Felix 3).
        "hours_for_others": ViewAs.for_request(request).actual_is_admin,
        "show_my_hours_card": viewer is not None and viewer.pk in manager_ids,
        "viewer_member_pk": viewer.pk if viewer is not None else None,
        "slot_form_locked": not can_edit_others_hours,
    }


def _manage_late_fees(equipment: Equipment) -> list[tuple[Any, Any]]:
    """The equipment's late cancellation fees (#456) newest first, each with its Waive form.

    Its reservations' fees and its owned orientations' fees, in one query carrying what
    each row's label and state read. The form per row has the fee's own prefix so N
    modals on one page never share a field id. Everyone who can open the manage page may
    waive every fee here: they all follow ``can_manage_equipment`` for this equipment.
    """
    from billing.forms import LateFeeWaiveForm
    from billing.models import LateCancellationFee

    fees = (
        LateCancellationFee.objects.filter(
            Q(reservation__equipment=equipment) | Q(orientation_booking__orientation_type__equipment=equipment)
        )
        .select_related(
            "member",
            "waived_by__member",
            "reservation__equipment",
            "orientation_booking__slot",
            "orientation_booking__orientation_type",
        )
        .order_by("-created_at", "-pk")
    )
    return [(fee, LateFeeWaiveForm(fee=fee)) for fee in fees]


def _access_tab_context(
    request: HttpRequest,
    equipment: Equipment,
    *,
    access_form: EquipmentReserveAccessForm | None,
    approve_form: ApprovedReserverAddForm | None,
) -> dict[str, Any]:
    """The Who Can Reserve tab (#1952): the three choices, and Approved Members for whoever may change that list.

    The member picker reads every active member, so it is built only for that card.
    """
    approves = can_approve_reservers(request, equipment)
    return {
        "access_form": access_form
        if access_form is not None
        else EquipmentReserveAccessForm(instance=equipment, lists_approved=approves),
        "approves_reservers": approves,
        "approved_reservers": list(
            AdminCapability.objects.filter(capability=AdminCapability.Capability.RESERVE_LOCATIONS).select_related(
                "member", "granted_by__member"
            )
        )
        if approves
        else [],
        "approve_form": (approve_form if approve_form is not None else ApprovedReserverAddForm()) if approves else None,
        "approve_form_open": approve_form is not None,
    }


def _render_manage(
    request: HttpRequest,
    equipment: Equipment,
    *,
    form: EquipmentForm | None = None,
    staff_add_form: EquipmentStaffAddForm | None = None,
    hours_formset: Any = None,
    settings_form: EquipmentSettingsForm | None = None,
    orientation_types_formset: Any = None,
    orientation_requests_form: EquipmentOrientationRequestsForm | None = None,
    slot_add_form: EquipmentOrientationSlotForm | None = None,
    block_form: EquipmentBlockForm | None = None,
    credit_form: EquipmentCreditForm | None = None,
    access_form: EquipmentReserveAccessForm | None = None,
    approve_form: ApprovedReserverAddForm | None = None,
    active_tab: str = "details",
    agreement_member_count: int | None = None,
) -> HttpResponse:
    """Render the manage panel with the given (possibly error-bearing) forms.

    ``agreement_member_count`` is how many members accepted the saved usage agreement
    (#734); the Details save passes the count it read before its form wrote the posted
    values onto ``equipment``, and every other caller lets it be read here.
    """
    from billing import payouts

    orientation_ctx = _orientation_tab_context(request, equipment)
    if agreement_member_count is None:
        agreement_member_count = equipment.current_agreement_member_count()
    from hub.reservation_bookings import reservation_thread_to_open

    viewer = cast(User, request.user)
    approvals = list(
        equipment.reservations.reservations()
        .awaiting_approval()
        .select_related("member")
        .with_unread_messages_for(viewer)  # the row's New message pill
    )
    # The hub's standard Paginator + table_pagination partial, capped at 25 rows. A request awaiting
    # approval lists in Needs Approval until it is decided (#748); an unpaid hold lists here as
    # Awaiting payment, with no Cancel (#749).
    upcoming = Paginator(
        equipment.reservations.upcoming()
        .reservations()
        .exclude(status=EquipmentReservation.Status.PENDING_APPROVAL)
        .select_related("member")
        .with_credited_unused()  # a credited row offers no Cancel (#787)
        .with_unread_messages_for(viewer),  # the row's New message pill
        25,
    ).get_page(request.GET.get("page", 1))
    upcoming.object_list = list(upcoming.object_list)
    blocks = list(equipment.reservations.upcoming().blocks().select_related("member"))
    attach_make_event(request, [*upcoming.object_list, *blocks])
    return render(
        request,
        "hub/equipment_manage.html",
        {
            **_get_hub_context(request),
            **orientation_ctx,
            **_access_tab_context(request, equipment, access_form=access_form, approve_form=approve_form),
            "equipment": equipment,
            "agreement_member_count": agreement_member_count,
            "form": form if form is not None else EquipmentForm(instance=equipment, **_form_scope(request, equipment)),
            "staff_memberships": list(equipment.staff_memberships.select_related("member", "granted_by")),
            "staff_add_form": staff_add_form
            if staff_add_form is not None
            else EquipmentStaffAddForm(equipment=equipment),
            "hours_formset": hours_formset
            if hours_formset is not None
            else EquipmentHoursWindowFormSet(initial=equipment.hours_windows(), prefix="hours"),
            "settings_form": settings_form if settings_form is not None else EquipmentSettingsForm(instance=equipment),
            # The Pricing card's line under Who gets paid (#749): None while payouts are off or nobody is picked.
            "payee_status": payouts.payee_status(equipment, _get_member(request)),
            "manager_cancel_form": EquipmentManagerCancelForm(),
            "orientation_types_formset": orientation_types_formset
            if orientation_types_formset is not None
            else EquipmentOrientationTypeFormSet(instance=equipment, prefix="otypes"),
            "orientation_requests_form": orientation_requests_form
            if orientation_requests_form is not None
            else EquipmentOrientationRequestsForm(instance=equipment, prefix=EquipmentOrientationRequestsForm.PREFIX),
            # The per type photo field (#502) rejects an oversized file before it posts.
            "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
            "slot_add_form": slot_add_form
            if slot_add_form is not None
            else EquipmentOrientationSlotForm(
                equipment=equipment,
                acting_member=_get_member(request),
                lock_to_acting=orientation_ctx["slot_form_locked"],
            ),
            "manage_reservations": upcoming,
            # The Sessions card (#1096): the latest started sessions here, newest first, while Sessions are on or any exist.
            "manage_sessions": list(
                equipment.reservations.reservations()
                .filter(session_started_at__isnull=False)
                .select_related("member")
                .with_credited_unused()  # the row's "Credited 6h" chip
                .order_by("-session_started_at")[:MANAGE_SESSIONS_SHOWN]
            ),
            # The Needs Approval card (#748), shown while the switch is on or anything still waits.
            "manage_approvals": approvals,
            "show_approvals_card": equipment.requires_approval or bool(approvals),
            # The Block Time card and its Upcoming Blocks list (#657).
            "block_form": block_form if block_form is not None else EquipmentBlockForm(),
            "manage_blocks": blocks,
            # The Give Credit card and Who Has Credit (#787), on hourly items only. A refused grant opens the form.
            # Built only for hourly items: its member list reads every active member.
            "credit_form": (credit_form if credit_form is not None else EquipmentCreditForm())
            if equipment.is_hourly
            else None,
            "credit_form_open": credit_form is not None,
            "credit_holders": Credit.objects.holders(equipment) if equipment.is_hourly else [],
            # The Reservations tab's late fee card (#456): the rows and where its Waive returns to.
            "manage_late_fees": _manage_late_fees(equipment),
            "manage_late_fees_next": f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=reservations",
            "active_tab": active_tab,
            # A message notice or a Send lands here with ?messages=res-<pk>: the Messages modal opens on it.
            "open_reservation_thread": reservation_thread_to_open(request),
            "reservations_tab_url": _manage_reservations_tab(equipment),
        },
    )


@login_required
@require_POST
def hub_equipment_block_add(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — hold a span on the manage tab (#657); a refused block re-renders the card with its message."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    form = EquipmentBlockForm(request.POST)
    if form.is_valid():
        try:
            equipment_service.block_time(
                equipment,
                member,
                form.cleaned_data["starts_at"],
                form.cleaned_data["ends_at"],
                reason=form.cleaned_data["reason"],
                space=form.space(),
            )
        except EquipmentError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Time blocked. Members can't book over it.")
            return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=reservations")
    return _render_manage(request, equipment, block_form=form, active_tab="reservations")


@login_required
@require_POST
def hub_equipment_block_remove(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — release a block (#657): no reason asked, nobody emailed, no fee."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    block = get_object_or_404(EquipmentReservation, pk=pk, equipment=equipment, kind=EquipmentReservation.Kind.BLOCK)
    try:
        block.remove_block(member)
    except EquipmentError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Block removed. The time is open again.")
    return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=reservations")


def _manage_reservations_tab(equipment: Equipment) -> str:
    """The equipment's Manage > Reservations tab, where the credit card's actions land."""
    return f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=reservations"


@login_required
@require_POST
def hub_equipment_credit_add(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — give a member hourly credit (#787): the Give Credit card, or a booking row's Credit Unused Time.

    A post carrying ``reservation`` is the row menu's modal: it credits that booking's unused
    time and lands back on ``next`` with a message. Otherwise it is the card: a refused grant
    re-renders the card with its errors inline.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    raw_reservation = request.POST.get("reservation", "")
    if raw_reservation:
        return _credit_unused_time(request, equipment, member, raw_reservation)
    form = EquipmentCreditForm(request.POST)
    if form.is_valid():
        try:
            credit = equipment_service.grant_credit(
                equipment,
                form.cleaned_data["member"],
                member,
                form.cleaned_data["minutes"],
                note=form.cleaned_data["note"],
            )
        except EquipmentError as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(
                request,
                f"Gave {form.cleaned_data['member'].staff_label} {duration_label(credit.amount)} of credit. They have been emailed.",
            )
            return redirect(_manage_reservations_tab(equipment))
    return _render_manage(request, equipment, credit_form=form, active_tab="reservations")


def _credit_unused_time(request: HttpRequest, equipment: Equipment, manager: Member, raw_pk: str) -> HttpResponse:
    """Credit a started booking's unused time from the row menu's modal (#787); land back on ``next``."""
    next_url = _safe_next(request, f"{reverse('hub_equipment_index')}?view=bookings")
    if not raw_pk.isdigit():
        raise Http404("No such reservation.")
    reservation = get_object_or_404(
        EquipmentReservation.objects.select_related("member"), pk=int(raw_pk), equipment=equipment
    )
    left = reservation.duration_minutes - Credit.objects.credited_on(reservation)
    form = EquipmentCreditUnusedForm(request.POST, limit_minutes=max(left, 0))
    if not form.is_valid():
        messages.error(request, "Pick how many hours to credit, up to what is left on the reservation.")
        return redirect(next_url)
    try:
        credit = equipment_service.grant_credit(
            equipment,
            reservation.member,
            manager,
            form.cleaned_data["minutes"],
            note=form.cleaned_data["note"],
            reservation=reservation,
        )
    except EquipmentError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f"Credited {_first_name(reservation.member)} {duration_label(credit.amount)}. They have been emailed.",
        )
    return redirect(next_url)


@login_required
@require_POST
def hub_equipment_credit_take_back(request: HttpRequest, slug: str, member_pk: int) -> HttpResponse:
    """POST — zero a member's credit on this item (#787), from Who Has Credit's Take back confirm. Nobody is emailed."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    target = get_object_or_404(Member, pk=member_pk)
    try:
        minutes = equipment_service.take_back_credit(equipment, target, member)
    except EquipmentError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Took back {target.staff_label}'s {duration_label(minutes)} of credit.")
    return redirect(_manage_reservations_tab(equipment))


def _first_name(member: Member) -> str:
    """The first word of a member's name, the way a toast names them ("Approved. Jane has been emailed.")."""
    return member.greeting_name.split(" ", 1)[0]


def _decide_target(request: HttpRequest, slug: str, pk: int) -> tuple[EquipmentReservation, Member, str] | HttpResponse:
    """The shared front half of approve and decline (#748): the row, the acting manager and where to land.

    Refuses anyone who cannot manage the equipment with a 403, before anything is read
    about the row, through ``can_manage_equipment`` like every manage action. Lands on a
    safe posted ``next`` (the Bookings tab) or the manage page's Reservations tab.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    reservation = get_object_or_404(
        EquipmentReservation.objects.select_related("member", "equipment"),
        pk=pk,
        equipment=equipment,
        kind=EquipmentReservation.Kind.RESERVATION,
    )
    back = _safe_next(request, f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=reservations")
    return reservation, member, back


@login_required
@require_POST
def hub_equipment_reservation_approve(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — approve a request awaiting approval (#748); no confirm, a toast names who was emailed."""
    target = _decide_target(request, slug, pk)
    if isinstance(target, HttpResponse):
        return target
    reservation, member, back = target
    try:
        reservation.approve(member)
    except EquipmentError as exc:
        messages.error(request, str(exc))
        return redirect(back)
    messages.success(request, f"Approved. {_first_name(reservation.member)} has been emailed.")
    return redirect(back)


@login_required
@require_POST
def hub_equipment_reservation_decline(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — decline a request awaiting approval (#748) with the reason the member will see; frees the time."""
    target = _decide_target(request, slug, pk)
    if isinstance(target, HttpResponse):
        return target
    reservation, member, back = target
    form = EquipmentManagerCancelForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Please tell the member why.")
        return redirect(back)
    try:
        reservation.decline(member, reason=form.cleaned_data["reason"])
    except EquipmentError as exc:
        messages.error(request, str(exc))
        return redirect(back)
    first_name = _first_name(reservation.member)
    if reservation.refund_outcome == "refunded":
        messages.success(request, f"Declined. {first_name} has been emailed and refunded.")
    elif reservation.refund_outcome == "failed":
        messages.success(request, f"Declined. {first_name} has been emailed.{_REFUND_FAILED_TAIL}")
    else:
        messages.success(request, f"Declined. {first_name} has been emailed.")
    return redirect(back)


def _thread_target(request: HttpRequest, pk: int) -> tuple[EquipmentReservation, bool]:
    """The reservation whose thread the request reads or writes, and whether the viewer is the manager side.

    The member who booked is the member side; anyone who may manage the equipment (admins
    included) is the manager side. Anyone else, and any block, gets a 404 as if it did not exist.

    Raises:
        Http404: When the reservation is missing, is a block, or the viewer has no side on it.
    """
    from hub.reservation_bookings import reservation_thread_side

    reservation = get_object_or_404(
        EquipmentReservation.objects.with_thread().select_related("equipment__guild"),
        pk=pk,
        kind=EquipmentReservation.Kind.RESERVATION,
    )
    side = reservation_thread_side(request, reservation)
    if side is None:
        raise Http404("No such reservation.")
    return reservation, side == "staff"


def _thread_home(reservation: EquipmentReservation, *, is_staff: bool) -> str:
    """Where a side's thread lives with its modal open: the manage tab for managers, the Bookings tab for the member."""
    return reservation.staff_messages_url if is_staff else reservation.member_messages_url


@login_required
def hub_equipment_reservation_messages(request: HttpRequest, pk: int) -> HttpResponse:
    """GET — a reservation's messages and the box to write, for the Messages modal; opening marks them read.

    Fetched into the modal by a row's Messages item or by a page arriving with
    ``?messages=res-<pk>``. Viewing tells nobody. A plain GET (a typed address, a history
    restore) is sent to the viewer's page with the modal open, never a bare fragment.
    ``next`` (a local path) is where the composer lands after Send.
    """
    from django.utils.http import url_has_allowed_host_and_scheme

    from hub.forms import ThreadMessageForm

    reservation, is_staff = _thread_target(request, pk)
    if not wants_fragment(request):
        return redirect(_thread_home(reservation, is_staff=is_staff))
    reservation.mark_messages_read(cast(User, request.user))
    next_url = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ""
    return render(
        request,
        "hub/partials/reservation_messages.html",
        {
            "reservation": reservation,
            "thread_messages": reservation.thread(),
            "viewer_is_staff": is_staff,
            "message_form": ThreadMessageForm(auto_id="id_resmsg_%s"),
            "thread_next": next_url,
        },
    )


@login_required
@require_POST
def hub_equipment_reservation_message(request: HttpRequest, pk: int) -> HttpResponse:
    """POST — post a message, with photos, on a reservation's thread; the other side is always told.

    The member who booked writes as the member; a manager or an admin writes as the managers.
    Anyone else gets a 404. Lands on ``next`` when it is a local path, else on the poster's page,
    with ``?messages=res-<pk>`` so the modal opens again on the new message. A refused message
    (a photo over the caps) lands the same way with the reason as an error.
    """
    from hub.forms import ThreadMessageForm
    from hub.views import _with_open_thread

    reservation, is_staff = _thread_target(request, pk)
    back = _with_open_thread(_safe_next(request, _thread_home(reservation, is_staff=is_staff)), reservation.thread_key)
    form = ThreadMessageForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, form.error_summary())
        return redirect(back)
    message = reservation.post_message(
        author=cast(User, request.user), body=form.cleaned_data["body"], photos=form.cleaned_data["photos"]
    )
    messages.success(request, "Sent." + message.told_sentence())
    return redirect(back)


@login_required
def hub_equipment_manage(request: HttpRequest, slug: str) -> HttpResponse:
    """The manage panel — Details, Staff, Who Can Reserve, Hours & Limits, Reservations and Orientation tabs."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    active_tab = request.GET.get("tab", "details")
    if active_tab not in {"details", "staff", "access", "hours", "reservations", "orientation"}:
        active_tab = "details"
    return _render_manage(request, equipment, active_tab=active_tab)


def _require_can_print(request: HttpRequest, equipment: Equipment) -> HttpResponse | None:
    """403 unless the request may print ``equipment``'s QR sheet, with the reason when it is retired.

    The manage gate: ``can_manage_equipment`` already holds everyone ``Equipment.is_run_by``
    names (the tool's staff rows and its guild's lead and staff), plus admins and the
    EQUIPMENT capability. A runner of a retired item hears why it cannot be printed.
    """
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    if equipment.qr_sheet_refusal:
        return HttpResponse(equipment.qr_sheet_refusal, status=403)
    return None


@login_required
def hub_equipment_flyer(request: HttpRequest, slug: str) -> HttpResponse:
    """The equipment QR sheet (#631): one printable Letter page to post at the machine.

    A QR to the equipment page, where a member reserves it or sees the orientation it needs,
    and, when it requires an orientation that is on, a second QR straight to booking it. With
    Sessions on (#1096) the second QR is the session QR instead, and the orientation is named.
    """
    equipment = get_object_or_404(_equipment_queryset().select_related("area"), slug=slug)
    forbidden = _require_can_print(request, equipment)
    if forbidden is not None:
        return forbidden
    return render(
        request,
        "hub/equipment_flyer.html",
        {
            "equipment": equipment,
            "qr_svg": equipment.qr_svg(),
            # The session QR (#1096), only while Sessions are on; "" leaves the sheet as it was.
            "session_qr_svg": equipment.session_qr_svg() if equipment.has_sessions else "",
            "orientations": equipment.qr_sheet_orientations,
            "requirement": equipment.qr_sheet_requirement,
        },
    )


@login_required
def hub_equipment_qr(request: HttpRequest, slug: str, fmt: str) -> HttpResponse:
    """Download the equipment page QR as SVG or PNG, gated like the sheet."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_print(request, equipment)
    if forbidden is not None:
        return forbidden
    if fmt == "svg":
        response = HttpResponse(equipment.qr_svg(), content_type="image/svg+xml")
    elif fmt == "png":
        response = HttpResponse(equipment.qr_png_bytes(), content_type="image/png")
    else:
        raise Http404
    response["Content-Disposition"] = f'attachment; filename="{equipment.slug}-qr.{fmt}"'
    return response


def _details_saved_message(equipment: Equipment, agreement_before: str, agreed_before: int) -> str:
    """The Details save's message: plain "Saved.", or how many members a changed usage agreement asks again (#734)."""
    if not equipment.has_usage_agreement or equipment.usage_agreement_fingerprint == agreement_before:
        return "Saved."
    if not agreed_before:
        return "Saved. Members will agree to the usage agreement before their next reservation."
    people = "1 member" if agreed_before == 1 else f"{agreed_before} members"
    return f"Saved. The usage agreement changed, so {people} who agreed will be asked to agree again."


@login_required
@require_POST
def hub_equipment_details_save(request: HttpRequest, slug: str) -> HttpResponse:
    """POST-only — save the manage panel's Details tab (the same form as the add page)."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    # Read before the form binds: validating writes the posted values onto the instance.
    agreement_before = equipment.usage_agreement_fingerprint
    asked_again = equipment.current_agreement_member_count()
    form = EquipmentForm(request.POST, request.FILES, instance=equipment, **_form_scope(request, equipment))
    if form.is_valid():
        form.save()
        messages.success(request, _details_saved_message(equipment, agreement_before, asked_again))
        return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=details")
    return _render_manage(request, equipment, form=form, active_tab="details", agreement_member_count=asked_again)


@login_required
@require_POST
def hub_equipment_photo_delete(request: HttpRequest, slug: str) -> HttpResponse:
    """POST-only — clear the equipment photo (the ``image_field`` component's delete endpoint)."""
    equipment = get_object_or_404(Equipment, slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    if equipment.photo:
        equipment.photo.delete(save=True)
        messages.success(request, "Photo removed.")
    return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=details")


@login_required
@require_POST
def hub_equipment_staff_add(request: HttpRequest, slug: str) -> HttpResponse:
    """POST-only — grant a member a manager role on this equipment."""
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    form = EquipmentStaffAddForm(request.POST, equipment=equipment)
    if form.is_valid():
        from membership import orientations

        EquipmentStaffMembership.objects.create(
            equipment=equipment,
            member=form.cleaned_data["member"],
            granted_by=_get_member(request),
        ).inherit_waiting_requests()
        # Someone back on the tool finds the hours they left (#1857).
        orientations.resume_equipment_orienter(equipment, form.cleaned_data["member"])
        messages.success(request, "Manager added.")
        return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=staff")
    return _render_manage(request, equipment, staff_add_form=form, active_tab="staff")


@login_required
@require_POST
def hub_equipment_staff_remove(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST-only — remove a member's manager role from this equipment."""
    equipment = get_object_or_404(Equipment, slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    staff = get_object_or_404(EquipmentStaffMembership, pk=pk, equipment=equipment)
    removed_member = staff.member
    member_name = removed_member.staff_label
    staff.delete()
    message = f"{member_name} no longer manages the {equipment.name}."
    # Remove their open times ONLY when they no longer RUN orientations here at all (their hours
    # rows stay for hub_equipment_staff_add to resume, #1857) —
    # they may still be on the owning guild's leadership, and those hours keep generating.
    # is_run_by is the same narrow set generation, the roster, and the booking gate read.
    if not equipment.is_run_by(removed_member):
        from membership import orientations

        _removed, booked_remaining = orientations.retire_equipment_orienter(equipment, removed_member)
        if booked_remaining:
            message += (
                f" They still have {booked_remaining} upcoming booked "
                f"orientation{'' if booked_remaining == 1 else 's'}. Cancel them from the "
                "Upcoming Slots card on the Orientation tab if they won't be run."
            )
    messages.success(request, message)
    return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=staff")


@login_required
@require_POST
def hub_equipment_orientation_types_save(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — save the Orientation Types formset (create/edit/retire/delete).

    Mirrors the guild editor's types save minus slot regeneration (equipment has no
    recurring rules to materialize). The shared base formset supplies both delete
    guards: booking history, and a type some equipment's requirement points at.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    formset = EquipmentOrientationTypeFormSet(request.POST, request.FILES, instance=equipment, prefix="otypes")
    # The custom request switch (#733) saves only when the card that draws it posted.
    requests_form = (
        EquipmentOrientationRequestsForm(
            request.POST, instance=equipment, prefix=EquipmentOrientationRequestsForm.PREFIX
        )
        if EquipmentOrientationRequestsForm.SHOWN_FIELD in request.POST
        else None
    )
    if formset.is_valid() and (requests_form is None or requests_form.is_valid()):
        formset.save()
        if requests_form is not None:
            requests_form.save()
        messages.success(request, "Saved.")
        return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=orientation")
    return _render_manage(
        request,
        equipment,
        orientation_types_formset=formset,
        orientation_requests_form=requests_form,
        active_tab="orientation",
    )


def _shared_rules(equipment: Equipment) -> Any:
    """The rows the Edit Shared Hours modal edits: the tool's shared (orientor-less) rows."""
    from membership.models import OrientationAvailability

    return OrientationAvailability.objects.for_equipment(equipment).guild_level()


@login_required
def hub_equipment_orientation_hours_form(request: HttpRequest, slug: str) -> HttpResponse:
    """Return the Edit Shared Hours modal's formset partial: the tool's shared (orientor-less) rows (HTMX GET).

    A person's own hours are set on My Hours since #1300: ``?orienter=<pk>``, the old Edit Hours,
    redirects there. Gated by ``can_edit_equipment_orienter_hours`` (403 otherwise), as the save is.
    """
    from hours.links import to_my_hours
    from membership.permissions import can_edit_equipment_orienter_hours

    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    if request.GET.get("orienter"):
        return to_my_hours(request, request.GET["orienter"])
    if not can_edit_equipment_orienter_hours(request, equipment, None):
        return HttpResponse("Forbidden", status=403)
    formset = EquipmentOrientationAvailabilityFormSet(
        prefix="modal_rules",
        queryset=_shared_rules(equipment),
        form_kwargs={"equipment": equipment},
    )
    return render(
        request,
        "hub/partials/_orienter_hours_modal_form.html",
        {
            "formset": formset,
            "hours_save_url": reverse("hub_equipment_orientation_hours_save", args=[equipment.slug]),
        },
    )


_EQUIPMENT_SHARED_FAREWELL = (
    "Shared hours deleted. From now on recurring hours are personal. "
    "Use an Any manager one time slot for shared coverage."
)


@login_required
@require_POST
def hub_equipment_orientation_hours_save(request: HttpRequest, slug: str) -> HttpResponse:
    """Save the tool's shared recurring orientation hours from the Edit Shared Hours modal (HTMX POST).

    A posted ``orienter_scope`` (a person's rows, the old Edit Hours) goes to My Hours since #1300,
    saving nothing. ``formset_prefix`` must be ``modal_rules`` on an HTMX request (404 otherwise,
    like the guild modal). Gate is ``can_edit_equipment_orienter_hours``. Deleted rows retire via
    ``retire_rule`` and saved hours materialize slots immediately. A valid save answers 204 +
    ``HX-Redirect`` to the Orientation tab; an invalid one re-renders the bound partial inside the modal.
    """
    from hours.links import to_my_hours
    from membership import orientations
    from membership.permissions import can_edit_equipment_orienter_hours

    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    if request.POST.get("orienter_scope"):
        return to_my_hours(request, request.POST["orienter_scope"])
    if not can_edit_equipment_orienter_hours(request, equipment, None):
        return HttpResponse("Forbidden", status=403)
    is_htmx = bool(request.headers.get("HX-Request"))
    prefix = _personal_hours_prefix(request, is_htmx=is_htmx)
    formset = EquipmentOrientationAvailabilityFormSet(
        request.POST,
        prefix=prefix,
        queryset=_shared_rules(equipment),
        form_kwargs={"equipment": equipment},
    )
    if formset.is_valid():
        deleted_rules, removed, kept = _apply_hours_formset(formset)
        orientations.generate_slots(equipment=equipment)
        shared_emptied = not _shared_rules(equipment).exists()
        messages.success(
            request,
            _hours_save_message(
                deleted_rules=deleted_rules,
                removed=removed,
                kept=kept,
                shared_farewell=_EQUIPMENT_SHARED_FAREWELL if shared_emptied else None,
                card="Upcoming Slots",  # the equipment tab keeps its own card name (#532)
            ),
        )
        response = HttpResponse(status=204)
        response["HX-Redirect"] = f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=orientation"
        return response
    return render(
        request,
        "hub/partials/_orienter_hours_modal_form.html",
        {
            "formset": formset,
            "hours_save_url": reverse("hub_equipment_orientation_hours_save", args=[equipment.slug]),
        },
    )


@login_required
@require_POST
def hub_equipment_orientation_slot_add(request: HttpRequest, slug: str) -> HttpResponse:
    """POST — add a one time MANUAL orientation slot (guild None; Runs with a manager or any manager)."""
    from membership.models import OrientationSlot
    from membership.permissions import can_edit_equipment_orienter_hours

    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    form = EquipmentOrientationSlotForm(
        request.POST,
        equipment=equipment,
        acting_member=_get_member(request),
        lock_to_acting=not can_edit_equipment_orienter_hours(request, equipment, None),
    )
    if form.is_valid():
        slot = form.save(commit=False)
        slot.source = OrientationSlot.Source.MANUAL
        slot.save()
        messages.success(request, "Time added.")
        return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=orientation")
    # Bound re-render: the reveal form comes back OPEN with its errors visible.
    return _render_manage(request, equipment, slot_add_form=form, active_tab="orientation")


@login_required
@require_POST
def hub_equipment_orientation_slot_cancel(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — cancel an orientation slot: full per-booking cancel fan-out + hold release."""
    from membership import orientations
    from membership.models import OrientationSlot

    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    forbidden = _require_can_manage(request, equipment)
    if forbidden is not None:
        return forbidden
    slot = get_object_or_404(OrientationSlot, pk=pk, orientation_type__equipment=equipment)
    orientations.cancel_slot(slot, reason=request.POST.get("reason", ""), actor=cast(User, request.user))
    messages.success(request, "Orientation time cancelled. Everyone booked on it has been notified.")
    return redirect(f"{reverse('hub_equipment_manage', args=[equipment.slug])}?tab=orientation")


# ── Priced reservations (#749): Pay now and the Stripe Checkout landings, the orientation pages' twins ──


@login_required
@require_POST
def hub_equipment_reservation_pay(request: HttpRequest, slug: str, pk: int) -> HttpResponse:
    """POST — Pay now on the member's own unpaid hold: the same live Checkout, never a dead one.

    The button's form is unboosted, so the browser follows the redirect to Stripe. Already
    paid lands on the return page; an expired checkout releases the hold and says so.
    """
    equipment = get_object_or_404(_equipment_queryset(), slug=slug)
    reservation = get_object_or_404(
        EquipmentReservation.objects.select_related("equipment", "member"), pk=pk, equipment=equipment
    )
    member = _get_member(request)
    if member is None or reservation.member_id != member.pk:
        return HttpResponse("Forbidden", status=403)
    detail_url = reverse("hub_equipment_detail", args=[equipment.slug])
    if not reservation.is_awaiting_payment:
        return redirect(detail_url)
    outcome, url = equipment_service.resume_checkout(reservation)
    if outcome == "open":
        return redirect(url)
    if outcome == "paid":
        return redirect(
            "hub_equipment_checkout_return",
            slug=equipment.slug,
            token=equipment_service.make_checkout_token(reservation),
        )
    if outcome == "released":
        messages.info(request, "That checkout expired, so the time was released. Pick a time to start again.")
    else:
        messages.error(request, "We couldn't check your payment just now. Try again in a minute.")
    return redirect(detail_url)


def _checkout_reservation(slug: str, token: str) -> EquipmentReservation | None:
    """The reservation a Checkout token names, or ``None`` for a bad token, a released hold or another item's row."""
    from django.core.signing import BadSignature

    try:
        reservation = equipment_service.read_checkout_token(token)
    except (BadSignature, EquipmentReservation.DoesNotExist):
        return None
    return reservation if reservation.equipment.slug == slug else None


@login_required
def hub_equipment_checkout_return(request: HttpRequest, slug: str, token: str) -> HttpResponse:
    """The Stripe ``success_url`` landing (#749): paid, still finalizing (polls), or a bad token.

    A hold still awaiting payment is checked with Stripe right here and finalized when paid,
    race safe against the webhook, so the member normally sees the result on the first render.
    The htmx poll asks the same URL with ``?n=<count>`` and gets only the card; after about a
    minute it settles on a calm "still processing" card.
    """
    is_fragment = wants_fragment(request)
    template = (
        "hub/partials/equipment_checkout_return_card.html" if is_fragment else "hub/equipment_checkout_return.html"
    )
    poll_count = _parse_week_value(request.GET.get("n", "0"))
    reservation = _checkout_reservation(slug, token)
    if reservation is None:
        return render(request, template, {**_get_hub_context(request), "state": "invalid"}, status=400)
    if reservation.is_awaiting_payment:
        if equipment_service.reconcile_landed_checkout(reservation) in ("finalized", "already"):
            reservation.refresh_from_db()
    if reservation.is_awaiting_payment:
        state = "pending" if poll_count < 20 else "still_processing"
    else:
        state = "booked"
    context = {
        **_get_hub_context(request),
        "state": state,
        "reservation": reservation,
        "equipment": reservation.equipment,
        "token": token,
        "next_poll": poll_count + 1,
    }
    return render(request, template, context)


@login_required
def hub_equipment_checkout_cancelled(request: HttpRequest, slug: str, token: str) -> HttpResponse:
    """The Stripe ``cancel_url`` landing (#749): GET asks, POST releases the hold after asking Stripe.

    The split keeps a browser or mail client prefetch from ever releasing a hold, and the
    POST keeps a paid one whose webhook lags.
    """
    reservation = _checkout_reservation(slug, token)
    if reservation is None:
        return redirect("hub_equipment_index")
    detail_url = reverse("hub_equipment_detail", args=[reservation.equipment.slug])
    if not reservation.is_awaiting_payment:
        return redirect(detail_url)
    if request.method != "POST":
        context = {
            **_get_hub_context(request),
            "state": "cancel_confirm",
            "reservation": reservation,
            "equipment": reservation.equipment,
            "token": token,
        }
        return render(request, "hub/equipment_checkout_return.html", context)
    level, text = _hold_release_message(reservation)
    messages.add_message(request, getattr(messages, level.upper()), text)
    return redirect(detail_url)
