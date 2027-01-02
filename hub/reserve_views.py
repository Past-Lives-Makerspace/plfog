"""The guide's page and its live day check (#1952, part 3). What it offers and how it saves is ``hub/reserve_guide.py``."""

from __future__ import annotations

import json
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET

from hub.event_media_views import event_media_context
from hub.forms import CommunityEventForm, RoomReservationForm, equipment_hour_choices
from hub.reserve_guide import (
    DETAILS,
    REVIEW,
    START,
    WHERE,
    EventRoad,
    Guide,
    GuideItem,
    What,
    shown_day,
    event_error_steps,
    room_error_steps,
)
from hub.views import _event_photo_context, _get_hub_context
from membership.models import CommunityEvent, EquipmentError, EquipmentReservation, Member

_AUDIENCE_HINTS = {
    CommunityEvent.GoogleCalendarTarget.MEMBER.value: "Goes on the members Google calendar.",
    CommunityEvent.GoogleCalendarTarget.PUBLIC.value: "Goes on the public Google calendar.",
}
_KIND_HINTS = {
    CommunityEvent.EventType.GUILD_MEETING.value: "Your guild is told.",
    CommunityEvent.EventType.COMMUNITY.value: "A workshop, show or social.",
}
_GUILD_HINT = "Whose event is this? Pick No guild for a makerspace wide one. A guild meeting needs a guild."
_STEP_TITLES = {START: "Start", WHERE: "Where and When", DETAILS: "Event Details", REVIEW: "Review"}


@login_required
def hub_reserve(request: HttpRequest) -> HttpResponse:
    """The guide: one page of steps, and one POST that saves. Forbidden to someone with nothing to do in it.

    ``?what=``, ``?guild=`` and ``?from=`` are what the page that opened it knew; ``?step=where`` opens the second
    step. A refused save answers 200 with everything typed, on the step with the problem.
    """
    guide = Guide(request)
    if not guide.choices:
        return HttpResponseForbidden("Forbidden")
    if request.method == "POST":
        what = request.POST.get("what", "")
        if what not in {value for value, _label, _hint in guide.choices}:
            return HttpResponseForbidden("Forbidden")
        if what == What.EVENT:
            return _save_event(request, guide)
        return _save_reservation(request, guide, what)
    what = guide.asked(request.GET.get("what", ""))
    step = WHERE if what and request.GET.get("step") == "where" else START
    return _render(request, guide, what=what, step=step)


@login_required
@require_GET
def hub_reserve_day(request: HttpRequest) -> HttpResponse:
    """The Where and When step's day and clash message for what is being typed. Writes nothing; 403 like the guide."""
    guide = Guide(request)
    if request.GET.get("what") not in {value for value, _label, _hint in guide.choices}:
        return HttpResponseForbidden("Forbidden")
    return render(request, "hub/partials/_reserve_day.html", {"panel": guide.day_panel(request.GET)})


def _save_event(request: HttpRequest, guide: Guide) -> HttpResponse:
    """Make the event by this person's own road, or come back on the step that was refused."""
    road = cast(EventRoad, guide.road)  # Start offers an event only with one
    form = road.form(request.POST, request.FILES)
    if form.is_valid() and road.save(request, form):
        return redirect(road.done_url(form.instance))
    return _render(request, guide, what=What.EVENT, event_form=form, error_steps=event_error_steps(form))


def _save_reservation(request: HttpRequest, guide: Guide, what: str) -> HttpResponse:
    """Book the room, or open the item's own page when it is a tool or needs more than a time."""
    item = guide.item(request.POST.get("item", ""), tool=what == What.TOOL)
    if item is not None and (item.is_tool or item.opens_own_page):
        return redirect(item.page_url(shown_day(request.POST.get("starts_at", "")[:10])))
    form = RoomReservationForm(request.POST, rooms=guide.room_queryset())
    member = guide.member
    if form.is_valid() and item is not None and member is not None:
        booked = _book(form, item, member)
        if booked is not None:
            _say_booked(request, booked)
            return redirect(item.page_url(timezone.localdate(booked.starts_at)))
    return _render(request, guide, what=what, room_form=form, error_steps=room_error_steps(form))


def _book(form: RoomReservationForm, item: GuideItem, member: Member) -> EquipmentReservation | None:
    """The reservation, or None with the service's refusal on the form."""
    try:
        return item.book(member, form)
    except EquipmentError as exc:
        form.add_error(None, str(exc))
        return None


def _say_booked(request: HttpRequest, booked: EquipmentReservation) -> None:
    if booked.is_awaiting_approval:
        # The item was switched to needing approval while the guide was open.
        messages.success(request, "Request sent. We'll email you when a manager decides.")
        return
    messages.success(request, f"{booked.equipment.name} is reserved for {booked.purpose}.")


def _render(
    request: HttpRequest,
    guide: Guide,
    *,
    what: str,
    step: int = START,
    event_form: CommunityEventForm | None = None,
    room_form: RoomReservationForm | None = None,
    error_steps: list[int] | None = None,
) -> HttpResponse:
    """The page, blank or holding a refused post."""
    steps = error_steps or []
    refused = event_form or room_form
    typed = request.POST if refused is not None else {}
    road = guide.road
    if event_form is None and road is not None:
        event_form = road.form()
    if room_form is None:
        room_form = RoomReservationForm(rooms=guide.room_queryset(), initial={"item": guide.starting_room})
    # One Space switch serves both answers: the refused form's own, else the event's or the reservation's blank one.
    space_form: Any = refused or event_form or room_form
    panel = guide.day_panel(typed) if refused is not None else None
    event = CommunityEvent()
    config = {
        "what": what,
        "phase": steps[0] if steps else step,
        "errorSteps": steps,
        "startsAt": typed.get("starts_at", ""),
        "endsAt": typed.get("ends_at", ""),
        "spaceTouched": refused is not None,
        "proposalPublishes": road is not None and road.publishes_proposal,
    }
    return render(
        request,
        "hub/reserve_guide.html",
        {
            **_get_hub_context(request),
            "guide": guide,
            "road": road,
            "form": event_form,
            "room_form": room_form,
            "space_form": space_form,
            "panel": panel,
            # A refusal the panel does not repeat (the time came free again, or the room changed) is still said.
            "where_error": "" if panel is None or panel.refuses else _where_error(event_form, room_form),
            "event": event,
            "tabs": list(_STEP_TITLES.items()),
            "times": equipment_hour_choices(),
            "time_errors": [*refused["starts_at"].errors, *refused["ends_at"].errors] if refused is not None else [],
            "details_errors": _details_errors(event_form),
            "config": config,
            "config_json": json.dumps(config),
            "audience_hints": _AUDIENCE_HINTS,
            "kind_hints": _KIND_HINTS,
            "guild_hint": "Your event goes on this guild's calendar." if road and road.must_pick_guild else _GUILD_HINT,
            "lost_photos": bool(request.FILES) and refused is not None,
            **_event_photo_context(),
            **event_media_context(event),
        },
    )


def _details_errors(event_form: CommunityEventForm | None) -> list[str]:
    """The event form's errors that belong to no field, without the taken room, which the day panel says."""
    if event_form is None:
        return []
    taken = event_form.room_check.refusal if event_form.room_check is not None else ""
    return [str(error) for error in event_form.non_field_errors() if str(error) != taken]


def _where_error(event_form: CommunityEventForm | None, room_form: RoomReservationForm) -> str:
    """What a save said about the time, from whichever form was posted."""
    if event_form is not None and event_form.room_check is not None and event_form.room_check.refuses:
        return event_form.room_check.refusal
    return " ".join(str(error) for error in room_form.non_field_errors())
