"""The Tours page: the Upcoming and Past tabs with their staff actions (#949), the My Hours tab, and
the Settings tab for admins (#947).

The page is opened from the Tours entry in the sidebar, which every active member has (#1278).
Everything here sits behind :func:`hub.view_as.tour_guide_access_required` (Tour Guides and
admins; anyone else opening a tab lands on Give Tours) or :func:`hub.view_as.fog_admin_required`
(the Settings tab). Give Tours and its Become a Tour Guide are
:func:`hub.view_as.give_tours_access_required` (any active member). Which guide's hours a request
may touch is decided once, in :func:`_target_guide`: a guide their own, an admin anyone who gives
tours, so a guide who names another guide in a POST gets a 403 before any form is read.

The Upcoming and Past tabs list :class:`~tours.models.TourBooking` rows themselves, never the
carved tours, since a booking is matched to its tour by guide and start alone (#948's known limit).
Which booking a request may act on is decided once, in :func:`_staff_booking` (a guide their own,
an admin any), so a forged POST gets the same 403 the page would. Edit Time stays on the tour's own
guide (:func:`_destination_guide`); a tour goes to another guide only by a trade they accept (#1308).
"""

from __future__ import annotations

import secrets
from dataclasses import replace
from functools import wraps
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qsl, urlencode, urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from billing.tour_credits import TourCreditRefusedError, credit_tour_by_admin, recent_joiners
from core.htmx import wants_fragment
from hours.links import my_hours_url
from hub.autosave import autosave_refused, autosave_saved, formset_rows, wants_autosave
from hub.calendar_pages import calendar_nav_params
from hub.toast import trigger_toast
from hub.tutorial import TutorialStep
from hub.view_as import (
    ROLE_ADMIN,
    fog_admin_required,
    give_tours_access_required,
    has_hours_access,
    has_tour_guide_access,
    tour_guide_access_required,
)
from membership import financials
from membership.models import AdminCapability, Member, WikiPage
from membership.permission_setup import SetupState
from membership.permissions import can_edit_wiki_page
from tours import calendar_sync, coverage, google
from tours.availability import OpenTour, open_tours
from tours.booking import (
    GONE_MESSAGE,
    OUTCOMES,
    STAFF_LOCKED_MESSAGES,
    TRADE_REFUSALS,
    GiveRefusedError,
    NotYourTradeError,
    add_tour,
    TourBookingError,
    TourLockedError,
    TradeRefusedError,
    answer_trade,
    cancel_tour_by_staff,
    confirm_tour_request,
    decline_tour_request,
    give_tour,
    lock_for_note,
    mark_tour_outcome,
    offer_take,
    offer_trade,
    propose_tour_time,
    withdraw_trade,
)
from tours.forms import (
    AddTourForm,
    FacilityTourSettingsForm,
    StaffRescheduleForm,
    StaffTourMessageForm,
    TourCalendarChoiceForm,
    TourConfirmModeForm,
    TourNoteForm,
    TourNoticeForm,
    TourPriorityHoursFormSet,
    TourTradeForm,
    TradeNoteForm,
)
from tours.models import (
    MAX_HORIZON_DAYS,
    FacilityTourSettings,
    TourBooking,
    TourBookingNote,
    TourCalendarConnection,
    TourGuideSettings,
    TourPriorityHours,
    guide_filter,
    tour_staff_filter,
)
from tours.leaderboard import PRESETS as LEADERBOARD_PRESETS
from tours.leaderboard import CUSTOM, LeaderboardForm, leaderboard
from tours.priority import tutorial_point
from tours.notify import (
    FollowUpAlreadySentError,
    FollowUpNotSentError,
    ReminderAlreadySentError,
    ReminderNotSentError,
    guide_first_name,
    reminders_sent,
    send_follow_up,
    send_reminder,
    short_when,
    when_label,
)
from tours.picker import build_picker, find_tour, guide_and_start
from tours.setup import become_tour_guide

if TYPE_CHECKING:
    from django.contrib.auth.models import User

#: Members who already have tour hours, whatever their permission says now: an admin can still open them.
_HAS_HOURS = Q(tour_hours__isnull=False)
#: Bookings per page on the Upcoming, Past and Cancelled tabs.
BOOKINGS_PER_PAGE = 25
UPCOMING = "upcoming"
PAST = "past"
CANCELLED = "cancelled"
#: The session key holding the Connect Google Calendar flow's ``state`` (#951), checked on the callback.
GOOGLE_STATE_SESSION_KEY = "tours_google_oauth_state"
#: Where every hours door leads since #1300 part 5.
MY_HOURS = "hours:my_hours"


def _is_admin(request: HttpRequest) -> bool:
    """Whether the request is an admin by the actual role, which may edit anyone's tour hours."""
    view_as = getattr(request, "view_as", None)
    return view_as is not None and view_as.has_actual(ROLE_ADMIN)


def _viewer(request: HttpRequest) -> Member:
    """The signed in member; an account with none has no tour hours of its own (404)."""
    member: Member | None = getattr(request.user, "member", None)
    if member is None:
        raise Http404("This account has no member record.")
    return member


def _setup(request: HttpRequest) -> dict[str, Any]:
    """The top of every Tours tab: the viewer's own Get Set Up card for Tour Guide (#1167), and whether My Hours shows.

    The card is None unless the viewer holds the grant (an admin without it gets no card). The load
    that finishes setup, or first sees it finished, toasts the badge. The My Hours tab is for Full
    Tour Guides and admins (#1451): a Limited Tour Guide has no tour hours.
    """
    member: Member | None = getattr(request.user, "member", None)
    state = SetupState.load(member, AdminCapability.Capability.TOUR_GUIDE) if member is not None else None
    if state is not None and state.just_finished:
        messages.success(request, state.spec.celebration)
    return {"setup": state, "setup_next": request.get_full_path(), "shows_my_hours": _sets_tour_hours(request)}


#: What a Limited Tour Guide's post to a tour hours setting reads (#1451).
LIMITED_HOURS_REFUSAL = "Tour hours are for Full Tour Guides."


def _target_guide(request: HttpRequest, raw: str) -> Member:
    """The guide whose hours this request reads or writes.

    Blank or the viewer's own pk is the viewer, who must be a Full Tour Guide or an admin (#1451: a
    Limited Tour Guide has no tour hours, 403). Anyone else is an admin's choice only (403 for a
    guide), and must give tours or already have tour hours (404 otherwise).
    """
    viewer = _viewer(request)
    if not raw or raw == str(viewer.pk):
        if not _is_admin(request) and not viewer.has_admin_capability(AdminCapability.Capability.FULL_TOUR_GUIDE):
            raise PermissionDenied(LIMITED_HOURS_REFUSAL)
        return viewer
    if not raw.isdigit():
        raise Http404("Unknown guide.")
    if not _is_admin(request):
        raise PermissionDenied("Only an admin can edit another guide's tour hours.")
    candidates = Member.objects.filter(guide_filter() | _HAS_HOURS).distinct()
    return get_object_or_404(candidates, pk=int(raw))


def _sets_tour_hours(request: HttpRequest) -> bool:
    """Whether the viewer has tour hours to open (#1451): a Full Tour Guide or an admin."""
    member: Member | None = getattr(request.user, "member", None)
    full = member is not None and member.has_admin_capability(AdminCapability.Capability.FULL_TOUR_GUIDE)
    return full or _is_admin(request)


def _hours_url(viewer: Member, target: Member) -> str:
    """My Hours for ``target``: the bare URL for the viewer's own, ``?member=`` for anyone else's (#1300)."""
    url = reverse(MY_HOURS)
    return url if target.pk == viewer.pk else f"{url}?member={target.pk}"


@login_required
def tour_hours(request: HttpRequest) -> HttpResponse:
    """The Tours page's old My Hours tab: it lives on My Hours since #1300, so bookmarks and old emails land there.

    ``?guide=<pk>`` (an admin's pick) carries across as ``?member=``, ``?add=`` (a Calendar gap) as it is;
    My Hours decides who may see what. Someone with no My Hours page lands on Give Tours, as the tab sent them.
    """
    if not has_hours_access(request) and not has_tour_guide_access(request):
        return redirect("tours:give")
    params = {"member": request.GET.get("guide", ""), "add": request.GET.get("add", "")}
    query = urlencode({name: value for name, value in params.items() if value})
    url = reverse(MY_HOURS)
    return redirect(f"{url}?{query}" if query else url)


@tour_guide_access_required
@require_POST
def tour_notice_save(request: HttpRequest) -> HttpResponse:
    """Save how far ahead website visitors must book the guide (#1312): the Booking Notice card.

    The card saves itself on change (#1279): an autosave post answers JSON, a refusal a 422 under
    the field. Without the script, a flash and a redirect back to My Hours. An admin sets anyone's
    through the posted ``guide``.
    """
    target = _target_guide(request, request.POST.get("guide", ""))
    instance = TourGuideSettings.objects.filter(guide=target).first() or TourGuideSettings(guide=target)
    form = TourNoticeForm(request.POST, instance=instance)
    if not form.is_valid():
        if wants_autosave(request):
            return autosave_refused(form)
        messages.error(request, str(next(iter(form.errors.values()))[0]))
        return redirect(_hours_url(_viewer(request), target))
    form.save()
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Booking notice saved.")
    return redirect(_hours_url(_viewer(request), target))


@tour_guide_access_required
@require_POST
def tour_confirm_mode_save(request: HttpRequest) -> HttpResponse:
    """Save whether the guide's website bookings wait for their Confirm (#1408): the Confirming Bookings card.

    Built like :func:`tour_notice_save`: the card saves itself on change, an autosave post answers
    JSON and a refusal a 422 under the field; without the script, a flash and a redirect back to
    My Hours. An admin sets anyone's through the posted ``guide``; a guide only their own.
    """
    target = _target_guide(request, request.POST.get("guide", ""))
    instance = TourGuideSettings.objects.filter(guide=target).first() or TourGuideSettings(guide=target)
    form = TourConfirmModeForm(request.POST, instance=instance)
    if not form.is_valid():
        if wants_autosave(request):
            return autosave_refused(form)
        messages.error(request, str(next(iter(form.errors.values()))[0]))
        return redirect(_hours_url(_viewer(request), target))
    form.save()
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Confirming bookings saved.")
    return redirect(_hours_url(_viewer(request), target))


@login_required
def tour_old_hours_editor(request: HttpRequest, pk: int | None = None) -> HttpResponse:
    """Where the old tab's saves and deletes posted (hours, dates, days off): My Hours, which sets them since #1300.

    Nothing is written. ``guide`` posted by an admin's old form carries across as ``?member=``.
    """
    return redirect(my_hours_url(request, request.POST.get("guide", "") or request.GET.get("guide", "")))


@tour_guide_access_required  # a member who gives no tours lands on Give Tours, like every other tab
@fog_admin_required
def tour_settings(request: HttpRequest) -> HttpResponse:
    """The Tours page's Settings tab (admins only): the front desk kiosk link (#950), then horizon,
    notice, cutoff, defaults and the bookings switch.

    Tour Settings save themselves as they are edited (#1279): an autosave post answers JSON, a
    refusal a 422 under the field, which leaves every stored value as it was. Without the
    script, a flash and a redirect, or the tab again with the errors.
    """
    instance = FacilityTourSettings.load()
    form = FacilityTourSettingsForm(request.POST or None, instance=instance)
    if request.method == "POST":
        if form.is_valid():
            form.save()
            if wants_autosave(request):
                return autosave_saved()
            messages.success(request, "Tour Settings saved.")
            return redirect("tours:settings")
        if wants_autosave(request):
            return autosave_refused(form)
    return _settings_page(request, instance, form, _priority_formset(None))


#: The Priority Hours formset's prefix (#1393): the autosave's row key and every row's field names.
PRIORITY_PREFIX = "priority"


def _priority_formset(data: Any) -> Any:
    """The Settings tab's Priority Hours rows (#1393), bound to ``data`` when posted, in week order."""
    return TourPriorityHoursFormSet(
        data,
        queryset=TourPriorityHours.objects.in_week_order().select_related("guide"),
        prefix=PRIORITY_PREFIX,
        form_kwargs={"guides": TourPriorityHours.guide_choices()},
    )


def _settings_page(request: HttpRequest, instance: FacilityTourSettings, form: Any, priority: Any) -> HttpResponse:
    """The Settings tab with its Tour Settings form and Priority Hours rows, either one possibly carrying errors."""
    context = {"form": form, "priority_formset": priority, "kiosk_url": _kiosk_url(instance), **_setup(request)}
    return render(request, "tours/settings.html", context)


@require_POST
@tour_guide_access_required
@fog_admin_required
def tour_priority_hours_save(request: HttpRequest) -> HttpResponse:
    """Save the Settings tab's Priority Hours card (#1393), admins only: add, change and delete rows.

    The card saves itself as it is edited (the formset idiom in FRONTEND.md): the autosave gets
    JSON with each row's pk, a refusal a 422 under the field. Without the script, a flash and a
    redirect, or the tab again with the errors.
    """
    formset = _priority_formset(request.POST)
    if formset.is_valid():
        formset.save()
        if wants_autosave(request):
            return autosave_saved({PRIORITY_PREFIX: formset_rows(formset)})
        messages.success(request, "Priority Hours saved.")
        return redirect("tours:settings")
    if wants_autosave(request):
        return autosave_refused(formset)
    instance = FacilityTourSettings.load()
    return _settings_page(request, instance, FacilityTourSettingsForm(instance=instance), formset)


@tour_guide_access_required
def tour_guide(request: HttpRequest) -> HttpResponse:
    """The Guide tab (#1167): the wiki page an admin linked to Tour Guide."""
    page = WikiPage.guide_page_for(AdminCapability.Capability.TOUR_GUIDE)
    if page is not None:
        page = WikiPage.objects.select_related("updated_by").prefetch_related("facts").get(pk=page.pk)
    return render(
        request,
        "tours/guide.html",
        {
            "tab": "guide",
            "is_admin": _is_admin(request),
            "page": page,
            "facts": list(page.facts.all()) if page is not None else [],
            "toc": page.toc() if page is not None and page.has_written_body else [],
            "can_edit": page is not None and can_edit_wiki_page(request, page),
            **_setup(request),
        },
    )


#: Whether Become a Tour Guide grants (#1278). Off while Felix pauses self serve sign ups: the last
#: tutorial step shows Reach Out to Morlock instead, and a POST that slips through is refused.
BECOME_GUIDE_OPEN = False
#: The toast on Give Tours for a POST to Become a Tour Guide while it is paused.
BECOME_GUIDE_PAUSED_MESSAGE = (
    "Becoming a Tour Guide is paused for now. Reach out to Morlock if you'd like to give tours."
)
#: The toast on My Hours after Become a Tour Guide (#1278).
BECAME_GUIDE_MESSAGE = "You're a Tour Guide now. Every tour shows here, and an email follows with your next steps."
#: The toast for a second Become a Tour Guide that raced the first past the view's check.
ALREADY_GUIDE_MESSAGE = "You're already a Tour Guide."


#: Give Tours' tutorial (#1278), one step per section of the Tour Guide Guide wiki page, drawn by
#: ``hub/partials/_tutorial.html``.
GIVE_TOURS_TUTORIAL = (
    # #1451: becoming a Tour Guide here makes a Limited one, who has no tour hours, so this step says what
    # they do; tour hours are for Full Tour Guides, whom an admin picks.
    TutorialStep(
        "Getting Started",
        (
            "You start by giving tours to people who are already here: friends and family you bring, and walk ins "
            "who pick you at the lobby kiosk.",
            "Every tour shows on the Upcoming tab of the Tours page, with Notes the guides share.",
            "Tours visitors book online go to Full Tour Guides, who set tour hours. An admin can make you one later.",
            "The Calendar tab shows every Full Tour Guide's hours and the days nobody covers yet.",
        ),
    ),
    TutorialStep(
        "When Someone Books",
        (
            "Visitors book an open time inside your hours online at tours.pastlives.space, or at the kiosk in the "
            "lobby.",
            "You get an email, a bell and a push for each booking, and an email and a bell when a visitor moves or "
            "cancels.",
            "A tour booked in your hours is confirmed at once, unless you pick Confirm First on My Hours; then each "
            "booking waits for you to press Confirm or Decline on Upcoming. A confirmed tour goes on your Google Calendar "
            "when you connect one.",
            "Reschedule or cancel from the Upcoming tab: press the ... on the tour for Edit Time, or Cancel "
            "Tour. The visitor is emailed, with your note if you add one.",
            "Can't make one? Trade this tour, on the same menu, offers it to another guide. It stays yours until "
            "they accept.",
        ),
    ),
    TutorialStep(
        "A Tour Day",
        (
            "Visitors get a reminder email on the morning of their tour. One booked after that morning gets none by "
            "itself: press the ... on it under Upcoming, then Send Reminder.",
            'Meet them in the lobby. When they check in at the kiosk you get a bell and a push that says "Your '
            '10:00 tour is here".',
            "Afterwards, mark the tour Attended or No Show on the Past tab.",
        ),
    ),
    TutorialStep(
        "The Lobby Kiosk",
        (
            "The screen in the lobby has two buttons, I Booked a Tour and Schedule a Tour.",
            "Visitors check in with the email they booked with or their name, and the kiosk tells them you will be "
            "right with them.",
            "Walk ins can book an open time right there.",
        ),
    ),
    TutorialStep(
        "Getting Paid",
        (
            "When a visitor you gave a tour to becomes a member, you're paid $50.",
            "Mark each tour Attended on the Past tab: that is the record of who you toured.",
            "Want to stop later? Delete your hours on My Hours, or ask an admin to turn Tour Guide off.",
        ),
    ),
)


def give_tours_tutorial() -> tuple[TutorialStep, ...]:
    """Give Tours' steps with today's Priority Hours (#1393) as When Someone Books' second point, when any are set.

    The point is read from the table (:func:`tours.priority.tutorial_point`, one query), so it never names a guide in code.
    """
    point = tutorial_point()
    if point is None:
        return GIVE_TOURS_TUTORIAL
    setting_up, booking, *rest = GIVE_TOURS_TUTORIAL
    return (setting_up, replace(booking, points=(booking.points[0], point, *booking.points[1:])), *rest)


@give_tours_access_required
def tour_give(request: HttpRequest) -> HttpResponse:
    """Give Tours (#1278): why giving tours is worth it, and the tutorial that ends in Become a Tour Guide.

    Where every member who gives no tours lands from the Tours entry. A Tour Guide or admin who
    opens it sees it too, with Open My Hours in place of the button that grants, or Go to Tours for a
    Limited Tour Guide, who has no tour hours (#1451).
    """
    return render(
        request,
        "tours/give.html",
        {
            "is_guide": has_tour_guide_access(request),
            "shows_my_hours": _sets_tour_hours(request),
            "become_paused": not BECOME_GUIDE_OPEN,
            "tutorial_steps": give_tours_tutorial(),
        },
    )


@give_tours_access_required
@require_POST
def tour_become_guide(request: HttpRequest) -> HttpResponse:
    """Become a Tour Guide, the tutorial's last step (#1278): grant Limited Tour Guide, then Upcoming with a toast.

    Upcoming, not My Hours, since #1451: the grant is Limited, which has no tour hours. A Tour Guide or
    admin pressing it again changes nothing and goes to Upcoming. While :data:`BECOME_GUIDE_OPEN` is off
    it grants nothing and goes back to Give Tours with a toast.
    """
    if has_tour_guide_access(request):
        return redirect("tours:upcoming")
    if not BECOME_GUIDE_OPEN:
        messages.info(request, BECOME_GUIDE_PAUSED_MESSAGE)
        return redirect("tours:give")
    # Two presses racing both pass the check above; the one that loses the lock is told so.
    messages.success(request, BECAME_GUIDE_MESSAGE if become_tour_guide(_viewer(request)) else ALREADY_GUIDE_MESSAGE)
    return redirect("tours:upcoming")


def _kiosk_url(house_rules: FacilityTourSettings) -> str:
    """The link the lobby screen opens once to become the kiosk (#950), or "" before one is made."""
    if not house_rules.kiosk_key:
        return ""
    return f"{settings.TOURS_BASE_URL}{reverse('tours_kiosk:home')}?{urlencode({'key': house_rules.kiosk_key})}"


@fog_admin_required
@require_POST
def tour_kiosk_key(request: HttpRequest) -> HttpResponse:
    """Create the kiosk key, or rotate it (#950): a screen holding the old one shows the public booking page."""
    house_rules = FacilityTourSettings.load()
    rotating = bool(house_rules.kiosk_key)
    house_rules.rotate_kiosk_key()
    if rotating:
        messages.success(request, "Kiosk key rotated. Open the new link on the lobby screen.")
    else:
        messages.success(request, "Kiosk link created. Open it once on the lobby screen.")
    return redirect("tours:settings")


# --- Google Calendar (#951) ---------------------------------------------------------------------
# Open to everyone with a My Hours page since #1300 part 4: an orientor connects their calendar so
# its busy times hide their orientations too. Each lands back on My Hours.


def _calendar_access_required(view_func: Any) -> Any:
    """Anyone with a My Hours page (``has_hours_access``: guides, orientors, admins); anyone else as the Tours gate answers."""
    guarded = tour_guide_access_required(view_func)

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if request.user.is_authenticated and has_hours_access(request):
            return cast(HttpResponse, view_func(request, *args, **kwargs))
        return cast(HttpResponse, guarded(request, *args, **kwargs))

    return wrapper


@_calendar_access_required
def tour_google_connect(request: HttpRequest) -> HttpResponse:
    """Start Connect (or Reconnect) Google Calendar for the signed in guide: a ``state`` in the session, then Google.

    Only ever the viewer's own calendar: Google signs in whoever presses it, so an admin cannot
    connect one for someone else.
    """
    _viewer(request)
    back = MY_HOURS
    if not google.is_configured():
        messages.error(request, "Connecting a Google Calendar is not set up yet.")
        return redirect(back)
    state = secrets.token_urlsafe(32)
    request.session[GOOGLE_STATE_SESSION_KEY] = state
    return redirect(google.authorize_url(state, login_hint=cast("User", request.user).email))


@_calendar_access_required
def tour_google_callback(request: HttpRequest) -> HttpResponse:
    """Where Google sends the guide back: check ``state``, store the connection, land on My Hours.

    The ``state`` is popped from the session first, so it works once. A cancel on Google's screen,
    a ``state`` that does not match, an unticked permission and a Google failure each land on My
    Hours with what to do, never an error page.
    """
    guide = _viewer(request)
    expected = request.session.pop(GOOGLE_STATE_SESSION_KEY, "")
    back = MY_HOURS
    if request.GET.get("error"):
        messages.info(request, "Google Calendar was not connected.")
        return redirect(back)
    state, code = request.GET.get("state", ""), request.GET.get("code", "")
    if not (code and state and expected and secrets.compare_digest(state, expected)):
        messages.error(request, "We could not check that Google sign in. Press Connect Google Calendar to try again.")
        return redirect(back)
    if not google.is_configured():
        messages.error(request, "Connecting a Google Calendar is not set up yet.")
        return redirect(back)
    try:
        calendar_sync.connect_from_code(guide, code)
    except google.GoogleMissingScopeError:
        messages.error(
            request,
            "Google did not share everything tours need. Connect again and leave every box ticked on Google's screen.",
        )
    except google.GoogleError:
        messages.error(request, "We could not connect your Google Calendar. Please try again.")
    else:
        messages.success(
            request,
            "Google Calendar connected. Tours you give will be added to it, and times it shows you busy "
            "are not offered to anyone booking you."
            if has_tour_guide_access(request)
            else "Google Calendar connected. Times it shows you busy are not offered to anyone booking you.",
        )
    return redirect(back)


@_calendar_access_required
@require_POST
def tour_google_calendar(request: HttpRequest) -> HttpResponse:
    """Pick which of the guide's own calendars tours are written to; their upcoming tours move there.

    The picker saves on change (#1279): an autosave post answers JSON, a refusal a 422 under it.
    """
    connection = get_object_or_404(
        TourCalendarConnection, guide=_viewer(request), status=TourCalendarConnection.Status.CONNECTED
    )
    form = TourCalendarChoiceForm(request.POST, connection=connection)
    if not form.is_valid():
        if wants_autosave(request):
            return autosave_refused(form)
        messages.error(request, "Pick one of your calendars from the list.")
        return redirect(MY_HOURS)
    if form.cleaned_data["calendar"] != connection.calendar_id:
        calendar_sync.choose_calendar(connection, form.cleaned_data["calendar"])
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, f"Tours will be written to {connection.calendar_label}.")
    return redirect(MY_HOURS)


@_calendar_access_required
@require_POST
def tour_google_disconnect(request: HttpRequest) -> HttpResponse:
    """Disconnect the guide's Google Calendar (after the confirm): revoke the token at Google and delete it here."""
    connection = get_object_or_404(TourCalendarConnection, guide=_viewer(request))
    if calendar_sync.disconnect(connection):
        messages.success(request, "Google Calendar disconnected. Tours already on it stay there.")
    else:
        messages.info(
            request,
            "Google Calendar disconnected here, but Google did not confirm it. You can also remove Past Lives "
            "from the apps connected to your Google Account.",
        )
    return redirect(MY_HOURS)


# --- Upcoming and Past (#949) ------------------------------------------------------------------


def _list_guide(request: HttpRequest) -> Member | None:
    """Whose bookings the Upcoming and Past tables list (#1274): every guide's (None), or ``?guide=``'s.

    Every Tour Guide sees every guide's bookings, read only on the rows that are not theirs
    (:func:`_may_act`); ``?guide=`` with their own pk is My Tours.
    """
    raw = request.GET.get("guide", "")
    if not raw:
        return None
    if not raw.isdigit():
        raise Http404("Unknown guide.")
    return get_object_or_404(Member, pk=int(raw))


def _filter_guides() -> list[Member]:
    """The table's guide filter: everyone who gives tours, of either tier, and anyone who has bookings, by name."""
    people = Member.objects.filter(tour_staff_filter() | Q(tour_bookings__isnull=False)).distinct()
    return sorted(people, key=lambda member: member.staff_label.casefold())


#: The Upcoming table's status chips (#1274): ``?show=`` and the statuses each one lists (All: every one).
SHOW_CHIPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "all": ("All", ()),
    "requested": ("Requested", (TourBooking.Status.PENDING,)),
    "confirmed": ("Confirmed", (TourBooking.Status.BOOKED,)),
}


def _may_act(request: HttpRequest, booking: TourBooking) -> bool:
    """Whether the viewer may edit, cancel, mark or email the visitor about ``booking``: its guide, or an admin."""
    return _is_admin(request) or booking.guide_id == _viewer(request).pk


def _with_row_rights(request: HttpRequest, bookings: list[TourBooking]) -> list[TourBooking]:
    """Stamp each row with what the viewer may do on it, for its "..." menu (never stored)."""
    viewer = _viewer(request)
    viewer_pk = viewer.pk
    is_admin = _is_admin(request)
    now = timezone.now()
    held = set(viewer.admin_capabilities.values_list("capability", flat=True))
    # Only a Full Tour Guide may take another guide's tour; a Tour Guide of either tier may give one
    # with no guide (#1451, I'm Giving This Tour).
    takes_tours = AdminCapability.Capability.FULL_TOUR_GUIDE in held
    gives_tours = AdminCapability.Capability.TOUR_GUIDE in held
    for booking in bookings:
        booking.can_act = is_admin or booking.guide_id == viewer_pk  # type: ignore[attr-defined]
        # A started tour stays on Upcoming until it ends (#1885): from its start it is marked, no longer
        # moved, traded or cancelled (a walk in under way still may be).
        may_change = not booking.staff_refusal(now)
        booking.has_started = booking.starts_at <= now  # type: ignore[attr-defined]
        booking.can_change = booking.can_act and may_change  # type: ignore[attr-defined]
        booking.can_mark = booking.can_act and booking.has_started and booking.status in TourBooking.COUNTS_AS_TOUR  # type: ignore[attr-defined]
        booking.shows_trade = booking.has_open_trade and may_change  # type: ignore[attr-defined]
        booking.shows_proposal = booking.has_open_proposal and may_change  # type: ignore[attr-defined]
        booking.can_answer = booking.is_request and booking.guide_id == viewer_pk  # type: ignore[attr-defined]
        # Trades between guides (#1308): who the open one waits on answers it, whoever made it may withdraw
        # it, and any Full Tour Guide but the tour's guide may ask to take a booked tour with none open.
        booking.trade_to_name = guide_first_name(booking.trade_to) if booking.has_open_trade else ""  # type: ignore[attr-defined]
        booking.answers_trade = booking.has_open_trade and booking.trade_answerer_id == viewer_pk  # type: ignore[attr-defined]
        booking.withdraws_trade = booking.has_open_trade and booking.trade_asker_id == viewer_pk  # type: ignore[attr-defined]
        booking.can_take = (  # type: ignore[attr-defined]
            takes_tours
            and may_change
            and booking.guide_id is not None
            and booking.guide_id != viewer_pk
            and not booking.has_open_trade
        )
        booking.can_give = gives_tours and booking.can_be_given_by_anyone(now)  # type: ignore[attr-defined]
        # Felix (#1274): any active member may become a Tour Guide (#1278), so a visitor's email and
        # phone reach only their own guide and the admins; never rendered for anyone else.
        booking.can_see_contact = booking.can_act  # type: ignore[attr-defined]
    # Send Reminder (#1722): when this start's reminder went, by hand or by the morning run, in one query.
    reminded = reminders_sent(
        [booking for booking in bookings if (is_admin or booking.guide_id == viewer_pk) and booking.offers_reminder]
    )
    for booking in bookings:
        booking.reminded_at = reminded.get(booking.pk)  # type: ignore[attr-defined]
    return bookings


def _render_bookings(request: HttpRequest, tab: str) -> HttpResponse:
    """One of the table tabs (#1274): every guide's bookings, or one guide's, paged, with each row's menu."""
    now = timezone.now()
    guide = _list_guide(request)
    show = request.GET.get("show", "all") if tab == UPCOMING else "all"
    if show not in SHOW_CHIPS:
        show = "all"
    bookings = TourBooking.objects.select_related(
        "guide", "proposed_guide", "follow_up_sent_by", "trade_to", "cancelled_by__member"
    ).annotate(note_count=Count("notes"))
    if tab == CANCELLED:
        listed = bookings.cancelled()
    else:
        listed = bookings.upcoming(now) if tab == UPCOMING else bookings.past(now)
    if guide is not None:
        listed = listed.filter(guide=guide)
    requested_count = 0
    if tab == UPCOMING:
        requested_count = listed.filter(status=TourBooking.Status.PENDING).count()
        if show != "all":
            listed = listed.filter(status__in=SHOW_CHIPS[show][1])
    page = Paginator(listed, BOOKINGS_PER_PAGE).get_page(request.GET.get("page"))
    listed_bookings = _with_row_rights(request, list(page.object_list))
    TourBooking.attach_shared_with(listed_bookings)
    _count_shared_notes(listed_bookings)
    viewer = _viewer(request)
    params: dict[str, Any] = {"guide": guide.pk if guide else "", "show": show}
    url = reverse(f"tours:{tab}")
    chips = [
        {
            "key": key,
            "label": label,
            "count": requested_count if key == "requested" else 0,
            "url": _with_query(url, {**params, "show": key}),
        }
        for key, (label, _statuses) in SHOW_CHIPS.items()
    ]
    return render(
        request,
        "tours/bookings.html",
        {
            "tab": tab,
            "tab_url": url,
            "is_admin": _is_admin(request),
            "viewer_pk": viewer.pk,
            "page": page,
            "bookings": listed_bookings,
            "filter_guides": _filter_guides(),
            "filter_guide": guide,
            "show": show,
            "chips": chips if tab == UPCOMING else [],
            "is_filtered": guide is not None or show != "all",
            "base_params": _with_query("", params).lstrip("?"),
            "notes_open": _notes_to_open(request),
            "notes_next": request.get_full_path(),
            # Someone from this tour joined (#1711): the members an admin may pick, read once for every row.
            "joiners": list(recent_joiners()) if tab == PAST and _is_admin(request) else [],
            **_setup(request),
        },
    )


def _with_query(url: str, params: dict[str, Any]) -> str:
    """``url`` with ``params``, leaving out blanks and the default ``show=all``."""
    query = {key: value for key, value in params.items() if value and not (key == "show" and value == "all")}
    return f"{url}?{urlencode(query)}" if query else url


def _count_shared_notes(bookings: list[TourBooking]) -> None:
    """A shared request's rows show one Notes thread (#1274), so each counts the whole group's notes (one query)."""
    groups = {booking.request_group for booking in bookings if booking.request_group is not None}
    if not groups:
        return
    counts = dict(
        TourBookingNote.objects.filter(booking__request_group__in=groups)
        .values_list("booking__request_group")
        .annotate(total=Count("pk"))
    )
    for booking in bookings:
        if booking.request_group is not None:
            booking.note_count = counts.get(booking.request_group, 0)  # type: ignore[attr-defined]


def _notes_to_open(request: HttpRequest) -> int | None:
    """The booking whose Notes the page opens on arrival (``?notes=<pk>``, a bell's link), or None."""
    raw = request.GET.get("notes", "")
    if not raw.isdigit() or not TourBooking.objects.filter(pk=int(raw)).exists():
        return None
    return int(raw)


@tour_guide_access_required
def tour_upcoming(request: HttpRequest) -> HttpResponse:
    """The Tours page's first tab: every guide's tours not over yet and open requests, soonest first (#1274: ``?guide=``, ``?show=``)."""
    return _render_bookings(request, UPCOMING)


@tour_guide_access_required
def tour_past(request: HttpRequest) -> HttpResponse:
    """The Past tab: tours that have ended, newest first, each to mark attended or no show."""
    return _render_bookings(request, PAST)


@tour_guide_access_required
def tour_cancelled(request: HttpRequest) -> HttpResponse:
    """The Cancelled tab (#1885): cancelled, declined and lapsed tours, latest first, read only but for Notes."""
    return _render_bookings(request, CANCELLED)


#: Who the Leaderboard refuses, by URL: it has no Give Tours landing like the other tabs (#1711).
LEADERBOARD_REFUSAL = "The Leaderboard is for Tour Guides and admins."


@login_required
def tour_leaderboard(request: HttpRequest) -> HttpResponse:
    """The Leaderboard tab (#1711): tours given, joins, referrals and $ earned per guide, for a date range.

    Tour Guides and admins by the actual role; anyone else gets a 403, not the Give Tours landing.
    """
    if not has_tour_guide_access(request):
        raise PermissionDenied(LEADERBOARD_REFUSAL)
    form = LeaderboardForm(request.GET, today=timezone.localdate())
    form.is_valid()
    selection = form.selection()
    return render(
        request,
        "tours/leaderboard.html",
        {
            "tab": "leaderboard",
            "is_admin": _is_admin(request),
            # Only a holder of Financials settles credits (#1892); for anyone else the tab is their own or refused.
            "can_pay_credits": financials.is_holder(request.user),
            "form": form,
            "selection": selection,
            "board": leaderboard(selection.rng, timezone.now()),
            "presets": [(key, label, urlencode({"range": key})) for key, label in LEADERBOARD_PRESETS if key != CUSTOM],
            **_setup(request),
        },
    )


def _staff_booking(request: HttpRequest, pk: int) -> TourBooking:
    """The booking a row action names: the guide's own, or any for an admin (403 otherwise)."""
    booking = get_object_or_404(TourBooking.objects.select_related("guide", "follow_up_sent_by"), pk=pk)
    if not _is_admin(request) and booking.guide_id != _viewer(request).pk:
        raise PermissionDenied("Only an admin can change another guide's tour.")
    return booking


def _destination_guide(request: HttpRequest, booking: TourBooking, raw: str) -> Member:
    """Whose open tours Edit Time picks from: the booking's own guide, or the viewer's for a tour with none.

    Since #1308 a tour goes to another guide only by a trade they accept, so a posted tour key on
    anyone else's tours is refused (403), whoever posts it.
    """
    own = booking.guide if booking.guide is not None else _viewer(request)
    if raw and raw != str(own.pk):
        raise PermissionDenied("Trade the tour to hand it to another guide.")
    return own


def _staff_tours(booking: TourBooking, guide: Member) -> list[OpenTour]:
    """The guide's open tours a staff member may move the booking to: room for the party, not its own tour.

    No minimum notice (any tour that has not started), within the horizon. A tour another guide's
    booked tour overlaps is left out (#1312: one tour at a time); the booking's own claim never counts.
    """
    today = timezone.localdate()
    return [
        tour
        for tour in open_tours(today, today + timedelta(days=MAX_HORIZON_DAYS), guide=guide, staff=True, moving=booking)
        if tour.seats_left >= booking.party_size
        and not (tour.guide.pk == booking.guide_id and tour.starts_at == booking.starts_at)
    ]


def _render_reschedule(
    request: HttpRequest,
    booking: TourBooking,
    guide: Member,
    *,
    raw_tour: str = "",
    raw_day: str = "",
    form: StaffRescheduleForm | None = None,
    error: str = "",
) -> HttpResponse:
    """The Reschedule modal's body: the guide picker (admins), the date strip and times, or the confirm."""
    tours = _staff_tours(booking, guide)
    chosen = find_tour(tours, raw_tour)
    if chosen is not None and form is None:
        form = StaffRescheduleForm(initial={"tour": chosen.key})
    if chosen is None:
        if form is not None and not error:
            # A refused message on a time that filled or closed meanwhile: say so over the picker.
            error = GONE_MESSAGE
        form = None
    day = f"{timezone.localdate(chosen.starts_at):%Y-%m-%d}" if chosen else raw_day
    is_admin = _is_admin(request)
    return render(
        request,
        "tours/partials/_reschedule.html",
        {
            "booking": booking,
            "when": when_label(booking.starts_at),
            "destination": guide,
            "is_admin": is_admin,
            "picker": build_picker(tours, day),
            "chosen": chosen,
            "chosen_when": when_label(chosen.starts_at) if chosen else "",
            "form": form,
            "error": error,
            "move_url": reverse("tours:booking_reschedule", args=[booking.pk]),
        },
    )


def _request_for_its_guide(request: HttpRequest, pk: int) -> TourBooking:
    """The request a Confirm or Decline names, only for the tour's own guide (#1166).

    Felix's rule overrides the admins see everything one here: an admin sees another guide's
    request on Upcoming but never answers it for them (403).
    """
    booking = get_object_or_404(TourBooking.objects.select_related("guide"), pk=pk)
    if booking.guide_id is None or booking.guide_id != _viewer(request).pk:
        raise PermissionDenied("Only the tour's guide can confirm or decline it.")
    return booking


def _back_url(request: HttpRequest, fallback: str = "tours:upcoming") -> str:
    """The Tours page or Home (#1213) the action came from (htmx's ``HX-Current-URL``), else ``fallback``'s tab."""
    current = request.headers.get("HX-Current-URL", "")
    parts = urlsplit(current)
    same_site = url_has_allowed_host_and_scheme(
        current, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    )
    if same_site and parts.path == reverse("hub_home"):
        # Keep the Home tab (#1360): an admin acting from My Home stays on it, not the Admin tab.
        return f"{parts.path}?{parts.query}" if parts.query else parts.path
    if same_site and parts.path.startswith(reverse("tours:upcoming")):
        return f"{parts.path}?{parts.query}" if parts.query else parts.path
    return reverse(fallback)


def _done(request: HttpRequest) -> HttpResponse:
    """Back to the tab the action came from, where the flash shows as a toast: ``HX-Redirect`` over htmx."""
    url = _back_url(request)
    if request.headers.get("HX-Request") == "true":
        response = HttpResponse(status=204)
        response["HX-Redirect"] = url
        return response
    return redirect(url)


@tour_guide_access_required
def tour_booking_reschedule(request: HttpRequest, pk: int) -> HttpResponse:
    """The Reschedule modal (GET, a fragment) and the move itself (POST), for a guide or an admin.

    The tour's own guide's times only (Edit Time since #1308: another guide gets a tour by a trade).
    GET ``?date=`` picks a day and ``?tour=<key>`` a time, which shows the confirm with the optional
    message to the visitor. The POST asks the visitor first (#1283,
    :func:`tours.booking.propose_tour_time`): the booking keeps its time until they accept, and the
    row shows it waiting. A refusal shows the modal again with why. A posted tour key on another
    guide's tours is a 403 (:func:`_destination_guide`). A plain GET (not htmx) lands on the Upcoming tab.
    """
    booking = _staff_booking(request, pk)
    if request.method != "POST":
        if not wants_fragment(request):
            return redirect("tours:upcoming")
        reason = booking.staff_refusal(timezone.now())
        if reason:
            return render(
                request,
                "tours/partials/_reschedule_locked.html",
                {"booking": booking, "message": STAFF_LOCKED_MESSAGES[reason]},
            )
        guide = _destination_guide(request, booking, request.GET.get("guide", ""))
        return _render_reschedule(
            request, booking, guide, raw_tour=request.GET.get("tour", ""), raw_day=request.GET.get("date", "")
        )
    form = StaffRescheduleForm(request.POST)
    target = guide_and_start(request.POST.get("tour", ""))
    guide = _destination_guide(request, booking, str(target[0].pk) if target else "")
    if target is None:
        return _render_reschedule(request, booking, guide, error=GONE_MESSAGE)
    if not form.is_valid():
        return _render_reschedule(request, booking, guide, raw_tour=form.data["tour"], form=form)
    try:
        proposed = propose_tour_time(
            booking,
            guide=guide,
            starts_at=target[1],
            actor=cast("User", request.user),
            message=form.cleaned_data["message"],
        )
    except TourLockedError as exc:
        messages.error(request, STAFF_LOCKED_MESSAGES[exc.reason])
        return _done(request)
    except TourBookingError as exc:
        return _render_reschedule(request, booking, guide, error=str(exc))
    messages.success(
        request,
        f"We asked {proposed.visitor_name} to move to {short_when(target[1])}. "
        "Their tour stays put until they accept, and you'll hear their answer.",
    )
    return _done(request)


@tour_guide_access_required
@require_POST
def tour_booking_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """Cancel a booking from the Upcoming tab's confirm, with an optional message to the visitor.

    Frees the seats and emails the visitor the cancellation with its calendar update, at any time
    before the tour starts (no cancel cutoff for staff).
    """
    booking = _staff_booking(request, pk)
    form = StaffTourMessageForm(request.POST)
    if not form.is_valid():
        messages.error(request, str(form.errors["message"][0]))
        return _done(request)
    try:
        cancelled = cancel_tour_by_staff(
            booking, actor=cast("User", request.user), message=form.cleaned_data["message"]
        )
    except TourLockedError as exc:
        messages.error(request, STAFF_LOCKED_MESSAGES[exc.reason])
        return _done(request)
    messages.success(
        request, f"{cancelled.visitor_name}'s tour on {short_when(cancelled.starts_at)} is cancelled. We emailed them."
    )
    return _done(request)


@tour_guide_access_required
@require_POST
def tour_booking_confirm(request: HttpRequest, pk: int) -> HttpResponse:
    """Confirm a visitor's request from the Upcoming tab (#1166): it becomes a booked tour, which the
    visitor already held as booked with its calendar invite (#1510)."""
    booking = _request_for_its_guide(request, pk)
    try:
        confirmed = confirm_tour_request(booking, actor=cast("User", request.user))
    except TourLockedError as exc:
        messages.error(request, STAFF_LOCKED_MESSAGES[exc.reason])
        return _done(request)
    # The visitor already holds it as booked (#1510): confirming emails them nothing.
    messages.success(request, f"{confirmed.visitor_name}'s tour on {short_when(confirmed.starts_at)} is confirmed.")
    return _done(request)


@tour_guide_access_required
@require_POST
def tour_booking_decline(request: HttpRequest, pk: int) -> HttpResponse:
    """Decline a visitor's request from the Upcoming tab's confirm (#1166), with an optional message.

    It goes to another free guide when one can take it (#1510), else it is cancelled and its seats freed.
    """
    booking = _request_for_its_guide(request, pk)
    form = StaffTourMessageForm(request.POST)
    if not form.is_valid():
        messages.error(request, str(form.errors["message"][0]))
        return _done(request)
    try:
        declined = decline_tour_request(booking, actor=cast("User", request.user), message=form.cleaned_data["message"])
    except TourLockedError as exc:
        messages.error(request, STAFF_LOCKED_MESSAGES[exc.reason])
        return _done(request)
    when = short_when(declined.starts_at)
    if declined.status == TourBooking.Status.BOOKED:
        messages.success(request, f"{declined.visitor_name}'s tour on {when} went to {declined.guide_first_name}.")
    else:
        messages.success(request, f"{declined.visitor_name}'s request for {when} is declined. We emailed them.")
    return _done(request)


# --- Trades between guides (#1308) -----------------------------------------------------------------


def _render_trade(request: HttpRequest, booking: TourBooking, form: TourTradeForm) -> HttpResponse:
    """Trade this tour's modal body: the guide picker and the note, or why it cannot be traded now."""
    reason = booking.staff_refusal(timezone.now())
    if reason:
        return render(
            request,
            "tours/partials/_reschedule_locked.html",
            {"booking": booking, "message": TRADE_REFUSALS[reason]},
        )
    return render(
        request,
        "tours/partials/_trade.html",
        {
            "booking": booking,
            "when": when_label(booking.starts_at),
            "form": form,
            "trade_url": reverse("tours:booking_trade", args=[booking.pk]),
        },
    )


@tour_guide_access_required
def tour_booking_trade(request: HttpRequest, pk: int) -> HttpResponse:
    """Trade this tour (#1308): the modal (GET, a fragment) and the offer (POST), for its guide or an admin.

    The offer changes neither the guide nor the time; the guide picked accepts it on their Upcoming
    tab. A new offer replaces an open one. A plain GET (not htmx) lands on the Upcoming tab.
    """
    booking = _staff_booking(request, pk)
    if request.method != "POST":
        if not wants_fragment(request):
            return redirect("tours:upcoming")
        return _render_trade(request, booking, TourTradeForm(booking=booking))
    form = TourTradeForm(request.POST, booking=booking)
    if not form.is_valid():
        return _render_trade(request, booking, form)
    to = form.cleaned_data["to"]
    try:
        offer_trade(booking, to=to, actor=cast("User", request.user), note=form.cleaned_data["note"])
    except TradeRefusedError as exc:
        messages.error(request, str(exc))
        return _done(request)
    messages.success(
        request,
        f"We offered {booking.visitor_name}'s tour to {guide_first_name(to)}. It stays yours until they accept.",
    )
    return _done(request)


@tour_guide_access_required
def tour_add(request: HttpRequest) -> HttpResponse:
    """Add a Tour (#1451): a Tour Guide of either tier puts a tour in by hand; an admin may pick any guide.

    Save adds it (:func:`tours.booking.add_tour`) and returns to Upcoming with a toast; a refused form
    comes back with its errors.
    """
    viewer = _viewer(request)
    form = AddTourForm(request.POST or None, viewer=viewer, is_admin=_is_admin(request))
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        booking = add_tour(
            form.visitor(),
            guide=data["tour_guide"],
            starts_at=data["starts_at"],
            party_size=data["party_size"],
            actor=cast("User", request.user),
        )
        messages.success(request, f"Added {booking.visitor_name}'s tour on {when_label(booking.starts_at)}.")
        return redirect("tours:upcoming")
    return render(request, "tours/add.html", {"form": form, **_setup(request)})


@tour_guide_access_required
@require_POST
def tour_booking_give(request: HttpRequest, pk: int) -> HttpResponse:
    """I'm Giving This Tour (#1451): the viewer, a Tour Guide of either tier, becomes the guide of a tour with none."""
    booking = get_object_or_404(TourBooking, pk=pk)
    try:
        give_tour(booking, guide=_viewer(request))
    except GiveRefusedError as exc:
        messages.error(request, str(exc))
        return _done(request)
    messages.success(request, f"{booking.visitor_name}'s tour is yours.")
    return _done(request)


@tour_guide_access_required
@require_POST
def tour_booking_take(request: HttpRequest, pk: int) -> HttpResponse:
    """Take this tour (#1308): ask another guide to give you their booked tour; it moves when they approve."""
    booking = get_object_or_404(TourBooking.objects.select_related("guide"), pk=pk)
    form = TradeNoteForm(request.POST)
    if not form.is_valid():
        messages.error(request, str(form.errors["note"][0]))
        return _done(request)
    try:
        offer_take(booking, taker=_viewer(request), actor=cast("User", request.user), note=form.cleaned_data["note"])
    except TradeRefusedError as exc:
        messages.error(request, str(exc))
        return _done(request)
    messages.success(
        request,
        f"We asked {guide_first_name(booking.guide)} for {booking.visitor_name}'s tour. "
        "It moves to you once they approve.",
    )
    return _done(request)


#: The toast after each answer to a trade (#1308), by (accepted, a take).
_ANSWERED: dict[tuple[bool, bool], str] = {
    (True, False): "{visitor}'s tour on {when} is yours now. We told {visitor_first} who their guide is.",
    (True, True): "{visitor}'s tour on {when} is {taker}'s now. We told {visitor_first} who their guide is.",
    (False, False): "You declined {visitor}'s tour on {when}. It stays with {guide}.",
    (False, True): "{visitor}'s tour on {when} stays yours.",
}


@tour_guide_access_required
@require_POST
def tour_booking_trade_answer(request: HttpRequest, pk: int) -> HttpResponse:
    """Accept Trade or Approve, or Decline (#1308), by the guide the trade waits on only (403 for anyone else, admins included)."""
    booking = get_object_or_404(TourBooking.objects.select_related("guide", "trade_to"), pk=pk)
    answer = request.POST.get("answer", "")
    if answer not in ("accept", "decline"):
        return HttpResponseBadRequest("Unknown answer.")
    was_take, taker, guide = booking.is_take, booking.trade_to, booking.guide
    try:
        answered = answer_trade(
            booking, accept=answer == "accept", key=request.POST.get("trade", ""), answerer=_viewer(request)
        )
    except NotYourTradeError as exc:
        raise PermissionDenied("Only the guide this trade waits on can answer it.") from exc
    except TradeRefusedError as exc:
        messages.error(request, str(exc))
        return _done(request)
    messages.success(
        request,
        _ANSWERED[(answer == "accept", was_take)].format(
            visitor=answered.visitor_name,
            visitor_first=answered.visitor_first_name,
            when=short_when(answered.starts_at),
            taker=guide_first_name(taker),
            guide=guide_first_name(guide),
        ),
    )
    return _done(request)


@tour_guide_access_required
@require_POST
def tour_booking_trade_withdraw(request: HttpRequest, pk: int) -> HttpResponse:
    """Withdraw (#1308): whoever made the open trade, or an admin, takes it back (403 for anyone else)."""
    booking = get_object_or_404(TourBooking.objects.select_related("guide"), pk=pk)
    try:
        withdrawn = withdraw_trade(
            booking, key=request.POST.get("trade", ""), asker=_viewer(request), is_admin=_is_admin(request)
        )
    except NotYourTradeError as exc:
        raise PermissionDenied("Only whoever made this trade can withdraw it.") from exc
    except TradeRefusedError as exc:
        messages.error(request, str(exc))
        return _done(request)
    messages.success(
        request, f"You withdrew the trade of {withdrawn.visitor_name}'s tour on {short_when(withdrawn.starts_at)}."
    )
    return _done(request)


# --- Notes (#1274) ---------------------------------------------------------------------------------


def _notes_context(request: HttpRequest, booking: TourBooking, *, form: TourNoteForm | None = None) -> dict[str, Any]:
    """What the Notes modal draws: the booking's thread and the box, with the visitor switch for whoever may act."""
    may_email = _may_email(request, booking)
    return {
        "booking": booking,
        "thread_messages": list(booking.note_thread().select_related("author").prefetch_related("photos")),
        "note_form": form
        if form is not None
        else TourNoteForm(may_email=may_email, auto_id=f"id_tournote{booking.pk}_%s"),
        "may_email": may_email,
        "email_note": _email_note(request, booking),
        "notes_next": _safe_tours_next(request),
    }


def _email_note(request: HttpRequest, booking: TourBooking) -> str:
    """Why the Notes box offers no email to the visitor, as its note line says it ("" when it does)."""
    if not _may_act(request, booking):
        return "Only the tour's guide or an admin can email the visitor."
    if booking.status == TourBooking.Status.CANCELLED:
        return "This tour is cancelled, so notes stay here."
    if booking.is_shared_request:
        return "Notes can be emailed to the visitor once a guide confirms this request."
    return ""


def _may_email(request: HttpRequest, booking: TourBooking) -> bool:
    """Whether the viewer may email a note to this booking's visitor: they may act on it, and the row allows it."""
    return _may_act(request, booking) and booking.may_email_visitor


def _safe_tours_next(request: HttpRequest) -> str:
    """The bookings table the Notes modal came from (``next``, filters kept), so Add Note lands back on it.

    Anything else, another site or another page, is Upcoming.
    """
    raw = request.POST.get("next") or request.GET.get("next") or ""
    tables = {reverse("tours:upcoming"), reverse("tours:past"), reverse("tours:cancelled")}
    if url_has_allowed_host_and_scheme(raw, allowed_hosts={request.get_host()}) and urlsplit(raw).path in tables:
        return raw
    return reverse("tours:upcoming")


def _with_notes_open(url: str, booking: TourBooking) -> str:
    """``url`` with ``?notes=<pk>`` in place of any it had, so the page opens the Notes modal again."""
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "notes"]
    query.append(("notes", str(booking.pk)))
    return f"{parts.path}?{urlencode(query)}"


@tour_guide_access_required
def tour_booking_notes(request: HttpRequest, pk: int) -> HttpResponse:
    """GET: a booking's notes and the box to add one, for the Notes modal (any Tour Guide or admin).

    A row whose notes moved (a shared request another guide took, #1274) shows the surviving row's.

    A plain GET (a typed address, a history restore) lands on Upcoming with the modal open.
    """
    booking = get_object_or_404(TourBooking.objects.select_related("guide", "notes_moved_to__guide"), pk=pk).note_target
    if not wants_fragment(request):
        return redirect(_with_notes_open(reverse("tours:upcoming"), booking))
    return render(request, "tours/partials/_notes.html", _notes_context(request, booking))


@tour_guide_access_required
@require_POST
def tour_booking_note(request: HttpRequest, pk: int) -> HttpResponse:
    """POST: add a note to a booking; with ``email_visitor`` also email it to the visitor.

    Any Tour Guide or admin may add a note. A row whose notes moved to another row of its resolved
    No preference request posts there (``TourBooking.note_target``). Emailing the visitor is for whoever may act on the
    booking (its guide, or an admin): anyone else asking for it gets a 403, before anything is
    saved. Lands back on the page it came from with the Notes modal open and a flash.
    """
    get_object_or_404(TourBooking, pk=pk)
    with transaction.atomic():
        # The request's rows and then this row are locked before its note target is read, in the
        # order a Confirm or Decline takes them: one that moves the notes meanwhile finishes first,
        # and the note lands on the row they went to, never on the one they left (#1274).
        locked = lock_for_note(pk)
        booking = TourBooking.objects.select_related("guide").get(pk=locked.note_target.pk)
        return _post_note(request, booking)


def _post_note(request: HttpRequest, booking: TourBooking) -> HttpResponse:
    """Add the posted note to ``booking`` (already resolved to its note target, inside the lock)."""
    back = _with_notes_open(_safe_tours_next(request), booking)
    may_email = _may_email(request, booking)
    if request.POST.get("email_visitor") and not may_email:
        raise PermissionDenied(
            "Only the tour's guide or an admin can email its visitor, and not on a shared or cancelled request."
        )
    form = TourNoteForm(request.POST, request.FILES, may_email=may_email)
    if not form.is_valid():
        messages.error(request, f"Not added. {form.error_summary()}")
        return redirect(back)
    note = TourBookingNote.post(
        author=cast("User", request.user),
        body=form.cleaned_data["body"],
        photos=form.cleaned_data["photos"],
        booking=booking,
        sent_to_visitor=bool(form.cleaned_data.get("email_visitor")),
    )
    messages.success(request, "Note added." + note.told_sentence())
    return redirect(back)


# --- Calendar (#1274) -------------------------------------------------------------------------------


@tour_guide_access_required
def tour_calendar(request: HttpRequest) -> HttpResponse:
    """The Calendar tab: every guide's hours and tours on the shared calendar, and the days nobody covers."""
    week_offset, month_offset, event_page = calendar_nav_params(request)
    return render(
        request,
        "tours/calendar.html",
        {
            "tab": "calendar",
            "is_admin": _is_admin(request),
            "cal": coverage.calendar_context(
                viewer=_viewer(request),
                is_admin=_is_admin(request),
                week_offset=week_offset,
                month_offset=month_offset,
                event_page=event_page,
            ),
            "gaps": coverage.open_hours(),
            "horizon_days": FacilityTourSettings.load().booking_horizon_days,
            **_setup(request),
        },
    )


@tour_guide_access_required
def tour_calendar_events(request: HttpRequest) -> HttpResponse:
    """The Calendar tab's grid and list for its Week and Month navigation (htmx); a plain GET lands on the tab."""
    if not wants_fragment(request):
        return redirect("tours:calendar")
    week_offset, month_offset, event_page = calendar_nav_params(request)
    cal = coverage.calendar_context(
        viewer=_viewer(request),
        is_admin=_is_admin(request),
        week_offset=week_offset,
        month_offset=month_offset,
        event_page=event_page,
    )
    return render(request, "hub/partials/calendar_content.html", cal)


def _with_setup_finished(request: HttpRequest, booking: TourBooking, outcome: str, text: str) -> str:
    """The Attended toast, plus the badge line when this tour finishes the guide's Get Set Up (#1167).

    Only the guide's own mark celebrates; an admin marking someone else's tour finishes their
    setup quietly, and the guide sees the toast on their next visit.
    """
    if outcome != TourBooking.Status.ATTENDED or booking.guide is None or booking.guide.user_id != request.user.pk:
        return text
    state = SetupState.load(booking.guide, AdminCapability.Capability.TOUR_GUIDE)
    if state is None or not state.just_finished:
        return text
    return f"{text} {state.spec.celebration}"


@tour_guide_access_required
@require_POST
def tour_booking_mark(request: HttpRequest, pk: int) -> HttpResponse:
    """Mark a tour that has started attended or no show (``outcome``); over htmx the row comes back with a toast."""
    booking = _staff_booking(request, pk)
    outcome = request.POST.get("outcome", "")
    if outcome not in OUTCOMES:
        return HttpResponseBadRequest("Unknown outcome.")
    try:
        booking = mark_tour_outcome(booking, outcome, actor=cast("User", request.user))
    except TourLockedError as exc:
        text, tone = STAFF_LOCKED_MESSAGES[exc.reason], "error"
        booking.refresh_from_db()
    else:
        label = "attended" if outcome == TourBooking.Status.ATTENDED else "a no show"
        text, tone = f"{booking.visitor_name} marked {label}.", "success"
        text = _with_setup_finished(request, booking, outcome, text)
    return _past_row_response(request, booking, text, tone)


@tour_guide_access_required
@require_POST
def tour_booking_follow_up(request: HttpRequest, pk: int) -> HttpResponse:
    """Send the Tour Follow Up email from the Past tab (#1345); over htmx the row comes back with a toast.

    A No Show tour is refused (400). A plain post sends only a tour never sent one (a stale page or a
    double click sends nothing and the row comes back as it is); ``again=1``, posted only by Send
    Follow Up Again's confirm, sends once more. A send that fails records nothing and says so.
    """
    booking = _staff_booking(request, pk)
    if not booking.offers_follow_up:
        return HttpResponseBadRequest("A follow up goes only to a tour that ran.")
    try:
        send_follow_up(booking, sender=_viewer(request), again=request.POST.get("again") == "1")
    except FollowUpAlreadySentError:
        text, tone = f"The follow up already went on {booking.follow_up_day}.", "info"
    except FollowUpNotSentError:
        text, tone = "The follow up did not send. Try again in a moment.", "error"
    else:
        text, tone = f"Follow up sent to {booking.visitor_name}.", "success"
    return _past_row_response(request, booking, text, tone)


#: Who may record a credit from a Past row (#1711): the refusal a guide's crafted post gets.
JOINED_REFUSAL = "Only an admin can record a tour credit."


@tour_guide_access_required
@require_POST
def tour_booking_joined(request: HttpRequest, pk: int) -> HttpResponse:
    """Someone from this tour joined (#1711): an admin picks the member, and the tour's guide gets the $50 credit.

    Admins only (403 for a guide). The rules and the guide's notice are :func:`billing.tour_credits.credit_tour_by_admin`'s;
    a refusal comes back as the toast, naming why. Over htmx the row comes back as the Past tab's other actions do.
    """
    if not _is_admin(request):
        raise PermissionDenied(JOINED_REFUSAL)
    booking = get_object_or_404(TourBooking.objects.select_related("guide"), pk=pk)
    raw = request.POST.get("member", "")
    if not raw.isdigit():
        return _past_row_response(request, booking, "Pick the member who joined.", "error")
    member = get_object_or_404(Member, pk=int(raw))
    try:
        credit = credit_tour_by_admin(booking, member)
    except TourCreditRefusedError as exc:
        return _past_row_response(request, booking, str(exc), "error")
    text = f"$50 tour credit recorded for {credit.earner.staff_label}: {member.staff_label} joined from this tour."
    return _past_row_response(request, booking, text, "success")


@tour_guide_access_required
@require_POST
def tour_booking_reminder(request: HttpRequest, pk: int) -> HttpResponse:
    """Send the visitor's tour reminder now from the Upcoming tab (#1722); over htmx the row comes back with a toast.

    Only a booked tour not yet started with a visitor email (400 otherwise). A plain post sends only when
    this start's reminder has not gone (a stale page or a double click sends nothing); ``again=1``, posted
    only by Send Reminder Again's confirm, sends once more. A send that fails counts as nothing sent.
    """
    booking = _staff_booking(request, pk)
    if not booking.offers_reminder:
        return HttpResponseBadRequest("A reminder goes only to a booked tour that has not started.")
    try:
        send_reminder(booking, again=request.POST.get("again") == "1")
    except ReminderAlreadySentError:
        sent_at = reminders_sent([booking])[booking.pk]
        text, tone = f"The reminder already went on {date_format(timezone.localtime(sent_at), 'M j')}.", "info"
    except ReminderNotSentError:
        text, tone = "The reminder did not send. Try again in a moment.", "error"
    else:
        text, tone = f"Reminder sent to {booking.visitor_name}.", "success"
    return _row_response(request, booking, text, tone, UPCOMING)


#: The flash level a Past tab action's toast tone becomes on a plain post.
_FLASH_LEVELS: dict[str, int] = {"success": messages.SUCCESS, "info": messages.INFO, "error": messages.ERROR}


def _past_row_response(request: HttpRequest, booking: TourBooking, text: str, tone: str) -> HttpResponse:
    """A started tour's action's answer, on the tab listing it (#1885: Upcoming until it ends, then Past)."""
    tab = UPCOMING if booking.table_url_name(timezone.now()) == "tours:upcoming" else PAST
    return _row_response(request, booking, text, tone, tab)


def _row_response(request: HttpRequest, booking: TourBooking, text: str, tone: str, tab: str) -> HttpResponse:
    """A row action's answer on ``tab``: the row and a toast over htmx, else a flash and that tab."""
    tab_url = f"tours:{tab}"
    if request.headers.get("HX-Request") != "true":
        messages.add_message(request, _FLASH_LEVELS[tone], text)
        return redirect(_back_url(request, tab_url))
    booking.note_count = booking.note_thread().count()  # type: ignore[attr-defined]
    response = render(
        request,
        "tours/partials/_booking_row.html",
        {
            "booking": _with_row_rights(request, [booking])[0],
            "tab": tab,
            "notes_next": _back_url(request, tab_url),
            "is_admin": _is_admin(request),
            "viewer_pk": _viewer(request).pk,
        },
    )
    trigger_toast(response, text, tone)
    return response
