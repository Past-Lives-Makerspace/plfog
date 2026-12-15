"""My Hours (#1300, parts 3 and 4): one person's week and hours, and editing them.

Reached from the places hours were set before it (part 5): the Tours page's My Hours tab, a guild's
or tool's Orientation Schedule, Manage Bookings' Your Hours; there is no sidebar link (Felix, 2026-11-23). Gated by :func:`hub.view_as.hours_access_required`. Whose hours a request
reads or writes is decided once, in :func:`_target`: a person their own, an admin anyone who has a
My Hours page or has hours (``member``, from the query or the POST). Nobody else edits anyone's
hours, leads included (Felix, 2026-11-23).

Every Week and Available On save themselves as they are edited (#1279's idiom, ``hub.autosave``):
each is one formset form (``hours.forms``), checked and written under the person's lock. + Add
Dates posts once, all or nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from datetime import date, timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBase
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from hours.days_off import DayOffForm, remove_day_off, still_booked
from hours.edit import and_list, gives_tours, held_owners
from hours.follow import lock_person
from hours.forms import MAX_DATES_AHEAD, AddDatesForm, AtOnceForm, Context, HoursSetFormSet, hours_formset
from hours.models import DayOff, Hours, OrientationsAtOnce
from hours import open_all
from hours.page import KIND_CLASSES, TOURS_KEY, MyHours, hours_people_q
from hub.autosave import autosave_refused, autosave_saved, wants_autosave
from hub.calendar_pages import calendar_nav_params
from hub.forms import half_hour_time_choices
from hub.toast import trigger_toast
from hub.view_as import ViewAs, has_hours_access, has_tour_guide_access, hours_access_required
from membership.models import AdminCapability, Member
from membership.permission_setup import SetupState
from tours import google
from tours.forms import TourCalendarChoiceForm, TourConfirmModeForm, TourNoticeForm
from tours.models import FacilityTourSettings, TourCalendarConnection, TourGuideSettings
from tours.priority import my_hours_notes

#: How the admin's Whose hours picker names each person's Google Calendar (#951, from the Tours page's guide picker).
CALENDAR_STATE_LABELS: dict[str, str] = {
    TourCalendarConnection.Status.CONNECTED: "Calendar connected",
    TourCalendarConnection.Status.BROKEN: "Calendar needs reconnecting",
}
NO_CALENDAR_LABEL = "No calendar"


def _people() -> Any:
    """Everyone an admin may pick: who has a My Hours page, and anyone who still has hours."""
    return Member.objects.filter(hours_people_q() | Q(hours__isnull=False)).distinct()


def _viewer(request: HttpRequest) -> Member:
    viewer: Member | None = getattr(request.user, "member", None)
    if viewer is None:
        raise Http404("This account has no member record.")
    return viewer


def _target(request: HttpRequest, raw: str) -> Member:
    """The person whose hours this request reads or writes: the viewer, or an admin's pick (403 for anyone else)."""
    viewer = _viewer(request)
    if not raw or raw == str(viewer.pk):
        return viewer
    if not ViewAs.for_request(request).actual_is_admin:
        raise PermissionDenied("Only an admin can see or change someone else's hours.")
    if not raw.isdigit():
        raise Http404("Unknown member.")
    return get_object_or_404(_people(), pk=int(raw))


def _context(target: Member) -> Context:
    return Context(
        member=target, gives_tours=gives_tours(target), owners=held_owners(target), defaults=FacilityTourSettings.load()
    )


def _page_url(request: HttpRequest, target: Member) -> str:
    base = reverse("hours:my_hours")
    return base if target.pk == _viewer(request).pk else f"{base}?member={target.pk}"


def _kind_css(page: MyHours, context: Context) -> dict[str, str]:
    """Each kind's colour: the week's own, then the next in turn for a guild or tool not offered yet."""
    css = {kind.key: kind.css for kind in page.kinds}
    css.setdefault(TOURS_KEY, "pl-kind--tours")
    taken = len([key for key in css if key != TOURS_KEY])
    for owner in context.owners:
        if owner.key not in css:
            css[owner.key] = KIND_CLASSES[taken % len(KIND_CLASSES)]
            taken += 1
    return css


def _calendar(target: Member, form: AddDatesForm) -> dict[str, object]:
    """What the Add Dates calendar (``plTourDates``) draws: the pickable range, days with hours, days off, picks."""
    today = timezone.localdate()
    last = today + timedelta(days=MAX_DATES_AHEAD)
    dated = Hours.objects.filter(member=target, date__range=(today, last)).values_list("date", flat=True)
    off: set[date] = set()
    for day_off in DayOff.objects.filter(member=target, ends_on__gte=today, starts_on__lte=last):
        day = max(day_off.starts_on, today)
        while day <= min(day_off.ends_on, last):
            off.add(day)
            day += timedelta(days=1)
    return {
        "today": today.isoformat(),
        "last": last.isoformat(),
        "dated": sorted({day.isoformat() for day in dated if day is not None}),
        "off": sorted(day.isoformat() for day in off),
        "picked": form.picked_iso,
    }


def _tour_guide_setup(request: HttpRequest, viewer: Member) -> dict[str, Any]:
    """The viewer's own Tour Guide Get Set Up card (#1167), as the Tours page's My Hours tab had it above its hours.

    None unless they hold the grant. The load that finishes setup, or first sees it finished, toasts the badge.
    """
    state = SetupState.load(viewer, AdminCapability.Capability.TOUR_GUIDE)
    if state is not None and state.just_finished:
        messages.success(request, state.spec.celebration)
    return {"setup": state, "setup_next": request.get_full_path()}


def _day_to_add(raw: str) -> date | None:
    """The ``?add=YYYY-MM-DD`` day a Tours Calendar gap links with (#1274), when Add Dates may pick it; else None."""
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        return None
    today = timezone.localdate()
    return day if today <= day <= today + timedelta(days=MAX_DATES_AHEAD) else None


def _times_to_add(request: HttpRequest) -> dict[str, str]:
    """The ``?from=HH:MM&until=HH:MM`` an Open Tour Hours range links with (#1721), each kept only when a From/Until choice."""
    slots = {value for value, _ in half_hour_time_choices(required=True)}
    picked = {"start_time": request.GET.get("from", ""), "end_time": request.GET.get("until", "")}
    return {name: value for name, value in picked.items() if value in slots}


def _picker(viewer: Member) -> list[dict[str, Any]]:
    """The admin's Whose hours picker: everyone else, each with their Google Calendar's state when it is set up."""
    people = sorted(_people().exclude(pk=viewer.pk), key=lambda m: m.staff_label.casefold())
    states: dict[int, str] = {}
    if google.is_configured():
        states = dict(TourCalendarConnection.objects.filter(guide__in=people).values_list("guide_id", "status"))
    return [
        {
            "pk": person.pk,
            "name": person.staff_label,
            "calendar": CALENDAR_STATE_LABELS.get(states.get(person.pk, ""), NO_CALENDAR_LABEL)
            if google.is_configured()
            else "",
        }
        for person in people
    ]


def limited_guides_see_card(view_func: Callable[..., HttpResponse]) -> Callable[..., HttpResponseBase]:
    """My Hours for a Limited Tour Guide with no other hours (#1451): a card saying tour hours are Full's.

    A GET from someone :func:`hub.view_as.hours_access_required` would refuse but who is a Tour Guide
    (Limited, since a Full one has a page) shows that card, with no editor; everyone else goes
    through the gate as before. Only a GET: their POSTs to My Hours stay 403s.
    """
    guarded = hours_access_required(view_func)

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponseBase:
        if (
            request.method in ("GET", "HEAD")
            and request.user.is_authenticated
            and not has_hours_access(request)
            and has_tour_guide_access(request)
        ):
            return render(request, "hours/limited_guide.html")
        return guarded(request, *args, **kwargs)

    return wrapper


@limited_guides_see_card
def my_hours(request: HttpRequest) -> HttpResponse:
    """My Hours: the week, Every Week, Available On, Days Off, Google Calendar, for an orientor Orientations at Once and, for a guide, Booking Notice.

    ``?member=<pk>`` is an admin's pick of whose hours; ``?week_offset=<n>`` moves the week;
    ``?add=YYYY-MM-DD`` (a gap on the Tours Calendar) opens + Add Dates with that day picked, and its
    ``&from=HH:MM&until=HH:MM`` (an Open Tour Hours range, #1721) sets From and Until.
    """
    target = _target(request, request.GET.get("member", ""))
    add = _day_to_add(request.GET.get("add", ""))
    return _render(request, target, add=add, add_times=_times_to_add(request) if add is not None else {})


def _render(
    request: HttpRequest,
    target: Member,
    *,
    weekly: HoursSetFormSet | None = None,
    dated: HoursSetFormSet | None = None,
    add_dates: AddDatesForm | None = None,
    refused: bool = False,
    day_off_form: DayOffForm | None = None,
    add: date | None = None,
    add_times: dict[str, str] | None = None,
) -> HttpResponse:
    viewer = _viewer(request)
    is_admin = ViewAs.for_request(request).actual_is_admin
    week_offset, _, _ = calendar_nav_params(request)
    page = MyHours.for_member(target, week_offset=week_offset)
    base = reverse("hours:my_hours")
    who = "" if target.pk == viewer.pk else f"member={target.pk}&"
    context = _context(target)
    add_dates = add_dates or AddDatesForm(context=context)
    if add is not None and not add_dates.is_bound:
        add_dates.picked = [add]
        add_dates.initial.update(add_times or {})
    is_self = target.pk == viewer.pk
    connection = TourCalendarConnection.objects.filter(guide=target).first()
    guide_settings = TourGuideSettings.objects.filter(guide=target).first()
    return render(
        request,
        "hours/my_hours.html",
        {
            "page": page,
            "target": target,
            "is_self": target.pk == viewer.pk,
            "is_admin": is_admin,
            "picker": _picker(viewer) if is_admin else [],
            "prev_week_url": f"{base}?{who}week_offset={week_offset - 1}",
            "next_week_url": f"{base}?{who}week_offset={week_offset + 1}",
            "weekly_formset": weekly or hours_formset(context, dated=False),
            "dated_formset": dated or hours_formset(context, dated=True),
            "summaries": {str(row.hours.pk): row for row in [*page.weekly, *page.dated]},
            "kind_css": _kind_css(page, context),
            "add_dates": add_dates,
            "add_dates_open": add_dates.is_bound or add is not None,
            "add_dates_calendar": _calendar(target, add_dates),
            "hours_refused": refused,
            "day_off_form": day_off_form or DayOffForm(member=target),
            "open_day_off": day_off_form is not None,
            "gcal_form": TourCalendarChoiceForm(connection=connection)
            if is_self and context.gives_tours and connection is not None and not connection.is_broken
            else None,
            "notice_form": TourNoticeForm(instance=guide_settings),
            "confirm_form": TourConfirmModeForm(instance=guide_settings),
            "at_once_form": AtOnceForm(
                instance=OrientationsAtOnce.objects.filter(member=target).first() or OrientationsAtOnce(member=target)
            )
            if context.owners
            else None,
            "gcal_configured": google.is_configured(),
            "open_kinds": open_all.kinds(target, gives_tours=context.gives_tours, owners=context.owners),
            "priority_notes": my_hours_notes(target, is_self=is_self) if page.gives_tours else [],
            **(_tour_guide_setup(request, viewer) if is_self else {"setup": None}),
        },
    )


@hours_access_required
@require_POST
def hours_save(request: HttpRequest) -> HttpResponse:
    """Save Every Week (``list=weekly``) or Available On (``list=dated``): every row that changed, in one POST.

    The posted ``member`` is checked before anything is read. Valid and invalid alike are checked
    and written under the person's lock. An autosave post answers JSON (each row's set id in posted
    order, rows deleted elsewhere under ``gone``, a 422 keyed by field otherwise); without the
    script, a flash and a redirect, or the page again with the refused rows open.
    """
    target = _target(request, request.POST.get("member", ""))
    dated = request.POST.get("list") == "dated"
    with transaction.atomic():
        lock_person(target.pk)
        formset = hours_formset(_context(target), dated=dated, data=request.POST)
        saved = formset.is_valid()
        if saved:
            formset.save()
    if wants_autosave(request):
        if not saved:
            return autosave_refused(formset)
        gone = formset.gone_rows
        prefix = "dated" if dated else "weekly"
        response = autosave_saved({prefix: formset.rows()}, gone={prefix: gone} if gone else None)
        if gone:
            trigger_toast(
                response, "Some of these hours were deleted elsewhere, so they are gone from this page.", "info"
            )
        return response
    if not saved:
        if dated:
            return _render(request, target, dated=formset, refused=True)
        return _render(request, target, weekly=formset, refused=True)
    messages.success(request, "Hours saved.")
    return redirect(_page_url(request, target))


@hours_access_required
@require_POST
def dates_add(request: HttpRequest) -> HttpResponse:
    """+ Add Dates: the same hours, open to the same kinds, on every date picked; all of them or none.

    Valid: "Added 3 dates." and back to the page. Invalid: the page again with the panel open, the
    picks and fields kept, and each problem named with its date.
    """
    target = _target(request, request.POST.get("member", ""))
    with transaction.atomic():
        lock_person(target.pk)
        form = AddDatesForm(request.POST, context=_context(target))
        saved = form.is_valid()
        added = len(form.save()) if saved else 0
    if not saved:
        return _render(request, target, add_dates=form)
    messages.success(request, f"Added {added} date{'' if added == 1 else 's'}.")
    return redirect(_page_url(request, target))


def _day_off_modal(request: HttpRequest, target: Member, form: DayOffForm) -> HttpResponse:
    return render(
        request,
        "hours/partials/_day_off_form.html",
        {"target": target, "is_self": target.pk == _viewer(request).pk, "day_off_form": form, **_booked(form)},
    )


def _booked(form: DayOffForm) -> dict[str, object]:
    """The still booked lines for the days the form names so far, and whether it is one day."""
    chosen = form.chosen()
    if chosen is None:
        return {"booked": None, "one_day": True}
    return {"booked": still_booked(form.member, *chosen), "one_day": chosen[0] == chosen[1]}


@hours_access_required
def day_off_preview(request: HttpRequest) -> HttpResponse:
    """GET ``member``, ``day_off-starts_on``, ``day_off-ends_on``: the still booked line, swapped into the open modal."""
    target = _target(request, request.GET.get("member", ""))
    form = DayOffForm(request.GET, member=target)
    return render(request, "hours/partials/_day_off_impact.html", _booked(form))


@hours_access_required
@require_POST
def day_off_save(request: HttpRequest) -> HttpResponse:
    """Add Day Off: one day or a run of days for every kind. Bookings already made stay booked; nothing is emailed.

    Valid: a flash, then ``HX-Redirect`` back to the page over HTMX (a plain redirect otherwise).
    Invalid: the modal body again with its errors over HTMX, or the page with the modal open.
    """
    target = _target(request, request.POST.get("member", ""))
    is_htmx = request.headers.get("HX-Request") == "true"
    with transaction.atomic():
        lock_person(target.pk)
        form = DayOffForm(request.POST, member=target)
        saved = form.is_valid()
        day_off = form.save() if saved else None
    if day_off is None:
        if is_htmx:
            return _day_off_modal(request, target, form)
        return _render(request, target, day_off_form=form)
    messages.success(request, f"Day off saved: {day_off.label}. Anything already booked stays booked.")
    url = _page_url(request, target)
    if is_htmx:
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


@hours_access_required
@require_POST
def day_off_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete a day off (after the confirm): the person's own, or anyone's for an admin (403 otherwise)."""
    day_off = get_object_or_404(DayOff, pk=pk)
    target = _target(request, str(day_off.member_id))
    with transaction.atomic():
        lock_person(target.pk)
        remove_day_off(day_off)
    messages.success(request, "Day off deleted. Those days are offered again.")
    return redirect(_page_url(request, target))


@hours_access_required
@require_POST
def open_all_save(request: HttpRequest) -> HttpResponse:
    """Open All Hours To (#1354): the posted ``kind`` on every set of the person's hours that lacks it.

    Only a kind the person gives (``open_all.kinds``); anything else is a 403. Under the person's
    lock. Back to the page with how many sets opened and each skipped set with its reason.
    """
    target = _target(request, request.POST.get("member", ""))
    context = _context(target)
    with transaction.atomic():
        lock_person(target.pk)
        found = {
            kind.key: kind for kind in open_all.kinds(target, gives_tours=context.gives_tours, owners=context.owners)
        }
        kind = found.get(request.POST.get("kind", ""))
        if kind is None:
            raise PermissionDenied("Only a kind these hours may offer can be opened on them.")
        result = open_all.open_all(target, kind, defaults=context.defaults)
    if result.opened:
        sets = "set" if result.opened == 1 else "sets"
        messages.success(request, f"{result.label} opened on {result.opened} {sets} of hours.")
    elif not result.skipped:
        messages.info(request, f"Every set of hours already offers {result.label}.")
    if result.skipped:
        count = len(result.skipped)
        by_reason: dict[str, list[str]] = {}
        for where, why in result.skipped:
            by_reason.setdefault(why, []).append(where)
        named = " ".join(f"{and_list(wheres)}: {why}" for why, wheres in by_reason.items())
        messages.warning(request, f"{result.label} not opened on {count} set{'' if count == 1 else 's'}. {named}")
    return redirect(_page_url(request, target))


@hours_access_required
@require_POST
def at_once_save(request: HttpRequest) -> HttpResponse:
    """Save Orientations at Once (#1681): how many members the person orients at the same time.

    The person's own, or anyone's for an admin (``member``); someone who gives no orientations is a
    403. Written under the person's lock, so a booking checking the limit waits. The card saves itself
    on change: an autosave post answers JSON, a refusal a 422 under the field; without the script, a
    flash and a redirect back to My Hours.
    """
    target = _target(request, request.POST.get("member", ""))
    if not held_owners(target):
        raise PermissionDenied("Only someone who gives orientations sets how many they run at once.")
    with transaction.atomic():
        lock_person(target.pk)
        instance = OrientationsAtOnce.objects.filter(member=target).first() or OrientationsAtOnce(member=target)
        form = AtOnceForm(request.POST, instance=instance)
        saved = form.is_valid()
        if saved:
            form.save()
    if not saved:
        if wants_autosave(request):
            return autosave_refused(form)
        messages.error(request, str(next(iter(form.errors.values()))[0]))
        return redirect(_page_url(request, target))
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Orientations at once saved.")
    return redirect(_page_url(request, target))
