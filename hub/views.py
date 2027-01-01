"""Views for the member hub."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from django.utils import timezone as dj_timezone

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, Min, Prefetch, Q, QuerySet
from django.forms import BaseForm, BaseInlineFormSet, BaseModelFormSet
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.formats import date_format
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST, require_http_methods

from billing import fines
from billing.exceptions import NoPaymentMethodError, TabLimitExceededError, TabLockedError
from billing.models import BillingSettings, Tab, TabCharge
from classes.access import class_access
from classes.models import Category, ClassOffering
from core.htmx import wants_fragment
from core.features import features_for, is_on
from core.models import (
    BiometricCredential,
    FeedbackRequest,
    HeroCropMixin,
    QueuedDiscordMessage,
    SiteConfiguration,
)
from hub.member_actions import MemberMenu
from hub.permission_setup_views import page_setups
from hours.links import to_my_hours
from hub.view_as import (
    ALL_ROLES,
    ROLE_ADMIN,
    ROLE_GUEST,
    ROLE_MEMBER,
    SESSION_ROLE_KEY,
    ViewAs,
    fog_admin_required,
    has_council_secretary_access,
)
from hub.forms import (
    BetaFeedbackForm,
    FeedbackCommentForm,
    CalendarFeedFormSet,
    CommunityEventForm,
    DeleteAccountConfirmForm,
    DiscordGuildEmojiFormSet,
    EventDateForm,
    EventGuestRSVPForm,
    EventMemberRSVPForm,
    GuildEditForm,
    GuildRoleFormSet,
    GuildStaffTitleForm,
    ManageCmsForm,
    ManageFeaturesForm,
    MarkOrientedForm,
    MemberAdminEditForm,
    MemberAgreementSettingsForm,
    MemberBadgesForm,
    MemberCapabilitiesForm,
    MemberGuildLeadForm,
    MemberGuildStaffForm,
    MemberContactForm,
    MemberContactFormSet,
    MemberSkillForm,
    NotificationEmailForm,
    OrientationRecordForm,
    PasswordSignInForm,
    OrgInfoPageForm,
    ProfileSettingsForm,
    FeatureAccessAddForm,
    FeatureSwitchFormSet,
    ScheduledJobStateFormSet,
    SiteSettingsForm,
    SkillSuggestionForm,
    SlideshowSettingsForm,
    SlideshowSlideFormSet,
    SlideshowZoneFormSet,
    TourSettingsForm,
    TourStateForm,
    VotePreferenceForm,
)
from hub.autosave import autosave_refused, autosave_saved, formset_rows, wants_autosave
from hub.event_media_views import event_media_context
from hub.toast import trigger_toast
from hub.calendar_entries import calendar_day
from hub.calendar_window import CALENDAR_PAGE_SIZE, calendar_window, calendar_window_context
from membership import financials, staff_onboarding
from membership.cycle import get_cycle_context
from membership.vote_calculator import compute_live_standings, compute_new_votes_since
from membership.models import (
    AdminCapability,
    AnnouncementDraft,
    AnnouncementDraftQuerySet,
    CommunityEvent,
    Equipment,
    FundingSnapshot,
    Guild,
    GuildMailingListOptOut,
    GuildMembership,
    GuildStaffMembership,
    HelpCategory,
    LeadershipBadge,
    LeadershipListing,
    LeadershipPage,
    LeadershipTab,
    Member,
    MemberContact,
    MemberSkill,
    OrgInfoPage,
    OrientationRecord,
    OrientationType,
    Skill,
    SkillCategory,
    SpaceRequestQuerySet,
    VotePreference,
    WikiArticle,
    MAX_RSVP_PARTY_SIZE,
)
from membership.ical import ical_timezone_lines
from membership.permissions import (
    EventCreateMode,
    actionable_members,
    can_administer_events,
    can_edit_calendar_entry,
    can_create_events,
    can_edit_event,
    can_fine,
    can_manage_cubbies,
    event_create_mode,
    is_own_open_proposal,
    manageable_guilds,
    runs_member_actions,
)
from membership.permissions import can_edit_category as _can_edit_category
from membership.permissions import can_edit_class as _can_edit_offering
from membership.permissions import can_edit_guild as _can_edit_guild
from membership.permissions import can_view_guild as _can_view_guild
from membership.permissions import sidebar_guilds
from membership.permissions import can_manage_orientations as _can_manage_orientations
from membership.permissions import editable_meeting_scopes
from membership.services.account_deletion import delete_own_account

if TYPE_CHECKING:
    from collections.abc import Iterable

    from billing.models import Product
    from hub.google_takeover import Original
    from hub.guild_tools import GuildToolsGuilds
    from membership.models import CalendarEvent, OrientationAvailabilityBlock, OrientationBooking, OrientationSlot
    from membership.orientation_pricing import OrientationPrice

logger = logging.getLogger("hub")


def _get_hub_context(request: HttpRequest) -> dict[str, Any]:
    """Build common sidebar context for all hub pages."""
    # The same list as hub_sidebar: visible() guilds, plus the hidden ones this viewer may open.
    guilds = sidebar_guilds(request)
    initials = ""
    photo_url = ""
    show_welcome_modal = False
    if request.user.is_authenticated:
        member: Member | None = getattr(request.user, "member", None)
        if member is not None:
            initials = member.initials
            if member.display_photo:
                photo_url = member.display_photo.url
            # First-login nudge: brand-new members who haven't customized anything and
            # haven't dismissed it yet. Established members are never shown it (no backfill).
            # It waits until the Member Agreement is accepted: the agreement page renders this
            # chrome, and both modal buttons POST to a path MemberAgreementMiddleware bounces
            # back to the agreement, so showing both at once walled new members behind a
            # pop-up they could not close (launch day, 2026-09-21).
            show_welcome_modal = (
                member.welcome_dismissed_at is None
                and not member.has_started_profile
                and not member.needs_member_agreement
            )
    return {
        "guilds": guilds,
        "user_initials": initials,
        "user_profile_photo_url": photo_url,
        "show_welcome_modal": show_welcome_modal,
    }


def _get_member(request: HttpRequest) -> Member | None:
    """Get the Member for the current user, or None.

    Anonymous-safe: an unauthenticated request (e.g. the public ``event_detail`` page) has no
    ``member`` on its user, so this returns None rather than raising.
    """
    member: Member | None = getattr(request.user, "member", None)
    return member


@login_required
@require_POST
def welcome_dismiss(request: HttpRequest) -> HttpResponse:
    """Dismiss the first-login 'set up your profile' welcome modal.

    Both modal buttons POST here so the dismissal always sticks server-side.
    "Set up my profile" (destination=profile) stamps and lands the member on their
    profile settings; "Maybe later" stamps and returns them to where they were.
    """
    member = _get_member(request)
    if member is not None:
        member.dismiss_welcome()
    if request.POST.get("destination") == "profile":
        return redirect(f"{reverse('hub_user_settings')}?tab=profile")
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect("hub_community_calendar")


@login_required
@require_POST
def tour_state(request: HttpRequest, tour_key: str) -> HttpResponse:
    """Record how a guided tour ended for this user (Spec C §5): completed or dismissed.

    The offer card's *No thanks* and the tour runtime's ``onDestroyStarted`` hook both
    POST here — there is deliberately no separate offer-dismiss endpoint. Unknown tour
    → 404; bad status → 400 with the form errors. ``mark_dismissed`` is a no-op on a
    completed row (completed is sticky), so a re-run Esc'd halfway never downgrades.
    No toast — tour endings are self-evident on screen.
    """
    from core.models import TourState

    form = TourStateForm(data={"tour_key": tour_key, "status": request.POST.get("status", "")})
    if not form.is_valid():
        if "tour_key" in form.errors:
            raise Http404("Unknown tour.")
        return JsonResponse({"errors": form.errors}, status=400)
    user = cast(User, request.user)
    if form.cleaned_data["status"] == "completed":
        TourState.objects.mark_completed(user, tour_key)
    else:
        TourState.objects.mark_dismissed(user, tour_key)
        member = _get_member(request)
        if member is not None:
            staff_onboarding.record_partway_exit(member, tour_key)
    return HttpResponse(status=204)


@login_required
@require_POST
def onboarding_dismiss(request: HttpRequest) -> HttpResponse:
    """Dismiss the home "Get started" onboarding checklist card (HTMX; empty 200 + toast).

    Returns an empty **200** body so the card's ``hx-swap="outerHTML"`` removes it — a 204
    would run no swap and leave the card in place. Sticky: the model records the dismissal so
    it never comes back. No dead end — the toast names where the member can still finish setup.
    """
    member = _get_member(request)
    if member is not None:
        member.dismiss_onboarding()
    response = HttpResponse("")
    trigger_toast(
        response,
        "You can finish setup anytime — Settings → Guilds, your profile, and the voting page.",
        "info",
    )
    return response


#: The toast after Reset Tutorials.
TUTORIALS_RESET_MESSAGE = "Tutorials reset. Every Get Set Up card and Get Started you hid shows again."


@login_required
@require_POST
def reset_tutorials(request: HttpRequest) -> HttpResponse:
    """Reset Tutorials on the Account tab: the one way back for a Get Set Up card or Get Started once hidden."""
    member = _get_member(request)
    if member is not None:
        member.reset_tutorials()
    messages.success(request, TUTORIALS_RESET_MESSAGE)
    return redirect(f"{reverse('hub_user_settings')}?tab=account")


@login_required
def guild_voting(request: HttpRequest) -> HttpResponse:
    """Guild voting page — members submit or update their persistent guild preferences."""
    member = _get_member(request)
    ctx = _get_hub_context(request)
    ctx["active_tab"] = "overview"  # the everyone-facing first tab of the Voting surface
    cycle_ctx = get_cycle_context()

    preference: VotePreference | None = None
    if member is not None:
        preference = getattr(member, "vote_preference", None)

    latest_snapshot = FundingSnapshot.objects.order_by("-snapshot_at").first()
    since = latest_snapshot.snapshot_at if latest_snapshot else None

    # Live vote standings: tally points from all current VotePreference records
    vote_standings = compute_live_standings()
    new_vote_standings = compute_new_votes_since(since)

    if member is None:
        messages.info(request, "Your account is not linked to a membership.")
        return render(
            request,
            "hub/guild_voting.html",
            {
                **ctx,
                **cycle_ctx,
                "member": None,
                "form": None,
                "preference": None,
                "latest_snapshot": latest_snapshot,
                "vote_standings": vote_standings,
                "new_vote_standings": new_vote_standings,
            },
        )

    if request.method == "POST":
        form = VotePreferenceForm(request.POST)
        if form.is_valid():
            VotePreference.objects.cast_ballot(
                member,
                guild_1st=form.cleaned_data["guild_1st"],
                guild_2nd=form.cleaned_data["guild_2nd"],
                guild_3rd=form.cleaned_data["guild_3rd"],
            )
            action = "updated" if preference else "submitted"
            messages.success(request, f"Your vote has been {action}.")
            return redirect("hub_guild_voting")
        reason = " ".join(str(error) for error in form.non_field_errors()) or "Check the choices marked below."
        messages.error(request, f"Your vote was not saved. {reason}")
    else:
        initial: dict[str, Any] = {}
        if preference is not None:
            initial = {
                "guild_1st": preference.guild_1st,
                "guild_2nd": preference.guild_2nd,
                "guild_3rd": preference.guild_3rd,
            }
        form = VotePreferenceForm(initial=initial)

    return render(
        request,
        "hub/guild_voting.html",
        {
            **ctx,
            **cycle_ctx,
            "member": member,
            "form": form,
            "preference": preference,
            "latest_snapshot": latest_snapshot,
            "vote_standings": vote_standings,
            "new_vote_standings": new_vote_standings,
        },
    )


@login_required
def leadership_directory(request: HttpRequest) -> HttpResponse:
    """Leadership Directory: who runs Past Lives and who leads each guild (#464), in tabs admins name (#564).

    One tab per :class:`LeadershipTab` in admin order, the first open unless ``?tab=<id>``
    names another, like the guild page. A People tab shows its listed cards with their role
    lines; one with nobody on it is left out of a member's view, and an admin still sees it,
    to know where the next person goes. The Guild Leads tab is derived from each visible
    guild's own lead, Co-Lead staff and contact address, so a change of lead on the guild's
    settings page changes this page with nothing retyped. Members only: the issue keeps a
    signed-out view out of scope.
    """
    ctx = _get_hub_context(request)
    # The Edit this page button in the hero; view-as aware, like the Admin Tools tile.
    is_admin = _viewing_as_admin(request)
    tabs = LeadershipTab.objects.for_directory(include_empty=is_admin)
    # visible() is the member-facing guild gate (active guilds, plus the example guild only
    # while display_demo_guild is on), the same set the sidebar and the guild directory show.
    # Under its own key: "guilds" is the sidebar's list, and overwriting it would change the
    # sidebar on this one page.
    ctx.update(
        {
            "is_admin": is_admin,
            "leadership_page": LeadershipPage.load(),
            "tabs": tabs,
            "open_tab": LeadershipTab.pick(tabs, request.GET.get("tab")),
            "guild_cards": Guild.objects.visible()
            .select_related("guild_lead")
            .prefetch_related("staff_memberships__member")
            .order_by("name"),
            # Over listed rows only: an edit to a profile nobody can see must not move the date.
            "last_updated": LeadershipListing.objects.listed().last_updated(),
        }
    )
    return render(request, "hub/leadership_directory.html", ctx)


def member_directory(request: HttpRequest) -> HttpResponse:
    """Member directory page — lists all active members.

    Sign-in is required unless the "Public member directory" site setting is on
    (the original open-directory behavior); anonymous visitors are otherwise sent
    through the same login redirect ``@login_required`` would issue.

    Prefetches each member's primary allauth ``EmailAddress`` so
    ``Member.primary_email`` stays O(1) per member instead of firing a query
    on every template access. See the three-email-store note on
    ``Member.primary_email`` and the Email Model section of membership/AGENTS.md.
    """
    if not request.user.is_authenticated and not SiteConfiguration.load().member_directory_public:
        return redirect_to_login(request.get_full_path())
    ctx = _get_hub_context(request)
    current_member = _get_member(request)
    view_as = getattr(request, "view_as", None)
    is_admin = view_as is not None and view_as.is_admin
    # Admins see every active member (a web-only affordance); everyone else gets the
    # shared directory-privacy filter (MemberQuerySet.directory_visible).
    if is_admin:
        member_qs = Member.objects.filter(status=Member.Status.ACTIVE).distinct()
    else:
        member_qs = Member.objects.directory_visible()
    skill_slug = request.GET.get("skill", "")
    if skill_slug:
        member_qs = member_qs.with_skill(skill_slug)
    # Guild filter: an unknown slug is ignored (show all), never an error.
    guilds = Guild.objects.filter(is_active=True).order_by("name")
    guild_slug = request.GET.get("guild", "")
    selected_guild = guilds.filter(slug=guild_slug).first() if guild_slug else None
    if selected_guild is not None:
        member_qs = member_qs.filter(guild_memberships__guild=selected_guild)
    commissions_only = request.GET.get("commissions") == "1"
    if commissions_only:
        member_qs = member_qs.open_for_commissions()
    query = request.GET.get("q", "").strip()
    if query:
        member_qs = member_qs.search_skills(query)
    from membership.models import GuildMembership

    members = (
        member_qs.with_open_shop()
        .select_related("membership_plan", "user")
        .prefetch_related(
            Prefetch(
                "user__emailaddress_set",
                queryset=EmailAddress.objects.filter(primary=True),
                to_attr="_primary_emailaddresses",
            ),
            # Approved skills for the chips (#1436): one query for every card, read by Member.approved_skills.
            Prefetch("skills", queryset=MemberSkill.objects.approved(), to_attr="prefetched_approved_skills"),
            Prefetch(
                "contacts",
                queryset=MemberContact.objects.filter(show_in_directory=True),
                to_attr="visible_contacts",
            ),
            # Per-card guild badges, N+1-free: active guilds only, name-ordered.
            Prefetch(
                "guild_memberships",
                queryset=GuildMembership.objects.filter(guild__is_active=True)
                .select_related("guild")
                .order_by("guild__name"),
                to_attr="directory_guild_memberships",
            ),
            # Leadership badges beside the member type (#650): one query for every card, in the
            # order they were made, as on the Leadership Directory cards.
            Prefetch("leadership_badges", queryset=LeadershipBadge.objects.order_by("id")),
            # Titles under the name: the cards on show on the Leadership Directory and their
            # role lines, two queries for every card (Member.leadership_titles reads them).
            Prefetch(
                "leadership_listings",
                queryset=LeadershipListing.objects.on_tabs(),
                to_attr="listed_leadership_listings",
            ),
        )
        .order_by("full_legal_name")
    )
    return render(
        request,
        "hub/member_directory.html",
        {
            **ctx,
            "members": members,
            "current_member": current_member,
            "is_admin": is_admin,
            # The Actions menu (#1889): admins, and whoever leads or staffs a guild.
            "shows_member_actions": runs_member_actions(request),
            # The Shop link (#1609) follows the Piece sales switch, like every Sell Your Work page.
            "shops_on": BillingSettings.piece_sales_on(),
            "skill_categories": _skill_categories_with_approved(),
            "selected_skill": skill_slug,
            "guilds": guilds,
            "selected_guild": selected_guild,
            "commissions_only": commissions_only,
            "query": query,
        },
    )


@login_required
def snapshot_history(request: HttpRequest) -> HttpResponse:
    """Funding snapshot history page — lists all past snapshots."""
    ctx = _get_hub_context(request)
    snapshots = FundingSnapshot.objects.order_by("-snapshot_at")
    return render(request, "hub/snapshot_history.html", {**ctx, "snapshots": snapshots})


@login_required
def snapshot_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Funding snapshot detail page — shows full results for a single snapshot."""
    ctx = _get_hub_context(request)
    snapshot = get_object_or_404(FundingSnapshot, pk=pk)
    return render(request, "hub/snapshot_detail.html", {**ctx, "snapshot": snapshot})


# Edit-permission helpers now live in membership/permissions.py (the single
# source of truth) and are imported above as _can_edit_guild / _can_edit_offering
# / _can_edit_category. Guild-lead authority comes solely from the
# Guild.guild_lead FK — no role or staff flag required.


@login_required
@require_POST
def hub_hero_adjust(request: HttpRequest) -> JsonResponse:
    """AJAX endpoint to update hero crop fields for Guild, Category, or ClassOffering."""
    try:
        data = json.loads(request.body)
        ct_id = int(data["content_type_id"])
        object_id = int(data["object_id"])
        crop = data["crop"]  # {"x": int, "y": int, "w": int, "h": int}
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return JsonResponse({"error": "Invalid request data"}, status=400)

    ct = get_object_or_404(ContentType, pk=ct_id)
    model_class = ct.model_class()
    if model_class not in [Guild, Category, ClassOffering, OrgInfoPage]:
        return JsonResponse({"error": "Unsupported model"}, status=400)

    obj = get_object_or_404(model_class, pk=object_id)

    # Permission checks
    allowed = False
    if isinstance(obj, Guild):
        allowed = _can_edit_guild(request, obj)
    elif isinstance(obj, ClassOffering):
        allowed = _can_edit_offering(request, obj)
    elif isinstance(obj, Category):
        allowed = _can_edit_category(request, obj)
    elif isinstance(obj, OrgInfoPage):
        allowed = _viewing_as_admin(request)

    if not allowed:
        return JsonResponse({"error": "Forbidden"}, status=403)

    # Update crop fields
    hero_obj = cast(HeroCropMixin, obj)
    x, y = int(crop["x"]), int(crop["y"])
    w, h = int(crop.get("w") or 0), int(crop.get("h") or 0)
    if w == 0 and h == 0:
        # A focal point is picked on the photo the page shows. A class page shows the copy
        # cut to its crop box, and this save drops that copy, so the point is mapped into
        # the original's coordinates first (identity on every other model).
        x, y = hero_obj.focal_point_on_source(x, y)
    hero_obj.hero_crop_x = x
    hero_obj.hero_crop_y = y
    hero_obj.hero_crop_w = w
    hero_obj.hero_crop_h = h
    hero_obj.save(update_fields=["hero_crop_x", "hero_crop_y", "hero_crop_w", "hero_crop_h"])

    return JsonResponse(
        {
            "status": "ok",
            "object_position": hero_obj.hero_object_position,
        }
    )


def _guild_pulse(guild: "Guild", limit: int = 6) -> list[dict[str, Any]]:
    """A short 'what's happening' feed for a guild: recent announcements and new classes.

    Synthesized from existing rows (no new activity table) and merged newest-first.
    Deliberately carries NO membership-derived lines: who follows a guild is a
    notification preference, not social content, so new subscriptions are never
    broadcast here by name.
    """
    from classes.models import ClassOffering

    items: list[dict[str, Any]] = []
    for announcement in guild.announcements.published().active().order_by("-published_at")[:limit]:
        items.append({"when": announcement.published_at, "text": f"Announcement: {announcement.title}"})
    classes = (
        ClassOffering.objects.listed_under(guild=guild)
        .filter(status=ClassOffering.Status.PUBLISHED)
        .exclude(published_at=None)
        .order_by("-published_at")[:limit]
    )
    for offering in classes:
        items.append({"when": offering.published_at, "text": f"New class: {offering.title}"})
    items.sort(key=lambda item: item["when"], reverse=True)
    return items[:limit]


@login_required
def guild_detail_redirect(request: HttpRequest, pk: int) -> HttpResponse:
    """301 an old numeric guild URL (/guilds/<id>/) to its slug URL — keeps shared links alive."""
    guild = get_object_or_404(Guild, pk=pk)
    return redirect("hub_guild_detail", slug=guild.slug, permanent=True)


@login_required
def guild_directory(request: HttpRequest) -> HttpResponse:
    """The guild directory, members only (#1616): featured guilds first, then alphabetical."""
    guilds = Guild.objects.directory().select_related("guild_lead").annotate(member_total=Count("memberships"))
    ctx = _get_hub_context(request)
    hero_stats = {
        "guilds": len(guilds),
        "members": (
            Member.objects.filter(guild_memberships__guild__in=guilds, status=Member.Status.ACTIVE).distinct().count()
        ),
        "classes": ClassOffering.objects.bookable().count(),
    }
    return render(request, "guilds/directory.html", {**ctx, "guilds": guilds, "hero_stats": hero_stats})


def _orientation_sections(
    orientation_types: list[Any],
    member: Member | None,
    slots_by_type: dict[int, list[Any]],
    *,
    slot_cap: int | None = 30,
) -> list[dict[str, Any]]:
    """One per-type section dict for an orientation slot-list surface (guild page or equipment page).

    The SHARED builder both surfaces render from, so their per-type state logic
    cannot drift: completed comes from the one resolver (a completed booking or a
    hand-entered record, issue #465), live booking / pending-payment hold from the
    member's bookings on exactly these types; the (caller-filtered, ordered) slot
    lists render only when the type is open for the member, and never a slot inside the
    type's Booking notice (#766, :meth:`OrientationType.offerable_slots`), whose member
    line rides along as ``booking_notice_sentence``. ``slot_cap`` can bound each type's
    list; both pages pass ``None`` (the five per page pager bounds the view). Extras are
    layered on by each caller: the guild view adds availability blocks and custom
    requests, the equipment page adds custom requests. ``is_new`` says whether the member would
    get the type's first orientation discount (#1856), which ``price_at`` reads; each caller then
    decides whether its page can offer it (:func:`offer_first_discount`).
    """
    from core.models import SiteConfiguration
    from hub.forms import ThreadMessageForm
    from membership.orientations import AudienceCache
    from membership.late_cancel import booking_cancel_warning, booking_sentence, policy_for_type
    from membership.models import OrientationBooking

    # One site row for every type's policy (a config read per section would be an N+1).
    site = SiteConfiguration.load() if orientation_types else None
    member_bookings: list[OrientationBooking] = []
    # One request audience lookup per owner on the page, however many bookings share it.
    audience_cache: AudienceCache = {}
    completed_type_ids: set[int] = set()
    new_type_ids: set[int] = set()
    record_by_type: dict[int, OrientationRecord] = {}
    if member is not None and orientation_types:
        member_bookings = list(
            member.orientation_bookings.filter(orientation_type__in=orientation_types)
            .with_thread()
            .select_related("slot", "slot__orienter")
        )
        completed_type_ids = member.completed_orientation_type_ids(orientation_types)
        new_type_ids = member.first_discount_type_ids(orientation_types)
        # The records themselves are read for their date: the page says "Recorded on"
        # under the done line only where the completion came from a record, not a booking.
        record_by_type = {
            r.orientation_type_id: r for r in member.orientation_records.filter(orientation_type__in=orientation_types)
        }
    booked_type_ids = {b.orientation_type_id for b in member_bookings if b.is_completed}
    live_by_type: dict[int, OrientationBooking] = {}
    hold_by_type: dict[int, OrientationBooking] = {}
    for booking in member_bookings:
        if booking.status in (OrientationBooking.Status.REQUESTED, OrientationBooking.Status.CONFIRMED):
            live_by_type.setdefault(booking.orientation_type_id, booking)
        elif booking.status == OrientationBooking.Status.PENDING_PAYMENT:
            hold_by_type.setdefault(booking.orientation_type_id, booking)
    sections: list[dict[str, Any]] = []
    for orientation_type in orientation_types:
        live_booking = live_by_type.get(orientation_type.pk)
        hold = hold_by_type.get(orientation_type.pk)
        done = orientation_type.pk in completed_type_ids
        record = None if orientation_type.pk in booked_type_ids else record_by_type.get(orientation_type.pk)
        open_for_type = not (done or live_booking or hold)
        type_slots = (
            orientation_type.offerable_slots(slots_by_type.get(orientation_type.pk, [])) if open_for_type else []
        )
        policy = policy_for_type(orientation_type, site=site)
        # The cancel modal's fee line (#456); "" otherwise, so the modal is unchanged.
        late_cancel_warning = booking_cancel_warning(live_booking, policy) if live_booking is not None else ""
        # Change Time (#1738): any requested or confirmed booking before it starts.
        can_change = live_booking is not None and live_booking.is_member_changeable
        sections.append(
            {
                "type": orientation_type,
                "is_oriented": done,
                "is_new": orientation_type.pk in new_type_ids,
                "record": record,
                "booking": live_booking,
                # The live booking's Messages composer, its ids kept apart from every other card's.
                "message_form": (
                    ThreadMessageForm(auto_id=f"id_booking_{live_booking.pk}_%s") if live_booking is not None else None
                ),
                # Whether the Orientors would hear a message from it: the composer says so only then.
                "orientors_hear": live_booking is not None and live_booking.orientors_hear_the_member(audience_cache),
                "hold": hold,
                "slots": type_slots[:slot_cap] if slot_cap is not None else type_slots,
                # Under length and price on the guild page and the card (#766); "" with no notice.
                "booking_notice_sentence": orientation_type.booking_notice_sentence,
                # The booking prompts append this; "" when no late fee applies to the type.
                "late_cancel_sentence": booking_sentence(policy, no_show=True),
                "late_cancel_warning": late_cancel_warning,
                "can_change": can_change,
            }
        )
    return sections


def offer_first_discount(
    section: dict[str, Any],
    times: Iterable[OrientationSlot | OrientationAvailabilityBlock],
    *,
    takes_custom: bool,
) -> None:
    """Set the section's ``first_price``: the first orientation discount to show by its price, or ``None`` (#1856).

    Only for a member who is new, and only where they could use it: at one of ``times`` (what the
    page lets them book) with no discount of its own, or at a time they propose. With nothing open
    at all it still shows, since the next time posted may take it.
    """
    price = section["type"].price_at(None, is_new=section["is_new"])
    open_times = list(times)
    usable = (
        takes_custom
        or not open_times
        or any(section["type"].price_at(time, is_new=True).is_first_discount for time in open_times)
    )
    section["first_price"] = price if price.is_first_discount and usable else None


def _offer_guild_first_discounts(sections: list[dict[str, Any]]) -> set[int]:
    """:func:`offer_first_discount` for each of the guild page's sections; returns the types the member is new to."""
    for section in sections:
        offer_first_discount(
            section,
            [*(slot for slot in section["slots"] if not slot.is_full), *section["blocks"]],
            takes_custom=section["type"].allows_custom_requests,
        )
    return {section["type"].pk for section in sections if section["is_new"]}


GUILD_ANNOUNCEMENTS_PAGE_SIZE = 10


@login_required
def guild_announcements(request: HttpRequest, slug: str) -> HttpResponse:
    """Every published announcement one guild has posted, newest first, expired ones too (#952).

    Gated like :func:`guild_detail`, members only (#1616), so whoever can read the guild page can
    read its past posts. Only Published rows: a pending, changes requested or declined proposal
    never shows.
    """
    from django.core.paginator import Paginator

    guild = get_object_or_404(Guild, slug=slug)
    announcements = guild.announcements.published().order_by("-published_at", "-pk")
    page = Paginator(announcements, GUILD_ANNOUNCEMENTS_PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "hub/guild_announcements.html",
        {**_get_hub_context(request), "guild": guild, "page": page},
    )


def _custom_request_forms(orientation_type: OrientationType) -> tuple[Any, Any]:
    """The propose a time form for one type's card, and its amount form for a sliding scale type (#733).

    ``(None, None)`` unless the type takes custom requests
    (:attr:`OrientationType.allows_custom_requests`), so the Orientations page card and the
    equipment page read one rule. The caller decides the section is open with no open time.
    The type rides a hidden input; the form renders only the time and the note, with ids
    of its own so two cards' fields never share one.
    """
    from hub.forms import OrientationAmountForm, OrientationCustomRequestForm

    if not orientation_type.allows_custom_requests:
        return None, None
    auto_id = f"id_custom_{orientation_type.pk}_%s"
    price = orientation_type.price_at(None)
    amount_form = OrientationAmountForm(price=price, auto_id=auto_id) if price.member_chooses else None
    return OrientationCustomRequestForm(auto_id=auto_id), amount_form


def _members_tab_context(request: HttpRequest, guild: Guild) -> dict[str, Any]:
    """The Members tab (#1723): every follower with their Actions menu, and the Mark Oriented modal (#1735).

    For the guild's lead, its staff and admins (the Cubbies rule, ``view_as`` aware); nothing, and
    no query, for anyone else. The modal needs only a type to mark: the Actions menu on the Member
    Directory and Manage Members (#1889) links here with ``?member=<pk>``, follower or not, and the
    modal opens for that member.
    """
    from membership.guild_roster import GuildRoster, preselected_member

    if not can_manage_cubbies(request, guild):
        return {}
    roster = GuildRoster.load(guild)
    may_fine = can_fine(request, guild)
    context: dict[str, Any] = {
        "guild_roster": roster,
        "roster_rows": [
            (row, MemberMenu.for_roster_row(request, guild, row, has_types=roster.can_mark, may_fine=may_fine))
            for row in roster.rows
        ],
    }
    if roster.can_mark:
        choices = actionable_members(request)
        context["mark_oriented_form"] = MarkOrientedForm(guild, members=choices)
        picked = preselected_member(choices, request.GET.get("member"))
        context["mark_oriented_member"] = choices.get(pk=picked) if picked is not None else None
    return context


@login_required
def guild_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """Guild detail page, members only (#1616): about text, active products, and cart interface."""
    from billing.forms import CONTEXT_MEMBER_GUILD_PAGE, TabItemForm, build_product_split_formset
    from billing.models import Product

    guild = get_object_or_404(
        Guild.objects.select_related("featured_class__class_record").prefetch_related(
            "featured_class__instructor_rows",
            "products__splits__guild",
            # Feeds Guild.studio_hours_display() + next_meeting_occurrence() from one cache (no N+1).
            "events__skips",
        ),
        slug=slug,
    )
    if not _can_view_guild(request, guild):
        raise Http404
    ctx = _get_hub_context(request)
    products = guild.products.order_by("name").prefetch_related("splits__guild")
    member = _get_member(request)

    tab: Tab | None = None
    if member is not None:
        tab, _created = Tab.objects.get_or_create(member=member)

    eyop_form = TabItemForm(context=CONTEXT_MEMBER_GUILD_PAGE, user=request.user, guild=guild)

    can_edit_this_guild = _can_edit_guild(request, guild)
    # The Cubbies tab's Set Up Cubbies link (#1015): the guild's lead and staff, and admins.
    can_manage_cubbies_here = can_manage_cubbies(request, guild)
    product_form = None
    product_splits_formset = None
    all_guilds = None
    if can_edit_this_guild:
        from billing.forms import ProductForm

        product_form = ProductForm()
        product_splits_formset = build_product_split_formset(instance=Product())
        all_guilds = Guild.objects.filter(is_active=True).order_by("name")

    gallery_images = guild.gallery_images.all()
    faq_items = guild.faq_items.all()
    # Prepend the always-present, virtual "[Guild] Classes" link so it leads the Links card.
    # Only here in the detail view — never in the edit Links formset (which iterates
    # guild.links directly), so it's structurally non-editable and non-deletable.
    links = [guild.classes_link(), *guild.links.all()]
    # One announcement, the newest still showing (#952); the rest live on the Past Announcements page,
    # linked once the guild has published more than one (expired ones count).
    published_announcements = guild.announcements.published()
    announcement = published_announcements.active().first()
    published_announcement_count = published_announcements.count()
    has_past_announcements = published_announcement_count > 1
    # The Meetings tab (#891) holds the guild's meeting notes (the ones leads post in the editor),
    # for signed in viewers, newest meeting first (Meta.ordering), attachments in the same prefetch.
    # It shows when the guild has notes or the viewer can edit it, so a lead's empty state can
    # point at the editor.
    meeting_notes = list(guild.meeting_notes.prefetch_related("attachments"))
    show_meetings_tab = bool(meeting_notes) or can_edit_this_guild
    # Gate the roster on the viewer, not just the guild opt-in: an anonymous guest
    # must never see member names/avatars (the count-only chip lives in the hero).
    roster = guild.roster_members() if guild.show_members and member is not None else None
    is_member_of_guild = member is not None and guild.memberships.filter(member=member).exists()
    # Share and Invite (#1137) show only on a guild members can see: a hidden guild's public link
    # opens for nobody but its leaders. Invite is the guild's lead, staff and admins.
    shows_share = guild.is_active
    can_invite_here = guild.is_active and can_manage_cubbies_here  # can_invite_to_guild
    from membership.guild_invites import banner_invite

    guild_invite = banner_invite(guild, member, is_member=is_member_of_guild) if member is not None else None

    from classes.models import ClassOffering

    # Every class the guild lists, its joint classes too (#1375); ownership stays on category.
    guild_classes = ClassOffering.objects.listed_under(guild=guild)
    member_count = guild.memberships.count()
    # The stat chips split the old flat "N classes" count: past = public published runs
    # whose first session has started (you can no longer join), current = open for
    # sign-up. Private classes are in neither bucket; a flexible class with a past
    # session can appear in both (it ran, and you can still sign up).
    current_class_count = guild_classes.bookable().count()
    past_class_count = (
        guild_classes.filter(status=ClassOffering.Status.PUBLISHED, is_private=False)
        .annotate(_first_session_at=Min("sessions__starts_at"))
        .filter(_first_session_at__lt=dj_timezone.now())
        .count()
    )
    upcoming_classes = guild_classes.bookable().select_related("class_record").prefetch_related("instructor_rows")[:4]
    calendar = _get_calendar_context(request, guild=guild)
    calendar["events_url"] = reverse("hub_guild_calendar_events", args=[guild.pk])
    # No default_filters_json: the guild calendar persists *disabled* filters
    # client-side (like the Community Calendar), so every legend key — including
    # this guild's own classes key — defaults to visible without a seeded list.
    pulse = _guild_pulse(guild)

    from membership.models import GuildOrientationSettings
    from membership.orientations import going_first, mark_going, soonest_going

    orientation = GuildOrientationSettings.objects.filter(guild=guild).first()
    # Per-type booking state (issue #282): the tab renders one section per type — a member can
    # be oriented for one type while booking another. The tab shows only when there is a type
    # to book or a booking to cancel (#502), so a guild with orientations on and nothing set up
    # shows no empty tab.
    orientation_types = orientation.guild_page_types(member) if orientation is not None else []
    show_orientation = bool(orientation_types)
    # Every type the guild owns, retired ones included: oriented for the guild means ANY
    # completed type, by booking or by admin record (issue #465), through the one resolver.
    completed_type_ids = (
        member.completed_orientation_type_ids(guild.orientation_types.all())
        if member is not None and show_orientation
        else set()
    )
    is_oriented = bool(completed_type_ids)  # oriented for the guild = ANY completed type
    orientation_all_done = bool(orientation_types) and all(t.pk in completed_type_ids for t in orientation_types)
    # bookable() (not upcoming()) so a departed orientor's surviving personal slot
    # never reappears in the member list once its booking is declined or cancelled.
    all_slots = (
        list(
            guild.orientation_slots.bookable()
            .with_seat_holding_count()  # is_full reads the annotation: no COUNT per row
            .with_active_booking_count()  # people going (#1473): requested + confirmed, no COUNT per row
            .select_related("orienter", "orientation_type")
            .order_by("starts_at")
        )
        if show_orientation and orientation is not None and not orientation.is_closed
        else []
    )
    # Guild-wide duplicate-first-name disambiguation ("with Bob P.") — computed here
    # because only a guild-wide view can see the collision; with_label stays cheap.
    orienter_labels = guild.orienter_name_labels() if all_slots else {}
    # People going (#1473): a count only, never who (membership.orientations.mark_going).
    mark_going(all_slots, show_going=orientation is not None and orientation.show_going)
    for slot in all_slots:
        if slot.orienter_id is None:
            slot.with_display = ""
        else:
            label = orienter_labels.get(slot.orienter_id, "")
            slot.with_display = f"with {label}" if label else slot.with_label
    slots_by_type: dict[int, list[Any]] = {}
    for slot in all_slots:
        slots_by_type.setdefault(slot.orientation_type_id, []).append(slot)
    # Availability blocks (issue #283): a "Pick a time" section renders per type only
    # when a block still has room for that type's duration — computed live, so booked
    # segments, cancellations, and expired holds are always reflected.
    upcoming_blocks = (
        list(guild.orientation_blocks.offered().select_related("orienter", "guild").order_by("starts_at"))
        if show_orientation and orientation is not None and not orientation.is_closed
        else []
    )
    orientation_sections = _orientation_sections(orientation_types, member, slots_by_type, slot_cap=None)
    # Guild-only (#1473): times people are going to come first; the Overview card points at the
    # soonest of them across the types still open to the member (a type done, booked or held has
    # no slots here).
    for section in orientation_sections:
        section["slots"] = going_first(section["slots"])
    orientation_going_slot = soonest_going([slot for section in orientation_sections for slot in section["slots"]])
    # Guild-only extra: availability blocks render per type while it is open for the member.
    for section in orientation_sections:
        open_for_type = not (section["is_oriented"] or section["booking"] or section["hold"])
        section["blocks"] = (
            [block for block in upcoming_blocks if block.valid_starts_for(section["type"])] if open_for_type else []
        )
    # With nothing posted for any type, the custom request is the only way to book, so it
    # renders as the primary button instead of the quiet one under a list of times.
    orientation_has_posted_times = any(section["slots"] or section["blocks"] for section in orientation_sections)

    from billing.fines import unpaid_fine_for
    from billing.late_fees import unpaid_fee_for
    from hub.forms import GuildJoinForm, OrientationAmountForm, OrientationCustomRequestForm

    custom_request_form = OrientationCustomRequestForm(
        guild=guild, new_type_ids=_offer_guild_first_discounts(orientation_sections)
    )
    custom_amount_form = OrientationAmountForm(follows_picker=True, auto_id="id_custom_amount_%s")
    join_form = GuildJoinForm()
    # The block until paid (#456): the orientation section shows the fee with a Pay button.
    unpaid_late_fee = unpaid_fee_for(member) if member is not None and show_orientation else None
    # So does the viewer's own unpaid fine from this guild (#1676), with a link to it.
    unpaid_fine = unpaid_fine_for(member, guild.pk) if member is not None and show_orientation else None

    # The Wiki tab (spec B). Two gates: the feature, as this visitor has it (#1815), and a linked
    # Member. The context builder runs ONLY inside this guard, so a wiki that is off or raising
    # cannot take a guild page down.
    wiki_tab_enabled = features_for(request)["wiki"].is_on and member is not None
    wiki_tab_context: dict[str, Any] = {}
    if wiki_tab_enabled:
        from hub.wiki_views import guild_wiki_tab_block

        wiki_tab_context = guild_wiki_tab_block(request, guild)

    # The Reservations tab (#502): the guild's items as the Reservations page's own cards, while
    # the guild has the tab on, for a linked Member (a user with no Member would see every card
    # read "Membership inactive").
    from hub.equipment_views import _equipment_queryset, reservation_cards

    guild_reservation_cards = (
        reservation_cards(member, _equipment_queryset().on_guild_page(guild), request=request)
        if member is not None
        else []
    )

    # The Cubbies tab (#977): while the guild has it on, for a linked Member (the Reservations
    # tab's gate). With the switch off it still shows the viewer's own Your
    # Cubby cards while they rent here (#978), so they can always cancel or fix their card.
    from membership.cubbies import CubbyTab

    cubby_tab = CubbyTab.for_page(guild, member) if member is not None else None

    # The Kiln Tickets tab (#691): the kiln guild's page only; None (no query) on every other guild.
    from kiln.services import guild_kiln_home

    kiln_home = guild_kiln_home(
        guild,
        member,
        show_older=request.GET.get("older") == "1",
        acting_admin=bool(getattr(getattr(request, "view_as", None), "is_admin", False)),
    )

    # The Polls tab (#925 part 2, #1764): shown when the guild has a poll of either kind or the viewer
    # may send one (can_edit_guild), who also sees each email poll's "N of M answered".
    from polls.models import GuildPolls

    guild_polls = GuildPolls.load(guild, member, dj_timezone.now(), is_sender=can_edit_this_guild)
    show_polls_tab = bool(guild_polls) or can_edit_this_guild

    guild_ct = ContentType.objects.get_for_model(Guild)

    from membership.models import NextMeetingSources
    from membership.services.location_status import guild_location_statuses

    # Meeting rows stay out of the Next Meeting card: the Meetings page that scheduled them is gone (#1171).
    meeting_sources = NextMeetingSources.load([guild], with_meetings=False)
    return render(
        request,
        "hub/guild_detail.html",
        {
            **ctx,
            "guild": guild,
            "guild_ct_id": guild_ct.pk,
            "products": products,
            "tab": tab,
            "eyop_form": eyop_form,
            "can_edit_this_guild": can_edit_this_guild,
            "can_manage_cubbies": can_manage_cubbies_here,
            "product_form": product_form,
            "product_splits_formset": product_splits_formset,
            "all_guilds": all_guilds,
            "gallery_images": gallery_images,
            "faq_items": faq_items,
            "links": links,
            "announcement": announcement,
            "has_past_announcements": has_past_announcements,
            # Every post expired: "No current announcements." rather than "No announcements yet."
            "has_published_announcements": published_announcement_count > 0,
            # The Next Meeting card and its stat chip show the soonest of anything (#953).
            "next_meeting": guild.next_meeting_occurrence(meeting_sources),
            "roster": roster,
            "member": member,
            "is_member_of_guild": is_member_of_guild,
            "shows_share": shows_share,
            "can_invite_to_guild": can_invite_here,
            # Only approved teachers (#1677): Teach a Class opens the guild's message instead of the form.
            # can_edit_this_guild already lets admins through by the View As role, so the admin role
            # is left out here and a preview as a member shows that member's button.
            "teach_locked": not can_edit_this_guild and not guild.welcomes_teacher(member, admin_counts=False),
            "guild_invite": guild_invite,
            "member_count": member_count,
            "current_class_count": current_class_count,
            "past_class_count": past_class_count,
            "upcoming_classes": upcoming_classes,
            "calendar": calendar,
            "pulse": pulse,
            "orientation": orientation,
            "is_oriented": is_oriented,
            "orientation_all_done": orientation_all_done,
            "show_orientation": show_orientation,
            "show_reservations": bool(guild_reservation_cards),
            "reservation_cards": guild_reservation_cards,
            "cubby_tab": cubby_tab,
            **_members_tab_context(request, guild),
            "orientation_sections": orientation_sections,
            "orientation_going_slot": orientation_going_slot,
            "orientation_has_posted_times": orientation_has_posted_times,
            "unpaid_late_fee": unpaid_late_fee,
            "unpaid_fine": unpaid_fine,
            "custom_request_form": custom_request_form,
            "custom_amount_form": custom_amount_form,
            "join_form": join_form,
            "wiki_tab_enabled": wiki_tab_enabled,
            **wiki_tab_context,
            "kiln_home": kiln_home,
            "show_meetings_tab": show_meetings_tab,
            "meeting_notes": meeting_notes,
            "guild_polls": guild_polls,
            "show_polls_tab": show_polls_tab,
            # Off in Guild Settings (#892): no section and no status query.
            "location_statuses": guild_location_statuses(guild) if guild.show_location_status else [],
        },
    )


def _require_can_edit_guild(request: HttpRequest, guild: Guild) -> HttpResponse | None:
    """Return a 403 response if the user cannot edit ``guild``, else None."""
    if not _can_edit_guild(request, guild):
        return HttpResponse("Forbidden", status=403)
    return None


def _owner_redirect(orientation_type: Any) -> HttpResponse:
    """Redirect to the orientation's owner page + anchor — guild page or equipment page."""
    return redirect(orientation_type.orientation_anchor_path())


def _orientation_return(request: HttpRequest, owner: Any) -> HttpResponse:
    """Where a booking road lands: the posted ``next`` when it is a local path, else the owner page.

    The Orientations page (#502) posts ``next=/orientations/`` so a member who books, picks
    a time, asks for a custom time or cancels from a card comes back to it; the guild and
    equipment pages post nothing and land where they always did. ``owner`` is the
    :class:`OrientationType` (its owner page and anchor) or, for the roads that may fail
    before a type is known, the :class:`Guild` (its page) or the :class:`Equipment` (its
    Orientation section). A ``next`` naming
    another host or a scheme is ignored, so the field can never send anyone off site.
    """
    next_url = _safe_next(request, "")
    if next_url:
        return redirect(next_url)
    if isinstance(owner, Guild):
        return redirect("hub_guild_detail", slug=owner.slug)
    if isinstance(owner, Equipment):
        return redirect(f"{reverse('hub_equipment_detail', args=[owner.slug])}#equipment-orientation")
    return _owner_redirect(owner)


def _safe_next(request: HttpRequest, default: str) -> str:
    """The posted ``next`` when it is a path on this site, else ``default``.

    The one rule every "land back where you were" form uses: a ``next`` naming another host
    or a scheme is ignored, so the field can never send anyone off site.
    """
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return default


def _orientation_bookings_tab() -> str:
    """The Orientations page opened on its Bookings tab: where the tab's actions land by default."""
    return f"{reverse('hub_orientations')}?view=bookings"


def _require_can_manage_booking(request: HttpRequest, booking: Any) -> HttpResponse | None:
    """403 unless the request may run this booking's orientation, whichever owner type.

    Equipment-owned bookings gate on ``can_manage_equipment`` (the three manager
    tiers); guild-owned keep the ``can_manage_orientations`` gate byte-identical.
    """
    from membership.permissions import can_manage_equipment

    orientation_type = booking.orientation_type
    if orientation_type.is_equipment_owned:
        if can_manage_equipment(request, orientation_type.equipment):
            return None
        return HttpResponse("Forbidden", status=403)
    return _require_can_manage_orientations(request, booking.guild)


def _require_can_run_orientation_type(request: HttpRequest, orientation_type: OrientationType) -> HttpResponse | None:
    """403 unless the request may run ``orientation_type``: the gate on recording and removing a record (#630).

    The type form of :func:`_require_can_manage_booking`: an equipment owned type follows
    ``can_manage_equipment``, a guild owned one ``can_manage_orientations`` on its guild.
    ``membership.permissions.manageable_orientation_types`` is its queryset form.
    """
    from membership.permissions import can_manage_equipment

    if orientation_type.is_equipment_owned:
        if can_manage_equipment(request, cast(Equipment, orientation_type.equipment)):
            return None
        return HttpResponse("Forbidden", status=403)
    return _require_can_manage_orientations(request, cast(Guild, orientation_type.guild))


def _require_can_manage_orientations(request: HttpRequest, guild: Guild) -> HttpResponse | None:
    """Return a 403 response if the user cannot run ``guild``'s orientations, else None.

    Wider than ``_require_can_edit_guild``: it also lets the guild's designated
    orientors through. Use it for the orientation operational surfaces (dashboard,
    booking responses, availability) — not for guild-page or class editing.
    """
    if not _can_manage_orientations(request, guild):
        return HttpResponse("Forbidden", status=403)
    return None


def _viewing_as_admin(request: HttpRequest) -> bool:
    """True when the request's effective (``view_as``-aware) role is admin."""
    view_as = getattr(request, "view_as", None)
    return view_as is not None and view_as.is_admin


def _require_admin(request: HttpRequest) -> HttpResponse | None:
    """Return a 403 response if the user is not viewing as an admin, else None.

    Mirrors the inline ``view_as.is_admin`` gate used by the directory/admin surfaces.
    """
    if not _viewing_as_admin(request):
        return HttpResponse("Forbidden", status=403)
    return None


def _google_sync_enabled() -> bool:
    """True only when Google Calendar push is on at BOTH gates: the ``GOOGLE_CALENDAR_SYNC_ENABLED``
    env master switch (credentials present on the server) AND the admin runtime toggle in Site
    Settings. Drives the sync-state badges (Screens C/E) — when False they stay hidden entirely,
    so spaces not using Google never see a "pending forever" badge.
    """
    env_on = bool(getattr(settings, "GOOGLE_CALENDAR_SYNC_ENABLED", False))
    return env_on and SiteConfiguration.load().google_calendar_sync_enabled


def _orientation_split_percents() -> dict[str, Any]:
    """The orientation payment split from BillingSettings — shown read-only on the guild page."""
    from billing.models import BillingSettings

    settings_obj = BillingSettings.load()
    return {
        "orientator": settings_obj.orientation_orientator_percent,
        "guild": settings_obj.orientation_guild_percent,
        "pl": settings_obj.orientation_pl_percent,
    }


def _guild_attention_context(request: HttpRequest, guild: Guild) -> dict[str, Any]:
    """The guild edit page's Needs Attention section: class reviews waiting on this guild.

    Ruling 10 moved this queue off the teaching overview, where it forced guild business
    through the instructor portal and was invisible to anyone without teaching access. It
    renders as a section above the tab strip rather than a thirteenth tab: most guilds have
    nothing queued most days, and a tab would land those visits on a screen holding one line.

    The pairing mirrors ``classes.views._guild_lead_review_queue`` — each pending class with
    the token of its undecided ``GUILD_LEAD`` approval, so Review links to the tokenized page
    a lead can use without teaching access — rather than importing it: that helper returns
    every guild the member staffs, and here the guild filter belongs in the query.

    ``guild_attention_visible`` is an explicit "does this viewer lead or staff THIS guild"
    test, not a row count. The review list holds only what this viewer reviews (the lead and
    Class Reviewers, #816, via ``awaiting_guild_lead``), so plain staff see the section with an
    empty review list. The queue is viewer-scoped, so an
    admin looking at a guild they do not staff gets an empty list — and
    telling them "all clear" would be a lie about a guild that really does have reviews
    waiting. They are shown nothing at all instead.
    """
    viewer = _get_member(request)
    if viewer is None or not (guild.guild_lead_id == viewer.pk or guild.is_staffed_by(viewer)):
        return {
            "guild_attention_visible": False,
            "guild_attention_review": [],
            "guild_attention_count": 0,
        }

    def _rows(queryset: QuerySet[ClassOffering]) -> list[ClassOffering]:
        # category__guild so the can_edit_class below reads a cached guild instead of
        # fetching one; approvals so the token and date reads stay off the DB too. A class
        # with no guild is listed on the page of every guild that could take it in (#1804).
        here = Q(category__guild=guild)
        if ClassOffering.guilds_reviewed_by(viewer).filter(pk=guild.pk).exists():
            here |= Q(category__guild__isnull=True)
        return list(
            queryset.filter(here)
            .select_related("category__guild")
            .prefetch_related("approvals", "instructor_rows")
            .order_by("created_at")
        )

    pending = _rows(ClassOffering.objects.awaiting_guild_lead(viewer))
    # ``can_open`` decides whether a row's title, Edit and View are live links: all three
    # point at the class screen, and a viewer who fails its gate would get three dead links.
    # The gate is ``can_edit_class`` — the leg ``classes.access.class_access`` composes for
    # guild lead-or-staff, never ``can_create_classes``. It is evaluated ONCE for the whole
    # section rather than per row: every row is a class in this guild, so its guild leg is
    # the same lead-or-staff test that made the section visible and gives every row the same
    # answer, while calling it per row re-runs ``Guild.is_staffed_by`` once per row. The
    # instructor leg can only widen that answer for a row, never narrow it.
    # A guildless row is not this guild's class, so this guild's gate says nothing about it: it
    # links to its review page only.
    sample = next((offering for offering in pending if not offering.is_guildless), None)
    can_open = sample is not None and _can_edit_offering(request, sample)
    review: list[dict[str, Any]] = []
    for offering in pending:
        gate = offering.review_queue_gate
        if gate is not None:
            guildless = offering.is_guildless
            review.append(
                {
                    "offering": offering,
                    "token": gate.token,
                    "submitted_at": gate.created_at,
                    "can_open": can_open and not guildless,
                    "guildless": guildless,
                }
            )
    return {
        "guild_attention_visible": True,
        "guild_attention_review": review,
        "guild_attention_count": len(review),
    }


def _overview_group(member: Any, rules: list[Any]) -> tuple[Any, list[Any], bool]:
    """One Orientation Schedule group: the person, their rows, and whether any row is an open window.

    A schedule line names its booking style only for a person who mixes the two shapes, so
    a guild that never opens a window keeps today's quiet lines (#532).
    """
    return member, rules, any(rule.is_open for rule in rules)


def attach_blocking_reservations(slots: list[Any]) -> None:
    """Set ``slot.blocking_reservation`` on each slot: the first confirmed reservation or block over it (#665).

    Reads every item the slot's type uses (:attr:`OrientationType.uses_equipment`), the
    same list ``OrientationSlotQuerySet.bookable()`` hides the slot by, so a slot flagged
    here is exactly one members cannot see. ``None`` when nothing is in the way. Two
    queries for the whole list, never one per row.
    """
    from membership.models import EquipmentReservation, OrientationType

    for slot in slots:
        slot.blocking_reservation = None
    if not slots:
        return
    items_by_type: dict[int, set[int]] = {}
    links = OrientationType.uses_equipment.through.objects.filter(
        orientationtype_id__in={slot.orientation_type_id for slot in slots}
    ).values_list("orientationtype_id", "equipment_id")
    for type_id, equipment_id in links:
        items_by_type.setdefault(type_id, set()).add(equipment_id)
    if not items_by_type:
        return
    reservations = list(
        EquipmentReservation.objects.upcoming()
        .filter(
            equipment_id__in=set().union(*items_by_type.values()),
            starts_at__lt=max(slot.ends_at for slot in slots),
        )
        .select_related("member", "equipment")
    )
    for slot in slots:
        items = items_by_type.get(slot.orientation_type_id, set())
        slot.blocking_reservation = next(
            (
                reservation
                for reservation in reservations
                if reservation.equipment_id in items
                and reservation.starts_at < slot.ends_at
                and reservation.ends_at > slot.starts_at
            ),
            None,
        )


def _upcoming_times(guild: Guild) -> list[dict[str, Any]]:
    """Everything the Upcoming Times card lists, fixed slots and open windows together, in start order.

    Each entry is ``{"kind": "slot" | "window", "item": <row>}``. A slot carved out of a
    live window (``FROM_BLOCK``) is not a row of its own; it shows as a booked segment
    under its window. Each window carries ``live_segments`` (its seat holding carved slots)
    and each segment ``holders`` (the members in it), both prefetched, so the card costs the
    same queries at eight windows as at one.
    """
    from django.db.models import Prefetch

    from membership.models import OrientationBooking, OrientationSlot

    slots = (
        guild.orientation_slots.upcoming()
        .exclude(source=OrientationSlot.Source.FROM_BLOCK, block__is_cancelled=False)
        .with_active_booking_count()  # one aggregate, not a COUNT per row — the list is unbounded
        .with_pending_hold_count()  # holds consume seats but hide from active() — show them, not ghosts
        .select_related("orienter", "orientation_type")
    )
    holders = Prefetch(
        "bookings", queryset=OrientationBooking.objects.seat_holding().select_related("member"), to_attr="holders"
    )
    segments = Prefetch(
        "slots",
        queryset=OrientationSlot.objects.holding_seats().select_related("orientation_type").prefetch_related(holders),
        to_attr="live_segments",
    )
    windows = (
        guild.orientation_blocks.upcoming().select_related("orienter", "orientation_type").prefetch_related(segments)
    )
    slot_rows = list(slots)
    # A slot over a reservation or block on an item it uses is hidden from members (#665).
    attach_blocking_reservations(slot_rows)
    times: list[dict[str, Any]] = [{"kind": "slot", "item": slot} for slot in slot_rows]
    times.extend({"kind": "window", "item": window} for window in windows)
    return sorted(times, key=lambda entry: entry["item"].starts_at)


def _guild_orientations_url(guild: Guild) -> str:
    """The guild's Orientations page (#672): where every orientation save lands and every link into it points."""
    return reverse("hub_guild_orientations", args=[guild.pk])


def _guild_orientations_context(
    request: HttpRequest,
    guild: Guild,
    *,
    orientation_form: Any = None,
    orientation_type_formset: Any = None,
    thankyou_email_form: Any = None,
    guild_rule_formset: Any = None,
) -> dict[str, Any]:
    """Build the render context for the guild's Orientations page (#672).

    Shared by ``guild_orientations`` (GET) and the orientation save views' invalid POST
    re-renders. Pass a bound ``orientation_form`` / ``orientation_type_formset`` /
    ``thankyou_email_form`` / ``guild_rule_formset`` to surface validation errors; unbound
    defaults are built otherwise.
    """
    from hub.forms import (
        GuildOrientationSettingsForm,
        GuildThankyouEmailForm,
        OrientationAvailabilityFormSet,
        OrientationSlotForm,
        OrientationTypeFormSet,
    )
    from hours.days_off import days_off_by_member
    from membership.models import GuildOrientationSettings
    from membership.permissions import can_edit_orienter_hours, guilds_for_new_orientation

    settings_obj, _ = GuildOrientationSettings.objects.get_or_create(guild=guild)

    # The Orientation Schedule overview + slots.
    # Every orientor edits their own recurring hours through the Edit Hours modal (its own
    # GET partial + save prefix) from their row in the overview — never by reloading this page.
    viewer = _get_member(request)
    can_edit_others_hours = can_edit_orienter_hours(request, guild, None)
    leadership = guild.leadership_members()
    leadership_ids = {m.pk for m in leadership}
    # An admin who is not on this guild's leadership gets no self row in the overview —
    # their personal rules would never generate slots (the save 403s that scope too). They clean
    # up any leftover rows via the Edit Hours modal on the Former Staff row. show_my_hours_card
    # now gates whether the viewer sees the Orientation Schedule (their own row within it).
    show_my_hours_card = viewer is not None and viewer.pk in leadership_ids
    rules_by_orienter: dict[int, list[Any]] = {}
    orphan_orienters: dict[int, Any] = {}
    for rule in guild.orientation_rules.exclude(orienter=None).select_related("orienter", "orientation_type"):
        orienter_id = rule.orienter_id
        assert orienter_id is not None  # guaranteed by the exclude(orienter=None) filter
        rules_by_orienter.setdefault(orienter_id, []).append(rule)
        if orienter_id not in leadership_ids:
            orphan_orienters[orienter_id] = rule.orienter
    orienter_overview = [_overview_group(m, rules_by_orienter.get(m.pk, [])) for m in leadership]
    former_staff_overview = sorted(
        (_overview_group(m, rules_by_orienter[pk]) for pk, m in orphan_orienters.items()),
        key=lambda group: group[0].staff_label.lower(),
    )
    guild_rules_qs = guild.orientation_rules.guild_level()
    has_guild_rules = guild_rules_qs.exists()
    upcoming_times_admin = _upcoming_times(guild)

    return {
        **_get_hub_context(request),
        "guild": guild,
        # The Orientations card's add opens the Add an Orientation page only when its Guild select offers this
        # guild (#680); a hidden guild an admin opens is not offered, so it adds a row here instead.
        "add_page_offers_guild": any(g.pk == guild.pk for g in guilds_for_new_orientation(request)),
        "orientation_form": (
            orientation_form if orientation_form is not None else GuildOrientationSettingsForm(instance=settings_obj)
        ),
        "orientation_type_formset": (
            orientation_type_formset
            if orientation_type_formset is not None
            else OrientationTypeFormSet(instance=guild, prefix="otypes")
        ),
        "orientation_is_paid": guild.orientation_types.active()
        .filter(Q(price_cents__gt=0) | Q(is_donation=True))
        .exists(),
        "orientation_split": _orientation_split_percents(),
        # The per type photo field (#502) rejects an oversized file before it posts.
        "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
        "thankyou_email_form": (
            thankyou_email_form if thankyou_email_form is not None else GuildThankyouEmailForm(instance=settings_obj)
        ),
        "viewer_member_pk": viewer.pk if viewer is not None else None,
        "show_my_hours_card": show_my_hours_card,
        "can_edit_others_hours": can_edit_others_hours,
        # Edit Hours on another staffer's row opens their My Hours: admins only (#1300, Felix 3).
        "hours_for_others": ViewAs.for_request(request).actual_is_admin,
        "orienter_overview": orienter_overview,
        # Each person's upcoming days off (#767), the "Off Nov 26, Dec 25." line under their rules.
        "days_off_by_member": days_off_by_member(leadership),
        "former_staff_overview": former_staff_overview,
        "guild_rule_formset": (
            guild_rule_formset
            if guild_rule_formset is not None
            else (
                OrientationAvailabilityFormSet(
                    instance=guild, prefix="guild_rules", queryset=guild_rules_qs, form_kwargs={"guild": guild}
                )
                if has_guild_rules and can_edit_others_hours
                else None
            )
        ),
        "guild_rules_readonly": (list(guild_rules_qs) if has_guild_rules and not can_edit_others_hours else []),
        "upcoming_times_admin": upcoming_times_admin,
        "slot_form": OrientationSlotForm(guild=guild, acting_member=viewer, lock_to_acting=not can_edit_others_hours),
        "slot_form_locked": not can_edit_others_hours,
    }


def _guild_edit_context(
    request: HttpRequest,
    guild: Guild,
    *,
    form: GuildEditForm | None = None,
    welcome_email_form: Any = None,
    studio_hours_formset: Any = None,
    mailing_list_formset: Any = None,
) -> dict[str, Any]:
    """Build the full render context for Guild Settings (every in-page tab).

    Shared by ``guild_edit`` (GET + invalid-POST re-render) and the per tab save views'
    invalid-POST re-renders. Pass a bound ``form`` (or a tab's bound form or formset) to
    surface validation errors; unbound defaults are built otherwise. FAQ and Links each save
    via their own endpoint (the FAQ/Links idiom), so their formsets are unbound here.
    Orientations have their own page and context (``_guild_orientations_context``, #672).
    """
    from hub.forms import (
        GuildApprovedTeacherAddForm,
        GuildFAQItemFormSet,
        GuildLeadForm,
        GuildLinkFormSet,
        GuildMailingListFormSet,
        GuildReservationsSettingsForm,
        GuildStaffAddForm,
        GuildStaffHeadingForm,
        GuildTeachersSettingsForm,
        GuildVisibilityForm,
        GuildWelcomeEmailForm,
        StudioHoursFormSet,
    )
    from hub.cubby_forms import GuildCubbiesSettingsForm
    from membership.models import GuildOrientationSettings
    from membership.permissions import can_create_equipment, can_set_class_reviewers, manageable_equipment_ids

    settings_obj, _ = GuildOrientationSettings.objects.get_or_create(guild=guild)
    ctx = _get_hub_context(request)
    recipients = guild.announcement_recipients()
    # The member Actions menu's Add to Staff and Approve to Teach (#1735, #1889) link here with
    # ?member=<pk>: anyone the viewer may act on starts picked in both add forms that offer them.
    from membership.guild_roster import preselected_member

    preselect = preselected_member(actionable_members(request), request.GET.get("member"))
    member_initial = {"member": preselect} if preselect is not None else None

    # The Reservations tab's item list (#502): every item the guild owns, active first, with a
    # Manage link only where the viewer may manage that item (editing the guild is not managing
    # its items), decided for the whole list at once.
    reservable_items = list(guild.equipment.order_by("-is_active", "name"))
    manageable_ids = manageable_equipment_ids(request, reservable_items)

    return {
        **ctx,
        # Ruling 10's Needs Attention section, above the tab strip. It lands in the shared
        # context builder so an invalid save re-renders it instead of blanking it.
        **_guild_attention_context(request, guild),
        "guild": guild,
        "announcement_recipient_count": len(recipients),
        "announcement_recipient_emails": sorted(user.email for user, _reason in recipients),
        "form": form if form is not None else GuildEditForm(instance=guild),
        "faq_formset": GuildFAQItemFormSet(instance=guild, prefix="faq"),
        "link_formset": GuildLinkFormSet(instance=guild, prefix="links"),
        "mailing_list_formset": (
            mailing_list_formset
            if mailing_list_formset is not None
            else GuildMailingListFormSet(instance=guild, prefix="mailing_list", queryset=guild.mailing_list_rows())
        ),
        "staff_rows": guild.staff_layout(),
        # Its own ids: the page's main form already has an id_name (the guild's name).
        "staff_heading_form": GuildStaffHeadingForm(auto_id="id_section_%s"),
        # The Staff tab's Class Reviewer switches (#816): who is on, and whether this viewer may flip them.
        "class_reviewer_ids": guild.class_reviewer_ids(),
        "can_set_class_reviewers": can_set_class_reviewers(request, guild),
        "staff_add_form": GuildStaffAddForm(
            initial=member_initial,
            member_queryset=_staff_candidates(),
            guild=guild,
            allow_co_lead=_viewing_as_admin(request),
            allow_class_reviewer=can_set_class_reviewers(request, guild),
        ),
        # Admin-only: the Guild Lead card on the Staff tab. None for everyone else, so the
        # template's {% if lead_form %} gate and the endpoint's _require_admin stay aligned.
        "lead_form": GuildLeadForm(member_queryset=_lead_candidates(guild)) if _viewing_as_admin(request) else None,
        "visibility_form": GuildVisibilityForm(instance=guild),
        "is_admin": _viewing_as_admin(request),
        "google_sync_enabled": _google_sync_enabled(),
        "notes": guild.meeting_notes.prefetch_related("attachments"),
        # Everything the guild has on the calendar except its standing studio hours, which
        # have their own editor on this page. Keyed on "not studio hours" rather than "is a
        # meeting" so a public event the guild hosts stays on its own Events tab (#505).
        # That leaves ``CommunityEventQuerySet.meetings()`` with no production caller; it is
        # kept for its spec and for anything that genuinely wants only the meetings.
        "events": (
            guild.events.exclude(event_type=CommunityEvent.EventType.STUDIO_HOURS).upcoming().select_related("guild")
        ),
        "studio_hours_formset": (
            studio_hours_formset
            if studio_hours_formset is not None
            else StudioHoursFormSet(
                queryset=guild.events.studio_hours(), prefix="studio_hours", form_kwargs={"guild": guild}
            )
        ),
        "welcome_email_form": (
            welcome_email_form if welcome_email_form is not None else GuildWelcomeEmailForm(instance=settings_obj)
        ),
        # The Reservations tab (#502): the guild page toggle, then the guild's items.
        "reservations_settings_form": GuildReservationsSettingsForm(instance=guild),
        # The Teachers tab (#1677): the Only approved teachers switch, its message, and the list.
        "teachers_settings_form": GuildTeachersSettingsForm(instance=guild),
        "approved_teacher_add_form": GuildApprovedTeacherAddForm(guild=guild, initial=member_initial),
        "approved_teachers": guild.approved_teachers.order_by("full_legal_name"),
        # The Cubbies tab (#977): the guild page switch; the shelves live on the Cubbies manager.
        # Only whoever runs the guild's cubbies sees it (#1015): the lead, staff and admins.
        "cubbies_settings_form": GuildCubbiesSettingsForm(instance=guild),
        "can_manage_cubbies": can_manage_cubbies(request, guild),
        "reservable_items": [{"equipment": item, "can_manage": item.pk in manageable_ids} for item in reservable_items],
        "can_create_equipment": can_create_equipment(request),
        # A Class Reviewer's Get Set Up card (#1167), on a guild they review for.
        **page_setups(request, *_class_reviewer_setup_for(request, guild)),
    }


def _class_reviewer_setup_for(request: HttpRequest, guild: Guild) -> list[str]:
    """Class Reviewer, when the viewer is one on ``guild``: its card belongs on the guilds they review."""
    from membership.models import SetupPermission

    member = _get_member(request)
    if member is None or not guild.staff_memberships.filter(member=member, can_review_classes=True).exists():
        return []
    return [SetupPermission.CLASS_REVIEWER]


@login_required
def guild_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Full guild edit page (GET) + handler (POST). Admin, or this guild's lead/staff only.

    Meeting Notes and Events are in-page tabs here (see ``_guild_edit_context``), not separate
    pages. Orientations moved to their own page (#672): a GET for the old ``?tab=orientations``
    redirects there, so links already shared in Discord and email keep working. The Cubbies tab
    is only for whoever runs the guild's cubbies (#1015, ``can_manage_cubbies``), so a GET for
    ``?tab=cubbies`` from anyone else lands on the page itself. Each
    non-Basic/Meetings/Images section saves via its own endpoint, so the main form below only
    covers Basic/Meetings/Images.
    """
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    if request.method == "GET" and request.GET.get("tab") == "orientations":
        return redirect(_guild_orientations_url(guild))
    if request.method == "GET" and request.GET.get("tab") == "cubbies" and not can_manage_cubbies(request, guild):
        # The Cubbies tab is the lead's, the staff's and the admins' (#1015); a stale link to it opens Basic Information.
        return redirect("hub_guild_edit", pk=guild.pk)

    if request.method == "POST":
        form = GuildEditForm(request.POST, request.FILES, instance=guild)
        if form.is_valid():
            from membership.needs_attention import clear_fixed

            form.save()
            guild.add_gallery_images(request.FILES.getlist("gallery_images"))
            # Setting a meeting from the Needs attention item clears it now, not on tomorrow's run (#953).
            clear_fixed(guild)
            if wants_autosave(request):
                return autosave_saved()
            messages.success(request, "Guild page updated.")
            if request.POST.get("after") == "edit":
                return redirect("hub_guild_edit", pk=guild.pk)
            return redirect("hub_guild_detail", slug=guild.slug)
        if wants_autosave(request):
            return autosave_refused(form)
        return render(request, "hub/guild_edit.html", _guild_edit_context(request, guild, form=form))

    return render(
        request,
        "hub/guild_edit.html",
        _guild_edit_context(request, guild),
    )


def _render_guild_orientations(request: HttpRequest, guild: Guild, **bound: Any) -> HttpResponse:
    """Render the guild's Orientations page, with any bound form or formset (``bound``) showing its errors."""
    return render(request, "hub/guild_orientations.html", _guild_orientations_context(request, guild, **bound))


@login_required
def guild_orientations(request: HttpRequest, pk: int) -> HttpResponse:
    """The guild's Orientations page (#672): every orientation setting for one guild, under its own title.

    Gated exactly like Guild Settings (``_require_can_edit_guild``): admins and the
    guild's lead and staff. An orientor sees only their own Edit Hours row; a lead or admin
    sees everyone's (``_guild_orientations_context``). Each card saves through its own
    endpoint, which lands back here.
    """
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    return _render_guild_orientations(request, guild)


def _qr_attachment(fmt: str, svg: Callable[[], str], png: Callable[[], bytes], filename: str) -> HttpResponse:
    """A QR code download: ``svg()`` or ``png()`` as ``<filename>.<fmt>``; any other ``fmt`` is a 404."""
    if fmt == "svg":
        resp = HttpResponse(svg(), content_type="image/svg+xml")
    elif fmt == "png":
        resp = HttpResponse(png(), content_type="image/png")
    else:
        raise Http404
    resp["Content-Disposition"] = f'attachment; filename="{filename}.{fmt}"'
    return resp


@login_required
def guild_qr_download(request: HttpRequest, pk: int, fmt: str) -> HttpResponse:
    """Download this guild's vanity-URL QR code as SVG (default) or PNG (editor-gated)."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    return _qr_attachment(fmt, guild.qr_svg, guild.qr_png_bytes, f"{guild.slug}-qr")


@login_required
def guild_flyer(request: HttpRequest, pk: int) -> HttpResponse:
    """Print-optimized one-page flyer for a guild (leads → Print → Save as PDF)."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    return render(request, "hub/guild_flyer.html", {"guild": guild, "qr_svg": guild.qr_svg()})


def _guild_with_donate_link(request: HttpRequest, pk: int) -> Guild | HttpResponse:
    """The guild for a donate QR or flyer (#1386), or the guild QR's 403; a guild with no donate link is a 404."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    if not guild.donate_url:
        raise Http404
    return guild


@login_required
def guild_donate_qr_download(request: HttpRequest, pk: int, fmt: str) -> HttpResponse:
    """Download a QR code of the guild's donate link as SVG or PNG (#1386), gated like the guild QR."""
    guild = _guild_with_donate_link(request, pk)
    if isinstance(guild, HttpResponse):
        return guild
    return _qr_attachment(fmt, guild.donate_qr_svg, guild.donate_qr_png_bytes, f"{guild.slug}-donate-qr")


@login_required
def guild_donate_flyer(request: HttpRequest, pk: int) -> HttpResponse:
    """The guild's one page donate flyer (#1386): "Donate to <Guild>", a large QR of the link and the link."""
    guild = _guild_with_donate_link(request, pk)
    if isinstance(guild, HttpResponse):
        return guild
    return render(request, "hub/guild_donate_flyer.html", {"guild": guild, "qr_svg": guild.donate_qr_svg()})


@login_required
@require_POST
def guild_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Soft-delete a guild (admin only). Hides it everywhere; its data and relations are kept."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    guild.soft_delete()
    messages.success(request, f"“{guild.name}” has been deleted.")
    return redirect("home")


@login_required
@require_POST
def guild_visibility_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save a guild's two admin switches: Visible to members and New Guild. Admin only.

    Posted whole (both booleans) by :class:`~hub.forms.GuildVisibilityForm` from the guild
    editor's Basic tab and from each row of Admin Tools > Guilds (:func:`admin_guilds`, #1086).
    Gated with ``_require_admin`` (the same effective-admin gate as the Danger Zone
    delete on this page), so a guild lead or staffer gets a 403 and never sees the
    control. Turning Visible off removes the guild from the sidebar, directory, community
    calendar, and voting (existing ``is_active`` behavior); the guild page and this
    settings page stay reachable by direct link so an admin can turn it back on.
    Redirects back to the Basic tab.
    """
    from hub.forms import GuildVisibilityForm

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    form = GuildVisibilityForm(request.POST, instance=guild)
    form.is_valid()  # single-boolean form; populates cleaned_data. save() below raises loudly if ever invalid.
    form.save()
    if wants_autosave(request):
        return autosave_saved()
    messages.success(
        request,
        "This guild is now visible to members." if guild.is_active else "This guild is now hidden from members.",
    )
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=basic")


@login_required
def admin_guilds(request: HttpRequest) -> HttpResponse:
    """Admin Tools > Guilds (#1086): every guild in one table with its two admin switches.

    Each row is a :class:`~hub.forms.GuildVisibilityForm` that autosaves to
    :func:`guild_visibility_save`, the same endpoint as the guild editor's Basic tab, so the two
    places cannot drift. Soft-deleted guilds are left out by ``Guild.objects``. Gated with
    ``_require_admin`` (effective admin, ``view_as`` aware), as the save is.
    """
    from hub.forms import GuildVisibilityForm

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    rows = [(guild, GuildVisibilityForm.for_row(guild)) for guild in Guild.objects.order_by("name")]
    return render(request, "hub/admin/guilds.html", {**_get_hub_context(request), "guild_rows": rows})


@login_required
def guild_orientation_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Save handler for the Orientations tab's settings form (recurring hours save separately).

    The editor itself is an in-page tab on ``guild_edit``, so a GET just sends the viewer there.
    A POST validates the settings, saves, regenerates slots (seat/duration changes affect them),
    and redirects back to the tab; an invalid POST re-renders the full guild edit page with the
    settings form's errors. Recurring hours save through their own form
    (:func:`guild_orientation_hours_save`). Open to anyone who may manage the guild's orientations
    (lead, admin, or staff).
    """
    from hub.forms import GuildOrientationSettingsForm
    from membership.models import GuildOrientationSettings

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_manage_orientations(request, guild)
    if forbidden is not None:
        return forbidden
    orientations_page = _guild_orientations_url(guild)
    if request.method != "POST":
        return redirect(orientations_page)

    settings_obj, _ = GuildOrientationSettings.objects.get_or_create(guild=guild)
    form = GuildOrientationSettingsForm(request.POST, instance=settings_obj)
    if form.is_valid():
        form.save()
        # Materialize bookable slots now so seat/duration changes show up immediately —
        # don't make the editor wait for the nightly generation cron.
        from membership import orientations

        orientations.generate_slots(guild=guild)
        if wants_autosave(request):
            return autosave_saved()
        messages.success(request, "Orientation settings updated.")
        return redirect(orientations_page)

    if wants_autosave(request):
        return autosave_refused(form)
    return _render_guild_orientations(request, guild, orientation_form=form)


@login_required
@require_POST
def guild_orientation_types_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the Orientation Types list from its own form on the Orientations tab.

    The types editor is its own ``<form>`` (the FAQ/Links idiom). A valid save
    regenerates slots (a type toggled inactive stops generating; a reactivated one
    resumes) and redirects back to the tab; an invalid save re-renders the page with
    the bound formset's errors. Open to anyone who may manage the guild's
    orientations (lead, admin, or staff).
    """
    from hub.forms import OrientationTypeFormSet
    from membership import orientations

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_manage_orientations(request, guild)
    if forbidden is not None:
        return forbidden
    formset = OrientationTypeFormSet(request.POST, request.FILES, instance=guild, prefix="otypes")
    if formset.is_valid():
        formset.save()
        orientations.generate_slots(guild=guild)
        if wants_autosave(request):
            return autosave_saved({"otypes": formset_rows(formset)})
        messages.success(request, "Orientations saved.")
        return redirect(_guild_orientations_url(guild))
    if wants_autosave(request):
        return autosave_refused(formset)
    return _render_guild_orientations(request, guild, orientation_type_formset=formset)


def _hours_save_message(
    *, deleted_rules: int, removed: int, kept: int, shared_farewell: str | None = None, card: str = "Upcoming Times"
) -> str:
    """The success flash for an hours save — with real retirement counts on a delete or a pause.

    Owner-neutral: leads with "Hours deleted." when a rule went, "Hours saved."
    otherwise, and appends the counts whenever a delete ran or a pause retired
    something (a pause keeps the rule but its open slots still vanish, so the
    member-facing effect is named). ``shared_farewell`` is the owner's one-way-door
    sentence, passed by the caller when a delete emptied the shared rows.
    """
    if not deleted_rules and not removed and not kept:
        return "Hours saved."
    if deleted_rules and shared_farewell:
        return shared_farewell
    parts = ["Hours deleted." if deleted_rules else "Hours saved."]
    if removed:
        parts.append(f"Removed {removed} upcoming open slot{'' if removed == 1 else 's'}.")
    if kept:
        pronoun = "it" if kept == 1 else "them"
        parts.append(f"{kept} booked slot{'' if kept == 1 else 's'} kept. Cancel {pronoun} from the {card} card.")
    return " ".join(parts)


_GUILD_SHARED_FAREWELL = (
    "Shared hours deleted. From now on recurring hours are personal. "
    "Use an Any orientor one-off slot for shared coverage."
)


def _personal_hours_prefix(request: HttpRequest, *, is_htmx: bool) -> str:
    """Pick the whitelisted formset prefix for the Edit Shared Hours modal (the equipment save's only scope now).

    The modal posts ``modal_rules`` over HTMX. It is accepted only WITH the ``HX-Request``
    header, so its DOM ids never collide with anything else on the page. Any other prefix, or
    ``modal_rules`` on a non-HTMX request, is a 404 (fail loudly).
    """
    prefix = request.POST.get("formset_prefix", "")
    if prefix != "modal_rules":
        raise Http404("Unknown formset prefix.")
    if not is_htmx:
        raise Http404("The modal hours editor requires an HTMX request.")
    return prefix


@login_required
@require_POST
def guild_orientation_hours_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the guild's shared recurring orientation hours (Guild Hours, Any Orientor) from the Orientations page.

    The legacy ``guild_rules`` rows only: a person's own hours are set on My Hours since #1300, so a
    posted ``orienter_scope`` (the old Edit Hours modal) goes there, saving nothing. Gate is
    ``can_edit_orienter_hours``. Deleted rows retire via ``retire_rule`` and saved hours materialize
    slots immediately. The card saves itself (``hub.autosave``): JSON either way; without the script,
    a flash and a redirect to the page, or the page again with the bound formset.
    """
    from hub.forms import OrientationAvailabilityFormSet
    from membership import orientations
    from membership.permissions import can_edit_orienter_hours

    guild = get_object_or_404(Guild, pk=pk)
    if request.POST.get("orienter_scope"):
        return to_my_hours(request, request.POST["orienter_scope"])
    if not can_edit_orienter_hours(request, guild, None):
        return HttpResponse("Forbidden", status=403)
    prefix = "guild_rules"
    formset = OrientationAvailabilityFormSet(
        request.POST,
        instance=guild,
        prefix=prefix,
        queryset=guild.orientation_rules.guild_level(),
        form_kwargs={"guild": guild, "orienter": None, "allow_open": False},
    )
    if formset.is_valid():
        deleted_rules, removed, kept = _apply_hours_formset(formset)
        orientations.generate_slots(guild=guild)
        if wants_autosave(request):
            return autosave_saved({prefix: formset_rows(formset)})
        shared_emptied = not guild.orientation_rules.guild_level().exists()
        messages.success(
            request,
            _hours_save_message(
                deleted_rules=deleted_rules,
                removed=removed,
                kept=kept,
                shared_farewell=_GUILD_SHARED_FAREWELL if shared_emptied else None,
            ),
        )
        return redirect(_guild_orientations_url(guild))
    if wants_autosave(request):
        return autosave_refused(formset)
    return _render_guild_orientations(request, guild, guild_rule_formset=formset)


@login_required
def guild_orientation_hours_form(request: HttpRequest, pk: int) -> HttpResponse:
    """The old Edit Hours modal for one orientor (``?orienter=<pk>``): My Hours, where hours are set since #1300."""
    get_object_or_404(Guild, pk=pk)
    return to_my_hours(request, request.GET.get("orienter", ""))


def _flipped_off(rule_form: Any) -> bool:
    """True for a saved rule whose Active toggle just went from on to off (never a delete or a new row)."""
    if not rule_form.instance.pk or not rule_form.cleaned_data or rule_form.cleaned_data.get("DELETE"):
        return False
    return "is_active" in rule_form.changed_data and not rule_form.cleaned_data["is_active"]


def _apply_hours_formset(formset: Any) -> tuple[int, int, int]:
    """Apply a valid shared hours formset (a guild's Guild Hours, a tool's Edit Shared Hours): retire deleted rules, save the rest.

    A saved rule whose Active toggle flipped from on to off also retires its future
    open generated slots (booked ones stay, capped), so a pause is as honest as a
    delete; the ``bookable()`` rule gate stops new bookings on the kept slots. Shared rows
    are always fixed start times and gain no new rows, so nothing is restyled or stamped
    (a person's own hours are set on My Hours since #1300).

    Returns ``(deleted_rules, open_slots_removed, kept_with_bookings)`` for the flash.
    """
    from membership import orientations

    removed = kept = deleted_rules = 0
    for rule_form in formset.deleted_forms:
        if rule_form.instance.pk:
            rule_removed, rule_kept = orientations.retire_rule(rule_form.instance)
            removed += rule_removed
            kept += rule_kept
            deleted_rules += 1
    paused = [rule_form.instance for rule_form in formset.forms if _flipped_off(rule_form)]
    for rule in formset.save(commit=False):
        rule.save()
    for rule in paused:
        rule_removed, rule_kept = orientations.retire_open_slots(rule)
        removed += rule_removed
        kept += rule_kept
    return deleted_rules, removed, kept


@login_required
@require_POST
def guild_studio_hours_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the weekly Studio Hours from their own form on the Studio Hours tab.

    The studio-hours list editor is its own ``<form>`` (outside the main guild form, like the
    FAQ/Links/recurring-hours editors), so it saves independently. Each row is a WEEKLY,
    PUBLIC-targeted ``STUDIO_HOURS`` :class:`CommunityEvent`; the form does the translation.
    Deleted rows are removed from Google *before* the FOG row is gone; saved rows are mirrored to
    the Public calendar best-effort (a Google outage never blocks the save). Editor-gated.
    """
    from hub.forms import StudioHoursFormSet

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    formset = StudioHoursFormSet(
        request.POST,
        queryset=guild.events.studio_hours(),
        prefix="studio_hours",
        form_kwargs={"guild": guild},
    )
    if formset.is_valid():
        for form in formset.deleted_forms:
            if form.instance.pk:
                form.instance.remove_from_google()  # best-effort; must run before the row is deleted
                form.instance.remove_from_discord()  # no-op for studio hours; keeps the delete paths parallel
        saved = formset.save()  # creates/updates the kept rows, deletes the flagged ones
        for event in saved:
            event.push_to_google()  # best-effort, gated — mirrors the row to the Public calendar
            event.push_to_discord()  # no-op for studio hours (never a Scheduled Event)
        if wants_autosave(request):
            return autosave_saved({"studio_hours": formset_rows(formset)})
        messages.success(request, "Studio hours saved.")
        return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=studio_hours")

    if wants_autosave(request):
        return autosave_refused(formset)
    ctx = _guild_edit_context(request, guild, studio_hours_formset=formset)
    return render(request, "hub/guild_edit.html", ctx)


def _staff_candidates() -> Any:
    """Active members who can be added as guild staff, the lead included: they can be an Orientor too (#1884)."""
    from membership.models import Member

    return Member.objects.filter(status=Member.Status.ACTIVE).without_hidden().order_by("full_legal_name")


def _lead_candidates(guild: Guild) -> Any:
    """Members an admin may pick as the guild's lead — everyone but the current lead.

    Deliberately wider than ``_staff_candidates``: like the ``set_guild_lead`` command, any
    member may be assigned, and ``Guild.assign_lead`` surfaces warnings (not Active, no linked
    user) instead of refusing.
    """
    from membership.models import Member

    qs = Member.objects.all()
    if guild.guild_lead_id is not None:
        qs = qs.exclude(pk=guild.guild_lead_id)
    return qs.order_by("full_legal_name")


@login_required
@require_POST
def guild_staff_add(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — a lead/admin/staff member assigns another member a guild staff role.

    The Class Reviewer switch on the form (#968) is honoured only for the lead or an admin
    (:func:`membership.permissions.can_set_class_reviewers`); for anyone else the form has no
    such field, so a forged value is dropped.
    """
    from hub.forms import GuildStaffAddForm
    from membership.permissions import can_set_class_reviewers

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    form = GuildStaffAddForm(
        request.POST,
        member_queryset=_staff_candidates(),
        guild=guild,
        allow_co_lead=_viewing_as_admin(request),
        allow_class_reviewer=can_set_class_reviewers(request, guild),
    )
    if form.is_valid():
        member = form.cleaned_data["member"]
        staff = guild.add_staff(
            member,
            role=form.cleaned_data["role"] or "",
            custom_title=form.cleaned_data["custom_title"],
            class_reviewer=form.cleaned_data["class_reviewer"],
            granted_by=cast(User, request.user),
        )
        messages.success(request, _staff_added_message(member, guild, staff))
    else:
        error_list = form.non_field_errors() or next(iter(form.errors.values()))
        messages.error(request, str(error_list[0]))
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff")


@login_required
@require_POST
def guild_staff_remove(request: HttpRequest, pk: int, staff_pk: int) -> HttpResponse:
    """POST-only — a lead/admin/staff member removes a staff role from this guild."""
    from membership.models import GuildStaffMembership

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    staff = get_object_or_404(GuildStaffMembership, pk=staff_pk, guild=guild)
    messages.success(request, _remove_staff(guild, staff, changed_by=cast(User, request.user)))
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff")


def _staff_added_message(member: Member, guild: Guild, staff: GuildStaffMembership | None) -> str:
    """The flash for :meth:`Guild.add_staff`, on the Staff tab and the member edit page alike (#968)."""
    if staff is None:
        return f"{member.staff_label} now reviews {guild.name} classes."
    message = f"{member.staff_label} is now {staff.display_title} of {guild.name}."
    if staff.can_review_classes and staff.custom_title != staff.CLASS_REVIEWER_TITLE:
        message += " Class Reviewer is on."
    return message


def _remove_staff(guild: Guild, staff: GuildStaffMembership, *, changed_by: User) -> str:
    """Remove one staff row through :meth:`Guild.remove_staff` and return the flash for it.

    Their personal orienter hours retire only when this was their last leadership row here;
    booked times they still hold are named so someone cancels or runs them. ``changed_by`` is
    who pressed Remove, named in the permission row (#1361).
    """
    member_name = staff.member.staff_label
    title_label = staff.display_title
    booked_remaining = guild.remove_staff(staff, changed_by=changed_by)
    message = f"{member_name} is no longer {title_label} of {guild.name}."
    if booked_remaining:
        message += (
            f" They still have {booked_remaining} upcoming booked "
            f"orientation{'' if booked_remaining == 1 else 's'}. Cancel them from the "
            "Upcoming Times card on the Orientations tab if they won't be run."
        )
    return message


@login_required
@require_POST
def guild_staff_class_reviewer(request: HttpRequest, pk: int, member_pk: int) -> HttpResponse:
    """Set a staff member's Class Reviewer switch on this guild (HTMX; 204 + toast) (#816).

    Only the guild lead and admins may (:func:`membership.permissions.can_set_class_reviewers`);
    anyone else gets a 403, and a member with no staff row on this guild a 404. The checkbox
    posts ``on`` when checked and omits it when unchecked, so its presence is the new state,
    and every staff row the member holds here is set together. Turning it on emails the member
    what Class Reviewer does (#1163); turning it off sends nothing.
    """
    from membership.models import Member
    from membership.permissions import can_set_class_reviewers

    guild = get_object_or_404(Guild, pk=pk)
    if not can_set_class_reviewers(request, guild):
        return HttpResponse("Forbidden", status=403)
    member = get_object_or_404(Member, pk=member_pk)
    on = "on" in request.POST
    if guild.set_class_reviewer(member, on, granted_by=cast(User, request.user)) == 0:
        raise Http404("That member is not on this guild's staff.")
    response = HttpResponse(status=204)
    if on:
        trigger_toast(response, f"{member.staff_label} now reviews {guild.name} classes.", "success")
    else:
        trigger_toast(response, f"{member.staff_label} no longer reviews {guild.name} classes.", "info")
    return response


@login_required
@require_POST
def guild_staff_order(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the Guild Staff list's new order at once, from a drag or an arrow on the Staff tab (#1535).

    The same gate as the Staff tab's other actions. A 204 when saved; a list that no longer names
    every item of the guild exactly once is refused with a 409 and the stale list toast, and nothing
    moves. Silent: no email, Discord post or activity line.
    """
    from hub.forms import GuildStaffOrderForm
    from membership.models import GuildStaffOrderStaleError

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    form = GuildStaffOrderForm(request.POST)
    try:
        if not form.is_valid():
            raise GuildStaffOrderStaleError(form.errors["order"][0])
        guild.reorder_staff(form.cleaned_data["order"])
    except GuildStaffOrderStaleError as exc:
        response = HttpResponse(status=409)
        trigger_toast(response, str(exc), "error")
        return response
    return HttpResponse(status=204)


def _staff_tab(guild: Guild) -> HttpResponse:
    """Back to Guild Settings > Staff."""
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff")


@login_required
@require_POST
def guild_staff_heading_add(request: HttpRequest, pk: int) -> HttpResponse:
    """+ Add a section on the Staff tab (#1535): a heading named as typed, last in the list; a blank name adds nothing."""
    from hub.forms import GuildStaffHeadingForm

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    form = GuildStaffHeadingForm(request.POST)
    if form.is_valid():
        heading = guild.add_staff_heading(form.cleaned_data["name"])
        messages.success(request, f"Added the section {heading.name}. Drag it where it belongs.")
    else:
        messages.error(request, str(form.errors["name"][0]))
    return _staff_tab(guild)


@login_required
@require_POST
def guild_staff_heading_rename(request: HttpRequest, pk: int, heading_pk: int) -> HttpResponse:
    """Rename a section in place on the Staff tab (#1535): JSON ``{"name": ...}``, or 422 with the toast for a blank one."""
    from hub.forms import GuildStaffHeadingForm
    from membership.models import GuildStaffHeading

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    heading = get_object_or_404(GuildStaffHeading, pk=heading_pk, guild=guild)
    form = GuildStaffHeadingForm(request.POST)
    if not form.is_valid():
        response = JsonResponse({"errors": form.errors}, status=422)
        trigger_toast(response, str(form.errors["name"][0]), "error")
        return response
    heading.rename(form.cleaned_data["name"])
    return JsonResponse({"name": heading.name})


@login_required
@require_POST
def guild_staff_heading_delete(request: HttpRequest, pk: int, heading_pk: int) -> HttpResponse:
    """Remove a section from the confirm on the Staff tab (#1535); every row stays where it was."""
    from membership.models import GuildStaffHeading

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    heading = get_object_or_404(GuildStaffHeading, pk=heading_pk, guild=guild)
    heading.delete()
    messages.success(request, f"Removed the section {heading.name}. Everyone listed under it stays where they were.")
    return _staff_tab(guild)


def _flash_hidden_times(request: HttpRequest, guild: Guild, previous: Member | None, new_lead: Member | None) -> None:
    """Flash :meth:`Guild.hidden_times_notice` after a lead is replaced or cleared, when it has something to say (#1129)."""
    notice = guild.hidden_times_notice(previous, new_lead)
    if notice:
        messages.warning(request, notice)


@login_required
@require_POST
def guild_lead_set(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — a fog admin sets or replaces this guild's lead (``Guild.guild_lead``).

    Admin-only by policy: leads and staff manage the staff roster below, but the lead FK
    itself is appointed by an admin (the web counterpart of the ``set_guild_lead`` command).
    """
    from hub.forms import GuildLeadForm

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden

    form = GuildLeadForm(request.POST, member_queryset=_lead_candidates(guild))
    if form.is_valid():
        member = form.cleaned_data["member"]
        previous = guild.guild_lead
        warnings = guild.assign_lead(member, changed_by=cast(User, request.user))
        messages.success(request, f"{member.staff_label} is now the lead of {guild.name}.")
        for warning in warnings:
            messages.warning(request, warning)
        _flash_hidden_times(request, guild, previous, member)
    else:
        error_list = form.non_field_errors() or next(iter(form.errors.values()))
        messages.error(request, str(error_list[0]))
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff")


@login_required
@require_POST
def guild_orientation_slot_add(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — add a one off to this guild: a fixed slot, or an open window (#532). Editors only."""
    from hub.forms import OrientationSlotForm
    from membership.models import OrientationSlot
    from membership.permissions import can_edit_orienter_hours

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_manage_orientations(request, guild)
    if forbidden is not None:
        return forbidden

    # Leads/admins may pick any leadership member (or "Any orientor"); plain staff
    # add slots for themselves only — the form locks and forces the acting member.
    form = OrientationSlotForm(
        request.POST,
        guild=guild,
        acting_member=_get_member(request),
        lock_to_acting=not can_edit_orienter_hours(request, guild, None),
    )
    if form.is_valid():
        if form.is_open:
            form.save_window()
            messages.success(request, "Open window added. Members can pick a time inside it.")
        else:
            slot = form.save(commit=False)
            slot.guild = guild
            slot.source = OrientationSlot.Source.MANUAL
            slot.save()
            messages.success(request, "Orientation slot added.")
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{field}: {error}")
    return redirect(_guild_orientations_url(guild))


@login_required
@require_POST
def guild_orientation_slot_space(request: HttpRequest, pk: int, slot_pk: int) -> HttpResponse:
    """POST: set whether an upcoming slot leaves its space open, and its note (#512 part 4).

    Guild staff and admins only, the Guild Settings gate. The slot is read through ``guild``, so a
    crafted POST naming another guild's slot is a 404. Autosaved from the Upcoming Times list.
    """
    from hub.forms import SlotSpaceForm

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    slot = get_object_or_404(guild.orientation_slots, pk=slot_pk)
    form = SlotSpaceForm.for_slot(slot, request.POST)
    if not form.is_valid():
        if wants_autosave(request):
            return autosave_refused(form)
        messages.error(request, "Keep the note to one short line.")
        return redirect(_guild_orientations_url(guild))
    form.save()
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Saved.")
    return redirect(_guild_orientations_url(guild))


@login_required
@require_POST
def guild_orientation_slot_cancel(request: HttpRequest, pk: int, slot_pk: int) -> HttpResponse:
    """POST-only — cancel a one-off or generated orientation slot (and its bookings). Editors only."""
    from membership import orientations

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_manage_orientations(request, guild)
    if forbidden is not None:
        return forbidden

    slot = get_object_or_404(guild.orientation_slots, pk=slot_pk)
    orientations.cancel_slot(slot, reason=request.POST.get("reason", ""), actor=cast(User, request.user))
    messages.success(request, "Orientation slot cancelled.")
    return redirect(_guild_orientations_url(guild))


def _bulk_cancel_message(cancelled: int, emailed: int) -> str:
    """The success line for a bulk cancel: how many times went, and how many members heard."""
    message = f"Cancelled {cancelled} upcoming time{'' if cancelled == 1 else 's'}."
    if emailed:
        message += f" {emailed} booked member{' was' if emailed == 1 else 's were'} emailed."
    return message


@login_required
@require_POST
def guild_orientation_times_bulk_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — cancel several Upcoming Times at once (#574). Editors only.

    The form reads the card's ``selected`` keys and ``orientations.cancel_times`` decides
    what is eligible and cancels it; a key that is not one of this guild's upcoming,
    uncancelled times is skipped, never an error page.
    """
    from hub.forms import OrientationTimesBulkCancelForm
    from membership import orientations

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_manage_orientations(request, guild)
    if forbidden is not None:
        return forbidden

    form = OrientationTimesBulkCancelForm(request.POST)
    form.is_valid()  # clean() never refuses: it only sorts keys and drops what is not one
    cancelled, emailed = orientations.cancel_times(
        guild, form.cleaned_data["slot_pks"], form.cleaned_data["window_pks"], actor=cast(User, request.user)
    )
    if cancelled:
        messages.success(request, _bulk_cancel_message(cancelled, emailed))
    else:
        messages.info(request, "Nothing to cancel. Those times were already cancelled or are not this guild's.")
    return redirect(_guild_orientations_url(guild))


def _booking_charge_cents(
    request: HttpRequest, orientation_type: OrientationType, member: Member, price: OrientationPrice
) -> int:
    """What ``member`` booking ``orientation_type`` at ``price`` pays, read from the POST: 0 books a free request, above 0 goes to checkout.

    On a sliding scale (#636) the member's ``amount``; otherwise the price itself, whatever was
    posted. Shared by the three booking roads so each refuses a bad amount before anything is
    booked, and a price that is no longer the ``quote`` the confirm step showed (#1856). A member
    who already holds this orientation is told that instead: booking it is what changed their price.

    Raises:
        OrientationError: When the member already has it, the price changed, or an amount is
            unreadable, missing or too low.
    """
    from hub.forms import OrientationAmountForm

    orientation_type.ensure_not_taken_by(member)
    price.ensure_quoted(request.POST.get("quote", ""))
    return price.charge_cents(OrientationAmountForm(request.POST).amount_cents() if price.member_chooses else None)


@login_required
@require_POST
def orientation_book(request: HttpRequest, slot_pk: int) -> HttpResponse:
    """POST-only — a logged-in member requests an orientation for a slot."""
    from membership import orientations
    from membership.models import OrientationError, OrientationSlot

    slot = get_object_or_404(
        OrientationSlot.objects.select_related("guild", "orientation_type", "guild__orientation_settings"), pk=slot_pk
    )
    member = _get_member(request)
    if member is None:
        messages.error(request, "You need a member profile to book an orientation.")
        return _orientation_return(request, slot.orientation_type)
    # Every refusal arrives as an OrientationError from OrientationSlot.ensure_bookable_for,
    # the choke point every booking road shares, and the handler below shows its sentence.
    price = slot.price_for(member)
    try:
        charge_cents = _booking_charge_cents(request, slot.orientation_type, member, price)
        if charge_cents:
            checkout_url = orientations.start_orientation_checkout(
                slot, member, note=request.POST.get("note", ""), amount_cents=charge_cents, quote=price.quote
            )
            return redirect(checkout_url)
        orientations.request_orientation(slot, member, note=request.POST.get("note", ""), quote=price.quote)
        confirmer = "a manager" if slot.orientation_type.is_equipment_owned else "the guild lead"
        messages.success(
            request,
            f"Orientation requested! Check your email for the details — it's not official until {confirmer} confirms.",
        )
    except OrientationError as exc:
        messages.error(request, str(exc))
    except Exception:
        logger.exception("Orientation checkout failed for slot %s.", slot.pk)
        messages.error(request, "We couldn't start the payment checkout. Please try again in a minute.")
    return _orientation_return(request, slot.orientation_type)


@login_required
@require_POST
def guild_orientation_request_custom(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — a member proposes a custom orientation time for a picked type.

    Creates a one-off slot at that time (sized by the type's duration, priced by the
    type) and books it, reusing the normal request/confirm/email flow via the
    :mod:`membership.orientations` service helpers."""
    from hub.forms import OrientationCustomRequestForm
    from membership.models import GuildOrientationSettings

    guild = get_object_or_404(Guild, pk=pk)
    member = _get_member(request)
    if member is None:
        messages.error(request, "You need a member profile to request an orientation.")
        return _orientation_return(request, guild)
    settings_obj = GuildOrientationSettings.objects.filter(guild=guild).first()
    if settings_obj is None or not settings_obj.takes_custom_requests:
        messages.error(request, "This guild isn't taking custom orientation requests right now.")
        return _orientation_return(request, guild)
    form = OrientationCustomRequestForm(request.POST, guild=guild)
    if not form.is_valid():
        messages.error(request, "Pick one of this guild's orientations and a valid future time.")
        return _orientation_return(request, guild)
    return _send_custom_request(
        request,
        guild,
        member,
        form,
        sent_message="Your orientation request was sent — the guild lead will confirm a time.",
    )


def _send_custom_request(
    request: HttpRequest, owner: Guild | Equipment, member: Member, form: Any, *, sent_message: str
) -> HttpResponse:
    """Book a validated custom time request for either owner and land the member (#733).

    The tail the guild and equipment roads share once their owner gate and
    ``OrientationCustomRequestForm`` have passed: a priced or sliding scale type opens Stripe
    Checkout first, a free one becomes a REQUESTED booking at once. The service rechecks
    the owner's switch, so a request the gate let through a moment too early still fails.
    """
    from membership import orientations
    from membership.models import OrientationError

    starts = form.cleaned_data["starts_at"]
    orientation_type = form.cleaned_data["orientation_type"]
    price = orientation_type.price_at(None, member)
    try:
        charge_cents = _booking_charge_cents(request, orientation_type, member, price)
    except OrientationError as exc:
        messages.error(request, str(exc))
        return _orientation_return(request, owner)
    if charge_cents:
        try:
            checkout_url = orientations.start_custom_orientation_checkout(
                owner,
                member,
                starts,
                orientation_type=orientation_type,
                note=form.cleaned_data["note"],
                amount_cents=charge_cents,
                quote=price.quote,
            )
        except OrientationError as exc:
            messages.error(request, str(exc))
            return _orientation_return(request, owner)
        except Exception:
            logger.exception("Custom orientation checkout failed for %s %s.", owner._meta.model_name, owner.pk)
            messages.error(request, "We couldn't start the payment checkout. Please try again in a minute.")
            return _orientation_return(request, owner)
        return redirect(checkout_url)
    try:
        orientations.request_custom_orientation(
            owner,
            member,
            starts,
            orientation_type=orientation_type,
            note=form.cleaned_data["note"],
            quote=price.quote,
        )
    except OrientationError as exc:
        messages.error(request, str(exc))
        return _orientation_return(request, owner)
    messages.success(request, sent_message)
    return _orientation_return(request, owner)


@login_required
def orientation_block_starts(request: HttpRequest, block_pk: int, type_pk: int) -> HttpResponse:
    """HTMX partial — the live valid start times inside one availability block for one type.

    Loaded into the guild page's pick-a-time modal. The options are computed fresh on
    every open, so a segment someone else just booked disappears before the member picks.
    """
    from hub.forms import OrientationAmountForm, OrientationBlockBookingForm
    from membership.models import OrientationAvailabilityBlock, OrientationType

    # offered(): a window whose orientor no longer runs the guild's orientations is gone (#1129).
    # A miss answers 200 with one line, not a 404: htmx drops a 4xx and would leave the
    # previous window's start form in the modal, which can book into that other window.
    block = (
        OrientationAvailabilityBlock.objects.offered().select_related("guild", "orienter").filter(pk=block_pk).first()
    )
    if block is None:
        return render(request, "hub/partials/orientation_block_start_form.html", {"block": None})
    orientation_type = get_object_or_404(OrientationType.objects.active(), pk=type_pk, guild_id=block.guild_id)
    form = OrientationBlockBookingForm(block=block, orientation_type=orientation_type)
    start_choices = list(form.fields["starts_at"].widget.choices)
    price = orientation_type.price_at(block, _get_member(request))
    # The Orientations page asks with ?next= so the booking lands back on it; only a local
    # path is carried into the form (the POST side checks it again).
    next_url = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ""
    return render(
        request,
        "hub/partials/orientation_block_start_form.html",
        {
            "block": block,
            "orientation_type": orientation_type,
            "form": form,
            "has_starts": bool(start_choices),
            "next_url": next_url,
            "price": price,
            "amount_form": OrientationAmountForm(price=price) if price.member_chooses else None,
        },
    )


@login_required
@require_POST
def orientation_block_book(request: HttpRequest, block_pk: int) -> HttpResponse:
    """POST-only — a member books a start time inside an availability block (issue #283).

    Free types ride :func:`membership.orientations.request_block_orientation`; paid types
    redirect into Stripe Checkout via the block checkout variant. Either way the interval
    is rechecked under the block-row lock, so a just-taken time fails with friendly copy.
    """
    from hub.forms import OrientationBlockBookingForm
    from membership import orientations
    from membership.models import OrientationAvailabilityBlock, OrientationError

    block = get_object_or_404(OrientationAvailabilityBlock.objects.select_related("guild"), pk=block_pk)
    member = _get_member(request)
    if member is None:
        messages.error(request, "You need a member profile to book an orientation.")
        return _orientation_return(request, block.guild)
    form = OrientationBlockBookingForm(request.POST, block=block)
    if not form.is_valid():
        messages.error(request, "Pick one of this guild's orientations and one of the listed times.")
        return _orientation_return(request, block.guild)
    starts = form.cleaned_data["starts_at"]
    orientation_type = form.cleaned_data["orientation_type"]
    note = form.cleaned_data["note"]
    price = orientation_type.price_at(block, member)
    try:
        charge_cents = _booking_charge_cents(request, orientation_type, member, price)
    except OrientationError as exc:
        messages.error(request, str(exc))
        return _orientation_return(request, block.guild)
    if charge_cents:
        try:
            checkout_url = orientations.start_block_orientation_checkout(
                block,
                member,
                starts,
                orientation_type=orientation_type,
                note=note,
                amount_cents=charge_cents,
                quote=price.quote,
            )
        except OrientationError as exc:
            messages.error(request, str(exc))
            return _orientation_return(request, block.guild)
        except Exception:
            logger.exception("Block orientation checkout failed for block %s.", block.pk)
            messages.error(request, "We couldn't start the payment checkout. Please try again in a minute.")
            return _orientation_return(request, block.guild)
        return redirect(checkout_url)
    try:
        orientations.request_block_orientation(
            block, member, starts, orientation_type=orientation_type, note=note, quote=price.quote
        )
        messages.success(
            request,
            "Orientation requested! Check your email for the details. It's not official until the guild confirms.",
        )
    except OrientationError as exc:
        messages.error(request, str(exc))
    return _orientation_return(request, block.guild)


def _info_first_prices(
    guild: Guild, orientation_types: list[OrientationType], member: Member | None
) -> dict[str, OrientationPrice]:
    """The first orientation discounts the info page shows ``member``, by orientation pk (#1856).

    The guild page's own rule (:func:`offer_first_discount`) over the times it would list, for a
    guild taking bookings. The times are read only when the member is new to an orientation with one.
    """
    from membership.models import OrientationAvailabilityBlock

    new_type_ids = member.first_discount_type_ids(orientation_types) if member is not None else set()
    if not new_type_ids:
        return {}
    slots = list(
        guild.orientation_slots.bookable().with_seat_holding_count().filter(orientation_type_id__in=new_type_ids)
    )
    blocks = list(guild.orientation_blocks.offered().select_related("orienter", "guild"))
    free_by_block = OrientationAvailabilityBlock.free_intervals_by_block(blocks)
    prices: dict[str, OrientationPrice] = {}
    for orientation_type in orientation_types:
        section: dict[str, Any] = {"type": orientation_type, "is_new": orientation_type.pk in new_type_ids}
        open_slots = [slot for slot in slots if slot.orientation_type_id == orientation_type.pk and not slot.is_full]
        offer_first_discount(
            section,
            [
                *orientation_type.offerable_slots(open_slots),
                *(b for b in blocks if b.valid_starts_for(orientation_type, free=free_by_block[b.pk])),
            ],
            takes_custom=orientation_type.allows_custom_requests,
        )
        if section["first_price"] is not None:
            prices[str(orientation_type.pk)] = section["first_price"]
    return prices


@login_required
def orientation_info(request: HttpRequest, pk: int) -> HttpResponse:
    """The guild's orientation info page (what to expect, how to prepare)."""
    from membership.models import GuildOrientationSettings

    guild = get_object_or_404(Guild, pk=pk)
    ctx = _get_hub_context(request)
    orientation = GuildOrientationSettings.objects.filter(guild=guild).first()
    orientation_types = list(guild.orientation_types.active())
    return render(
        request,
        "hub/orientation_info.html",
        {
            **ctx,
            "guild": guild,
            "orientation": orientation,
            "orientation_types": orientation_types,
            "first_prices": (
                _info_first_prices(guild, orientation_types, _get_member(request))
                if orientation is not None and orientation.is_accepting
                else {}
            ),
        },
    )


@login_required
def orientation_respond(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """Lead/admin respond view — confirm, decline, or cancel an orientation request."""
    from membership import orientations
    from membership.models import OrientationBooking

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("slot", "guild", "member", "orientation_type__equipment"),
        pk=booking_pk,
    )
    forbidden = _require_can_manage_booking(request, booking)
    if forbidden is not None:
        return forbidden

    from membership.models import OrientationError

    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "confirm":
                # Decision 7: credit the staffer who actually confirmed, not the guild lead.
                orientations.confirm_orientation(booking, oriented_by=_get_member(request))
                messages.success(request, "Orientation confirmed. We emailed the member.")
            elif action == "decline":
                orientations.decline_orientation(
                    booking, note=request.POST.get("note", ""), actor=cast(User, request.user)
                )
                messages.success(request, "Orientation declined. We let the member know.")
            elif action in ("confirm_change", "decline_change"):
                # A member's change of time (#1738): the form carries the change it was drawn for.
                result = orientations.answer_member_change(
                    booking,
                    confirm=action == "confirm_change",
                    key=request.POST.get("change", ""),
                    actor=_get_member(request),
                )
                messages.info(request, _CHANGE_ANSWER_MESSAGES[result])
        except OrientationError as exc:
            # E.g. a PENDING_PAYMENT checkout hold — not a booking yet, never actionable here.
            messages.error(request, str(exc))
        # The Bookings tab's menu posts ``next`` so the lead lands back on the tab (#626).
        return redirect(_safe_next(request, reverse("hub_orientation_respond", args=[booking.pk])))

    return _respond_page(request, booking)


#: The request page's line after an Orientor answers a member's change of time (#1738).
_CHANGE_ANSWER_MESSAGES = {
    "change_confirmed": "The new time is confirmed. We emailed the member an updated invite.",
    "change_declined": "Change declined. The booking keeps its time, and we let the member know.",
    "unavailable": "That time can't be booked anymore, so the booking keeps its time. We let the member know.",
    "passed": "That new time already passed, so the booking keeps its time.",
    "stale": "That change was withdrawn or replaced. The page shows where things stand.",
    "already": "This booking is no longer live, so nothing changed.",
}


def _respond_page(request: HttpRequest, booking: Any, *, message_form: Any = None) -> HttpResponse:
    """The request page for ``booking``: its details, actions, move modal and messages.

    ``message_form`` is a refused message, rendered back with what the leader typed.
    """
    from billing import late_fees
    from billing.forms import LateFeeWaiveForm
    from billing.models import LateCancellationFee
    from hub.forms import ThreadMessageForm
    from hub.view_as import has_refund_authority
    from membership.models import OrientationBooking

    # The booking's late cancellation fee (#456), if its self cancel was late: one query,
    # with what the card's label and the waive rule read.
    late_fee = (
        LateCancellationFee.objects.filter(orientation_booking=booking)
        .select_related(
            "member",
            "waived_by__member",
            "orientation_booking__slot",
            "orientation_booking__orientation_type__guild",
            "orientation_booking__orientation_type__equipment",
        )
        .first()
    )
    from hub.forms import OrientationMoveForm
    from membership.permissions import is_effective_staff

    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/orientation_respond.html",
        {
            **ctx,
            "booking": booking,
            "thread_messages": OrientationBooking.objects.with_thread().get(pk=booking.pk).thread(),
            "message_form": message_form or ThreadMessageForm(),
            # Who a message tells, beside Send; nothing for a member with no account, who hears nothing.
            "member_hears_line": (
                ""
                if booking.member.user_id is None
                else f"{booking.member.staff_label} gets it by email."
                if booking.member.is_locked_out
                else f"{booking.member.staff_label} gets it in the app and by email, per their settings."
            ),
            # Move to Another Time (#853): the modal's form, seeded with the current time.
            "move_form": OrientationMoveForm(booking=booking, auto_id="id_move_%s") if booking.is_movable else None,
            "refund_state": booking.refund_state if booking.amount_paid_cents else "none",
            "viewer_has_refund_authority": has_refund_authority(request),
            "viewer_is_admin": is_effective_staff(request),
            "late_fee": late_fee,
            "late_fee_waive_form": LateFeeWaiveForm(fee=late_fee) if late_fee is not None else None,
            "can_waive_fee": late_fee is not None and late_fees.can_waive(request, late_fee),
            "late_fee_waive_next": reverse("hub_orientation_respond", args=[booking.pk]),
        },
    )


@login_required
@require_POST
def orientation_lead_cancel(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """POST-only — a lead/admin cancels a confirmed orientation (used by the respond page modal)."""
    from membership import orientations
    from membership.models import OrientationBooking

    from membership.models import OrientationError

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("guild", "orientation_type__equipment"), pk=booking_pk
    )
    forbidden = _require_can_manage_booking(request, booking)
    if forbidden is not None:
        return forbidden
    try:
        orientations.cancel_orientation(booking, actor_label="the guild", actor=cast(User, request.user))
        messages.success(request, f"Orientation cancelled. We let the member know.{_membership_stays(booking)}")
    except OrientationError as exc:
        messages.error(request, str(exc))
    return _after_taking_back(request, booking, reverse("hub_orientation_respond", args=[booking.pk]))


@login_required
@require_POST
def orientation_move(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """POST-only: a leader moves a booking to another time, now or by asking the member first (#853).

    Gated like Confirm and Cancel (``_require_can_manage_booking``). ``OrientationMoveForm``
    reads the new date, start and choice; a bad form or a booking that cannot move answers
    with an error message and changes nothing. Neither road refunds or charges anything.
    Lands on ``next`` when it is a local path, else the request page.
    """
    from hub.forms import OrientationMoveForm
    from membership import orientations
    from membership.models import OrientationBooking, OrientationError

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("slot", "guild", "member", "orientation_type__equipment"),
        pk=booking_pk,
    )
    forbidden = _require_can_manage_booking(request, booking)
    if forbidden is not None:
        return forbidden
    landing = _safe_next(request, reverse("hub_orientation_respond", args=[booking.pk]))
    form = OrientationMoveForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Couldn't move the orientation. {form.error_summary()}")
        return redirect(landing)
    name = booking.member.staff_label
    try:
        if form.asks_member_first:
            orientations.propose_orientation_time(
                booking,
                form.cleaned_data["starts_at"],
                actor=_get_member(request),
                message=form.cleaned_data["message"],
            )
            messages.success(request, f"We asked {name} about the new time. Their booking stays put until they answer.")
        else:
            orientations.move_orientation(
                booking,
                form.cleaned_data["starts_at"],
                actor=_get_member(request),
                message=form.cleaned_data["message"],
            )
            messages.success(request, f"Orientation moved and confirmed. We emailed {name}.")
    except OrientationError as exc:
        messages.error(request, str(exc))
    return redirect(landing)


@login_required
@require_POST
def orientation_proposal_answer(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """POST-only: a member accepts or keeps their time against a proposed new one (#853).

    The booking card's two buttons post ``answer`` (``accept`` or ``keep``) and the
    ``proposal`` they were drawn for, so a card left open while the leader proposed again
    never accepts a time the member has not seen. Only the booking's member may answer.
    """
    from membership import orientations
    from membership.models import OrientationBooking

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("slot", "guild", "member", "orientation_type__equipment"),
        pk=booking_pk,
    )
    member = _get_member(request)
    if member is None or booking.member_id != member.pk:
        return HttpResponse("Forbidden", status=403)
    answer = request.POST.get("answer", "")
    if answer not in ("accept", "keep"):
        return HttpResponseBadRequest("Say answer=accept or answer=keep.")
    result = orientations.answer_proposal(booking, accept=answer == "accept", proposal=request.POST.get("proposal", ""))
    if result == "accepted":
        messages.success(request, "Your orientation moved to the new time. It's confirmed.")
    elif result == "kept":
        messages.success(request, "You kept your current time. We let the guild know.")
    elif result == "passed":
        messages.info(request, "That new time has already passed, so your orientation stays at its current time.")
    elif result == "unavailable":
        messages.info(request, "That new time can't be booked anymore, so your orientation stays at its current time.")
    elif result == "card_failed":
        messages.error(
            request,
            "We couldn't charge your card for the new time, so your request was declined. "
            "You were not charged. Please book again.",
        )
    elif result == "try_again":
        messages.error(request, "We couldn't reach our payment processor, so nothing changed. Try again in a minute.")
    else:
        messages.info(request, "That new time is no longer open. Your booking shows where things stand.")
    return _orientation_return(request, booking.orientation_type)


def _with_open_thread(url: str, thread_key: int | str) -> str:
    """``url`` with ``messages=<key>`` in its query, so the page it lands on opens that thread.

    The key is an orientation booking's pk, or a reservation's ``thread_key`` ("res-12").

    A boosted redirect drops a ``#fragment``, so the query carries it: the thread script
    (``components/thread_script.html``) opens and scrolls to the thread it names.
    """
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "messages"]
    query.append(("messages", str(thread_key)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


@login_required
def orientation_booking(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """The member's page for one of their orientation bookings: where it stands and its messages.

    Where a message to the member links, and where a booking the cards no longer show (a
    declined or cancelled one) keeps its conversation. Someone who runs the booking lands on
    the request page's Messages card instead; anyone else gets a 404, as if it did not exist,
    and so does a checkout hold, which is not a booking yet.
    """
    from membership.models import OrientationBooking

    booking = get_object_or_404(OrientationBooking.objects.with_thread().select_related("slot"), pk=booking_pk)
    if not booking.takes_messages:
        raise Http404
    member = _get_member(request)
    if member is None or booking.member_id != member.pk:
        if _require_can_manage_booking(request, booking) is None:
            return redirect(booking.staff_messages_url)
        raise Http404
    return _member_booking_page(request, booking)


def _member_booking_page(request: HttpRequest, booking: Any, *, message_form: Any = None) -> HttpResponse:
    """Render the member's booking page; ``message_form`` is a refused message, kept as typed."""
    from hub.forms import ThreadMessageForm

    return render(
        request,
        "hub/orientation_booking.html",
        {
            **_get_hub_context(request),
            "booking": booking,
            "thread_messages": booking.thread(),
            "message_form": message_form or ThreadMessageForm(),
            "orientors_hear": booking.orientors_hear_the_member(),
        },
    )


@login_required
@require_POST
def orientation_message(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """Post a message, with photos, on a booking's thread; the other side is always told.

    The booking's member writes as the member side; anyone who may run the booking (its
    orientors, the equipment's managers, admins) writes as the guild. Anyone else gets a 404, and
    a checkout hold takes no messages (a 404 too).
    A refused message renders the poster's page again with what they typed: the member's
    booking page, or the request page. Lands on ``next`` when it is a local path, with the
    thread reopened, else on that same page.
    """
    from hub.forms import ThreadMessageForm
    from membership.models import OrientationBooking

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("slot", "guild", "member", "orientation_type__equipment"),
        pk=booking_pk,
    )
    if not booking.takes_messages:
        raise Http404
    member = _get_member(request)
    is_member = member is not None and booking.member_id == member.pk
    if not is_member and _require_can_manage_booking(request, booking) is not None:
        raise Http404
    form = ThreadMessageForm(request.POST, request.FILES)
    if not form.is_valid():
        if is_member:
            return _member_booking_page(
                request,
                OrientationBooking.objects.with_thread().select_related("slot").get(pk=booking.pk),
                message_form=form,
            )
        return _respond_page(request, booking, message_form=form)
    message = booking.post_message(
        author=cast(User, request.user), body=form.cleaned_data["body"], photos=form.cleaned_data["photos"]
    )
    messages.success(request, "Sent." + message.told_sentence())
    default = booking.member_messages_url if is_member else booking.staff_messages_url
    return redirect(_with_open_thread(_safe_next(request, default), booking.pk))


@login_required
@require_POST
def orientation_cancel_mine(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """POST-only — a member cancels their own orientation booking."""
    from membership import orientations
    from membership.models import OrientationBooking

    from membership.models import OrientationError

    booking = get_object_or_404(OrientationBooking, pk=booking_pk)
    member = _get_member(request)
    if member is None or booking.member_id != member.pk:
        return HttpResponse("Forbidden", status=403)
    try:
        fee = orientations.cancel_orientation(
            booking, actor_label=member.staff_label, actor=cast(User, request.user), self_cancel=True
        )
    except OrientationError as exc:
        messages.error(request, str(exc))
        return _orientation_return(request, booking.orientation_type)
    if fee is None:
        messages.success(request, "Your orientation was cancelled.")
        return _orientation_return(request, booking.orientation_type)
    # A late cancel (#456): straight to Stripe Checkout. The modal's form is unboosted for
    # exactly this redirect, so the browser follows it to Stripe's page.
    from billing import late_fees

    try:
        checkout_url = late_fees.start_fee_checkout(fee)
    except Exception:
        logger.exception("Late fee checkout failed for orientation booking %s.", booking.pk)
        messages.info(
            request,
            "Your orientation was cancelled. A late cancellation fee applies; use the Pay button to pay it.",
        )
        return _orientation_return(request, booking.orientation_type)
    return redirect(checkout_url)


def _own_booking_or_403(request: HttpRequest, booking_pk: int) -> tuple[Any, HttpResponse | None]:
    """The booking at ``booking_pk`` and ``None``, or a 403 when it is not the signed in member's own (#1738)."""
    from membership.models import OrientationBooking

    booking = get_object_or_404(
        OrientationBooking.objects.select_related(
            "slot", "guild", "member", "orientation_type__guild", "orientation_type__equipment"
        ),
        pk=booking_pk,
    )
    member = _get_member(request)
    if member is None or booking.member_id != member.pk:
        return booking, HttpResponse("Forbidden", status=403)
    return booking, None


@login_required
def orientation_change_mine(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """The member's Change Time (#1738): GET the picker into the card's modal, POST the picked time.

    Only the booking's member, any time before it starts (the service refuses after, whatever
    was posted). A request moves at once; a confirmed booking keeps its time until an
    Orientor confirms. Lands on ``next`` when it is a local path, else the owner page.
    """
    from hub.forms import OrientationChangeForm
    from membership import orientations
    from membership.models import OrientationBooking, OrientationError

    booking, forbidden = _own_booking_or_403(request, booking_pk)
    if forbidden is not None:
        return forbidden
    if request.method != "POST":
        next_url = request.GET.get("next", "")
        if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            next_url = ""
        return render(
            request,
            "hub/partials/_orientation_change_picker.html",
            {
                "booking": booking,
                "form": OrientationChangeForm(booking=booking, auto_id=f"id_change_{booking.pk}_%s")
                if booking.is_member_changeable
                else None,
                "next_url": next_url,
            },
        )
    form = OrientationChangeForm(request.POST, booking=booking)
    if not form.is_valid():
        messages.error(request, "That time is no longer open. Pick another one.")
        return _orientation_return(request, booking.orientation_type)
    try:
        changed = orientations.change_orientation_time(booking, form.cleaned_data["target"])
    except OrientationError as exc:
        messages.error(request, str(exc))
        return _orientation_return(request, booking.orientation_type)
    if changed.status == OrientationBooking.Status.REQUESTED:
        messages.success(request, "Your request moved to the new time. The Orientors for it will confirm it.")
    else:
        messages.success(request, "We asked the Orientors to move you. Your time stays the same until one confirms.")
    return _orientation_return(request, booking.orientation_type)


@login_required
@require_POST
def orientation_change_keep(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """Keep My Current Time (#1738): the member withdraws the change they asked for. Only the booking's member."""
    from membership import orientations

    booking, forbidden = _own_booking_or_403(request, booking_pk)
    if forbidden is not None:
        return forbidden
    if orientations.withdraw_member_change(booking):
        messages.success(request, "You kept your current time.")
    else:
        messages.info(request, "That change was already answered. Your booking shows where things stand.")
    return _orientation_return(request, booking.orientation_type)


def _own_pending_hold_or_none(request: HttpRequest, booking_pk: int) -> Any:
    """The request member's own ``PENDING_PAYMENT`` hold, or ``None`` (wrong owner / wrong state)."""
    from membership.models import OrientationBooking

    booking = get_object_or_404(OrientationBooking.objects.select_related("slot", "guild", "member"), pk=booking_pk)
    member = _get_member(request)
    if member is None or booking.member_id != member.pk:
        return None
    if booking.status != OrientationBooking.Status.PENDING_PAYMENT:
        return None
    return booking


@login_required
def orientation_checkout_return(request: HttpRequest, token: str) -> HttpResponse:
    """The Stripe ``success_url`` landing — states A (booked), B (webhook lag, polls), C (bad token).

    A still-``PENDING_PAYMENT`` hold is reconciled against Stripe synchronously
    (paid → finalized right here, webhook-race-safe), so the member normally
    sees their confirmation on the first render. The HTMX poll requests the
    same URL (retrying the reconcile); an ``HX-Request`` gets just the card
    partial. The poll carries ``?n=<count>`` so after ~60 s of pending it swaps
    to a calm "still processing" fallback instead of spinning forever.
    """
    from django.core.signing import BadSignature

    from membership import orientations
    from membership.models import OrientationBooking

    # The polling card is a fragment; a navigation that lands here is not. Both a Back
    # (the hub keeps no history cache, so Back refetches) and the boosted redirect from
    # "Resume payment" arrive carrying HX-Request, which is why this cannot be decided on
    # that header alone. See core.htmx for the full rule.
    is_fragment = wants_fragment(request)
    try:
        poll_count = int(request.GET.get("n", "0"))
    except ValueError:
        poll_count = 0
    try:
        booking = orientations.read_checkout_token(token)
    except (BadSignature, OrientationBooking.DoesNotExist):
        context = {**_get_hub_context(request), "state": "invalid", "token": token}
        template = (
            "hub/partials/orientation_checkout_return_card.html"
            if is_fragment
            else ("hub/orientation_checkout_return.html")
        )
        return render(request, template, context, status=400)
    if booking.status == OrientationBooking.Status.PENDING_PAYMENT:
        # Don't just wait for the webhook — ask Stripe directly and finalize a
        # paid session on the spot (race-safe), so the confirmation renders
        # immediately even where the webhook lags or is not configured.
        outcome = orientations.reconcile_landed_checkout(booking)
        if outcome in ("finalized", "cancelled_slot", "already"):
            booking.refresh_from_db()
    if booking.status == OrientationBooking.Status.PENDING_PAYMENT:
        state = "pending" if poll_count < 20 else "still_processing"
    else:
        state = "booked"
    context = {
        **_get_hub_context(request),
        "state": state,
        "booking": booking,
        "token": token,
        "next_poll": poll_count + 1,
    }
    template = (
        "hub/partials/orientation_checkout_return_card.html" if is_fragment else "hub/orientation_checkout_return.html"
    )
    return render(request, template, context)


@login_required
def orientation_checkout_cancelled(request: HttpRequest, token: str) -> HttpResponse:
    """The Stripe ``cancel_url`` landing — GET confirms, POST releases (Stripe-verified).

    The GET/POST split exists so an email-client or browser prefetch can never
    delete a hold. The POST verifies payment status with Stripe first: a
    paid-but-webhook-lagged hold is kept and flipped, never eaten.
    """
    from django.core.signing import BadSignature

    from membership import orientations
    from membership.models import OrientationBooking

    try:
        booking = orientations.read_checkout_token(token)
    except (BadSignature, OrientationBooking.DoesNotExist):
        return redirect("hub_guild_directory")
    if booking.status != OrientationBooking.Status.PENDING_PAYMENT:
        # Already released, recovered, or resolved — plain redirect, no message drama.
        return _owner_redirect(booking.orientation_type)
    if request.method != "POST":
        context = {**_get_hub_context(request), "state": "cancel_confirm", "booking": booking, "token": token}
        return render(request, "hub/orientation_checkout_return.html", context)
    outcome = orientations.release_hold_if_unpaid(booking)
    if outcome == "released":
        messages.info(request, "No charge was made. Your card was not billed.")
    elif outcome == "held":
        messages.success(
            request,
            "Good news, your checkout already went through. Your booking request is in, "
            "and your card is held, not charged, until an Orientor confirms.",
        )
    elif outcome == "paid":
        messages.success(request, "Good news, your payment already went through. Your booking request is in.")
    else:
        messages.error(request, "We couldn't check your payment status just now. Try again in a minute.")
    return _owner_redirect(booking.orientation_type)


@login_required
@require_POST
def orientation_checkout_cancel_hold(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """The guild page's pending-state Cancel — session-authenticated, own hold only.

    Distinct from the token-authorized Stripe ``cancel_url`` path. Verifies
    payment status with Stripe before deleting (a finalizing payment is kept).
    """
    from membership import orientations
    from membership.models import OrientationBooking

    booking = get_object_or_404(OrientationBooking.objects.select_related("slot", "guild"), pk=booking_pk)
    member = _get_member(request)
    if member is None or booking.member_id != member.pk:
        return HttpResponse("Forbidden", status=403)
    if booking.status != OrientationBooking.Status.PENDING_PAYMENT:
        return _orientation_return(request, booking.orientation_type)
    outcome = orientations.release_hold_if_unpaid(booking)
    if outcome == "released":
        messages.success(request, "Booking cancelled. You were not charged.")
    elif outcome == "held":
        messages.info(
            request,
            "Your checkout already went through, so this is now a request. "
            "Cancel the request instead and the hold on your card is released.",
        )
    elif outcome == "paid":
        messages.info(
            request,
            "Your payment is finalizing, so this booking can't be cancelled that way. "
            "You can cancel the confirmed request instead and get an automatic refund.",
        )
    else:
        messages.error(request, "We couldn't check your payment status just now. Try again in a minute.")
    return _orientation_return(request, booking.orientation_type)


@login_required
@require_POST
def orientation_checkout_resume(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """Resume a checkout in progress — Stripe-verified, never a dead Checkout URL.

    Retrieves the stored session and branches on its status first: ``open`` →
    the same live session's URL (nothing minted — an idempotency-key replay
    against an expired session would hand back a dead URL); paid → the recovery
    flip and the return page; expired → release the hold and bounce to the guild
    page (re-booking re-runs every guard, since the slot may have filled).
    """
    from billing import stripe_utils

    from membership import orientations

    booking = _own_pending_hold_or_none(request, booking_pk)
    if booking is None:
        return HttpResponse("Forbidden", status=403)
    try:
        session = stripe_utils.retrieve_checkout_session(session_id=booking.stripe_session_id)
        landed = orientations.landed_payment(session)
    except Exception:
        logger.exception("Resume: could not retrieve Checkout session for booking %s.", booking.pk)
        messages.error(request, "We couldn't check your payment status just now. Try again in a minute.")
        return _owner_redirect(booking.orientation_type)
    if landed is not None:
        # Paid, or (#1128) the card is held: either way the checkout is done.
        orientations.finalize_landed(booking, landed)
        return redirect("hub_orientation_checkout_return", token=orientations.make_checkout_token(booking))
    if session["status"] == "open" and session["url"]:
        return redirect(session["url"])
    orientations.release_hold_if_unpaid(booking)
    messages.info(request, "That checkout expired. Pick a time to start again.")
    return _owner_redirect(booking.orientation_type)


def _own_late_fee_or_404(request: HttpRequest, pk: int) -> Any:
    """The request member's own late cancellation fee, whatever its status, else 404."""
    from billing.models import LateCancellationFee

    fee = get_object_or_404(LateCancellationFee.objects.select_related("member"), pk=pk)
    member = _get_member(request)
    if member is None or fee.member_id != member.pk:
        raise Http404("No such late cancellation fee.")
    return fee


@login_required
def hub_late_fee_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """The fee's own page (#456): what it is for, where it stands, and the Pay button while unpaid.

    The cancellation emails link here rather than straight to Stripe: a GET must never mint
    a session (mail clients prefetch links), so the page shows the fee and the POST pays it.
    """
    fee = _own_late_fee_or_404(request, pk)
    return render(request, "hub/late_fee_detail.html", {**_get_hub_context(request), "fee": fee})


@login_required
@require_POST
def hub_late_fee_pay(request: HttpRequest, pk: int) -> HttpResponse:
    """Pay an UNPAID late cancellation fee (#456): mint a fresh Checkout Session and go there.

    The member's own UNPAID fee only, else 404. Every click mints a new session, so an
    expired Checkout is never handed back.
    """
    from billing import late_fees
    from billing.models import LateCancellationFee

    fee = _own_late_fee_or_404(request, pk)
    if fee.status != LateCancellationFee.Status.UNPAID:
        raise Http404("This late cancellation fee is not unpaid.")
    try:
        checkout_url = late_fees.start_fee_checkout(fee)
    except Exception:
        logger.exception("Late fee checkout failed for fee %s.", fee.pk)
        messages.error(request, "We couldn't open the payment page just now. Try again in a minute.")
        return redirect("hub_late_fee_detail", pk=fee.pk)
    return redirect(checkout_url)


@login_required
def hub_late_fee_return(request: HttpRequest, token: str) -> HttpResponse:
    """The Stripe ``success_url`` landing for a fee (#456): paid, not confirmed yet, or a bad token.

    A still-UNPAID fee is reconciled against Stripe synchronously (paid means marked paid
    right here, race-safe against the webhook), so "Paid. Thank you." normally renders on
    the first visit. When Stripe has not confirmed yet the page says so and keeps the Pay
    button; a refresh reconciles again. A bad token renders 400.
    """
    from django.core.signing import BadSignature

    from billing import late_fees
    from billing.models import LateCancellationFee

    try:
        fee = late_fees.read_checkout_token(token)
    except (BadSignature, LateCancellationFee.DoesNotExist):
        return render(
            request, "hub/late_fee_return.html", {**_get_hub_context(request), "state": "invalid"}, status=400
        )
    member = _get_member(request)
    if member is None or fee.member_id != member.pk:
        raise Http404("No such late cancellation fee.")
    if fee.status == LateCancellationFee.Status.UNPAID:
        if late_fees.reconcile_landed_checkout(fee) in ("paid", "already"):
            fee.refresh_from_db()
    if fee.status == LateCancellationFee.Status.PAID:
        state = "paid"
    elif fee.status == LateCancellationFee.Status.UNPAID:
        state = "pending"
    else:
        state = "settled"
    return render(request, "hub/late_fee_return.html", {**_get_hub_context(request), "state": state, "fee": fee})


@login_required
def hub_late_fee_checkout_cancelled(request: HttpRequest, token: str) -> HttpResponse:
    """The Stripe ``cancel_url`` landing for a fee (#456): the fee is still due; back to the owner page."""
    from django.core.signing import BadSignature

    from billing import late_fees
    from billing.models import LateCancellationFee

    try:
        fee = late_fees.read_checkout_token(token)
    except (BadSignature, LateCancellationFee.DoesNotExist):
        return redirect("hub_home")
    member = _get_member(request)
    if member is None or fee.member_id != member.pk:
        raise Http404("No such late cancellation fee.")
    if fee.status == LateCancellationFee.Status.UNPAID:
        messages.info(request, "Your late cancellation fee is still due. Pay it from the Pay button any time.")
    return redirect(fee.owner_page_path())


@login_required
@require_POST
def hub_late_fee_waive(request: HttpRequest, pk: int) -> HttpResponse:
    """Waive an UNPAID late cancellation fee (#456, part 3) and return to the page the form came from.

    Who may waive is :func:`billing.late_fees.can_waive` (an admin, the governing guild's
    staff or the governing equipment's managers); anyone else gets a 403 whose body names
    the governing owner, and a toast saying the same for an htmx caller. The check is on
    the ``HX-Request`` header alone, which is right only because this view is POST-only
    (a history restore is a GET, so it can never reach here). ``next`` is honoured when it
    is a local path, else the fee's owner page.
    """
    from billing import late_fees
    from billing.forms import LateFeeWaiveForm
    from billing.models import LateCancellationFee

    fee = get_object_or_404(
        LateCancellationFee.objects.select_related(
            "member",
            "reservation__equipment",
            "orientation_booking__slot",
            "orientation_booking__orientation_type__guild",
            "orientation_booking__orientation_type__equipment",
        ),
        pk=pk,
    )
    if not late_fees.can_waive(request, fee):
        sentence = late_fees.waive_refusal(fee)
        response = HttpResponse(sentence, status=403, content_type="text/plain; charset=utf-8")
        if request.headers.get("HX-Request") == "true":
            trigger_toast(response, sentence, "error")
        return response
    next_url = _safe_next(request, fee.owner_page_path())
    form = LateFeeWaiveForm(request.POST, fee=fee)
    if not form.is_valid():
        messages.error(request, "Say why the fee is being waived. The reason is required.")
        return redirect(next_url)
    try:
        late_fees.waive(fee, actor=cast(User, request.user), reason=form.cleaned_data["reason"])
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect(next_url)
    messages.success(
        request,
        f"Waived {fee.member.staff_label}'s {fee.amount_display} late cancellation fee. They can book again.",
    )
    return redirect(next_url)


def _token_cancel_fee_context(booking: Any, action: str, result: str | None) -> dict[str, Any]:
    """What the no-login cancel page says about the late fee (#456).

    Before the click: the fee sentence when cancelling this CONFIRMED booking right now
    would be late. After a cancel: the fee it created, with the link to its page (the
    member pays from there once signed in; this page never redirects to Stripe).
    """
    from billing.models import LateCancellationFee
    from membership.late_cancel import booking_cancel_warning, policy_for

    # The one fee line rule, so a booking the guild moved (#853) shows no fee here either.
    warning = booking_cancel_warning(booking, policy_for(booking)) if action == "cancel" else ""
    late_fee = (
        LateCancellationFee.objects.filter(orientation_booking=booking).first() if result == "cancelled" else None
    )
    return {
        "late_cancel_warning": warning,
        "late_fee": late_fee,
        "late_fee_url": reverse("hub_late_fee_detail", args=[late_fee.pk]) if late_fee is not None else "",
    }


def orientation_action(request: HttpRequest, token: str) -> HttpResponse:
    """No-login landing for email action links (lead confirm/decline, member cancel).

    GET shows a one-click confirmation page (so email-client link prefetch can't
    mutate); POST applies the action. The signed token authorizes exactly one
    action on one booking.
    """
    from django.core.signing import BadSignature

    from membership import orientations
    from membership.models import OrientationBooking

    try:
        booking, action, recipient = orientations.read_action_token(token)
    except (BadSignature, OrientationBooking.DoesNotExist):
        return render(request, "hub/orientation_action.html", {"invalid": True}, status=400)
    proposal = orientations.read_action_proposal(token)
    result = (
        orientations.apply_token_action(
            booking,
            action,
            recipient=recipient,
            proposal=proposal,
            addressed=orientations.read_action_addressed(token),
        )
        if request.method == "POST"
        else None
    )
    # An Accept or Keep link (#853) that can no longer act says why before the click.
    if result is None:
        result = orientations.proposal_link_verdict(booking, action, proposal) or None
    return render(
        request,
        "hub/orientation_action.html",
        {"booking": booking, "action": action, "result": result, **_token_cancel_fee_context(booking, action, result)},
    )


def _manageable_slots(request: HttpRequest) -> Any:
    """Upcoming slots this request may add members to: all for admins, own-guild for leads/staff."""
    from membership.models import OrientationSlot

    qs = (
        OrientationSlot.objects.upcoming()
        .select_related("guild", "orientation_type__guild", "orientation_type__equipment")
        .with_pending_hold_count()
    )
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual("admin"):
        return qs
    member = _get_member(request)
    if member is None:
        return OrientationSlot.objects.none()
    return qs.filter(Q(guild__guild_lead=member) | Q(guild__staff_memberships__member=member)).distinct()


@login_required
def orientations_dashboard(request: HttpRequest) -> HttpResponse:
    """The old staff dashboard's address: the Manage Bookings home (#768).

    A 302, not a 301, so a cached redirect never outlives a later move. The URL name stays so a
    stray ``reverse()`` still resolves. It pointed at the Orientations page's Bookings tab from
    #626 until #768; the home links to that tab, so the dashboard's old filters are dropped
    rather than carried.
    """
    return redirect("hub_manage_bookings")


@login_required
def orientations_export(request: HttpRequest) -> HttpResponse | StreamingHttpResponse:
    """Download the Bookings tab's rows as CSV: the same scope, chip and filters, staff only (#626)."""
    from hub.orientation_bookings import staff_rows
    from membership.orientation_exports import stream_orientations_csv
    from membership.permissions import manages_orientations

    if not manages_orientations(request):
        return HttpResponse("Forbidden", status=403)
    return stream_orientations_csv(staff_rows(request))


@login_required
@require_POST
def orientation_add_member(request: HttpRequest) -> HttpResponse:
    """POST-only — staff add a member, or someone new by name and email (#1893), to an orientation slot.

    They are emailed like a self-booking. The window posts over htmx: a refusal draws its form again
    with each problem beside its field, and a booking answers ``HX-Redirect`` to ``next`` (a local
    path, else the Bookings tab). A plain post gets the same outcome as a message and a redirect.
    """
    from hub.orientation_bookings import add_member_form, add_member_form_context
    from membership.permissions import manages_orientations

    if not manages_orientations(request):
        return HttpResponse("Forbidden", status=403)
    landing = _safe_next(request, _orientation_bookings_tab())
    form = add_member_form(request, request.POST)
    added = form.book(actor=cast(User, request.user)) if form.is_valid() else ""
    in_window = request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true"
    if added:
        messages.success(request, added)
    elif in_window:
        context = {**add_member_form_context(request, form), "bookings_next": landing}
        return render(request, "hub/partials/orientation_add_member_form.html", context)
    else:
        messages.error(request, f"Couldn't add them. {form.error_summary()}")
    if in_window:
        response = HttpResponse()
        response["HX-Redirect"] = landing
        return response
    return redirect(landing)


def _booked_name(request: HttpRequest, booking: OrientationBooking) -> str:
    """Whose booking it is, for a message to this viewer: never an email kept from them (#1895)."""
    from membership.permissions import is_effective_staff

    return booking.member.label_for(sees_every_email=is_effective_staff(request))


def _membership_stays(booking: OrientationBooking) -> str:
    """What a message about taking back ``booking``'s orientation adds when it started a membership, else ""."""
    return " Their membership has started and stays." if booking.keeps_started_membership else ""


def _after_taking_back(request: HttpRequest, booking: OrientationBooking, fallback: str) -> HttpResponse:
    """Where undoing, cancelling or a no-show lands: ``next``, or the booking's page when it started a membership.

    That page says the membership stays and gives an admin the link to it (#1895).
    """
    page = reverse("hub_orientation_respond", args=[booking.pk])
    return redirect(page if booking.keeps_started_membership else _safe_next(request, fallback))


@login_required
@require_POST
def orientation_toggle_completed(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """POST-only — set an orientation's completed flag (that booking's managers only).

    ``completed=1`` marks a confirmed booking oriented, ``completed=0`` undoes that. Setting a state rather than
    flipping one means two staff clicking Mark Oriented at once both get what they asked for;
    anything else is a 400. Marking oriented sends the member the follow-up email the nightly
    sweep sends (#1813), once per booking however often it is undone and marked again; a bill
    stays silent. It also starts the membership an admin tied to the booking (#1895); undoing it never ends
    that, and lands on the booking's page, which says so. Lands on ``next`` when it is a local path, else the Bookings tab.
    """
    from membership.models import OrientationBooking, OrientationError
    from membership.orientations import mark_oriented

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("guild", "member", "orientation_type__equipment"), pk=booking_pk
    )
    forbidden = _require_can_manage_booking(request, booking)
    if forbidden is not None:
        return forbidden
    wanted = request.POST.get("completed", "")
    if wanted not in ("0", "1"):
        return HttpResponseBadRequest("Say completed=1 or completed=0.")
    completed = wanted == "1"
    name = _booked_name(request, booking)
    if completed:
        try:
            marking = mark_oriented(booking, by=cast(User, request.user))
        except OrientationError as exc:
            messages.error(request, str(exc))
        else:
            if marking.is_new:
                started = " Their membership started today." if marking.started_membership else ""
                messages.success(request, f"Marked {name} as oriented.{started}")
            if marking.refusal:
                messages.error(request, f"Their membership did not start. {marking.refusal}")
    elif booking.is_completed:
        booking.uncomplete()
        messages.success(request, f"{name} is no longer marked oriented.{_membership_stays(booking)}")
        return _after_taking_back(request, booking, _orientation_bookings_tab())
    return redirect(_safe_next(request, _orientation_bookings_tab()))


@login_required
@require_POST
def orientation_no_show(request: HttpRequest, booking_pk: int) -> HttpResponse:
    """POST-only — mark a booking a no-show or undo that (that booking's managers only, #1680).

    ``no_show=1`` marks a started confirmed booking a no-show (charging the owner's late fee
    when one applies, and emailing the member); ``no_show=0`` puts it back to confirmed and
    waives an unpaid fee, emailing nobody. Anything else is a 400. A refusal (already marked,
    not a no-show) is a flash message. Lands on ``next`` when it is a local path, else the Bookings tab;
    a no-show on a booking that started a membership says it stays and lands on the booking (#1895).
    """
    from membership import orientations
    from membership.models import OrientationBooking, OrientationError

    booking = get_object_or_404(
        OrientationBooking.objects.select_related("guild", "member", "orientation_type__equipment", "slot"),
        pk=booking_pk,
    )
    forbidden = _require_can_manage_booking(request, booking)
    if forbidden is not None:
        return forbidden
    wanted = request.POST.get("no_show", "")
    if wanted not in ("0", "1"):
        return HttpResponseBadRequest("Say no_show=1 or no_show=0.")
    actor = cast(User, request.user)
    name = _booked_name(request, booking)
    try:
        if wanted == "1":
            fee = orientations.mark_no_show(booking, actor=actor)
            charged = f" Their {fee.amount_display} late fee is charged." if fee is not None else ""
            messages.success(
                request, f"Marked {name} as a no-show. We emailed them.{charged}{_membership_stays(booking)}"
            )
            return _after_taking_back(request, booking, _orientation_bookings_tab())
        else:
            orientations.undo_no_show(booking, actor=actor)
            messages.success(request, f"{name} is no longer marked as a no-show.")
    except OrientationError as exc:
        messages.error(request, str(exc))
    return redirect(_safe_next(request, _orientation_bookings_tab()))


@login_required
@require_POST
def orientation_block_cancel(request: HttpRequest, block_pk: int) -> HttpResponse:
    """POST-only — cancel an open window from the Upcoming Times card. Stops new bookings; carved-out slots live on."""
    from membership.models import OrientationAvailabilityBlock

    block = get_object_or_404(OrientationAvailabilityBlock.objects.select_related("guild"), pk=block_pk)
    forbidden = _require_can_manage_orientations(request, block.guild)
    if forbidden is not None:
        return forbidden
    block.cancel()
    messages.success(request, "Open window cancelled. Anything already booked inside it is untouched.")
    return redirect(_guild_orientations_url(block.guild))


def _surface_product_errors(request: HttpRequest, form: Any, formset: Any) -> None:
    """Flash per-field form + formset errors onto ``request`` as messages."""
    if form.errors:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{field}: {error}")
    for non_form_error in formset.non_form_errors():
        messages.error(request, f"Splits: {non_form_error}")
    for idx, form_errors in enumerate(formset.errors):
        for field, errors in form_errors.items():
            for error in errors:
                messages.error(request, f"Split row {idx + 1} ({field}): {error}")
    if not (
        form.errors or formset.non_form_errors() or any(formset.errors)
    ):  # pragma: no cover — defensive; is_valid()=False implies at least one error source
        messages.error(request, "Could not add product — see errors below.")


@login_required
@require_POST
def guild_product_create(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — create a Product for this guild with its revenue splits.

    Permission: admin, or this guild's lead or staff.
    """
    from billing.forms import ProductForm, build_product_split_formset
    from billing.models import Product

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    form = ProductForm(data=request.POST)
    formset = build_product_split_formset(data=request.POST, instance=Product())

    if form.is_valid() and formset.is_valid():
        product = form.save(commit=False)
        product.guild = guild  # always bind to the page's guild
        product.save()
        formset.instance = product
        formset.save()
        messages.success(request, f"Added product '{product.name}'.")
    else:
        _surface_product_errors(request, form, formset)

    return redirect("hub_guild_detail", slug=guild.slug)


@login_required
@require_POST
def guild_product_update(request: HttpRequest, pk: int, product_pk: int) -> HttpResponse:
    """POST-only — update a Product (and its revenue splits) for this guild.

    Permission: admin, or this guild's lead or staff.
    """
    from billing.forms import ProductForm, build_product_split_formset
    from billing.models import Product

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    product = get_object_or_404(Product, pk=product_pk, guild=guild)
    form = ProductForm(data=request.POST, instance=product)
    # The Alpine modal posts fresh splits rows (no PKs) regardless of mode, so
    # we replace the existing splits wholesale rather than diffing them. Build
    # the formset against an unsaved Product instance so it treats every row
    # as new; the actual link to ``product`` happens on save() below.
    formset = build_product_split_formset(data=request.POST, instance=Product())

    if form.is_valid() and formset.is_valid():
        updated = form.save(commit=False)
        updated.guild = guild  # always bind to the page's guild
        updated.save()
        updated.splits.all().delete()
        formset.instance = updated
        formset.save()
        messages.success(request, f"Updated product '{updated.name}'.")
    else:
        _surface_product_errors(request, form, formset)

    return redirect("hub_guild_detail", slug=guild.slug)


@login_required
@require_POST
def guild_product_delete(request: HttpRequest, pk: int, product_pk: int) -> HttpResponse:
    """POST-only — delete a product from this guild. Permission same as guild_edit."""
    from billing.models import Product

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    product = get_object_or_404(Product, pk=product_pk, guild=guild)
    name = product.name
    product.delete()
    messages.success(request, f"Deleted product '{name}'.")
    return redirect("hub_guild_detail", slug=guild.slug)


@login_required
@require_POST
def guild_cart_confirm(request: HttpRequest, pk: int) -> HttpResponse:
    """Batch-add cart items to the member's tab. Expects JSON body with items array."""

    # The Buyables tab is not rendered unless My Tab is On, but a crafted POST must not put
    # entries on a tab that would bill the moment the switch comes back On (#416).
    if not is_on("my_tab"):
        return JsonResponse({"error": "My Tab isn't available right now."}, status=400)

    guild = get_object_or_404(Guild, pk=pk)
    member = _get_member(request)
    if member is None:  # pragma: no cover — defensive; signal auto-creates Member on User creation
        return JsonResponse({"error": "No linked membership."}, status=400)

    tab, _created = Tab.objects.get_or_create(member=member)
    if not tab.can_add_entry:
        return JsonResponse({"error": "Payment method required."}, status=400)

    try:
        body = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON."}, status=400)

    items = body.get("items", [])
    if not items:
        return JsonResponse({"error": "Cart is empty."}, status=400)

    active_products = {p.pk: p for p in guild.products.all()}
    to_add: list[tuple[Product, int]] = []
    for item in items:
        product_pk = item.get("product_pk")
        product = active_products.get(product_pk)
        if product is None:
            return JsonResponse({"error": f"Product {product_pk} not found."}, status=400)
        to_add.append((product, max(int(item.get("quantity", 1)), 0)))

    try:
        entries_created = tab.add_products(to_add, added_by=request.user)  # type: ignore[arg-type]
    except (TabLockedError, TabLimitExceededError) as e:
        response = JsonResponse({"error": str(e)}, status=400)
        trigger_toast(response, str(e), "error")
        return response

    success_response = HttpResponse(status=204)
    item_word = "item" if entries_created == 1 else "items"
    trigger_toast(success_response, f"{entries_created} {item_word} added to your tab!", "success")
    return success_response


@login_required
@require_http_methods(["GET", "POST"])
def guild_eyop_form(request: HttpRequest, pk: int) -> HttpResponse:
    """Return the EYOP form partial (GET) or process submission (POST)."""
    from billing.forms import CONTEXT_MEMBER_GUILD_PAGE, TabItemForm

    # Same guard as guild_cart_confirm: with My Tab off nothing reaches a tab (#416).
    if not is_on("my_tab"):
        return HttpResponse("My Tab isn't available right now.", status=400)

    guild = get_object_or_404(Guild, pk=pk)
    member = _get_member(request)
    if member is None:  # pragma: no cover — defensive; signal auto-creates Member on User creation
        return HttpResponse("No linked membership.", status=400)

    tab, _created = Tab.objects.get_or_create(member=member)

    if request.method == "POST":
        form = TabItemForm(request.POST, context=CONTEXT_MEMBER_GUILD_PAGE, user=request.user, guild=guild)
        if form.is_valid():
            quantity = form.cleaned_data["quantity"]
            try:
                if not tab.can_add_entry:
                    raise NoPaymentMethodError("Payment method required.")
                with tab.adding_together(form.cleaned_data["amount"] * quantity):
                    for _ in range(quantity):
                        form.apply_to_tab(tab, added_by=request.user, is_self_service=True)  # type: ignore[arg-type]
                response = HttpResponse(status=204)
                word = "item" if quantity == 1 else "items"
                trigger_toast(response, f"{quantity} {word} added to your tab!", "success")
                return response
            except NoPaymentMethodError:
                response = HttpResponse(status=400)
                trigger_toast(response, "You need a payment method on file.", "error")
                return response
            except TabLockedError:
                response = HttpResponse(status=400)
                trigger_toast(response, "Your tab is locked.", "error")
                return response
            except TabLimitExceededError:
                response = HttpResponse(status=400)
                trigger_toast(response, "This would exceed your tab limit.", "error")
                return response

        return render(request, "hub/partials/eyop_form.html", {"eyop_form": form, "guild": guild})

    form = TabItemForm(context=CONTEXT_MEMBER_GUILD_PAGE, user=request.user, guild=guild)
    return render(request, "hub/partials/eyop_form.html", {"eyop_form": form, "guild": guild})


def _handle_tours_form(
    request: HttpRequest, member: Member | None
) -> tuple[TourSettingsForm | None, HttpResponse | None]:
    """The ``form_id="tours"`` branch of ``user_settings`` (Spec C §6.4).

    Returns ``(form_for_render, response)`` — a non-None response short-circuits
    the view (successful save → message + redirect back to the Notifications tab,
    matching the tab's sibling forms; unlinked account → the established error path).
    """
    if not (request.method == "POST" and request.POST.get("form_id") == "tours"):
        return (TourSettingsForm(instance=member) if member is not None else None), None
    if member is None:
        messages.error(request, "Your account is not linked to a membership.")
        return None, redirect("hub_user_settings")
    form = TourSettingsForm(request.POST, instance=member)
    if form.is_valid():
        form.save()
        messages.success(request, "Guided tour preference saved.")
        return form, redirect(f"{request.path}?tab=notifications")
    return form, None


def _save_notifications(
    request: HttpRequest,
    user: User,
    redirect_to: str,
    *,
    actor: User | None = None,
    include_staff_section: bool = True,
) -> HttpResponse:
    """Save the notification matrix POST for ``user``, then answer the way the page asked.

    The matrix saves itself (``_notification_matrix.html``): its X-Autosave post gets JSON and
    no flash message, which would otherwise surface as a stale toast on the next page. A
    browser without the script posts the Save button and gets the redirect and message.
    """
    from core.events import settings_matrix

    settings_matrix.save_matrix(user, request.POST, actor=actor, include_staff_section=include_staff_section)
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Notification preferences updated.")
    return redirect(redirect_to)


def _notification_prefs_via_token(request: HttpRequest) -> HttpResponse:
    """Render/save ONLY the notification matrix for a logged-out member via an email token.

    The token (``t``) is minted per-recipient in the email footer's "manage preferences"
    link. A missing or invalid token falls back to the normal login redirect, so
    ``/settings/`` stays login-gated for everyone else; a valid one authorizes editing the
    notification matrix and nothing else.
    """
    from django.contrib.auth.views import redirect_to_login

    from core.email_prefs import read_prefs_token
    from core.events import settings_matrix

    token = request.POST.get("t") or request.GET.get("t") or ""
    resolved = read_prefs_token(token)
    if resolved is None:
        return redirect_to_login(request.get_full_path())
    user = cast(User, resolved)

    if request.method == "POST" and request.POST.get("form_id") == "notifications":
        return _save_notifications(request, user, f"{reverse('hub_user_settings')}?tab=notifications&t={token}")

    notif_matrix = settings_matrix.build_matrix(user)
    notif_channels = [
        (channel, settings_matrix.CHANNEL_LABELS[channel]) for channel in settings_matrix.visible_channels(user)
    ]
    return render(
        request,
        "hub/settings_notifications_token.html",
        {
            "notif_matrix": notif_matrix,
            "notif_page_channels": settings_matrix.page_editable_channels(notif_matrix),
            "notif_channels": notif_channels,
            "notif_channel_labels": {channel.value: label for channel, label in notif_channels},
            "prefs_token": token,
            "prefs_email": user.email,
            "member": None,
        },
    )


@login_required
def guild_updates_prompt(request: HttpRequest) -> HttpResponse:
    """First-login interstitial: pick which guilds you want updates from (one-time).

    Routed here by the allauth adapter for members with no answered-stamp and no
    subscriptions. GET renders the multi-select picker; POST Save subscribes to the
    picks and stamps, POST Skip (``skip`` in POST) stamps with zero picks — Skip
    deliberately discards any boxes checked alongside it (the UI disables Skip once
    anything is picked, but the server pins the semantics). Ineligible visits redirect
    home silently: the page is one-time and a bookmark never resurrects it. Zero active
    guilds → stamp and redirect (never trap a member on an empty picker). Full-page
    form, so feedback is Django messages, not toasts.
    """
    from hub.forms import GuildUpdatesPromptForm
    from hub.guild_membership import build_my_guilds_rows

    member = _get_member(request)
    if member is None:
        messages.info(request, "Your account is not linked to a membership.")
        return redirect("hub_home")
    if not member.needs_guild_updates_prompt:
        return redirect("hub_home")
    if not Guild.objects.filter(is_active=True).exists():
        member.mark_guild_updates_answered()
        return redirect("hub_home")

    form = GuildUpdatesPromptForm()
    picked: list[str] = []
    if request.method == "POST":
        if "skip" in request.POST:
            member.answer_guild_updates_prompt([])
            messages.info(request, "No problem. You can pick guilds anytime in Settings.")
            return redirect("hub_home")
        form = GuildUpdatesPromptForm(request.POST)
        if form.is_valid():
            count = member.answer_guild_updates_prompt(form.cleaned_data["guilds"])
            if count:
                plural = "" if count == 1 else "s"
                messages.success(
                    request,
                    f"You'll get updates from {count} guild{plural}. Change your picks anytime in Settings.",
                )
            else:
                messages.info(request, "You didn't pick any guilds. You can choose some anytime in Settings.")
            return redirect("hub_home")
        # Re-render with the member's checks preserved. Keep only pks that render a
        # real checked row (valid, active, deduped) — the template seeds the Alpine
        # ``picked`` counter from this list's length, and counting invalid pks would
        # leave Skip stuck disabled after unchecking every visible box.
        valid_pks = {str(pk) for pk in Guild.objects.filter(is_active=True).values_list("pk", flat=True)}
        picked = [pk for pk in dict.fromkeys(request.POST.getlist("guilds")) if pk in valid_pks]

    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/guild_updates_prompt.html",
        {
            **ctx,
            "member": member,
            "form": form,
            "guild_rows": build_my_guilds_rows(member),
            "picked": picked,
        },
    )


@login_required
def hub_member_agreement(request: HttpRequest) -> HttpResponse:
    """The one-time Member Agreement prompt.

    Shown if `Member.needs_member_agreement` is true, with a link to the document
    set on the Member Agreement admin page. POSTing with the `agree` checkbox saves a
    MemberAgreementAcceptance record, logging the URL they agreed to and their IP.
    """
    from core.models import SiteConfiguration
    from django.utils.http import url_has_allowed_host_and_scheme
    from hub.forms import MemberAgreementForm

    member = _get_member(request)
    if not member or member.status != member.Status.ACTIVE:
        return redirect("hub_home")

    config = SiteConfiguration.objects.first()
    if not config or not config.member_agreement_required or not config.member_agreement_url:
        return redirect("hub_home")

    if not member.needs_member_agreement:
        next_url = request.GET.get("next") or request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(url=next_url, allowed_hosts={request.get_host()}):
            return redirect(next_url)
        return redirect("hub_home")

    form = MemberAgreementForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if form.is_valid():
            member.accept_member_agreement(request, config.member_agreement_url)
            next_url = request.POST.get("next")
            if next_url and url_has_allowed_host_and_scheme(url=next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)
            return redirect("hub_home")
        messages.error(request, str(form.errors["agree"][0]))

    return render(
        request,
        "hub/member_agreement.html",
        {
            **_get_hub_context(request),
            "member": member,
            "agreement_url": config.member_agreement_url,
            "form": form,
            "next": request.GET.get("next", ""),
        },
    )


def user_settings(request: HttpRequest) -> HttpResponse:
    """Tabbed user settings page — Guilds, Notifications, Profile, Account, and Payouts for payees (#662).

    Three concerns POST to this endpoint, disambiguated by the ``form_id`` hidden
    field: ``profile`` (member info), ``notifications`` (the event × channel preference
    matrix), and ``tours``. Email address management (add, primary, verify, remove) lives
    on the Account tab and POSTs to allauth's ``account_email`` URL, which is overridden
    in ``plfog.urls`` to redirect back here (``?tab=account``) after each action. The
    Notifications tab is the unified preferences matrix (design §2.7) sourced from the
    event registry.
    """
    if not request.user.is_authenticated:
        # Logged-out visitors are bounced to login, except the email "manage preferences"
        # link, which carries a token that opens the notifications matrix alone.
        return _notification_prefs_via_token(request)

    from allauth.account.forms import AddEmailForm
    from allauth.account.models import EmailAddress

    from hub import api_token

    # The API tab's create, revoke and replace (#1792). A create or replace renders the key in this
    # one response, so it is never stored to show later.
    api_token_key, api_response = api_token.handle_post(request)
    if api_response is not None:
        return api_response
    api_tab = api_token.api_tab_allowed(request)

    ctx = _get_hub_context(request)
    member = _get_member(request)

    profile_form: ProfileSettingsForm | None
    # Parameterized on purpose: django-stubs 6.0.8 types inlineformset_factory's product as
    # BaseInlineFormSet[MemberContact, Member, MemberContactForm], and a bare BaseInlineFormSet
    # means BaseInlineFormSet[Any, Any, ModelForm[Any]], which no longer accepts that assignment.
    contact_formset: BaseInlineFormSet[MemberContact, Member, MemberContactForm] | None
    if request.method == "POST" and request.POST.get("form_id") == "profile":
        if member is None:
            messages.error(request, "Your account is not linked to a membership.")
            return redirect("hub_user_settings")
        profile_form = ProfileSettingsForm(request.POST, request.FILES, instance=member)
        contact_formset = MemberContactFormSet(request.POST, instance=member, prefix="contacts")
        contacts_ok = contact_formset.is_valid()
        if profile_form.is_valid() and contacts_ok:
            profile_form.save()
            contact_formset.save()
            _log_profile_updated(cast(User, request.user), member)
            messages.success(request, "Profile updated.")
            return redirect(f"{request.path}?tab=profile")
        if profile_form.has_only_photo_errors and contacts_ok:
            # A rejected photo (too large / not an image) must never discard the member's
            # other edits — save everything except the photo and flag just the photo.
            profile_form.save_keeping_existing_photo()
            contact_formset.save()
            _log_profile_updated(cast(User, request.user), member)
            messages.warning(request, f"Your profile was saved, but the new photo wasn't: {profile_form.photo_error}")
            return redirect(f"{request.path}?tab=profile")
    elif member is not None:
        profile_form = ProfileSettingsForm(instance=member)
        contact_formset = MemberContactFormSet(instance=member, prefix="contacts")
    else:
        profile_form = None
        contact_formset = None

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    include_staff = _settings_include_staff(request)
    if request.method == "POST" and request.POST.get("form_id") == "notifications":
        return _save_notifications(
            request, user, f"{request.path}?tab=notifications", include_staff_section=include_staff
        )

    tours_form, tours_response = _handle_tours_form(request, member)
    if tours_response is not None:
        return tours_response

    add_email_form = AddEmailForm(user=request.user)
    email_addresses = list(EmailAddress.objects.filter(user=request.user).order_by("-primary", "email"))
    primary_email = next((ea for ea in email_addresses if ea.primary), None)
    primary_verified_json = "true" if primary_email is None or primary_email.verified else "false"

    notification_email_form = _notification_email_form(member, user, email_addresses)

    from billing import payouts

    payouts_tab = payouts.settings_tab(request, member)
    active_tab = _settings_active_tab(request, member, payouts_tab_shown=payouts_tab is not None, api_tab_shown=api_tab)

    _note_unlinked_account(request, member)

    from core.events import settings_matrix
    from core.events.channels import push_device_count
    from hub.guild_membership import build_my_guilds_rows

    notif_matrix = settings_matrix.build_matrix(user, include_staff_section=include_staff)
    notif_channels = [
        (channel, settings_matrix.CHANNEL_LABELS[channel])
        for channel in settings_matrix.visible_channels(user, include_staff_section=include_staff)
    ]
    # Channel labels keyed by channel value, so each matrix cell can build its own
    # screen-reader name (event × channel) via the get_item template filter.
    notif_channel_labels = {channel.value: label for channel, label in notif_channels}
    # Full admins get a shortcut from the Admin / Permissions section to their own capability
    # checkboxes (the master switch for those emails). Only admins can edit capabilities, so
    # the link is theirs alone; guild leads see the section but manage it via channel toggles.
    capabilities_url = (
        f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=permissions"
        if member is not None and member.fog_role == Member.FogRole.ADMIN
        else None
    )

    response = render(
        request,
        "hub/user_settings.html",
        {
            **ctx,
            **api_token.tab_context(request, allowed=api_tab, api_token_key=api_token_key),
            **page_setups(
                request,
                AdminCapability.Capability.DISCOUNT_APPROVER,
                AdminCapability.Capability.REFUNDS,
                AdminCapability.Capability.WEBMASTER,
            ),
            "member": member,
            "capabilities_url": capabilities_url,
            "profile_form": profile_form,
            "contact_formset": contact_formset,
            "skill_categories": _skill_categories_with_approved(),
            "add_email_form": add_email_form,
            "email_addresses": email_addresses,
            "notification_email_form": notification_email_form,
            "primary_verified_json": primary_verified_json,
            "active_tab": active_tab,
            "payouts_tab": payouts_tab,
            "notif_matrix": notif_matrix,
            "notif_page_channels": settings_matrix.page_editable_channels(notif_matrix),
            "notif_channels": notif_channels,
            "notif_channel_labels": notif_channel_labels,
            "push_device_count": push_device_count(user),
            "biometric_credentials": list(BiometricCredential.objects.active_for(user)),
            "tours_form": tours_form,
            "my_guilds_rows": build_my_guilds_rows(member),
            "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
            "photo_upload_hint": (
                "Optional. Shown next to your name in the member directory and in the navbar. "
                f"Max {settings.MAX_UPLOAD_IMAGE_BYTES / (1024 * 1024):.0f} MB."
            ),
        },
    )
    return api_token.keep_key_out_of_caches(response, api_token_key=api_token_key)


def _note_unlinked_account(request: HttpRequest, member: Member | None) -> None:
    """Tell an account with no Member row, once on a bare Settings load, that it is not linked."""
    if member is None and request.method == "GET" and not request.GET.get("tab"):
        messages.info(request, "Your account is not linked to a membership.")


def _notification_email_form(
    member: Member | None, user: User, email_addresses: list[EmailAddress]
) -> NotificationEmailForm | None:
    """The Account-tab notification-email picker form, or None when it shouldn't render.

    Only meaningful with a Member row and a real choice (2+ verified addresses).
    Always unbound — the save endpoint redirects in every branch, so message banners
    are the only feedback surface. The stored value is matched against the verified
    rows with the resolver's iexact semantics and mapped to the canonical casing; no
    match (deleted/unverified since) → "" so the select never renders a dangling value
    or claims "Primary" while mail routes elsewhere — delivery falls back to the
    primary at send time and the UI self-heals here.
    """
    verified_addresses = [ea for ea in email_addresses if ea.verified]
    if member is None or len(verified_addresses) < 2:
        return None
    stored = member.notification_email.strip()
    initial_email = (
        next((ea.email for ea in verified_addresses if ea.email.lower() == stored.lower()), "") if stored else ""
    )
    return NotificationEmailForm(user, initial={"notification_email": initial_email})


def _settings_include_staff(request: HttpRequest) -> bool:
    """Whether the Admin / Permissions notification section should render (and save).

    An admin previewing the page as a Member or Guest must not see — or, on save, wipe — the
    section. The flag flips only when an admin is previewing down; an actual plain member
    (incl. a guild lead, whose ``fog_role`` is member) always keeps their
    staff rows. GET and the subsequent POST share the session-backed view-as choice, so build
    and save agree (§5.2 — the save-without-flag wipe trap).
    """
    va = getattr(request, "view_as", None)
    if va is None:
        return True
    previewing_down = va.view_as_role in (ROLE_MEMBER, ROLE_GUEST)
    return not (previewing_down and va.actual_is_admin)


def _settings_active_tab(
    request: HttpRequest, member: Member | None, *, payouts_tab_shown: bool, api_tab_shown: bool
) -> str:
    """Resolve the active settings tab for a request.

    On POST, derive the tab from the submitted ``form_id`` so a failed save re-renders on the
    tab that failed (not the guilds default) and never stamps the guild-updates answer on a
    landing the user didn't navigate to. The mapping covers all three save forms so any future
    validating handler inherits the right tab for free. On GET, defer to
    :func:`_resolve_settings_tab` (which whitelists the param and stamps a Guilds landing). (§5.3)
    The API tab's create and replace render their key on the API tab (#1792); only a viewer
    with the tab reaches that render.
    """
    if request.method == "POST":
        return {
            "profile": "profile",
            "tours": "notifications",
            "notifications": "notifications",
            "api_token_create": "api",
            "api_token_replace": "api",
        }.get(request.POST.get("form_id", ""), "guilds")
    return _resolve_settings_tab(request, member, payouts_tab_shown=payouts_tab_shown, api_tab_shown=api_tab_shown)


def _resolve_settings_tab(
    request: HttpRequest, member: Member | None, *, payouts_tab_shown: bool, api_tab_shown: bool
) -> str:
    """Whitelist the settings ``tab`` param and record a Guilds-tab landing.

    The whitelist matters because the tab flows into an Alpine x-data JS expression —
    HTML escaping alone isn't enough to stop a payload like ``?tab='+alert(1)+'``.

    Guilds is now the default (and unknown-value fallback) tab. The legacy ``?tab=emails``
    deep link resolves to ``account`` — its Manage Email Addresses card moved there — so old
    links keep working. ``?tab=payouts`` (#662) is honoured only for someone who gets the
    Payouts tab; anyone else falls back to Guilds like any unknown value. ``?tab=api`` (#1792)
    is the same: only a viewer with the API tab (an admin, not previewing below admin) gets it.

    Landing on the Guilds tab counts as having seen and chosen your guild updates — the
    checklist step, the prompt's Skip fallback, and every cross-link arrive this way. With
    guilds as the default, this now fires on every bare ``/settings/`` GET, not just the
    ``?tab=guilds`` deep link. A deliberate idempotent write-on-GET (login-gated, one-way,
    no-op after the first hit); see ``Member.mark_guild_updates_answered``.
    """
    tab_param = request.GET.get("tab", "guilds")
    if tab_param == "emails":  # legacy deep links land on the email card's new home
        tab_param = "account"
    allowed = (
        {"profile", "notifications", "guilds", "account"}
        | ({"payouts"} if payouts_tab_shown else set())
        | ({"api"} if api_tab_shown else set())
    )
    active_tab = tab_param if tab_param in allowed else "guilds"
    if active_tab == "guilds" and member is not None:
        member.mark_guild_updates_answered()
    return active_tab


def _log_profile_updated(user: User, member: Member) -> None:
    """Record a profile-update activity entry (used by both the full and photo-only saves)."""
    from core.models import SiteActivity

    SiteActivity.log(SiteActivity.Kind.PROFILE_UPDATED, actor=user, target=member)


@login_required
@require_POST
def profile_photo_delete(request: HttpRequest) -> HttpResponse:
    """Clear the logged-in member's profile photo and return them to where they deleted it.

    Two surfaces edit the member photo — Profile settings and the teaching portal's Instructor
    Profile tab — so the caller says where to land with a ``next`` field. Off-site targets are
    refused (``url_has_allowed_host_and_scheme``), and no ``next`` keeps the original settings
    destination, which is what the settings page itself posts.
    """
    member = _get_member(request)
    if member is None:
        messages.error(request, "Your account is not linked to a membership.")
        return redirect("hub_user_settings")
    if member.profile_photo:
        member.profile_photo.delete(save=True)
        messages.success(request, "Profile photo removed.")
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect(f"{reverse('hub_user_settings')}?tab=profile")


@login_required
@require_POST
def notification_email_set(request: HttpRequest) -> HttpResponse:
    """Save which verified address the member's notification emails go to.

    POST-only companion to the picker in the Settings → Account "Manage Email
    Addresses" card. Every branch redirects back to that tab — message banners are
    the only feedback surface (the settings view always renders an unbound form).
    Validation lives in :class:`hub.forms.NotificationEmailForm`, whose choices are
    the user's verified addresses alone, so an unlisted or unverified value can only
    arrive via a tampered POST — nothing is written on that path.
    """
    member = _get_member(request)
    if member is None:
        messages.error(request, "Your account is not linked to a membership.")
        return redirect("hub_user_settings")
    form = NotificationEmailForm(cast(User, request.user), request.POST)
    if form.is_valid():
        form.save()
        messages.success(request, "Notification email updated.")
    else:
        messages.error(request, "Choose one of your verified addresses.")
    return redirect(f"{reverse('hub_user_settings')}?tab=account")


@login_required
@require_POST
def account_delete(request: HttpRequest) -> HttpResponse:
    """Self-service account deletion: anonymize PII, lock login, sign the member out."""
    member = _get_member(request)
    if member is None:
        messages.error(request, "Your account is not linked to a membership.")
        return redirect("hub_user_settings")

    form = DeleteAccountConfirmForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Type DELETE exactly to confirm account deletion.")
        return redirect(f"{reverse('hub_user_settings')}?tab=account")

    delete_own_account(member)
    auth_logout(request)
    return redirect("hub_account_deleted")


def account_deleted(request: HttpRequest) -> HttpResponse:
    """Public confirmation shown after self-service deletion has signed the member out.

    Deliberately undecorated (no ``@login_required``): the member is already logged out
    by the time they land here, so this must render for an anonymous visitor. It confirms
    the deletion on its own — it does not rely on a flash message, which ``auth_logout``'s
    session flush would discard before the redirect.
    """
    return render(request, "hub/account_deleted.html")


def _skill_categories_with_approved() -> QuerySet[SkillCategory]:
    """Categories with their approved skills prefetched, for the skill picker."""
    return SkillCategory.objects.prefetch_related(
        Prefetch("skills", queryset=Skill.objects.filter(status=Skill.Status.APPROVED).order_by("name"))
    )


def _render_profile_skills(request: HttpRequest, member: Member, message: str, level: str) -> HttpResponse:
    """Re-render the member's skill editor partial and attach a toast."""
    response = render(
        request,
        "hub/partials/profile_skills.html",
        {"member": member, "skill_categories": _skill_categories_with_approved()},
    )
    trigger_toast(response, message, level)
    return response


def _skills_no_member_response(request: HttpRequest) -> HttpResponse:
    """Error response for a logged-in account with no linked membership."""
    response = HttpResponse(status=403)
    trigger_toast(response, "Your account is not linked to a membership.", "error")
    return response


@login_required
@require_POST
def skill_add(request: HttpRequest) -> HttpResponse:
    """POST-only — add a skill to the logged-in member's profile."""
    member = _get_member(request)
    if member is None:
        return _skills_no_member_response(request)
    form = MemberSkillForm(member=member, data=request.POST)
    if form.is_valid():
        form.save()
        return _render_profile_skills(request, member, "Skill added.", "success")
    return _render_profile_skills(request, member, form.errors.as_text(), "error")


@login_required
@require_POST
def skill_remove(request: HttpRequest, skill_pk: int) -> HttpResponse:
    """POST-only — remove one of the logged-in member's skills."""
    member = _get_member(request)
    if member is None:
        return _skills_no_member_response(request)
    member.skills.filter(pk=skill_pk).delete()
    return _render_profile_skills(request, member, "Skill removed.", "success")


@login_required
@require_POST
def skill_suggest(request: HttpRequest) -> HttpResponse:
    """POST-only — suggest a new skill, created pending admin approval."""
    member = _get_member(request)
    if member is None:
        return _skills_no_member_response(request)
    form = SkillSuggestionForm(member=member, data=request.POST)
    if form.is_valid():
        form.save()
        return _render_profile_skills(request, member, "Thanks! Your skill is pending review.", "success")
    return _render_profile_skills(request, member, form.errors.as_text(), "error")


@login_required
@require_POST
def guild_banner_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Clear a guild's banner image and redirect back to the guild page."""
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    if guild.banner_image:
        guild.banner_image.delete(save=True)
        messages.success(request, "Banner removed.")
    return redirect("hub_guild_detail", slug=guild.slug)


@login_required
@require_POST
def biometric_revoke(request: HttpRequest, pk: int) -> HttpResponse:
    """Revoke one of the caller's biometric credentials from the settings card (HTMX).

    Scoped to ``request.user``: the lookup itself is the authorization, so there is no way
    to aim this at somebody else's phone. Returns the re-rendered card so the revoked row
    disappears, plus a toast saying what that phone will do next.
    """
    user = cast(User, request.user)
    credential = get_object_or_404(BiometricCredential, pk=pk, user=user)
    BiometricCredential.objects.revoke(credential)
    response = render(
        request,
        "hub/partials/_biometric_devices.html",
        {"biometric_credentials": list(BiometricCredential.objects.active_for(user))},
    )
    trigger_toast(response, "That phone will ask for an emailed code next time.", "success")
    return response


@login_required
@require_POST
def guild_membership_set(request: HttpRequest, pk: int) -> HttpResponse:
    """Subscribe to / unsubscribe from a guild's updates via the settings toggle (HTMX; 204 + toast).

    Delegates to the fat-model subscribe/unsubscribe path and returns a toast instead
    of a full-page redirect. The toggle's checkbox posts ``joined`` when checked
    (subscribe) and omits the field when unchecked (unsubscribe), so the presence of
    ``joined`` in POST is the switch state. Every hit — either direction — stamps
    ``guild_updates_prompt_answered_at``: flipping any toggle is an answer, so the
    first-login prompt never resurrects (including for a legacy member unsubscribing
    from their last guild).

    The same switch in Home's Edit Your Guilds modal (#1318) posts ``surface=home``: the
    join or leave is identical, the toast says joined or left, and the response carries
    Home's Your Guilds chips out of band so they follow the switch.
    """
    guild = get_object_or_404(Guild, pk=pk)
    member = _get_member(request)
    response = HttpResponse(status=204)
    if member is None:
        trigger_toast(response, "Your account is not linked to a membership.", "error")
        return response
    if request.POST.get("surface") == "home":
        return _home_guild_membership_set(request, guild, member)
    if "joined" in request.POST:
        member.subscribe_to_guild(guild)
        trigger_toast(response, f"You'll get updates from {guild.name}.", "success")
    else:
        member.unsubscribe_from_guild(guild)
        trigger_toast(
            response,
            f"You won't get updates from {guild.name} anymore. Turn them back on anytime.",
            "info",
        )
    member.mark_guild_updates_answered()
    return response


def _home_guild_membership_set(request: HttpRequest, guild: Guild, member: Member) -> HttpResponse:
    """Join or leave from Home's Edit Your Guilds modal: the Settings path, Home's words, the chips OOB (#1318)."""
    from hub.home import my_guild_shortcuts

    if "joined" in request.POST:
        member.subscribe_to_guild(guild)
        message, kind = f"You joined {guild.name}.", "success"
    else:
        member.unsubscribe_from_guild(guild)
        message, kind = f"You left {guild.name}. You can rejoin any time.", "info"
    member.mark_guild_updates_answered()
    response = render(
        request,
        "hub/partials/_home_my_guilds_list.html",
        {"my_guilds": my_guild_shortcuts(member), "oob": True},
    )
    trigger_toast(response, message, kind)
    return response


def _guild_cta_context(request: HttpRequest, guild: Guild, member: Member | None) -> dict[str, Any]:
    """Shared context for the hero Join/Member CTA partial and its OOB sibling fragments.

    Recomputed after a join/leave so the swapped fragments (hero CTA, sticky mini-CTA,
    member-count chip, roster card, Get Involved status) each render standalone and in
    sync. The initial page render reuses the keys ``guild_detail`` already builds.
    """
    is_member = member is not None and guild.memberships.filter(member=member).exists()
    roster = guild.roster_members() if guild.show_members and member is not None else None
    return {
        "guild": guild,
        "member": member,
        "is_member_of_guild": is_member,
        "member_count": guild.memberships.count(),
        "roster": roster,
    }


def _announce_join_to_discord(guild: Guild, member: Member) -> None:
    """Best-effort: post a short celebratory note to the guild's own Discord channel.

    Uses ``guild_webhook`` + ``post_embed``: the per-guild webhook gate (posting enabled AND
    a non-blank webhook URL), the member named in the embed title, no @-mention.
    Wrapped so a Discord hiccup can never fail or roll back the join — the ``GuildMembership``
    row is the source of truth. Only the deliberate web join with the box ticked reaches here;
    the silent paths (first-login picker, Settings toggle) never announce.
    """
    from core.events.channels import Message
    from core.events.discord import guild_webhook, post_embed

    try:
        hook = guild_webhook(guild)
        if hook:
            post_embed(hook, Message(title=f"{member.display_name} just joined {guild.name}!", body=""))
    except Exception:
        logger.exception("guild_join: Discord announce failed for guild=%s member=%s", guild.pk, member.pk)


def join_guild_from_page(
    guild: Guild, member: Member, *, source: str, send_welcome: bool, announce_discord: bool
) -> tuple[bool, bool]:
    """The deliberate web join both the hero Join and an invite banner's Join run (#1137).

    Records the subscription through :meth:`Member.subscribe_to_guild` (which closes any open
    invite), stamps the first-login prompt as answered, and, only when the member is newly
    joined, sends the guild's welcome email once (when asked for and the site-wide switch is
    on) and posts the Discord hello (when asked for).

    Returns:
        ``(joined, welcomed)``: whether the subscription was new, and whether the welcome went out.
    """
    joined = member.subscribe_to_guild(guild, source)
    member.mark_guild_updates_answered()
    welcomed = bool(joined and send_welcome and SiteConfiguration.load().guild_welcome_email_enabled)
    if welcomed:
        member.send_guild_welcome(guild)
    if joined and announce_discord:
        _announce_join_to_discord(guild, member)
    return joined, welcomed


def joined_guild_response(request: HttpRequest, guild: Guild, member: Member, *, welcomed: bool) -> HttpResponse:
    """The flipped CTA with its OOB sibling fragments (the invite banner among them) and the joined toast."""
    ctx = _guild_cta_context(request, guild, member)
    ctx["oob"] = True
    response = render(request, "hub/partials/_guild_join_cta.html", ctx)
    message = (
        f"You joined {guild.name}! Check your inbox for your welcome email."
        if welcomed
        else f"You joined {guild.name}!"
    )
    trigger_toast(response, message, "success")
    return response


@login_required
@require_POST
def guild_join(request: HttpRequest, pk: int) -> HttpResponse:
    """Join a guild from the hero button (HTMX). Members-surface only.

    The one deliberate web join path (:func:`join_guild_from_page`): the welcome email goes
    out only when the member is newly joined AND left the modal's "send welcome email" box
    checked AND the site-wide guild-welcome-email switch is on (the toast only promises an
    inbox check when a send was actually attempted).
    Returns the flipped CTA plus the OOB sibling fragments and a success toast. An
    unlinked account gets a guarded error toast and no row.
    """
    guild = get_object_or_404(Guild, pk=pk)
    member = _get_member(request)
    if member is None:
        response = HttpResponse(status=204)
        trigger_toast(response, "Your account is not linked to a membership.", "error")
        return response
    _joined, welcomed = join_guild_from_page(
        guild,
        member,
        source=GuildMembership.Source.APP,
        send_welcome=bool(request.POST.get("send_welcome")),
        announce_discord=bool(request.POST.get("announce_discord")),
    )
    return joined_guild_response(request, guild, member, welcomed=welcomed)


@login_required
@require_POST
def guild_leave(request: HttpRequest, pk: int) -> HttpResponse:
    """Leave a guild from the Member-state overflow (HTMX). Members-surface only.

    Deletes the subscription (fat model, drops the Discord role) and returns the CTA
    flipped back to the Join state plus the OOB sibling fragments and an info toast.
    """
    guild = get_object_or_404(Guild, pk=pk)
    member = _get_member(request)
    if member is None:
        response = HttpResponse(status=204)
        trigger_toast(response, "Your account is not linked to a membership.", "error")
        return response
    member.unsubscribe_from_guild(guild)
    ctx = _guild_cta_context(request, guild, member)
    ctx["oob"] = True
    response = render(request, "hub/partials/_guild_join_cta.html", ctx)
    trigger_toast(response, f"You left {guild.name}. You can rejoin any time.", "info")
    return response


@login_required
@require_POST
def guild_welcome_test(request: HttpRequest, pk: int) -> HttpResponse:
    """Send the guild's welcome email to the editing lead's own inbox (HTMX; 204 + toast).

    Editor only. Fires the real welcome send to the lead's ``primary_email`` so they can
    proof the exact banner + copy members receive.
    """
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    member = _get_member(request)
    response = HttpResponse(status=204)
    if member is None:
        trigger_toast(response, "Your account is not linked to a membership.", "error")
        return response
    from membership.orientations import send_guild_welcome_test

    send_guild_welcome_test(guild, member)
    trigger_toast(response, f"Test sent to {member.primary_email}.", "success")
    return response


@login_required
def guild_welcome_preview(request: HttpRequest, pk: int) -> HttpResponse:
    """Render the guild's welcome email into the editor preview modal (editor only).

    Renders the real ``guild_welcome.html`` shell with the guild's *current saved* copy and a
    sample greeting name, so a lead proofs the exact banner + copy without sending. Reuses the
    announcement composer's iframe preview partial.
    """
    from django.template.loader import render_to_string

    from membership.models import GuildOrientationSettings
    from membership.orientations import _guild_welcome_context

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    settings_obj, _ = GuildOrientationSettings.objects.get_or_create(guild=guild)
    member = _get_member(request)
    sample_name = member.greeting_name if member is not None else "Sample Member"
    email_ctx = _guild_welcome_context(guild, sample_name, settings_obj.welcome_email_body_resolved)
    preview_html = render_to_string("membership/emails/guild_welcome.html", email_ctx)
    return render(
        request,
        "hub/partials/_compose_email_preview.html",
        {"preview_html": preview_html, "preview_subject": settings_obj.welcome_email_subject_resolved},
    )


@login_required
@require_POST
def guild_image_delete(request: HttpRequest, pk: int, image_pk: int) -> HttpResponse:
    """Delete a gallery image. Editor only."""
    from membership.models import GuildImage

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    image = get_object_or_404(GuildImage, pk=image_pk, guild=guild)
    image.image.delete(save=False)
    image.delete()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return HttpResponse(status=204)
    messages.success(request, "Image removed.")
    return redirect("hub_guild_edit", pk=guild.pk)


@login_required
@require_POST
def guild_image_upload(request: HttpRequest, pk: int) -> HttpResponse:
    """AJAX endpoint — upload a gallery image for this guild. Editor only."""
    from membership.models import GuildImage

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    if guild.gallery_images.count() >= 10:
        return JsonResponse({"error": "Maximum 10 gallery images."}, status=400)

    file = request.FILES.get("image")
    if not file:
        return JsonResponse({"error": "No file provided."}, status=400)

    # Check size against the shared image-upload limit (settings.MAX_UPLOAD_IMAGE_BYTES).
    max_bytes = settings.MAX_UPLOAD_IMAGE_BYTES
    if file.size is None or file.size > max_bytes:
        return JsonResponse({"error": f"Image must be {max_bytes / (1024 * 1024):.0f} MB or smaller."}, status=400)

    next_order = (guild.gallery_images.order_by("-sort_order").values_list("sort_order", flat=True).first() or 0) + 1
    img = GuildImage(guild=guild, image=file, sort_order=next_order)
    img.save()

    return JsonResponse({"id": img.pk, "url": img.image.url, "alt_text": img.alt_text})


@login_required
@require_POST
def guild_image_reorder(request: HttpRequest, pk: int) -> HttpResponse:
    """AJAX endpoint — reorder gallery images for this guild. Editor only."""
    from membership.models import GuildImage

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    try:
        payload = json.loads(request.body)
        order = payload.get("order", [])
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if not order:
        return JsonResponse({"error": "No order provided"}, status=400)

    # Reorder the images
    images = {img.pk: img for img in guild.gallery_images.all()}
    to_save = []
    for idx, image_pk in enumerate(order):
        if image_pk in images:
            img = images[image_pk]
            img.sort_order = idx
            to_save.append(img)

    GuildImage.objects.bulk_update(to_save, ["sort_order"])
    return HttpResponse(status=204)


@login_required
@require_POST
def guild_image_alt_update(request: HttpRequest, pk: int, image_pk: int) -> HttpResponse:
    """AJAX endpoint — update alt text for a gallery image. Editor only."""
    from membership.models import GuildImage

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden

    image = get_object_or_404(GuildImage, pk=image_pk, guild=guild)

    try:
        payload = json.loads(request.body)
        alt_text = payload.get("alt_text", "")
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    image.alt_text = alt_text
    image.save(update_fields=["alt_text"])
    return HttpResponse(status=204)


# --- Announcement compose wizard (/announcements/compose/) -----------------------------
# One Alpine-stepper page replacing the old site-settings plain composer AND the guild-edit
# inline create form: Step 1 audience + rich message, Step 2 "also email" + live preview,
# Step 3 Discord channel + opt-in @mention. Drafts (AnnouncementDraft) save / resume / delete.


def _compose_editable_guilds(request: HttpRequest, member: Member | None) -> QuerySet[Guild]:
    """Guilds this user may address in the composer: all active guilds for an admin, else staffed."""
    if _viewing_as_admin(request):
        return Guild.objects.filter(is_active=True).order_by("name")
    if member is not None:
        return member.staffed_guilds.filter(is_active=True).order_by("name")
    return Guild.objects.none()


def _compose_editable_classes(request: HttpRequest, member: Member | None) -> QuerySet[ClassOffering]:
    """Classes this user may address in the composer: the published classes they instruct.

    Scoped to ``for_instructor`` (not ``editable_by``) on purpose — announcing to a class's
    roster is the instructor's own duty, distinct from edit rights; an admin who does not
    teach sees no class options (they reach members via the site/guild audiences instead).

    **Then narrowed to what the send gate will actually accept.** ``for_instructor`` is a bare
    ``instructor=member`` comparison and is not that gate: :func:`_can_announce_to_class` asks
    ``classes.access.class_access``, whose instructor leg also requires the teaching grant. A
    member put through :meth:`membership.models.Member.revoke_teaching` still matches the FK on
    every class they were ever named on, so without this narrowing the dropdown would offer an
    audience whose Send answers 403 — the surface-shown, action-refused shape #371 exists to
    remove, rebuilt on the composer's own affordance by the change that closed it on the class
    screen. The gate is asked; it is never re-derived here.

    It is asked **once** where one answer provably covers the set, which is what keeps this off
    the N+1 path that ``_can_compose`` and ``_tools_page_title`` walk on ordinary renders.
    Every row here shares ``instructor_id == member.pk``, so the only leg of ``class_access``
    that can answer differently between two rows is the guild leg — and that leg is reached only
    when the instructor leg has already failed, which with the grant in hand it never does. So
    with the grant, one row's answer is every row's answer, including the answers that come from
    the guest and preview legs above it; ``it_offers_no_class_to_an_admin_previewing_guest``
    pins the case that separates asking the gate once from assuming the grant is a yes. Without
    the grant the guild leg is live and each row is asked for itself, which is a small population
    over a short list.
    """
    if member is None:
        return ClassOffering.objects.none()
    taught = (
        ClassOffering.objects.for_instructor(member)
        .filter(status=ClassOffering.Status.PUBLISHED)
        .select_related("category__guild")
        .order_by("title")
    )
    if member.can_create_classes:
        first = taught.first()
        return taught if first is None or _can_announce_to_class(request, first) else ClassOffering.objects.none()
    return taught.filter(pk__in=[offering.pk for offering in taught if _can_announce_to_class(request, offering)])


def _can_announce_to_class(request: HttpRequest, offering: ClassOffering) -> bool:
    """True when the user may announce to a class's roster: :attr:`ClassAccess.can_send_email`, delegated.

    **This is the same object the Send Email link reads**, not a second expression that agrees
    with it. ``templates/classes/_components/class_screen_base.html`` renders the link behind
    ``{% if access.can_send_email %}``, so delegating here makes the affordance and the endpoint
    one predicate rather than two that happen to match. #414's review found they matched only because ``classes/access.py``
    was the stricter of the two, and called that agreement "not by construction". It is by
    construction now: the "button that lies" shape #371 was opened about stops being expressible.

    Three populations move. Two are the ticket, and the third is a consequence of delegating to
    a resolver whose guild leg is wider than "the lead of this class's guild":

    * A **guild lead or staffer** on a class in their own guild is admitted (#371 item 1). They
      were already shown the composer — ``_can_compose`` admits them on their staffed guild — and
      then refused on Send with a 403. Now the Send succeeds, and the link is offered.
    * A member merely **named as a class's instructor who was never granted teaching access** is
      refused, where the old two-clause expression admitted them on ``instructor_id`` alone.
      ``class_access``'s instructor leg has always required ``member.can_create_classes`` as well
      (``classes.access`` ``describe_and_nobody_else_ruling_6``), so this is the stricter half of
      the same delegation. They reach the class screen nowhere else either — that leg returns
      ``None`` for them — so admitting them here was the two expressions disagreeing, not a
      capability anyone designed.

    ``class_access`` is view-as aware and reads ``request.view_as``, which is what keeps the
    previewing admin, the guest and the unauthenticated request refused without a clause here.

    Args:
        request: The incoming request, carrying ``view_as`` from the middleware.
        offering: The class whose roster is being addressed.

    Returns:
        True when this request holds ``can_send_email`` on this class.
    """
    access = class_access(request, offering)
    return access is not None and access.can_send_email


def _teaching_member(member: Member | None) -> Member | None:
    """``member`` when they teach any class (an instructors row on it, any status), else ``None`` (#1042).

    Who may address My past students, and whose students it reaches: an admin only when they
    teach too, and then as themselves.
    """
    if member is None or not ClassOffering.objects.for_instructor(member).exists():
        return None
    return member


def _can_compose(request: HttpRequest, member: Member | None) -> bool:
    """True when the user can compose *something* — an admin, a guild lead/staff, or an instructor.

    Instructing counts by what the member actually teaches (the same source the composer's class
    audience options use), not only the public profile flag — ``is_instructor`` is merely "has an
    instructor page" (``instructor_slug``), and a teaching instructor without one must still reach
    the composer to email their registrants.
    """
    if _viewing_as_admin(request):
        return True
    if member is None:
        return False
    return (
        member.staffed_guilds.filter(is_active=True).exists()
        or member.is_instructor
        or _compose_editable_classes(request, member).exists()
    )


def _can_enter_compose(request: HttpRequest, member: Member | None, raw_audience: str | None) -> bool:
    """Gate for the composer surfaces: general compose rights, or rights over a pre-scoped class.

    The class pages link here with ``?audience=class:<pk>&lock=1``, so a pre-scoped class target
    the viewer may announce to admits them on its own (:func:`_can_announce_to_class`) even when
    the class is not yet published — a pending class's instructor legitimately emails its early
    registrants before publish, and a guild lead reaches their own guild's classes this way,
    since :func:`_compose_editable_classes` lists only the classes the viewer personally teaches.
    "May announce to" is the capability, not the FK: a member named as a class's instructor who
    holds no teaching access is not admitted here. The send and save paths re-check the audience
    server-side regardless (:func:`_compose_audience_forbidden`).
    """
    if _can_compose(request, member):
        return True
    if not raw_audience:
        return False
    if raw_audience == AnnouncementDraft.Audience.STUDENTS.value:
        # My Classes links here for anyone who teaches a class, published or not (#1042), so the
        # link never lands on a refusal; whose students it reaches is decided by _teaching_member.
        return _teaching_member(member) is not None
    if raw_audience == AnnouncementDraft.Audience.LEADS.value:
        # Council Reminders' Email Council Members (#1737): a Council Secretary who leads no guild
        # still emails the council, and only the council (_compose_audience_refusal).
        return has_council_secretary_access(request)
    from hub.forms import split_audience

    _audience, _guild, offering = split_audience(raw_audience)
    return offering is not None and _can_announce_to_class(request, offering)


# What everyone who simply cannot compose is told; specs import it, so the copy cannot drift.
COMPOSE_REFUSAL = "Your account cannot use Email Members."


def _compose_refusal_message(request: HttpRequest) -> str:
    """Why the composer turned this request away, in the refused viewer's own terms.

    Two sentences for two populations, because one sentence would have to lie to one of them.
    A previewing admin is not short of rights: the role they are looking through is, and the way
    back is the "Viewing as" switcher, so the message points at it. Telling them they lacked
    permission would be the same untruth about this surface that #371 exists to remove. Everyone
    else genuinely cannot compose, and is told so on Home.

    **Only ever called on a refusal**, and that precondition is what lets the branch test
    ``actual_is_admin`` alone. :func:`_can_enter_compose` admits everyone :func:`_can_compose`
    admits, and that short-circuits on :func:`_viewing_as_admin`, which reads the EFFECTIVE role.
    So no request reaching here has admin as its effective role, and one that holds admin
    *actually* is previewing something lower by construction. Testing ``is_previewing`` as well
    would read as load-bearing while never being able to change an answer.

    Args:
        request: The refused request, carrying ``view_as`` from the middleware.

    Returns:
        A member-friendly sentence naming the actual obstacle and the way past it.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.actual_is_admin:
        return (
            "Sending this email is an admin action, and your Viewing as switcher is set to "
            f"{view_as.current_label}. Switch it back to Admin to send this."
        )
    return COMPOSE_REFUSAL


def _compose_refused(request: HttpRequest, *, switch_helps: bool = True) -> HttpResponse:
    """The composer's HTMX refusal: 403 carrying the reason as an error toast.

    The ``_skills_no_member_response`` idiom. htmx swaps no 4xx response, so a bare 403 on any of
    these three buttons is invisible whatever it targets: "Send a test to me" and the push test
    are ``hx-swap="none"`` and say nothing by design, and Refresh preview's ``#compose-preview``
    target is simply left holding whatever it held before. The reason therefore has to travel in
    the ``HX-Trigger`` header, which htmx reads off an error response before it decides not to
    swap, and which the toast script already listens on.
    """
    response = HttpResponse("Forbidden", status=403)
    # switch_helps=False where Admin would be refused too (My Past Students for an admin who teaches nothing).
    trigger_toast(response, _compose_refusal_message(request) if switch_helps else COMPOSE_REFUSAL, "error")
    return response


def _tools_page_title(request: HttpRequest, member: Member | None) -> str | None:
    """What the tools page (``hub_admin_tools``, its sidebar entry and Home quick link) is called here, or None.

    "Admin Tools" for an admin (view as aware). "Guild Tools" for anyone else who runs a guild
    (#921): the lead or a staff member of a guild, through the ``view_as`` aware
    :func:`~hub.guild_tools.runs_a_guild`, so an admin previewing as the member they are when
    they lead a guild sees the page as that viewer would. Then,
    unchanged, "Admin Tools" for an instructor (by the public profile flag or by actually
    teaching, same as :func:`_can_compose`), a Billing Administrator (Payments and Reports), a
    Calendar Administrator (Manage Events) or the Guild Executor (Violation Register, #1676). Tour Guide no longer counts: Tours has its own sidebar
    entry (#1278). An actual admin previewing below admin who runs no
    guild gets None, as before, and so does a member with none of these roles.

    Args:
        request: the request, carrying ``view_as`` from the middleware.
        member: the signed in member, or None for an unlinked account.

    Returns:
        :data:`~hub.guild_tools.ADMIN_TOOLS_TITLE`, :data:`~hub.guild_tools.GUILD_TOOLS_TITLE`
        or None when the page is not for this viewer.
    """
    from hub.guild_tools import ADMIN_TOOLS_TITLE, GUILD_TOOLS_TITLE, runs_a_guild

    if _viewing_as_admin(request):
        return ADMIN_TOOLS_TITLE
    if runs_a_guild(request):
        return GUILD_TOOLS_TITLE
    is_actual_admin = getattr(request.user, "is_superuser", False) or (member is not None and member.is_fog_admin)
    if is_actual_admin or member is None:
        return None
    unlocks_a_tool = (
        member.is_instructor
        or _compose_editable_classes(request, member).exists()
        # One query for every grant and the Guild Executor's title: this runs on every hub page through the sidebar.
        or Member.objects.filter(pk=member.pk)
        .filter(
            Q(
                admin_capabilities__capability__in=[
                    AdminCapability.Capability.BILLING_APPROVER,
                    AdminCapability.Capability.FINANCIALS,
                    AdminCapability.Capability.EVENTS_APPROVER,
                ]
            )
            | Q(pk__in=fines.executors().values("pk"))
        )
        .exists()
    )
    return ADMIN_TOOLS_TITLE if unlocks_a_tool else None


def _compose_form_kwargs(request: HttpRequest, requested: str | None = None) -> dict[str, Any]:
    """Permission-derived kwargs for :class:`~hub.forms.AnnouncementComposeForm` (audience choices).

    ``requested`` overrides the request's own ``audience`` parameter — the draft-resume path
    passes the draft's audience, which arrives in no query string.
    """
    from core.events.discord_dm import discord_user_id_for

    member = _get_member(request)
    editable_guilds = list(_compose_editable_guilds(request, member))
    editable_classes = list(_compose_editable_classes(request, member))
    # A pre-scoped (locked) target the user may address but doesn't personally own must still be a
    # valid audience choice — e.g. an admin sending to one class's roster from that class's page,
    # where the class isn't in their own "classes I teach" list. Only ever ADD a target the user is
    # actually allowed to address (re-checked here); the send path re-checks again.
    requested = requested or request.GET.get("audience") or request.POST.get("audience")
    if requested:
        from hub.forms import split_audience

        _audience, guild, offering = split_audience(requested)
        if offering is not None and offering not in editable_classes and _can_announce_to_class(request, offering):
            editable_classes.append(offering)
        if guild is not None and guild not in editable_guilds and _can_edit_guild(request, guild):
            editable_guilds.append(guild)
    return {
        "is_admin": _viewing_as_admin(request),
        # The Council Secretary addresses Guild leads without being an admin (#1737).
        "offers_leads": has_council_secretary_access(request),
        "editable_guilds": editable_guilds,
        "editable_classes": editable_classes,
        # The sender is the signed in account (the save names it the author), never a viewed-as member.
        "sender_discord_linked": bool(discord_user_id_for(cast(User, request.user))),
        "teaching_member": _teaching_member(member),
    }


def _compose_audience_refusal(request: HttpRequest, raw_audience: str) -> str | None:
    """Why this request may not address ``raw_audience``, or None when it may (never trust the posted audience).

    The audience gate, answering "may you address THIS audience?" rather than "may you compose at
    all?" (:func:`_compose_refusal_message`), so the reason names the audience (#415): a guild lead
    who lost the role while the composer sat open can still compose, just not to that guild.

    Args:
        request: The request, carrying ``view_as`` from the middleware.
        raw_audience: The composer's combined audience value, as posted.

    Returns:
        None when the audience is addressable, else a member-friendly sentence naming it.
    """
    from hub.forms import split_audience
    from membership.models import AnnouncementDraft

    audience, guild, offering = split_audience(raw_audience)
    admin_only = (AnnouncementDraft.Audience.SITE.value, AnnouncementDraft.Audience.INSTRUCTORS.value)
    if audience in admin_only:
        if _viewing_as_admin(request):
            return None
    elif audience == AnnouncementDraft.Audience.LEADS.value:
        # Every guild lead and staffer: admins, and the Council Secretary by the actual role (#1737).
        if _viewing_as_admin(request) or has_council_secretary_access(request):
            return None
    elif audience == AnnouncementDraft.Audience.STUDENTS.value:
        # Anyone who teaches, admins included and only when they teach (#1042).
        if _teaching_member(_get_member(request)) is not None:
            return None
    elif audience == AnnouncementDraft.Audience.GUILD.value and guild is not None and _can_edit_guild(request, guild):
        return None
    elif (
        audience == AnnouncementDraft.Audience.CLASS.value
        and offering is not None
        and _can_announce_to_class(request, offering)
    ):
        return None
    # Switching Viewing as back to Admin never helps with My Past Students: whose students they
    # are is read from who teaches, not from the previewed role (_teaching_member).
    return _audience_refusal_message(
        request,
        _compose_audience_name(request, audience, guild, offering),
        admin_would_pass=audience != AnnouncementDraft.Audience.STUDENTS.value,
    )


def _compose_audience_name(
    request: HttpRequest, audience: str, guild: Guild | None, offering: ClassOffering | None
) -> str:
    """The refused audience as the refusal sentence names it: "everyone", "members of Wood", "that audience".

    A guild or class is named only when this request could already see it (an open guild or one
    it may view, a published class that is not private); otherwise "that guild" or "that class",
    because pks are sequential and a named refusal would let anyone list hidden guilds and draft
    classes one number at a time.
    """
    from membership.models import AnnouncementDraft

    if guild is not None:
        return f"members of {guild.name}" if _can_view_guild(request, guild) else "that guild"
    if offering is not None:
        public = offering.status == ClassOffering.Status.PUBLISHED and not offering.is_private
        return f"the class {offering.title}" if public else "that class"
    names = {
        AnnouncementDraft.Audience.SITE.value: "everyone",
        AnnouncementDraft.Audience.LEADS.value: "the guild leads",
        AnnouncementDraft.Audience.INSTRUCTORS.value: "all instructors",
        AnnouncementDraft.Audience.STUDENTS.value: "past students",
    }
    # A guild or class pk that no longer resolves, or a value the picker never offers.
    return names.get(audience, "that audience")


def _audience_refusal_message(request: HttpRequest, audience_name: str, *, admin_would_pass: bool = True) -> str:
    """The audience gate's sentence: the previewing admin is pointed at the switcher, as in :func:`_compose_refusal_message`.

    Unlike that helper this one is reached by actual admins who are not previewing (an admin who
    teaches nothing is refused My Past Students), so it tests ``is_previewing`` as well, and
    ``admin_would_pass`` is False where switching back would not help: telling that admin to
    switch back to Admin would be untrue.
    """
    view_as = getattr(request, "view_as", None)
    if admin_would_pass and view_as is not None and view_as.actual_is_admin and view_as.is_previewing:
        return (
            f"Your Viewing as switcher is set to {view_as.current_label}, which cannot email {audience_name}. "
            "Switch it back to Admin to send this."
        )
    return AUDIENCE_REFUSAL.format(audience=audience_name)


# What the audience gate tells everyone else; distinct from COMPOSE_REFUSAL on purpose (#415).
AUDIENCE_REFUSAL = "Your account cannot email {audience}."


def _compose_audience_forbidden(request: HttpRequest, raw_audience: str) -> HttpResponse | None:
    """403 carrying the audience refusal as an error toast if the user can't address ``raw_audience``, else None.

    The toast rides ``HX-Trigger`` because every caller but Send is htmx, and htmx swaps no 4xx but
    reads that header (:func:`_compose_refused`). Send renders its own refusal (:func:`hub_compose_send`).
    """
    reason = _compose_audience_refusal(request, raw_audience)
    if reason is None:
        return None
    response = HttpResponse("Forbidden", status=403)
    trigger_toast(response, reason, "error")
    return response


# The refusal when a draft the composer was asked to save over or send is no longer the
# requester's to handle: sent, queued, deleted, or addressed to an audience they may not reach.
_DRAFT_GONE_MESSAGE = "This draft can no longer be edited. It may have been sent or deleted."


def _announcement_rows(
    request: HttpRequest,
    member: Member | None,
    *,
    within: AnnouncementDraftQuerySet | None = None,
) -> AnnouncementDraftQuerySet:
    """Every announcement this request may see and act on: the one predicate behind the Announcements page.

    A request may see, open, save over, send or delete an announcement exactly when the composer
    would let it address that announcement's stored audience: :func:`_compose_audience_refusal`
    with :attr:`AnnouncementDraft.audience_value` answers ``None``. The gate is asked, never
    re-derived, and the list, the sent view and every composer lookup (:func:`_handled_draft`) read
    this one helper, so nothing is shown that cannot be acted on and nothing is acted on that is
    not shown.

    An admin (view-as aware) short-circuits to every row: an effective admin passes the gate on
    every audience. Anyone else gets the candidates that concern them, then the gate is asked
    **once per distinct audience** among those candidates, never per row:

    * rows addressed to a guild they lead or staff (:func:`_compose_editable_guilds`),
    * rows addressed to a class they teach, or a class in one of those guilds (#371),
    * rows they last saved, which catches a target reached through a class page's locked link.

    Args:
        request: The request, carrying ``view_as`` from the middleware.
        member: The request's member, or ``None`` for an unlinked account.
        within: Narrow the candidates first (a single pk lookup), so the gate is asked only about
            the rows that matter. Defaults to every announcement.

    Returns:
        The rows this request may handle, a queryset ready for the state filters.
    """
    rows = AnnouncementDraft.objects.all() if within is None else within
    if _viewing_as_admin(request):
        return rows
    candidates = Q(author=request.user)
    if member is not None:
        guild_ids = list(_compose_editable_guilds(request, member).values_list("pk", flat=True))
        candidates |= (
            Q(guild_id__in=guild_ids)
            | Q(class_offering__in=ClassOffering.objects.for_instructor(member))
            | Q(class_offering__category__guild_id__in=guild_ids)
        )
    candidate_rows = rows.filter(candidates)
    targets = {
        (audience, guild_id, class_id): AnnouncementDraft(
            audience=audience, guild_id=guild_id, class_offering_id=class_id
        ).audience_value
        for audience, guild_id, class_id in candidate_rows.values_list(
            "audience", "guild_id", "class_offering_id"
        ).distinct()
    }
    addressable = {target for target in set(targets.values()) if _compose_audience_refusal(request, target) is None}
    allowed = Q(pk__in=[])
    for (audience, guild_id, class_id), target in targets.items():
        if target in addressable:
            allowed |= Q(audience=audience, guild_id=guild_id, class_offering_id=class_id)
    return candidate_rows.filter(allowed)


def _can_open_announcements(request: HttpRequest, member: Member | None) -> bool:
    """Whether this request may open the Announcements page: it can compose, or it has rows to see.

    The second clause admits an instructor who reaches the composer only through a class page's
    locked link and so holds no general compose rights, once they have saved something there.
    """
    return _can_compose(request, member) or _announcement_rows(request, member).exists()


def _handled_draft(request: HttpRequest, raw_pk: str | int | None) -> AnnouncementDraft | None:
    """The resumable draft ``raw_pk`` names, when this request may handle its stored audience, else ``None``.

    Every composer path that takes a ``draft_pk`` resolves it here: resume, Save draft, Send,
    Delete, and the preview, test email and push test (which learn from it whether they render a
    results announcement). A sent or queued row, one addressed to an audience the request may not
    reach (:func:`_announcement_rows`), a vanished pk and garbage all answer ``None``, so a crafted
    pk can neither take a row over nor give its results title to someone who may not handle it.
    """
    raw = "" if raw_pk is None else str(raw_pk)
    if not (raw.isascii() and raw.isdigit()):
        return None
    resumable = (
        AnnouncementDraft.objects.resumable()
        .filter(pk=int(raw))
        .select_related("guild", "class_offering", "author__member", "funding_snapshot")
    )
    return _announcement_rows(request, _get_member(request), within=resumable).first()


def _announcement_previews(draft: AnnouncementDraft) -> dict[str, Any]:
    """What each channel shows for ``draft``, built exactly as the send builds it.

    The composer's preview and the sent view both render from here, so the two cannot drift: the
    email from :meth:`AnnouncementDraft.build_email_message`, the Discord card from
    :meth:`AnnouncementDraft.build_discord_message` through the embed builder the send posts with,
    and the push line from :meth:`AnnouncementDraft.build_push_message`. With "Post on Discord as
    me" on, the card shows the sender's Discord name and picture from the same payload, read through
    the briefly remembered lookup so a preview refresh is not a Discord call. A guild audience also
    gets its guild page post from :meth:`AnnouncementDraft.build_guild_announcement`, the post the
    send saves (#1103), dated when it went out, or today while it is a draft; any other audience
    has no page, so ``guild_announcement`` is ``None``.
    """
    from core.events.discord import build_embed_payload, discord_markdown_html
    from membership.orientations import _absolute_url

    site_url = _absolute_url("/")
    message = draft.build_email_message(site_url)
    payload = build_embed_payload(draft.build_discord_message(site_url, draft.discord_sender_identity(cached=True)))
    embeds = cast(list[dict[str, str]], payload["embeds"])
    push = draft.build_push_message(site_url)
    guild_announcement = None
    if draft.audience == AnnouncementDraft.Audience.GUILD:
        guild_announcement = draft.build_guild_announcement()
        # A draft is dated the start of today, so two refreshes render the same bytes (the card shows only the date).
        today = dj_timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        guild_announcement.published_at = draft.sent_at or today
    return {
        "preview_html": message.html_body,
        "preview_subject": draft.title,
        "discord_title": embeds[0]["title"],
        "discord_description_html": discord_markdown_html(embeds[0]["description"]),
        "discord_sender_name": payload.get("username", ""),
        "discord_sender_avatar_url": payload.get("avatar_url", ""),
        "discord_image_url": cast(dict[str, Any], embeds[0]).get("image", {}).get("url", ""),
        "push_title": push.title,
        "push_body": push.body,
        "guild_announcement": guild_announcement,
    }


def _compose_count_for(
    audience: str,
    guild: Guild | None,
    offering: ClassOffering | None = None,
    *,
    include_waitlist: bool = False,
    include_never_logged_in: bool = False,
    sender: User | None = None,
) -> int:
    """Live recipient count for an audience (reuses the model's roster-backed count).

    ``include_waitlist`` widens a class count to its waitlisted registrants too, and
    ``include_never_logged_in`` a site count to members who have never logged in, matching what
    each toggle will actually send. ``sender`` is whose past students a ``students`` count counts.
    """
    from membership.models import AnnouncementDraft

    if audience == AnnouncementDraft.Audience.GUILD.value and guild is None:
        return 0
    if audience == AnnouncementDraft.Audience.CLASS.value and offering is None:
        return 0
    return AnnouncementDraft(
        audience=audience or AnnouncementDraft.Audience.SITE.value,
        author=sender,
        guild=guild,
        class_offering=offering,
        include_waitlist=include_waitlist,
        include_never_logged_in=include_never_logged_in,
    ).recipient_count()


def _draft_initial(draft: AnnouncementDraft) -> dict[str, Any]:
    """Form ``initial`` for resuming a draft — the combined audience value + the saved fields."""
    initial = {
        "audience": draft.audience_value,
        # The subject read back out of the title: blank when the title is the automatic one (#1039).
        "subject": draft.written_subject,
        "body": draft.body,
        "featured_class": str(draft.featured_class_id or ""),
        "push_message": draft.push_message,
        "push_enabled": draft.push_enabled,
        "send_email": draft.send_email,
        "discord_enabled": draft.discord_enabled,
        "mark_as_urgent": draft.mark_as_urgent,
        "show_sender": draft.show_sender,
        "include_waitlist": draft.include_waitlist,
        "include_never_logged_in": draft.include_never_logged_in,
        "added_recipients": [f"user:{pk}" for pk in (draft.added_recipients or {}).get("users", [])]
        + [f"custom:{addr}" for addr in (draft.added_recipients or {}).get("custom", [])],
        "discord_channel": draft.discord_channel,
        "mention": draft.mention,
        "discord_post_as_me": draft.discord_post_as_me,
        "expires_at": draft.expires_at,
        # A scheduled class email (#1724) reopens on Schedule with its time; the field shows it in Pacific.
        "when": "schedule" if draft.send_at is not None else "now",
        "send_at": draft.send_at,
    }
    # A present selection resumes exactly those recipients; an empty one (the default) is left
    # unset so the form falls back to all-selected.
    selection = draft.recipient_selection or {}
    if selection:
        initial["recipients"] = [f"user:{pk}" for pk in selection.get("users", [])] + [
            f"custom:{addr}" for addr in selection.get("custom", [])
        ]
    return initial


def _render_compose(
    request: HttpRequest,
    *,
    form: Any,
    draft: Any,
    locked: bool = False,
    locked_label: str = "",
    compose_heading: str = "",
    compose_lead: str = "",
    poll_forms: tuple[Any, Any] | None = None,
) -> HttpResponse:
    """Render the single-screen composer for GET and for an invalid-POST re-render (with errors).

    The Email | Poll picker (#1142) opens on Poll for a saved poll or a posted one; ``poll_forms``
    carries a refused poll's bound forms back with their errors.

    ``can_open_announcements`` shows the Back to Announcements link to whoever may open that page;
    a resumed ``draft`` carries the line saying who last saved it (or that the job made it).
    """

    # The URL-bearing live-count refresh (fires on audience change; the form can't reverse URLs).
    # The waitlist toggle fires the same refresh so the roster + count re-scope when it flips; both
    # controls include the other's value (and the never-logged-in toggle's) so switching audience
    # keeps each choice (and back).
    count_url = reverse("hub_compose_count")
    for name in ("audience", "include_waitlist"):
        form.fields[name].widget.attrs.update(
            {
                "hx-get": count_url,
                "hx-trigger": "change",
                # The subject rides along so the re-rendered Subject field keeps what was typed (#1039).
                "hx-include": "[name=audience],[name=include_waitlist],[name=include_never_logged_in],[name=subject]",
                "hx-swap": "none",
            }
        )
    # Who "Everyone" reaches, for the site Recipients note: worked out only for a sender who may pick
    # that audience here. The never-logged-in toggle switches the count between the two totals in the
    # browser, with no refresh: the refresh re-renders the Discord picker, which would drop the
    # channel the sender chose.
    site = AnnouncementDraft.Audience.SITE.value
    site_reach = None
    site_offered = any(value == site for value, _label in form.fields["audience"].choices)
    if site_offered and not (locked and form.current_audience != site):
        logged_in = _compose_count_for(site, None)
        everyone = _compose_count_for(site, None, include_never_logged_in=True)
        site_reach = {"logged_in": logged_in, "never_logged_in": everyone - logged_in, "everyone": everyone}
        form.fields["include_never_logged_in"].widget.attrs["x-on:change"] = "recipientCount = siteCount()"
    # Who All Instructors reaches, split so the Email switch moves the count in the browser: an
    # instructor with no account but an address on file gets the email only (#806).
    instructors = AnnouncementDraft.Audience.INSTRUCTORS.value
    instructor_reach = None
    if any(value == instructors for value, _label in form.fields["audience"].choices):
        instructor_ids, instructor_emails = AnnouncementDraft(audience=instructors)._instructor_recipients()
        instructor_reach = {"users": len(instructor_ids), "email_only": len(instructor_emails)}
    email_on = bool(form["send_email"].value())
    if site_reach is not None and form.current_audience == site:
        count = site_reach["everyone"] if form.never_logged_in_included else site_reach["logged_in"]
        count += sum(1 for _value, _label, email_only in form.site_added_rows if email_on or not email_only)
    elif instructor_reach is not None and form.current_audience == instructors:
        count = instructor_reach["users"] + (instructor_reach["email_only"] if email_on else 0)
    else:
        count = _compose_count_for(
            form.current_audience,
            form.current_guild,
            form.current_class,
            include_waitlist=form.waitlist_included,
            sender=cast(User, request.user),
        )
    # The auto category (title) for the current audience, without the client-side "Urgent: " lead.
    # A resumed results announcement keeps its "<cycle> Voting Results" title.
    category_draft = AnnouncementDraft(
        audience=form.current_audience or AnnouncementDraft.Audience.SITE.value,
        guild=form.current_guild,
        class_offering=form.current_class,
        funding_snapshot=draft.funding_snapshot if draft is not None else None,
    )
    ctx = _get_hub_context(request)
    remove_posted = form.is_bound and bool(form.data.get("remove_image"))
    # A re-render cannot hand a chosen file back to the browser: unless the file itself was refused
    # (its error says why), the sender is asked to choose it again rather than losing it silently.
    image_lost = form.is_bound and "image" in form.files and not form.errors.get("image")
    return render(
        request,
        "hub/announcement_compose.html",
        {
            **ctx,
            "form": form,
            "draft": draft,
            "audience_value": form.audience_value,
            "initial_recipient_count": count,
            "site_reach": site_reach,
            "instructor_reach": instructor_reach,
            "announcement_category": category_draft.announcement_category,
            "can_open_announcements": _can_open_announcements(request, _get_member(request)),
            "locked": locked,
            "locked_label": locked_label,
            "compose_heading": compose_heading,
            "compose_lead": compose_lead,
            "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
            # The saved image the field shows (#1064); a re-render after Remove shows none.
            "compose_image": draft.image if draft is not None and draft.image and not remove_posted else None,
            "compose_image_lost": image_lost,
            **_compose_poll_context(request, draft, poll_forms, form.fields["audience"].choices),
        },
    )


def _compose_poll_context(
    request: HttpRequest,
    draft: AnnouncementDraft | None,
    poll_forms: tuple[Any, Any] | None,
    audience_choices: Any,
) -> dict[str, Any]:
    """What the Poll side of the composer reads (#1142): its forms, which side opens, and the limits."""
    from polls.models import MAX_OPTIONS, MAX_QUESTIONS

    poll_form, questions = poll_forms or _compose_poll_forms(request, draft)
    # A fresh compose opens on Poll from ?kind=poll (#1142 AC16: New Poll on Guild Settings and the Email Members header).
    fresh_poll = (
        draft is None and request.method == "GET" and request.GET.get("kind") == AnnouncementDraft.Kind.POLL.value
    )
    opens_poll = fresh_poll or (
        _posts_poll(request)
        if request.method == "POST"
        else (draft is not None and draft.kind == AnnouncementDraft.Kind.POLL)
    )
    leads = AnnouncementDraft.Audience.LEADS.value
    offers_leads = any(value == leads for value, _label in audience_choices)
    return {
        # A Guild leads poll also reaches every admin (#1142 AC12): the Poll confirm counts them.
        "poll_leads_reach": len(AnnouncementDraft(audience=leads).poll_recipient_ids()) if offers_leads else 0,
        "poll_form": poll_form,
        "question_formset": questions,
        "compose_kind": "poll" if opens_poll else "email",
        "max_questions": MAX_QUESTIONS,
        "max_options": MAX_OPTIONS,
    }


def _compose_lock(requested: str | None, want_lock: bool) -> tuple[bool, str, str, str]:
    """Resolve the locked-audience banner from a pre-scoped audience value.

    Returns ``(locked, locked_label, heading, lead)``. Locked when a class or guild target resolves, or for
    Guild leads (Council Reminders' Email Council Members, #1737); a site audience is never locked. Used by both the GET entry
    (``?audience=…&lock=1``) and the invalid-POST re-render (the hidden ``lock`` field). A class
    target frames the page as emailing the roster — that is what the class page's "Send Email"
    button promises — so its heading and lead line say so; guild and unlocked composes keep the
    announcement framing (empty ``lead`` falls back to the template's default line).
    """
    if not (want_lock and requested):
        return False, "", "", ""
    from hub.forms import split_audience

    _audience, guild, offering = split_audience(requested)
    if offering is not None:
        return (
            True,
            f"Registrants of {offering.title}",
            f"Email the registrants of {offering.title}",
            "This goes to everyone registered for this class. Delivered by email plus their app notifications.",
        )
    if guild is not None:
        return True, f"Members of {guild.name}", f"Email the members of {guild.name}", ""
    if requested == AnnouncementDraft.Audience.LEADS.value:
        # Council Reminders' Email Council Members (#1737).
        return (
            True,
            "Council Members (every guild lead and staffer)",
            "Email Council Members",
            "This goes to every guild lead and staffer. Delivered by email plus their app notifications.",
        )
    return False, "", "", ""


def _results_compose_lock(draft: AnnouncementDraft | None) -> tuple[bool, str, str, str] | None:
    """The locked "Sending to: Everyone" row for a results announcement, else ``None``.

    A draft linked to a funding snapshot only ever goes to everyone, so the composer shows the
    audience fixed (the same locked row and hidden ``audience`` input as a pre-scoped class or
    guild) rather than a picker that would let it be retargeted. The server refuses a retarget
    regardless (``AnnouncementComposeForm(results_announcement=True)``).
    """
    if draft is None or draft.funding_snapshot_id is None:
        return None
    return True, AnnouncementDraft.Audience.SITE.label, "", ""


def _compose_send_refused(request: HttpRequest, draft: AnnouncementDraft, exc: Exception) -> HttpResponse:
    """Turn a send or queue the model refused into a message and a redirect, never a 500.

    A results announcement lands on its snapshot's page, which says whether the results went out.
    A draft still resumable (it was saved before the send was refused) reopens in the composer, so
    the work typed is kept, unless its send is running in another request right now (a repeat that
    arrived mid-send, #1038): nothing was typed that the row does not hold, and it lands on the
    Sent tab like a sent one. Anything else lands on the Sent tab of the Announcements page.
    """
    from django.core.exceptions import ValidationError

    reason = exc.messages[0] if isinstance(exc, ValidationError) else str(exc)
    messages.error(request, reason)
    if draft.funding_snapshot_id is not None:
        return redirect("hub_admin_voting_history_detail", pk=draft.funding_snapshot_id)
    if draft.is_resumable and not draft.sending_in_request:
        return redirect("hub_compose_resume", draft_pk=draft.pk)
    return redirect(_announcements_sent_url())


def _announcements_sent_url() -> str:
    """The Sent tab of the Announcements page, where a send lands."""
    return f"{reverse('hub_announcements')}?tab=sent"


def _compose_preselection(request: HttpRequest, requested: str | None) -> dict[str, Any]:
    """The pre-checked recipient set carried in on a fresh compose URL, as form ``initial``.

    The teaching portal's Registrations tab hands its ticked students over as
    ``?recipients=<token>&recipients=<token>…`` (plus ``include_waitlist=1`` when one of them is
    waitlisted, without which the composer's roster would not contain them at all). Only tokens
    that appear in this audience's own roster survive, so a hand-crafted
    ``?recipients=user:1`` cannot pre-check somebody who is not registered for the class; the
    send path re-validates server-side regardless, but the checklist must not display a name
    that is not on the roster.

    Returns ``{}`` when nothing usable was asked for, which leaves the composer's default in
    place: the whole roster checked. That is deliberate — an empty checklist reads as "send to
    nobody" while the send path treats "nothing chosen" as everyone.
    """
    from hub.forms import announcement_recipient_choices, split_audience

    wanted = request.GET.getlist("recipients")
    if not (wanted and requested):
        return {}
    include_waitlist = bool(request.GET.get("include_waitlist"))
    audience, guild, offering = split_audience(requested)
    roster = {
        value
        for value, _label in announcement_recipient_choices(
            audience, guild, offering, include_waitlist=include_waitlist, sender=_teaching_member(_get_member(request))
        )
    }
    picked = [token for token in wanted if token in roster]
    if not picked:
        return {}
    return {"recipients": picked, "include_waitlist": include_waitlist}


def _compose_first_error(form: Any) -> str:
    """A member-friendly message for the save-draft error toast (title is the common miss)."""
    if form.errors.get("title"):
        return "Add a subject before saving."
    for errors in form.errors.values():
        if errors:
            return str(errors[0])
    return "Fix the highlighted fields before saving."


def _posts_poll(request: HttpRequest) -> bool:
    """Whether the composer posted its Poll side (#1142): the Email | Poll picker's hidden ``kind``."""
    return request.POST.get("kind") == AnnouncementDraft.Kind.POLL.value


def _compose_poll_forms(request: HttpRequest, draft: AnnouncementDraft | None) -> tuple[Any, Any]:
    """The Poll side's form and question list: bound to a posted poll, else filled from ``draft``'s saved poll."""
    from hub.forms import BaseEmailPollQuestionFormSet, EmailPollComposeForm, EmailPollQuestionFormSet
    from polls.models import EmailPoll

    if request.method == "POST" and _posts_poll(request):
        return EmailPollComposeForm(request.POST), EmailPollQuestionFormSet(request.POST, prefix="question")
    poll = EmailPoll.objects.filter(draft=draft).select_related("draft").first() if draft is not None else None
    return (
        EmailPollComposeForm(initial=EmailPollComposeForm.initial_for(poll)),
        EmailPollQuestionFormSet(initial=BaseEmailPollQuestionFormSet.initial_for(poll), prefix="question"),
    )


def _validated_poll(request: HttpRequest, draft: AnnouncementDraft | None) -> tuple[Any, Any, Any]:
    """The Poll side's form and questions, and the poll they make: ``None`` when it is not a poll or not valid."""
    poll_form, questions = _compose_poll_forms(request, draft)
    if not _posts_poll(request) or not (poll_form.is_valid() & questions.is_valid()):
        return poll_form, questions, None
    return poll_form, questions, poll_form.draft_data(questions)


def _poll_first_error(poll_form: Any, questions: Any) -> str:
    """The first poll error, for the Save draft toast: the title, a setting, the list, then a question."""
    for errors in poll_form.errors.values():
        return str(errors[0])
    for error in questions.non_form_errors():
        return str(error)
    for number, errors in enumerate(questions.errors, start=1):
        for field_errors in errors.values():
            return f"Question {number}: {field_errors[0]}"
    return "Fix the highlighted fields before saving."


@login_required
def hub_compose(request: HttpRequest, draft_pk: int | None = None) -> HttpResponse:
    """The compose wizard page. GET renders the Compose and Preview & send phases.

    A ``draft_pk`` resumes a draft this request may handle (:func:`_handled_draft`: shared by
    everyone who may address its audience). A sent or queued row the viewer may see redirects to
    its record (:func:`announcement_sent`); a foreign-audience or missing pk 404s.
    ``?audience=guild:<pk>`` pre-scopes a fresh compose, and ``?recipients=<token>`` (repeatable,
    with ``?include_waitlist=1``) narrows the checklist to a roster hand-off — see
    :func:`_compose_preselection`. A member who can compose nothing (not an admin, leads no
    guild) is redirected to Home, carrying :func:`_compose_refusal_message` so the landing is
    explained rather than silent (#1157 removed the member suggestion page it used to land on).
    """
    from hub.forms import AnnouncementComposeForm

    member = _get_member(request)
    draft = None
    initial: dict[str, Any] = {}
    locked, locked_label, heading, lead = False, "", "", ""
    requested: str | None
    if draft_pk is not None:
        # Resolve the draft before the gate: a resume URL carries no ?audience, so the gate must
        # judge the draft's own audience — otherwise a lock-only instructor (admitted via their
        # class, no general compose rights) could save a draft yet never resume it.
        draft = _handled_draft(request, draft_pk)
        if draft is None:
            # A row this viewer may see that _handled_draft refused is sent or queued: Save draft
            # wrote its resume URL into the address bar, so a reload after the send lands on its
            # record rather than a 404. A row the viewer may not see stays a 404.
            seen = _announcement_rows(request, member, within=AnnouncementDraft.objects.filter(pk=draft_pk)).first()
            if seen is not None:
                return redirect("hub_announcement_sent", pk=seen.pk)
            raise Http404("No such draft.")
        initial = _draft_initial(draft)
        requested = initial["audience"]
        locked, locked_label, heading, lead = _results_compose_lock(draft) or (False, "", "", "")
    else:
        requested = request.GET.get("audience")
    if not _can_enter_compose(request, member, requested):
        # The redirect alone is silent: hub/base.html boosts the hub body, so the refused page
        # just becomes Home. The message is what makes it a refusal rather than a teleport, and
        # ToastFlashMiddleware carries it across the boosted redirect.
        messages.error(request, _compose_refusal_message(request))
        return redirect("hub_home")
    if draft_pk is None:
        # A pre-scoped audience the viewer may not address is dropped, never rendered (#415): its
        # roster, mailing list and lock banner would show another guild's or class's people.
        refusal = _compose_audience_refusal(request, requested) if requested else None
        if refusal is not None:
            messages.error(request, refusal)
            requested = None
        if requested:
            initial["audience"] = requested
        locked, locked_label, heading, lead = _compose_lock(requested, bool(request.GET.get("lock")))
        # After the gate on purpose: building the pre-selection reads a class roster, and an
        # unauthorized GET has no business making the server assemble one.
        initial.update(_compose_preselection(request, requested))

    form = AnnouncementComposeForm(
        initial=initial,
        draft=draft,
        # A results draft offers no Subject (#1039), on the first GET as on its saves.
        results_announcement=_results_compose_lock(draft) is not None,
        **_compose_form_kwargs(request, requested=requested),
    )
    return _render_compose(
        request,
        form=form,
        draft=draft,
        locked=locked,
        locked_label=locked_label,
        compose_heading=heading,
        compose_lead=lead,
    )


def _compose_preview_draft(request: HttpRequest) -> AnnouncementDraft:
    """An unsaved draft built from the posted composer form: what the preview and both tests render.

    The title is the posted subject, else the auto category, built the way the save builds it
    (:meth:`AnnouncementDraft.title_from_subject`), so a results announcement reads "<cycle> Voting
    Results" whatever was posted. The snapshot that makes it one comes only from the posted
    ``draft_pk``, resolved to a resumable draft this request may handle (:func:`_handled_draft`),
    never from a posted snapshot id: the ``draft_pk`` of a draft the requester may not handle gets
    the plain category.
    """
    from core.html_sanitize import RICH_TEXT_MAX_CHARS, sanitize_rich_html
    from hub.forms import split_audience

    from classes.past_students import featurable_classes

    user = cast(User, request.user)
    audience, guild, offering = split_audience(request.POST.get("audience") or "")
    handled = _handled_draft(request, request.POST.get("draft_pk"))
    # A featured class only on a past students email, and only one the sender may feature (#1042).
    teacher = _teaching_member(_get_member(request))
    featured_pk = request.POST.get("featured_class") or ""
    featured = (
        featurable_classes(teacher).filter(pk=int(featured_pk)).first()
        if teacher is not None and audience == AnnouncementDraft.Audience.STUDENTS.value and featured_pk.isdigit()
        else None
    )
    draft = AnnouncementDraft(
        author=user,
        audience=audience or AnnouncementDraft.Audience.SITE.value,
        guild=guild,
        class_offering=offering,
        featured_class=featured,
        mark_as_urgent=bool(request.POST.get("mark_as_urgent")),
        show_sender=bool(request.POST.get("show_sender")),
        # Clipped to the size limit: a preview never saves, and the save itself refuses a longer
        # body with its own message, so this only bounds the work an oversized POST can cost.
        body=sanitize_rich_html((request.POST.get("body") or "")[:RICH_TEXT_MAX_CHARS]),
        push_message=(request.POST.get("push_message") or "").strip(),
        discord_post_as_me=bool(request.POST.get("discord_post_as_me")),
        funding_snapshot=handled.funding_snapshot if handled is not None else None,
        results_of_poll=handled.results_of_poll if handled is not None else None,
        # The code box comes only from the saved draft (#1416): no composer field sets a code.
        code=handled.code if handled is not None else "",
    )
    draft.title = draft.title_from_subject(request.POST.get("subject") or "")
    return draft


def _compose_attach_image(request: HttpRequest, draft: AnnouncementDraft) -> str:
    """Give the preview or test ``draft`` the image the composer holds right now (#1064).

    A file just chosen (the preview only: a test with one saves it first, :func:`hub_compose_test`)
    is checked as Save draft checks it (:func:`hub.forms.clean_announcement_image`) and carried in
    the page (:meth:`AnnouncementDraft.show_unsaved_image`); nothing is stored. With none chosen, the
    posted draft's saved image shows, unless the sender pressed Remove; a ``draft_pk`` this request
    may not handle carries none. Push is text only, so the push test never calls this.

    Returns:
        The refusal to show the sender when the chosen file is not an image or is too large, with
        the draft left without an image; ``""`` otherwise.
    """
    from django.core.exceptions import ValidationError

    from hub.forms import clean_announcement_image

    upload = request.FILES.get("image")
    if upload is not None:
        try:
            draft.show_unsaved_image(clean_announcement_image(upload))
        except ValidationError as exc:
            return str(exc.messages[0])
        return ""
    if request.POST.get("remove_image"):
        return ""
    handled = _handled_draft(request, request.POST.get("draft_pk"))
    if handled is not None and handled.image:
        draft.image = handled.image.name
    return ""


def _compose_save_posted(request: HttpRequest) -> AnnouncementDraft | HttpResponse:
    """Save the posted composer as a draft, as Save draft does, or the response that refuses it.

    Two audience checks, both needed: the **posted** audience must be one the request may address
    (403), and a posted ``draft_pk`` must name a draft whose **stored** audience it may handle
    (:func:`_handled_draft`). Without the second, a lead could post an admin's site draft pk with
    their own guild as the audience and take the row over. A draft that can no longer be saved
    (sent, queued, deleted, or not the requester's to handle) is a 404 with an error toast in
    ``HX-Trigger``; an invalid form is a 204 with its first error as an error toast. Either way no
    row is written.
    """
    from hub.forms import AnnouncementComposeForm

    raw = request.POST.get("audience") or ""
    if not _can_enter_compose(request, _get_member(request), raw):
        return _compose_refused(request)
    forbidden = _compose_audience_forbidden(request, raw)
    if forbidden is not None:
        return forbidden
    draft_pk = request.POST.get("draft_pk") or ""
    instance = None
    if draft_pk:
        instance = _handled_draft(request, draft_pk)
        if instance is None:
            gone = HttpResponse("Not found", status=404)
            trigger_toast(gone, _DRAFT_GONE_MESSAGE, "error")
            return gone
        if instance.sending_in_request:
            # Saving over a row mid send (a scheduled email at its time, #1724) would undo the send's marks.
            busy = HttpResponse("Sending", status=409)
            trigger_toast(busy, _EMAIL_SENDING_MESSAGE, "error")
            return busy
    form = AnnouncementComposeForm(
        request.POST,
        request.FILES,
        results_announcement=_results_compose_lock(instance) is not None,
        draft=instance,
        **_compose_form_kwargs(request),
    )
    if not form.is_valid():
        response = HttpResponse(status=204)
        trigger_toast(response, _compose_first_error(form), "error")
        return response
    poll = None
    if _posts_poll(request):
        poll_form, questions = _compose_poll_forms(request, instance)
        if not (poll_form.is_valid() & questions.is_valid()):
            response = HttpResponse(status=204)
            trigger_toast(response, _poll_first_error(poll_form, questions), "error")
            return response
        poll = poll_form.draft_data(questions)
    return AnnouncementDraft.save_from_form(form, cast(User, request.user), instance=instance, poll=poll)


def _compose_saved_response(request: HttpRequest, draft: AnnouncementDraft, toast: str | None = None) -> HttpResponse:
    """The response to a save: the out of band draft pk and image field, the resume URL and any ``toast``."""
    response = render(
        request,
        "hub/partials/_compose_save_result.html",
        {"draft": draft, "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES},
    )
    response["HX-Replace-Url"] = reverse("hub_compose_resume", args=[draft.pk])
    if toast is not None:
        trigger_toast(response, toast)
    return response


@login_required
@require_POST
def hub_compose_preview(request: HttpRequest) -> HttpResponse:
    """HTMX: render the announcement email preview — byte-faithful to what sends.

    The title is the written subject, else the auto category (audience + urgency), and the
    email carries the class subline + optional "From <sender>". Building an unsaved draft and
    reusing its own :meth:`AnnouncementDraft.build_email_message` keeps the preview identical to
    the sent email. The same response refreshes the Discord preview card out of band, from
    :meth:`AnnouncementDraft.build_discord_message` through the embed builder the send posts with,
    so the card shows exactly the title and description Discord gets, and the Guild Page card
    the same way for a guild audience (#1103): the unsaved post the send would save, rendered by
    the guild page's own card partial. Built by :func:`_announcement_previews`, the helper the
    sent view also renders from. Nothing is sent or saved.
    """
    if not _can_enter_compose(request, _get_member(request), request.POST.get("audience")):
        return _compose_refused(request)
    draft = _compose_preview_draft(request)
    image_error = _compose_attach_image(request, draft)
    return render(
        request,
        "hub/partials/_compose_email_preview.html",
        {**_announcement_previews(draft), "image_error": image_error},
    )


@login_required
def hub_compose_count(request: HttpRequest) -> HttpResponse:
    """HTMX: push the live recipient count (HX-Trigger) + OOB-swap the re-scoped channel picker.

    The re-scope also OOB-swaps the email recipient checklist so a multi-guild lead who switches
    guilds gets the new guild's roster (all checked) instead of the previous guild's — otherwise
    the checklist would send the wrong subset. It re-renders the Subject field too (#1039): the
    placeholder and hint name the new audience's automatic title, and the typed subject, posted
    with the audience, is kept.
    """
    from hub.forms import AnnouncementComposeForm, split_audience

    raw = request.GET.get("audience") or request.POST.get("audience") or ""
    if not _can_enter_compose(request, _get_member(request), raw):
        return _compose_refused(request, switch_helps=raw != AnnouncementDraft.Audience.STUDENTS.value)
    forbidden = _compose_audience_forbidden(request, raw)
    if forbidden is not None:
        return forbidden
    audience, guild, offering = split_audience(raw)
    include_waitlist = bool(request.GET.get("include_waitlist") or request.POST.get("include_waitlist"))
    include_never_logged_in = bool(
        request.GET.get("include_never_logged_in") or request.POST.get("include_never_logged_in")
    )
    count = _compose_count_for(
        audience,
        guild,
        offering,
        include_waitlist=include_waitlist,
        include_never_logged_in=include_never_logged_in,
        sender=cast(User, request.user),
    )
    subject = request.GET.get("subject") or request.POST.get("subject") or ""
    form = AnnouncementComposeForm(
        initial={"audience": raw, "include_waitlist": include_waitlist, "subject": subject},
        **_compose_form_kwargs(request),
    )
    response = render(request, "hub/partials/_compose_oob_refresh.html", {"form": form})
    response["HX-Trigger"] = json.dumps({"compose-count": {"count": count}})
    return response


@login_required
@require_POST
def hub_compose_site_add(request: HttpRequest) -> HttpResponse:
    """HTMX: vet people added to a site announcement and return a recipient row for each new one.

    Takes the typed addresses (``site_add``) or a member picked from the list (``site_add_member``),
    checks each with :func:`hub.forms.classify_site_additions` against who everyone already
    reaches, and returns the rows not already added, to append to the composer's added list.
    Anything refused comes back as one toast. Admins only, as the site audience is.
    """
    from hub.forms import classify_site_additions, split_site_additions

    if not _can_enter_compose(request, _get_member(request), None):
        return _compose_refused(request)
    forbidden = _compose_audience_forbidden(request, AnnouncementDraft.Audience.SITE.value)
    if forbidden is not None:
        return forbidden
    tokens = split_site_additions(f"{request.POST.get('site_add') or ''} {request.POST.get('site_add_member') or ''}")
    already = set(request.POST.getlist("added_recipients"))
    rows, refused = classify_site_additions(
        tokens, include_never_logged_in=bool(request.POST.get("include_never_logged_in"))
    )
    refused += [f"{label} is already added." for value, label, _email_only in rows if value in already]
    response = render(
        request, "hub/partials/_compose_site_added_rows.html", {"rows": [row for row in rows if row[0] not in already]}
    )
    if refused:
        trigger_toast(response, " ".join(refused), "error")
    return response


@login_required
@require_POST
def hub_compose_add_addresses(request: HttpRequest) -> HttpResponse:
    """HTMX: vet addresses typed into a guild or class announcement and return a row for each (#729).

    Takes ``add_addresses`` (commas, spaces or new lines between them) and the posted ``audience``,
    which must be a guild or class the request may address (403 otherwise). Each valid address
    comes back as a checked ``recipients`` row to append to the added area: a member's address as
    that member, any other as email only (:func:`hub.forms.classify_announcement_additions`). On a
    guild audience, an address that unsubscribed from that guild's list is refused (#1763).
    Anything refused comes back as one error toast. Nothing is saved here; a guild's list is
    written when the announcement is sent.
    """
    from hub.forms import classify_announcement_additions, split_audience, split_site_additions

    raw = request.POST.get("audience") or ""
    if not _can_enter_compose(request, _get_member(request), raw):
        return _compose_refused(request)
    forbidden = _compose_audience_forbidden(request, raw)
    if forbidden is not None:
        return forbidden
    if not raw.startswith(("guild:", "class:")):
        return HttpResponse("Forbidden", status=403)
    rows, refused = classify_announcement_additions(split_site_additions(request.POST.get("add_addresses") or ""))
    _audience, guild, _offering = split_audience(raw)
    if guild is not None:
        # An address that unsubscribed from this guild's list (#1763) is refused, never emailed again.
        unsubscribed = GuildMailingListOptOut.objects.addresses_for(guild)
        refused += [
            f"{value.removeprefix('custom:')} unsubscribed from this mailing list and can't be added back."
            for value, _label, email_only in rows
            if email_only and value.removeprefix("custom:") in unsubscribed
        ]
        rows = [row for row in rows if not (row[2] and row[0].removeprefix("custom:") in unsubscribed)]
    if not rows and not refused:
        refused = ["Type an email address to add."]
    response = render(request, "hub/partials/_compose_added_rows.html", {"rows": rows})
    if refused:
        trigger_toast(response, " ".join(refused), "error")
    return response


@login_required
@require_POST
def hub_compose_test(request: HttpRequest) -> HttpResponse:
    """HTMX: send a branded test of the current draft to the author's own inbox (never the spine)."""
    from core.email import send as send_email
    from membership.orientations import _absolute_url

    if not _can_enter_compose(request, _get_member(request), request.POST.get("audience")):
        return _compose_refused(request)
    to = (cast(User, request.user).email or "").strip()
    if not to:
        response = HttpResponse(status=204)
        trigger_toast(response, "Your account has no email address to send a test to.", "error")
        return response
    draft = _compose_preview_draft(request)
    toast = f"Test sent to {to}."
    if request.FILES.get("image") is not None:
        # A mail client fetches the picture later, so a new file must be stored: it is saved onto the
        # draft as Save draft saves it, and the field swaps back holding it, so the next press reuses
        # it rather than storing another copy. A file Save draft would refuse sends nothing.
        saved = _compose_save_posted(request)
        if isinstance(saved, HttpResponse):
            return saved
        draft.image = saved.image.name
        response = _compose_saved_response(request, saved)
        toast = f"Test sent to {to}. Your draft is saved with the image."
    else:
        _compose_attach_image(request, draft)
        response = HttpResponse(status=204)
    message = draft.build_email_message(_absolute_url("/"))
    send_email(
        to=to,
        subject=draft.title,
        trigger_kind="announcement.test",
        text_body=message.body,
        html_body=message.html_body,
        best_effort=True,
        stop_link=message.stop_link,
    )
    trigger_toast(response, toast)
    return response


@login_required
@require_POST
def hub_compose_poll_test(request: HttpRequest) -> HttpResponse:
    """HTMX: email the sender the poll's go-live email as it will look (#1764 AC7); nothing is saved or answered.

    Built from the posted Poll side, unsaved (:meth:`polls.models.PollDraft.send_test`); a poll that
    would not save says why in the toast instead.
    """
    member = _get_member(request)
    if not _can_enter_compose(request, member, request.POST.get("audience")):
        return _compose_refused(request)
    response = HttpResponse(status=204)
    to = (cast(User, request.user).email or "").strip()
    if not to:
        trigger_toast(response, "Your account has no email address to send a test to.", "error")
        return response
    poll_form, questions, data = _validated_poll(request, None)
    if data is None:
        trigger_toast(response, _poll_first_error(poll_form, questions), "error")
        return response
    first_name = member.greeting_name.split(" ")[0] if member is not None else ""
    data.send_test(to=to, first_name=first_name, now=dj_timezone.now())
    trigger_toast(response, f"Test sent to {to}. Its link answers nothing.")
    return response


@login_required
@require_POST
def hub_compose_push_test(request: HttpRequest) -> HttpResponse:
    """HTMX: fire the draft's own push notification at the author's devices (never the spine).

    The push equivalent of :func:`hub_compose_test` — lets the composer confirm their own
    phone/browser is actually registered before sending the announcement, and see the title and
    line members will get (:meth:`AnnouncementDraft.build_push_message`; the canned test line
    stands in while the message is still empty). Best-effort; a dead token is reaped by the
    sender mid-loop, so it doubles as a cleanup pass.
    """
    from core.push_admin import send_test_push

    if not _can_enter_compose(request, _get_member(request), request.POST.get("audience")):
        return _compose_refused(request)
    from core.events.channels import push_channel_for

    push = _compose_preview_draft(request).build_push_message(request.build_absolute_uri("/"))
    result = send_test_push(
        cast(User, request.user),
        url=push.url,
        title=push.title,
        body=push.body,
        channel_id=push_channel_for(push.trigger_kind),
    )
    response = HttpResponse(status=204)
    if result.attempted == 0:
        trigger_toast(response, "No push devices are registered on your account yet.", "error")
    elif result.all_delivered:
        trigger_toast(response, f"Test push sent to your {result.delivered} device(s).")
    else:
        trigger_toast(
            response,
            f"Sent to {result.delivered} of {result.attempted} device(s); the rest didn't respond.",
            "error",
        )
    return response


@login_required
def hub_push_test(request: HttpRequest) -> HttpResponse:
    """Admin support tool: inspect a member's push devices and fire a test push.

    A staffer types a member's email; on lookup the page lists their registered devices
    (native app tokens + browser subscriptions). "Send test push" fires a canned notification
    at every one and reports how many were delivered — a dead token is reaped by the sender
    mid-send, so it doubles as a cleanup pass. Admin-only (a diagnostic, not a member surface).
    """
    from core.push_admin import PushStatus, TestSendResult, send_test_push, status_for
    from hub.forms import PushTestForm

    if not _viewing_as_admin(request):
        return HttpResponse("Forbidden", status=403)

    status: PushStatus | None = None
    result: TestSendResult | None = None
    target: User | None = None
    form = PushTestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        target = form.cleaned_data["user"]
        if "send" in request.POST:
            result = send_test_push(target, url=request.build_absolute_uri("/"))
        status = status_for(target)
    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/push_test.html",
        {**ctx, "form": form, "status": status, "result": result, "target": target},
    )


class ToolCard(NamedTuple):
    """One Tools page card (#1286): its branch in ``hub/partials/_tool_card.html``, its title and its flag.

    The title is the one the card shows and the one its section sorts by, so the two cannot disagree.
    The flag is the view's ``tool_*`` visibility flag; several cards of a section may share one.
    ``summary`` and ``keywords`` are what top bar search (#1477) shows and matches for the card.
    """

    key: str
    title: str
    flag: str
    summary: str
    keywords: tuple[str, ...]
    ring: str = ""

    @property
    def search_key(self) -> str:
        """The card's key in the search index (#1477), one per card."""
        return f"tools.{self.key.replace('_', '-')}"

    @property
    def target(self) -> str:
        """The key the card carries as ``data-guidance-target``, which a search result rings on arrival (#1477).

        ``ring`` when the card already carried one for What's New (an element holds one target), else its search key.
        """
        return self.ring or self.search_key


# The tools page's sections in page order (#1291, Felix): Admin, Webmaster, the viewer's guild, Classes. A section
# shows its cards alphabetically by title (#1286, :func:`admin_tool_sections`), so the order written here is not the
# order on the page, and a viewer sees every section they qualify for.
# - "admin": admins; a Billing Administrator alone gets Payments (Reports is Reconciliation, admins only, #250 and
#   #1294), a Calendar Administrator alone Events, the Guild Executor alone Violation Register (#1676).
# - "webmaster": only an admin holding the Webmaster capability. Tile visibility only: each page keeps its own gate.
# - "guild": one guild's cards under that guild's name, for its lead or staff who is not viewing as an admin (#921).
#   Payments and Reports (#1294) open the billing pages, scoped to every guild the viewer runs.
# - "classes": Email Members for whoever teaches, by the test :func:`_can_compose` uses (the profile flag or a class
#   they teach); My Classes and Registrations only with the teaching portal's own gate, granted and ACTIVE; Payments
#   and Reports (#1294) for a non-admin who teaches any class, scoped to those classes (:func:`_teaching_member`).
ADMIN_TOOL_SECTIONS: tuple[tuple[str, tuple[ToolCard, ...]], ...] = (
    (
        "admin",
        (
            ToolCard(
                "manage_classes",
                "All Classes",
                "tool_manage_classes",
                "Review, approve, and schedule classes across the makerspace.",
                (
                    "classes",
                    "approve classes",
                    "review",
                    "schedule",
                ),
            ),
            ToolCard(
                "checkout",
                "Checkout",
                "tool_checkout",
                "How far people get when they sign up for a class, and where they stop.",
                (
                    "sign-ups",
                    "registration form",
                    "drop off",
                    "abandoned",
                    "analytics",
                ),
            ),
            ToolCard(
                "cubbies",
                "Cubbies",
                "tool_cubbies",
                "Every guild's rental cubbies: build the shelves and set the price.",
                (
                    "cubby",
                    "shelves",
                    "storage",
                    "rent",
                ),
            ),
            ToolCard(
                "manage_events",
                "Events",
                "tool_manage_events",
                "Every event on the Calendar: review proposals, publish, duplicate and unpublish.",
                (
                    "events",
                    "approve events",
                    "calendar",
                    "publish",
                ),
            ),
            ToolCard(
                "growth",
                "Growth",
                "tool_growth",
                "How the Member Portal has grown since launch: new members, class signups, classes and more.",
                (
                    "growth",
                    "stats",
                    "trends",
                    "metrics",
                    "charts",
                ),
            ),
            ToolCard(
                "holiday_bizarre",
                "Holiday Bizarre HQ",
                "tool_holiday_bizarre",
                "The organising hub: doors, goals, volunteer shifts, the wine wall and the ledger.",
                (
                    "holiday",
                    "market",
                    "vendors",
                    "bazaar",
                    "booths",
                ),
            ),
            ToolCard(
                "manage_members",
                "Members",
                "tool_manage_members",
                "Add, edit, and review members and their roles.",
                (
                    "members",
                    "people",
                    "accounts",
                    "invite",
                    "roles",
                ),
            ),
            ToolCard(
                "memberships",
                "Memberships",
                "tool_memberships",
                "Add, cancel, restart and price memberships, and set the plans.",
                (
                    "membership",
                    "join",
                    "cancel",
                    "price",
                    "plans",
                    "comped",
                ),
            ),
            ToolCard(
                "orientations",
                "Orientations",
                "tool_orientations",
                "Review and run new-member orientations for your guild.",
                (
                    "orientations",
                    "bookings",
                    "training",
                    "sign off",
                ),
            ),
            ToolCard(
                "payments",
                "Payments",
                "tool_payments",
                "Review payments across the makerspace, with refund history and CSV export.",
                (
                    "payments",
                    "refunds",
                    "charges",
                    "stripe",
                    "money",
                ),
            ),
            ToolCard(
                "polls",
                "Polls",
                "tool_polls",
                "Ask members one question on Home, close it, and see past results.",
                (
                    "polls",
                    "vote",
                    "survey",
                    "results",
                ),
            ),
            ToolCard(
                "reports",
                "Reports",
                "tool_reports",
                "Revenue reports and guild payout summaries, with CSV export.",
                (
                    "reports",
                    "reconciliation",
                    "payouts",
                    "accounting",
                ),
            ),
            ToolCard(
                "slideshow",
                "Slideshow",
                "tool_slideshow",
                "The wall monitors: screens, slides, and what shows automatically.",
                (
                    "slideshow",
                    "lobby",
                    "screen",
                    "kiosk",
                    "display",
                ),
            ),
            ToolCard(
                "spotlight",
                "Spotlight",
                "tool_spotlight",
                "Short messages that crawl across the top of Home.",
                (
                    "spotlight",
                    "ticker",
                    "notices",
                    "banner",
                    "discord pings",
                ),
            ),
            ToolCard(
                "usage",
                "Usage",
                "tool_usage",
                "Which pages each role opens, the least used pages, and the activity log counted by week.",
                (
                    "usage",
                    "page views",
                    "analytics",
                    "traffic",
                ),
            ),
            ToolCard(
                "violations",
                "Violation Register",
                "tool_violations",
                "Every fine a member was sent, and what became of it.",
                (
                    "fines",
                    "violations",
                    "penalties",
                    "fine register",
                ),
            ),
        ),
    ),
    (
        "webmaster",
        (
            ToolCard(
                "activity",
                "Activity Log",
                "tool_webmaster",
                "The site-wide feed of what's happening across the makerspace.",
                (
                    "activity",
                    "audit log",
                    "email log",
                    "history",
                ),
            ),
            ToolCard(
                "automations",
                "Automations",
                "tool_webmaster",
                "Every scheduled job: pause it, run it now and look back at what it did.",
                (
                    "automations",
                    "cron",
                    "jobs",
                    "scheduled tasks",
                ),
            ),
            ToolCard(
                "cms",
                "CMS",
                "tool_webmaster",
                "The legacy CMS sync, instructor discount codes and how classes match their instructors.",
                (
                    "cms",
                    "website",
                    "public pages",
                    "content",
                ),
            ),
            ToolCard(
                "features",
                "Features",
                "tool_webmaster",
                "What shows in the sidebar, and the site wide switches such as class registration and late fees.",
                (
                    "features",
                    "switches",
                    "toggles",
                    "flags",
                ),
            ),
            ToolCard(
                "feedback",
                "Feedback Inbox",
                "tool_webmaster",
                "Bug reports and feature requests members sent. Set where each stands and the sender is told.",
                (
                    "feedback",
                    "bug reports",
                    "requests",
                    "inbox",
                ),
            ),
            ToolCard(
                "guilds",
                "Guilds",
                "tool_webmaster",
                "Every guild in one list: whether members can see it, and its New Guild badge.",
                (
                    "guilds",
                    "new guild",
                    "guild leads",
                ),
                "admin.guilds-card",
            ),
            ToolCard(
                "leadership",
                "Leadership Directory",
                "tool_webmaster",
                "The Leadership Directory's tabs, who is on each, in what order, and the words around them.",
                (
                    "leadership",
                    "directory",
                    "council",
                    "officers",
                ),
            ),
            ToolCard(
                "locations",
                "Locations",
                "tool_webmaster",
                "The areas of the building that classes, events, orientations and equipment use.",
                (
                    "locations",
                    "rooms",
                    "areas",
                    "places",
                ),
            ),
            ToolCard(
                "member_agreement",
                "Member Agreement",
                "tool_webmaster",
                "Whether members must accept the agreement before using the portal, its link and its edition.",
                (
                    "agreement",
                    "waiver",
                    "terms",
                    "rules",
                ),
            ),
            ToolCard(
                "notifications",
                "Notification Settings",
                "tool_webmaster",
                "Configure which events notify members, and how.",
                (
                    "notifications",
                    "email templates",
                    "notices",
                    "alerts",
                ),
            ),
            ToolCard(
                "push_test",
                "Push Notification Test",
                "tool_webmaster",
                "Check a member's push devices and send them a test notification.",
                (
                    "push",
                    "test notification",
                    "phone",
                    "app",
                ),
            ),
            ToolCard(
                "site_settings",
                "Site Settings",
                "tool_webmaster",
                "The site's brand, sign in and registration, Calendar feeds, emails and the Discord connection.",
                (
                    "site settings",
                    "branding",
                    "discord",
                    "configuration",
                ),
            ),
        ),
    ),
    (
        "guild",
        (
            ToolCard(
                "guild_cubbies",
                "Cubbies",
                "tool_guild_cubbies",
                "Build the shelves and set the price for the guild's rental cubbies.",
                (
                    "cubby",
                    "shelves",
                    "storage",
                    "rent",
                ),
            ),
            ToolCard(
                "announcements",
                "Email Members",
                "tool_announcements",
                "Email a class, a guild or everyone, post it to Discord and send an app notification.",
                (
                    "email",
                    "newsletter",
                    "announcement",
                    "message members",
                ),
            ),
            ToolCard(
                "guild_events",
                "Events",
                "tool_guild",
                "Add and edit the guild's events on the calendar.",
                (
                    "events",
                    "guild events",
                    "calendar",
                ),
            ),
            ToolCard(
                "guild_settings",
                "Guild Settings",
                "tool_guild",
                "The guild page, meetings, studio hours, staff and the welcome email.",
                (
                    "guild settings",
                    "edit guild",
                    "about",
                    "photos",
                ),
            ),
            ToolCard(
                "mailing_lists",
                "Mailing Lists",
                "tool_mailing_lists",
                "Who your guild's emails reach: its members, plus the addresses you add or import.",
                (
                    "mailing list",
                    "followers",
                    "subscribers",
                ),
            ),
            ToolCard(
                "orientation_bookings",
                "Orientation Bookings",
                "tool_orientation_bookings",
                "Every booking for the orientations you run, with CSV export.",
                (
                    "orientations",
                    "bookings",
                    "training",
                ),
            ),
            ToolCard(
                "guild_orientations",
                "Orientations",
                "tool_guild",
                "The guild's orientations, who runs them and their hours.",
                (
                    "orientations",
                    "training",
                    "schedule",
                    "price",
                ),
            ),
            ToolCard(
                "guild_payments",
                "Payments",
                "tool_guild",
                "What members paid the guilds you run: classes, orientations, reservations, cubbies and products.",
                (
                    "payments",
                    "money",
                    "charges",
                    "refunds",
                ),
                "billing.payments-card",
            ),
            ToolCard(
                "registrations",
                "Registrations",
                "tool_registrations",
                "Who signed up for your guild's classes, with a date range and CSV export.",
                (
                    "registrations",
                    "sign ups",
                    "students",
                    "roster",
                ),
            ),
            ToolCard(
                "guild_reports",
                "Reports",
                "tool_guild",
                "Your guild's share of what it collected, with CSV and PDF export.",
                (
                    "reports",
                    "earnings",
                    "share",
                    "money",
                ),
            ),
            ToolCard(
                "guild_reservations",
                "Reservations",
                "tool_guild",
                "The guild's reservable equipment and its Reservations tab on the guild page.",
                (
                    "reservations",
                    "equipment",
                    "machines",
                    "booking rules",
                ),
            ),
        ),
    ),
    (
        "classes",
        (
            ToolCard(
                "classes_announcements",
                "Email Members",
                "tool_teaching",
                "Email a class, a guild or everyone, post it to Discord and send an app notification.",
                (
                    "email",
                    "students",
                    "message",
                    "past students",
                ),
            ),
            ToolCard(
                "my_classes",
                "My Classes",
                "tool_teaching_portal",
                "Every class you teach, from draft to past, with its schedule and status.",
                (
                    "my classes",
                    "teaching",
                    "classes",
                    "draft",
                ),
            ),
            ToolCard(
                "teach_payments",
                "Payments",
                "tool_teaching_payments",
                "What students paid for the classes you teach, with CSV export.",
                (
                    "payments",
                    "money",
                    "charges",
                ),
                "billing.payments-card",
            ),
            ToolCard(
                "teach_registrations",
                "Registrations",
                "tool_teaching_portal",
                "Everyone signed up for the classes you teach, grouped by class.",
                (
                    "registrations",
                    "sign ups",
                    "students",
                    "roster",
                ),
            ),
            ToolCard(
                "teach_reports",
                "Reports",
                "tool_teaching_payments",
                "Your share of what your classes collected, with CSV and PDF export.",
                (
                    "reports",
                    "earnings",
                    "money",
                    "payout",
                ),
            ),
        ),
    ),
)


def admin_tool_sections(flags: dict[str, bool]) -> dict[str, list[ToolCard]]:
    """Each Admin Tools section's cards the viewer may open, alphabetically by title, ignoring case (#1286).

    A section with no card left is an empty list, which the template reads as not rendering it.

    Args:
        flags: every card's ``tool_*`` visibility flag, as the view hands them to the template.

    Returns:
        Each section key from :data:`ADMIN_TOOL_SECTIONS` mapped to its shown cards in title order.

    Raises:
        KeyError: a card names a flag the view did not compute.
    """
    return {
        key: sorted((card for card in cards if flags[card.flag]), key=lambda card: card.title.casefold())
        for key, cards in ADMIN_TOOL_SECTIONS
    }


def _guild_cubby_counts(guild: Guild) -> dict[str, int]:
    """Open and out of service cubbies for the Guild Tools Cubbies card (#977), in one query."""
    from membership.models import Cubby

    counts = (
        Cubby.objects.active()
        .filter(unit__guild=guild)
        .aggregate(total=Count("pk"), out=Count("pk", filter=Q(out_of_service=True)))
    )
    return {"open": counts["total"] - counts["out"], "out": counts["out"], "total": counts["total"]}


class ToolsPage(NamedTuple):
    """Who the tools page is for and which cards it shows them (#921, #1291).

    The page and top bar search (#1477) both read it, so a search result lists a card exactly
    when the page would show it.
    """

    title: str
    guild_tools: GuildToolsGuilds | None
    flags: dict[str, bool]
    is_admin: bool

    @property
    def sections(self) -> dict[str, list[ToolCard]]:
        """Each section's shown cards, as :func:`admin_tool_sections` orders them."""
        return admin_tool_sections(self.flags)

    def section_name(self, section: str) -> str:
        """What a section is headed on the page: Admin, Webmaster, Classes, or the guild's own name."""
        if section == "guild":
            assert self.guild_tools is not None and self.guild_tools.selected is not None
            return self.guild_tools.selected.name
        return TOOL_SECTION_NAMES[section]


#: The headings ``hub/admin_tools.html`` gives each section but the guild's, which carries the guild's name.
TOOL_SECTION_NAMES = {"admin": "Admin", "webmaster": "Webmaster", "classes": "Classes"}


def tools_page(request: HttpRequest) -> ToolsPage | None:
    """The tools page for this request, or ``None`` when it has nothing to show the viewer.

    Open to whoever :func:`_tools_page_title` names it for (admin, lead or staff, instructor, Billing
    or Calendar Administrator); each card's flag says who can use it.
    """
    from classes.models import ClassOffering
    from hub.guild_tools import GUILD_TOOLS_TITLE, GuildToolsGuilds
    from hub.view_as import has_billing_admin_access, has_events_admin_access

    member = _get_member(request)
    tools_page_title = _tools_page_title(request, member)
    if tools_page_title is None:
        return None
    is_admin = _viewing_as_admin(request)
    guild_tools = GuildToolsGuilds.for_request(request) if tools_page_title == GUILD_TOOLS_TITLE else None
    # The billing and Manage Events cards use the has_*_admin_access twins (has_actual-based)
    # rather than is_admin (view-as-aware) like the other tool_* flags, so a non-admin capability
    # holder keeps them whatever they preview. Do not "fix" this to is_admin. An actual admin
    # previewing below admin reaches this page only as Guild Tools (#921), and sees it as the
    # lead they preview would, so their own admin standing must not add these cards.
    view_as = getattr(request, "view_as", None)
    previewing_admin = view_as is not None and view_as.actual_is_admin and not is_admin
    tool_payments = has_billing_admin_access(request) and not previewing_admin
    # Reports opens Reconciliation for a holder of Financials (#1892) and an admin's own share without it, so a
    # Billing Administrator who is neither gets no Reports tile here (#1294). One who leads, staffs or teaches still
    # has the scoped Reports tile in that section.
    tool_reports = is_admin or (not previewing_admin and financials.is_holder(request.user))
    tool_manage_events = has_events_admin_access(request) and not previewing_admin
    selected = guild_tools.selected if guild_tools is not None else None
    tool_guild = selected is not None
    flags = {
        # Admin (#1291): admins, plus the capability holders' own cards above.
        "tool_manage_classes": is_admin,
        # Guild cubbies (#977): admins open the manager here, with its guild picker.
        "tool_cubbies": is_admin,
        "tool_manage_events": tool_manage_events,
        "tool_growth": is_admin,
        # Admins reach the HQ here as well as from the sidebar, which shows it to them once an HQ exists.
        "tool_holiday_bizarre": is_admin,
        "tool_manage_members": is_admin,
        "tool_memberships": is_admin,
        # Guild Tools shows the same page as Orientation Bookings in the guild section instead.
        "tool_orientations": is_admin,
        "tool_payments": tool_payments,
        "tool_polls": is_admin,
        "tool_reports": tool_reports,
        "tool_slideshow": is_admin,
        "tool_spotlight": is_admin,
        "tool_usage": is_admin,
        "tool_checkout": is_admin,
        # The Guild Executor opens it too (#1676), so the page's own gate says who.
        "tool_violations": fines.can_see_register(request),
        # Webmaster (#1291, Felix): only an admin holding the Webmaster capability sees these twelve tiles. Each page
        # behind them keeps its own gate, so another admin still opens them by URL; this is the tiles alone.
        "tool_webmaster": is_admin
        and member is not None
        and member.has_admin_capability(AdminCapability.Capability.WEBMASTER),
        # The guild section (#921): one guild the viewer leads or staffs, never for an admin.
        "tool_guild": tool_guild,
        # Cubbies (#1015): only for a guild whose cubbies the viewer runs, its lead or staff.
        "tool_guild_cubbies": selected is not None and can_manage_cubbies(request, selected),
        "tool_announcements": tool_guild and _can_compose(request, member),
        "tool_mailing_lists": tool_guild,
        "tool_orientation_bookings": tool_guild,
        "tool_registrations": guild_tools is not None
        and ClassOffering.objects.filter(category__guild__in=guild_tools.guilds).exists(),
        # Classes (#1291): Email Members for whoever teaches, by the test _can_compose uses; an admin who teaches too.
        "tool_teaching": member is not None
        and (member.is_instructor or _compose_editable_classes(request, member).exists()),
        # My Classes and Registrations open the teaching portal, so they follow its gate (teaching_member_required):
        # an ACTIVE member granted teaching. A revoked instructor keeps a profile slug but not these tiles.
        "tool_teaching_portal": member is not None
        and member.status == Member.Status.ACTIVE
        and member.can_create_classes,
        # Payments and Reports for the classes they teach (#1294): the billing scope's own test, an instructors row on
        # any class. Not for an admin, whose Admin section already opens both unscoped.
        "tool_teaching_payments": not is_admin and _teaching_member(member) is not None,
    }
    return ToolsPage(tools_page_title, guild_tools, flags, is_admin)


@login_required
def hub_admin_tools(request: HttpRequest) -> HttpResponse:
    """The tools page: Admin Tools for an admin, Guild Tools for anyone else who runs a guild (#921).

    Its cards sit in four sections (#1291, :data:`ADMIN_TOOL_SECTIONS`): Admin, Webmaster (an admin
    holding the Webmaster capability), one guild the viewer runs (``?guild=<pk>`` picks it,
    :class:`GuildToolsGuilds`) and Classes; a viewer sees every section they qualify for. Open to
    whoever :func:`_tools_page_title` names it for (admin, lead or staff, instructor, Billing or
    Calendar Administrator); each card shows only to whoever can use it, and a section with no card
    it may open is not rendered. View as aware for actual admins: an admin previewing as a plain
    member is bounced home, and others with no tool are too.

    The guild section's Orientation Bookings (the Orientations page's Bookings tab, scoped to what
    the viewer runs, with its CSV export) and Registrations (while a guild they run has a class)
    are already scoped, so nothing site wide is offered that the viewer could not open before.
    """
    page = tools_page(request)
    if page is None:
        return redirect("hub_home")
    flags, guild_tools, is_admin = page.flags, page.guild_tools, page.is_admin
    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/admin_tools.html",
        {
            **ctx,
            **flags,
            "tool_sections": page.sections,
            "tools_page_title": page.title,
            **page_setups(request, AdminCapability.ADMIN_ROLE),
            "guild_tools": guild_tools,
            "guild_cubby_counts": _guild_cubby_counts(guild_tools.selected)
            if flags["tool_guild_cubbies"] and guild_tools and guild_tools.selected
            else None,
            "feedback_received_count": FeedbackRequest.objects.received().count() if flags["tool_webmaster"] else 0,
            "spotlight_waiting_count": QueuedDiscordMessage.objects.waiting().count() if is_admin else 0,
        },
    )


@login_required
@require_POST
def hub_compose_save_draft(request: HttpRequest) -> HttpResponse:
    """HTMX Save draft: upsert the draft and stay in the composer.

    Two audience checks, both needed: the **posted** audience must be one the request may address
    (403), and a posted ``draft_pk`` must name a draft whose **stored** audience it may handle
    (:func:`_handled_draft`). Without the second, a lead could post an admin's site draft pk with
    their own guild as the audience and take the row over.

    Valid: 200 carrying only the out-of-band ``#compose-draft-pk`` input (so the next save updates
    the same row), an ``HX-Replace-Url`` of the draft's resume URL (a reload, or Back after leaving,
    reopens the draft instead of a blank composer) and a success toast. Invalid: 204 with the
    first error as an error toast, no row. A draft that can no longer be saved (sent, queued,
    deleted, or not the requester's to handle): 404 with an error toast in ``HX-Trigger`` (htmx
    swaps no 4xx but reads the header), and no new row. The checks and the save are
    :func:`_compose_save_posted`, shared with a test that carries a new image.
    """
    raw_pk = request.POST.get("draft_pk") or ""
    was_scheduled = (
        raw_pk.isascii() and raw_pk.isdigit() and AnnouncementDraft.objects.scheduled().filter(pk=int(raw_pk)).exists()
    )
    saved = _compose_save_posted(request)
    if isinstance(saved, HttpResponse):
        return saved
    # Saving takes a scheduled email back to a draft (#1724), so the toast says it is not scheduled.
    if was_scheduled or (request.POST.get("when") == "schedule" and saved.audience == AnnouncementDraft.Audience.CLASS):
        return _compose_saved_response(
            request, saved, "Draft saved. It is not scheduled until you press Schedule email."
        )
    return _compose_saved_response(request, saved, "Draft saved.")


@login_required
@require_POST
def hub_compose_send(request: HttpRequest) -> HttpResponse:
    """Full-page POST: re-check the audience server-side, persist the draft, send, then redirect.

    A site-wide send is queued rather than sent here (:meth:`AnnouncementDraft.queue_send`):
    reaching every active member outlives a web worker, so ``send_queued_announcements`` sends it
    within 15 minutes. Guild and class sends are small and still go out in the request. A results
    announcement only goes to everyone: a POST retargeting it is a form error, and nothing is
    saved. A send or queue the model refuses (already sent, results already out or already
    sending) becomes a message and a redirect, never a 500 (:func:`_compose_send_refused`).

    The posted audience is checked (403), and a posted ``draft_pk`` must name a draft whose stored
    audience the request may handle (:func:`_handled_draft`); one that is gone, sent, queued or
    someone else's audience lands on the Announcements page with a message, and nothing is saved.
    A send lands on the Sent tab with the existing message; saving names the sender, so the
    email's From line and the send actor are whoever pressed Send.

    A fresh compose (no ``draft_pk``) that repeats a send this sender made within the last minute,
    same audience target, body and recipients (:meth:`AnnouncementDraft.recent_twin_of`), is that
    send's repeat: a second tap that beat the modal's lock, a retry, a browser resubmit. Nothing is
    saved; the row takes the send branch and refuses itself (already sent, still sending in the
    first request, or a queued site send that :meth:`AnnouncementDraft.queue_send` leaves as it
    is), so the repeat lands on the Sent tab with the existing message and no second announcement
    goes out (#1038). A ``draft_pk`` whose send is running right now
    (:attr:`AnnouncementDraft.sending_in_request`) is refused the same way before anything is
    saved, because saving it over would clear the in-flight mark.
    """
    from hub.forms import AnnouncementComposeForm
    from membership.models import ANNOUNCEMENT_ALREADY_SENT, AlreadySentError

    raw = request.POST.get("audience") or ""
    refusal = _compose_audience_refusal(request, raw)
    if refusal is not None:
        return _compose_send_audience_refused(request, refusal)
    draft_pk = request.POST.get("draft_pk") or ""
    instance = None
    if draft_pk:
        instance = _handled_draft(request, draft_pk)
        if instance is None:
            messages.error(request, _DRAFT_GONE_MESSAGE)
            return redirect("hub_announcements")
        if instance.sending_in_request:
            # The same draft posted again while its send runs in another request: saving it over
            # would wipe the in-flight mark and send it twice, so it is refused before any save.
            return _compose_send_refused(request, instance, AlreadySentError(ANNOUNCEMENT_ALREADY_SENT))
    results_lock = _results_compose_lock(instance)
    is_poll = _posts_poll(request)
    form = AnnouncementComposeForm(
        request.POST,
        request.FILES,
        require_body=not is_poll,
        results_announcement=results_lock is not None,
        draft=instance,
        **_compose_form_kwargs(request),
    )
    poll_form, questions, poll = _validated_poll(request, instance)
    if not (form.is_valid() & (poll is not None or not is_poll)):
        locked, locked_label, heading, lead = results_lock or _compose_lock(raw, bool(request.POST.get("lock")))
        return _render_compose(
            request,
            form=form,
            draft=instance,
            locked=locked,
            locked_label=locked_label,
            compose_heading=heading,
            compose_lead=lead,
            poll_forms=(poll_form, questions),
        )
    sender = cast(User, request.user)
    draft = None if instance is not None else AnnouncementDraft.recent_twin_of(form, sender, poll=poll)
    if draft is None:
        draft = AnnouncementDraft.save_from_form(form, sender, instance=instance, poll=poll)
    if draft.kind == AnnouncementDraft.Kind.POLL:
        return _send_poll_draft(request, draft)
    send_at = form.cleaned_data["send_at"]
    if send_at is not None:
        return _schedule_email_draft(request, draft, send_at)
    return _send_email_draft(request, draft)


#: What Save draft or Delete says about an email whose send is running right now (#1724).
_EMAIL_SENDING_MESSAGE = "This email is sending right now, so it can no longer be changed or deleted."


def _schedule_email_draft(request: HttpRequest, draft: AnnouncementDraft, send_at: datetime) -> HttpResponse:
    """Schedule a saved class email for ``send_at`` and land on the Scheduled tab (#1724).

    A refusal (already sent, a time too soon, nothing to send) is a message and a redirect, as a
    refused send is (:func:`_compose_send_refused`).
    """
    from django.core.exceptions import ValidationError

    from membership.models import AlreadySentError

    try:
        draft.schedule(send_at)
    except (AlreadySentError, ValidationError) as exc:
        return _compose_send_refused(request, draft, exc)
    messages.success(request, f"Email scheduled for {_pacific_label(send_at)} Pacific.")
    return redirect(f"{reverse('hub_announcements')}?tab=scheduled")


def _pacific_label(moment: datetime) -> str:
    """``moment`` as the composer and the Scheduled tab say it, in the site's Pacific time: "Tue, Dec 16 at 9:00 AM"."""
    return date_format(dj_timezone.localtime(moment), "D, M j \\a\\t g:i A")


# What a refused Send keeps when it re-renders (#415): only what does not depend on the audience.
# The audience, its recipient rows, the added people, the waitlist and never-logged-in switches,
# the Discord channel and the lock all name or reach the refused target, so binding them would
# render that target's roster and addresses and let a second Send carry them to a new audience.
_REFUSED_SEND_KEEPS = (
    "subject",
    "body",
    "featured_class",
    "push_message",
    "push_enabled",
    "send_email",
    "discord_enabled",
    "mark_as_urgent",
    "show_sender",
    "mention",
    "discord_post_as_me",
    "expires_at",
    "remove_image",
    "kind",
    "draft_pk",
)


def _compose_send_refused_page(request: HttpRequest) -> HttpResponse:
    """A refused Send from someone who can no longer compose at all: their words, read only, and nothing else (#415).

    A lead of one guild who loses the role while the composer is open can no longer reach any
    composer, so this page is where the announcement survives: the refusal, then the posted
    subject (or poll title) and message as plain text to copy. It carries no form, no audience,
    no recipients and no directory; the message is flattened to text and the template escapes it.
    """
    from core.html_sanitize import rich_html_to_lines, sanitize_rich_html

    subject = request.POST.get("subject") or request.POST.get("poll-title") or ""
    message = rich_html_to_lines(sanitize_rich_html(request.POST.get("body") or ""))
    return render(
        request,
        "hub/announcement_refused.html",
        {
            **_get_hub_context(request),
            "refusal": _compose_refusal_message(request),
            "subject": subject,
            "message": message,
        },
        status=403,
    )


def _compose_send_audience_refused(request: HttpRequest, refusal: str) -> HttpResponse:
    """Send refused at the audience gate (#415): the message survives, the refused audience does not.

    Rights can change while the composer sits open (a lead loses the role, a class is reassigned,
    an admin flips Viewing as in another tab). Someone who can no longer compose at all gets the
    composer's own refusal on a read only page holding their words (:func:`_compose_send_refused_page`),
    never a composer.
    Anyone else gets the composer again, status 403 and nothing saved, bound to a copy of the post
    holding only :data:`_REFUSED_SEND_KEEPS`, the poll's fields and the uploaded files: the
    audience comes back blank with the reason on it, so nothing of the refused target (its
    roster, its mailing list, its name when hidden) is rendered or carried into the next Send.
    A posted ``draft_pk`` is kept only while the draft's stored audience is still theirs.

    Args:
        request: The refused Send POST.
        refusal: :func:`_compose_audience_refusal`'s sentence for the posted audience.

    Returns:
        The read only refusal page or the composer page, both with status 403.
    """
    from django.forms import ChoiceField
    from django.http import QueryDict

    from hub.forms import AnnouncementComposeForm

    if not _can_enter_compose(request, _get_member(request), None):
        return _compose_send_refused_page(request)
    kept = QueryDict(mutable=True)
    for key in request.POST:
        if key in _REFUSED_SEND_KEEPS or key.startswith(("poll-", "question-")):
            kept.setlist(key, request.POST.getlist(key))
    kept["audience"] = ""
    draft_pk = kept.get("draft_pk") or ""
    instance = _handled_draft(request, draft_pk) if draft_pk else None
    if instance is None:
        kept.pop("draft_pk", None)
    results_lock = _results_compose_lock(instance)
    form = AnnouncementComposeForm(
        kept,
        request.FILES,
        require_body=not _posts_poll(request),
        results_announcement=results_lock is not None,
        draft=instance,
        # It adds a requested target only when the request may address it, so the refused one never joins.
        **_compose_form_kwargs(request),
    )
    # A blank first option, so the picker shows no audience rather than the browser's first one
    # with no roster behind it: choosing one fires the count refresh, which loads its roster.
    audience_field = cast(ChoiceField, form.fields["audience"])
    audience_field.choices = [
        ("", "Choose who this email is for"),
        *cast(list[tuple[str, str]], audience_field.choices),
    ]
    # Bind and clean so the kept text re-renders; the blank audience's own error gives way to the reason.
    form.is_valid()
    form.errors["audience"] = form.error_class([refusal])
    messages.error(request, f"{refusal} Nothing was sent, and your message is still here.")
    # Never _compose_lock with the refused target: its banner would name it.
    locked, locked_label, heading, lead = results_lock or (False, "", "", "")
    response = _render_compose(
        request,
        form=form,
        draft=instance,
        locked=locked,
        locked_label=locked_label,
        compose_heading=heading,
        compose_lead=lead,
        poll_forms=_compose_poll_forms(request, instance),
    )
    response.status_code = 403
    return response


def _send_email_draft(request: HttpRequest, draft: AnnouncementDraft) -> HttpResponse:
    """Send a saved email row: a site send is queued, any other goes out in the request."""
    from django.core.exceptions import ValidationError

    from membership.models import AlreadySentError, ResultsAlreadySentError

    refusals = (AlreadySentError, ResultsAlreadySentError, ValidationError)
    if draft.audience == AnnouncementDraft.Audience.SITE:
        try:
            draft.queue_send()
        except refusals as exc:
            return _compose_send_refused(request, draft, exc)
        messages.success(
            request,
            "Your email is sending in the background. "
            f"It reaches {draft.recipient_count()} recipient(s) within 15 minutes.",
        )
        return redirect(_announcements_sent_url())
    try:
        emailed, total = draft.send_in_request()
    except refusals as exc:
        return _compose_send_refused(request, draft, exc)
    sent_note = (
        "Posted to the guild page. Nobody was notified."
        if draft.posts_to_guild_page_only
        else f"Email sent to {total} recipient(s)."
    )
    messages.success(request, sent_note)
    return redirect(_announcements_sent_url())


def _send_poll_draft(request: HttpRequest, draft: AnnouncementDraft) -> HttpResponse:
    """Send a saved poll row (#1142): it opens now, and a site wide poll's emails go from the queue.

    The repeat-send guards run first, as for an email: the caller already folded a repeated fresh
    compose into the row it repeats (:meth:`AnnouncementDraft.recent_twin_of`), and here
    :meth:`AnnouncementDraft.queue_send` (site) or :meth:`AnnouncementDraft.send_in_request` refuses a
    row already sent or sending before anything opens. A site poll opens at Send, so members can
    answer while the queue emails them; ``open`` keeps the first window when the job reaches it.
    Either way the sender lands on the poll's own page with its results (#1764 AC5).
    """
    from django.core.exceptions import ValidationError
    from django.utils import timezone

    from membership.models import AlreadySentError, ResultsAlreadySentError

    refusals = (AlreadySentError, ResultsAlreadySentError, ValidationError)
    if draft.audience == AnnouncementDraft.Audience.SITE:
        try:
            draft.queue_send()
        except refusals as exc:
            return _compose_send_refused(request, draft, exc)
        draft.poll.open(timezone.now())
        reached = draft.poll.recipients.count()
        note = f"Your poll is open for {reached} recipient(s)."
        if draft.send_email:
            note += " Its email reaches them within 15 minutes."
        messages.success(request, note)
        return redirect(draft.poll.answer_path)
    try:
        emailed, total = draft.send_in_request()
    except refusals as exc:
        return _compose_send_refused(request, draft, exc)
    messages.success(request, f"Your poll is open for {total} recipient(s). {emailed} emailed.")
    return redirect(draft.poll.answer_path)


@login_required
@require_POST
def hub_compose_delete_draft(request: HttpRequest, draft_pk: int) -> HttpResponse:
    """Full-page POST (the overview's confirm modal): delete a draft, back to the Drafts tab.

    The pk is looked up among the resumable drafts this request may handle (:func:`_handled_draft`);
    a sent, queued, foreign-audience or missing row is a 404 and nothing is deleted. Deleting a
    draft deletes only that row: a results draft's snapshot keeps its numbers and its "made"
    stamp, so the job does not make it again. The toast crosses the boosted redirect through
    ``ToastFlashMiddleware``.

    Someone who could open the page only because of this draft (an instructor who reaches the
    composer through a class page's locked link) can no longer open it once it is gone, so they
    land on their home page with just the toast, not on the page's refusal.
    """
    draft = _handled_draft(request, draft_pk)
    if draft is None:
        raise Http404("No such draft.")
    if draft.sending_in_request:
        # A scheduled email at its time (#1724), or a send running in another request: it is going out.
        messages.error(request, _EMAIL_SENDING_MESSAGE)
        return redirect(_announcements_sent_url())
    scheduled = draft.send_at is not None
    draft.delete()
    messages.success(request, "Scheduled email deleted. It will not be sent." if scheduled else "Draft deleted.")
    # The class Registrations tab lists its scheduled emails too (#1724) and posts its own page as ``next``.
    next_url = request.POST.get("next") or ""
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(next_url)
    if not _can_open_announcements(request, _get_member(request)):
        return redirect("hub_home")
    return redirect(f"{reverse('hub_announcements')}?tab=scheduled" if scheduled else reverse("hub_announcements"))


@login_required
def announcements_overview(request: HttpRequest) -> HttpResponse:
    """The Email Members page: every draft and every sent email this request may see, and the
    guilds whose mailing lists it may manage.

    Three tabs by query string, ``?tab=drafts`` (the default, and the reading of any other value),
    ``?tab=scheduled`` (class emails waiting for their time, soonest first, #1724), ``?tab=sent`` and
    ``?tab=mailing-lists`` (#920), server rendered so links, Back and pagination
    work. Mailing Lists shows when :func:`membership.permissions.manageable_guilds` is not empty,
    and each row opens that guild's Your Mailing List card in Guild Settings. Someone who has a
    mailing list but may not see Drafts or Sent gets that tab alone. Rows come from
    :func:`_announcement_rows` (admins see every row; leads, staff and instructors see their
    audiences'). Drafts sort by last edit; Sent by when it went out or was queued
    (``Coalesce(sent_at, send_requested_at)``), so a queued row heads the list. The Sent tab reads
    reach and emails sent for its page in one ledger query each (``reach_for``, ``emails_for``), and
    a sending row's progress (:meth:`AnnouncementDraft.send_progress`).

    Whoever may neither compose nor see a row is refused the way the composer refuses, view-as
    aware: a message and Home.
    """
    from django.db.models.functions import Coalesce

    from classes.table import prepare_table

    member = _get_member(request)
    can_open = _can_open_announcements(request, member)
    guilds = list(manageable_guilds(request))
    asked = request.GET.get("tab")
    # The instructor's lists (#1294) are read only for the tab that shows them; every tab counts them.
    student_lists = StudentMailingLists.for_request(request, member, full=asked == "mailing-lists" or not can_open)
    if not can_open and not guilds and student_lists is None:
        messages.error(request, _compose_refusal_message(request))
        return redirect("hub_home")
    rows = _announcement_rows(request, member)
    lists_count = len(guilds) + (student_lists.count if student_lists is not None else 0)
    if lists_count and (asked == "mailing-lists" or not can_open):
        return render(
            request,
            "hub/announcements.html",
            {
                **_get_hub_context(request),
                "tab": "mailing-lists",
                "can_open": can_open,
                "mailing_lists": [(guild, _mailing_list_url(guild)) for guild in guilds],
                "student_lists": student_lists,
                "mailing_lists_count": lists_count,
                "drafts_count": rows.drafts().count() if can_open else 0,
                "scheduled_count": rows.scheduled().count() if can_open else 0,
                "sent_count": rows.sent_or_sending().count() if can_open else 0,
                "polls_count": _sent_polls(rows).count() if can_open else 0,
            },
        )
    if asked == "polls":
        return _polls_tab(request, rows, guilds, lists_count)
    tab = asked if asked in ("sent", "scheduled") else "drafts"
    rows = rows.select_related("guild", "class_offering", "author__member", "funding_snapshot")
    drafts = rows.drafts()
    scheduled = rows.scheduled()
    sent = rows.sent_or_sending().annotate(activity_at=Coalesce("sent_at", "send_requested_at"))
    sort_key = {"sent": "activity_at", "scheduled": "send_at"}.get(tab, "updated_at")
    table = prepare_table(
        request,
        {"sent": sent, "scheduled": scheduled}.get(tab, drafts),
        search_fields=[],
        default_sort=sort_key,
        # The soonest scheduled email first; the newest draft or send first.
        default_dir="asc" if tab == "scheduled" else "desc",
        per_page=25,
        sortable=frozenset({sort_key}),
    )
    page_rows = list(table["page"].object_list)
    reach = AnnouncementDraft.objects.reach_for(page_rows) if tab == "sent" else {}
    emails = AnnouncementDraft.objects.emails_for(page_rows) if tab == "sent" else {}
    return render(
        request,
        "hub/announcements.html",
        {
            **_get_hub_context(request),
            "tab": tab,
            "rows": [
                (row, reach.get(row.pk), emails.get(row.pk), row.send_progress() if tab == "sent" else None)
                for row in page_rows
            ],
            "page": table["page"],
            "base_params": table["base_params"],
            "drafts_count": drafts.count(),
            "scheduled_count": scheduled.count(),
            "sent_count": sent.count(),
            "polls_count": _sent_polls(rows).count(),
            "can_open": True,
            "mailing_lists": [(guild, _mailing_list_url(guild)) for guild in guilds],
            "mailing_lists_count": lists_count,
            # The release update composer moved here from Site Settings (#922); admins only.
            "can_send_release": _viewing_as_admin(request),
        },
    )


def _sent_polls(rows: AnnouncementDraftQuerySet) -> Any:
    """The sent polls among the Email Members rows this request may see (#1142 part 4), newest first."""
    from polls.models import EmailPoll

    return EmailPoll.objects.sent().filter(draft__in=rows).order_by("-opens_at", "-pk")


def _polls_tab(
    request: HttpRequest, rows: AnnouncementDraftQuerySet, guilds: list[Guild], lists_count: int
) -> HttpResponse:
    """Email Members' Polls tab (#1142 part 4): each sent poll this sender may see, its audience,
    how many of those it went to answered, open or closed, and View Results. One query for the
    page of polls, their counts annotated."""
    from classes.table import prepare_table

    polls = (
        _sent_polls(rows).with_counts().select_related("draft__guild", "draft__class_offering", "draft__author__member")
    )
    table = prepare_table(
        request,
        polls,
        search_fields=[],
        default_sort="opens_at",
        default_dir="desc",
        per_page=25,
        sortable=frozenset({"opens_at"}),
    )
    now = dj_timezone.now()
    page_polls = list(table["page"].object_list)
    return render(
        request,
        "hub/announcements.html",
        {
            **_get_hub_context(request),
            "tab": "polls",
            "poll_rows": [(poll, poll.is_open(now)) for poll in page_polls],
            "page": table["page"],
            "base_params": table["base_params"],
            "drafts_count": rows.drafts().count(),
            "scheduled_count": rows.scheduled().count(),
            "sent_count": rows.sent_or_sending().count(),
            "polls_count": table["page"].paginator.count,
            "can_open": True,
            "mailing_lists": [(guild, _mailing_list_url(guild)) for guild in guilds],
            "mailing_lists_count": lists_count,
            "can_send_release": _viewing_as_admin(request),
        },
    )


@login_required
def manage_mailing_lists(request: HttpRequest) -> HttpResponse:
    """The old Manage Mailing Lists page, now the Mailing Lists tab of Email Members (#920)."""
    return redirect(f"{reverse('hub_announcements')}?tab=mailing-lists")


@dataclass(frozen=True)
class StudentMailingLists:
    """An instructor's lists on the Mailing Lists tab (#1294): My Past Students and each class's roster.

    Attributes:
        past_students: how many people My Past Students reaches (``classes.past_students.past_students``:
            every confirmed registrant of every class they teach, once each, less opt outs); None when
            only counted.
        classes: each class they teach with anyone confirmed on it and that they may email, newest
            first, with how many are confirmed (what the class audience reaches without the waitlist);
            empty when only counted.
        count: how many lists there are: one for My Past Students plus one per class.
    """

    count: int
    past_students: int | None = None
    classes: tuple[tuple[ClassOffering, int], ...] = ()

    @classmethod
    def for_request(cls, request: HttpRequest, member: Member | None, *, full: bool) -> StudentMailingLists | None:
        """The viewer's lists, or None when they are no instructor.

        An instructor is whoever teaches a class (:func:`_teaching_member`, the composer's own test) or
        holds the instructor profile or the teaching grant (Felix: Your Students always shows for an
        instructor). With nobody registered yet the section still shows, Past Students at 0 and no class.

        The classes are the ones :func:`_can_announce_to_class` admits, asked once for a member with the
        teaching grant (every row then answers the same, as :func:`_compose_editable_classes` explains)
        and per class otherwise. ``full`` reads the roster sizes; without it only the lists are counted.
        """
        from classes.models import Registration
        from classes.past_students import past_students

        teacher = _teaching_member(member)
        if teacher is None and member is not None and (member.is_instructor or member.can_create_classes):
            teacher = member
        if teacher is None:
            return None
        taught = list(
            ClassOffering.objects.for_instructor(teacher)
            .annotate(confirmed=Count("registrations", filter=Q(registrations__status=Registration.Status.CONFIRMED)))
            .filter(confirmed__gt=0)
            .select_related("category")
            .order_by("-created_at", "-pk")
        )
        if teacher.can_create_classes:
            reachable = taught if taught and _can_announce_to_class(request, taught[0]) else []
        elif not full:
            # The Drafts, Sent and Polls tabs only count the lists (#1294 review): no per class gate there.
            # Without the grant, _can_announce_to_class admits a class to an effective admin or to the lead or
            # staff of its own guild (classes.access, the guild leg); a reviewer grant never sends email.
            return cls(count=1 + _guild_reachable_count(request, teacher, taught))
        else:
            reachable = [offering for offering in taught if _can_announce_to_class(request, offering)]
        if not full:
            return cls(count=1 + len(reachable))
        students = past_students(teacher)
        return cls(
            count=1 + len(reachable),
            past_students=len(students.users) + len(students.guests),
            classes=tuple((offering, offering.confirmed) for offering in reachable),  # type: ignore[attr-defined]
        )


def _guild_reachable_count(request: HttpRequest, teacher: Member, taught: Sequence[ClassOffering]) -> int:
    """How many of ``taught`` a member without the teaching grant may email, in one query (#1294 review).

    The count :class:`StudentMailingLists` shows off the Mailing Lists tab, matching what
    :func:`_can_announce_to_class` admits there: every class for an effective admin, none in a Guest
    preview, else the classes of a guild they lead or staff.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is None or not view_as.is_member:
        return 0
    if view_as.is_admin:
        return len(taught)
    staffed = set(teacher.staffed_guilds.values_list("pk", flat=True))
    return sum(1 for offering in taught if offering.category is not None and offering.category.guild_id in staffed)


def _mailing_list_url(guild: Guild) -> str:
    """Where a guild's mailing list lives: Guild Settings, Email Members tab, at the list's card."""
    return f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=announcements#mailing-list"


@login_required
def announcement_sent(request: HttpRequest, pk: int) -> HttpResponse:
    """The read-only record of a sent (or sending) announcement: who it reached and what went out.

    The pk must be one this request may see (:func:`_announcement_rows`), else 404. A pk that is
    still a draft redirects to its resume URL, so an old link never dead ends. Reach comes from
    :meth:`AnnouncementDraft.reach`; the channel previews from :func:`_announcement_previews`, the
    same build the composer's preview uses. The page is rebuilt from the saved row, not a stored
    copy: the message, title and results chart are what went out, while a class renamed since, or
    a sender who changed their name, shows the new name. Nothing here sends, edits or deletes.
    """
    one = AnnouncementDraft.objects.filter(pk=pk).select_related(
        "guild", "class_offering", "author", "funding_snapshot"
    )
    row = _announcement_rows(request, _get_member(request), within=one).first()
    if row is None:
        raise Http404("No such announcement.")
    if row.is_resumable:
        return redirect("hub_compose_resume", draft_pk=row.pk)
    return render(
        request,
        "hub/announcement_sent.html",
        {
            **_get_hub_context(request),
            "row": row,
            "reach": row.reach(),
            "added_labels": row.added_labels if row.added_recipients else [],
            **_announcement_previews(row),
        },
    )


def _visible_row(request: HttpRequest, pk: int) -> AnnouncementDraft | None:
    """The announcement ``pk`` if this request may see it (:func:`_announcement_rows`), else ``None``."""
    one = AnnouncementDraft.objects.filter(pk=pk).select_related(
        "guild", "class_offering", "author", "funding_snapshot"
    )
    return _announcement_rows(request, _get_member(request), within=one).first()


def _visible_sent_row(request: HttpRequest, pk: int) -> AnnouncementDraft:
    """The sent or sending announcement ``pk`` if this request may see it, else 404."""
    row = _visible_row(request, pk)
    if row is None or row.is_resumable:
        raise Http404("No such announcement.")
    return row


@login_required
def announcement_progress(request: HttpRequest, pk: int) -> HttpResponse:
    """HTMX poll: a sending announcement's progress line, or a page refresh once it is not sending.

    While the row is sending, returns the line again (it polls itself). Once it has sent, the
    queue gave up on it (a draft again, Could not send), it was deleted, or this request may no
    longer see it, ``HX-Refresh`` reloads the page so every count and state on it is current; after
    the reload nothing polls that row. Never a 404, which htmx would keep polling.
    """
    row = _visible_row(request, pk)
    if row is None or row.state != AnnouncementDraft.DraftState.SENDING:
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return response
    return render(request, "hub/partials/_announcement_progress.html", {"row": row, "progress": row.send_progress()})


@login_required
def announcement_recipients(request: HttpRequest, pk: int) -> HttpResponse:
    """HTMX: the recipients modal for a sent or sending announcement, from the delivery ledger.

    Everyone it reached, with which channels each got, and anyone whose email failed and why
    (:meth:`AnnouncementDraft.recipient_list`). The same visibility as the record page.
    """
    row = _visible_sent_row(request, pk)
    return render(
        request,
        "hub/partials/_announcement_recipients.html",
        {"row": row, "recipient_list": row.recipient_list()},
    )


def _save_guild_email_form(
    request: HttpRequest, form: Any, *, flash: str, back: str, rerender: Callable[[Any], HttpResponse]
) -> HttpResponse:
    """Save one of the guild's email forms: JSON for the autosave, else a redirect to ``back`` or ``rerender(form)``."""
    if form.is_valid():
        form.save()
        if wants_autosave(request):
            return autosave_saved()
        messages.success(request, flash)
        return redirect(back)
    if wants_autosave(request):
        return autosave_refused(form)
    return rerender(form)


@login_required
def guild_emails_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the guild's thank-you or welcome email. Editor only.

    The thank-you email is a card on the guild's Orientations page (#672) and the welcome
    email a tab of Guild Settings, so a GET just sends the viewer to the Orientations page.
    A POST carries a ``form_id`` discriminator (the house multi-form-per-endpoint pattern).
    A valid POST saves and redirects back to the form's page; an invalid POST re-renders
    that page with the form's errors. An unknown or missing ``form_id`` on a POST is a 404
    (fail loudly).
    """
    from hub.forms import GuildThankyouEmailForm, GuildWelcomeEmailForm
    from membership.models import GuildOrientationSettings

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    if request.method != "POST":
        return redirect(_guild_orientations_url(guild))
    form_id = request.POST.get("form_id")
    settings_obj, _ = GuildOrientationSettings.objects.get_or_create(guild=guild)
    if form_id == "thankyou_email":
        return _save_guild_email_form(
            request,
            GuildThankyouEmailForm(request.POST, instance=settings_obj),
            flash="Thank-you email saved.",
            back=_guild_orientations_url(guild),
            rerender=lambda bound: _render_guild_orientations(request, guild, thankyou_email_form=bound),
        )
    if form_id == "welcome_email":

        def rerender_welcome(bound: Any) -> HttpResponse:
            ctx = _guild_edit_context(request, guild, welcome_email_form=bound)
            ctx["active_tab"] = "welcome_email"
            return render(request, "hub/guild_edit.html", ctx)

        return _save_guild_email_form(
            request,
            GuildWelcomeEmailForm(request.POST, instance=settings_obj),
            flash="Welcome email saved.",
            back=f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=welcome_email",
            rerender=rerender_welcome,
        )
    raise Http404("Unknown email form.")


@login_required
@require_POST
def guild_reservations_settings_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the Reservations tab toggle from the guild editor's Reservations tab (#502). Editor only.

    A single-boolean ModelForm on ``Guild`` — it cannot fail validation, so there is no
    error branch beyond the edit gate. Redirects back to the Reservations tab.
    """
    from hub.forms import GuildReservationsSettingsForm

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    form = GuildReservationsSettingsForm(request.POST, instance=guild)
    form.is_valid()  # single-boolean form; populates cleaned_data. save() below raises loudly if ever invalid.
    form.save()
    if wants_autosave(request):
        return autosave_saved()
    messages.success(request, "Saved.")
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=reservations")


@login_required
@require_POST
def guild_announcement_delete(request: HttpRequest, pk: int, announcement_pk: int) -> HttpResponse:
    """Delete a guild announcement. Editor only.

    The companion *create* endpoint fires the ``guild.announcement`` notification to
    the guild's members (see :meth:`membership.models.GuildAnnouncement.notify_members`).
    Deleting does not notify.
    """
    from membership.models import GuildAnnouncement

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    get_object_or_404(GuildAnnouncement, pk=announcement_pk, guild=guild).delete()
    messages.success(request, "Announcement deleted.")
    return redirect("hub_guild_edit", pk=guild.pk)


@login_required
@require_POST
def guild_faq_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the guild's FAQ rows from their own form on the FAQ tab. Editor only.

    The FAQ section is its own ``<form>`` (it can't be nested in the main edit form), so it
    persists here independently and redirects back to the same tab with a Django message.
    """
    from hub.forms import GuildFAQItemFormSet

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    formset = GuildFAQItemFormSet(request.POST, request.FILES, instance=guild, prefix="faq")
    if formset.is_valid():
        formset.save()
        if wants_autosave(request):
            return autosave_saved({"faq": formset_rows(formset)})
        messages.success(request, "FAQ saved.")
    else:
        if wants_autosave(request):
            return autosave_refused(formset)
        messages.error(request, "Couldn't save the FAQ — check the highlighted fields.")
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=content")


@login_required
@require_POST
def guild_links_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the guild's Links rows from their own form on the Links tab. Editor only."""
    from hub.forms import GuildLinkFormSet

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    formset = GuildLinkFormSet(request.POST, instance=guild, prefix="links")
    if formset.is_valid():
        formset.save()
        if wants_autosave(request):
            return autosave_saved({"links": formset_rows(formset)})
        messages.success(request, "Links saved.")
    else:
        if wants_autosave(request):
            return autosave_refused(formset)
        messages.error(request, "Couldn't save the links — check the highlighted fields.")
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=links")


@login_required
def guild_mailing_list_save(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the guild's custom mailing-list addresses from the Announcements/Emails tab. Editor only.

    A GET just sends the viewer to the tab. A POST validates the inline formset and saves,
    then redirects back to the tab; an invalid POST re-renders the full guild edit page with
    the bound formset so the row errors show inline (mirrors ``guild_emails_save``, not
    ``guild_links_save``, so the typed input is preserved), re-opening the Announcements tab.
    """
    from hub.forms import GuildMailingListFormSet

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    announcements_tab = f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=announcements"
    if request.method != "POST":
        return redirect(announcements_tab)

    formset = GuildMailingListFormSet(
        request.POST,
        instance=guild,
        prefix="mailing_list",
        queryset=guild.mailing_list_rows(),
    )
    if formset.is_valid():
        formset.save()
        if wants_autosave(request):
            return autosave_saved({"mailing_list": formset_rows(formset)})
        messages.success(request, "Mailing list saved.")
        return redirect(announcements_tab)

    if wants_autosave(request):
        return autosave_refused(formset)
    ctx = _guild_edit_context(request, guild, mailing_list_formset=formset)
    ctx["active_tab"] = "announcements"
    return render(request, "hub/guild_edit.html", ctx)


@login_required
@require_POST
def guild_mailing_list_import(request: HttpRequest, pk: int) -> HttpResponse:
    """Import custom mailing-list addresses from an uploaded CSV / text file. Editor only.

    Decodes the upload and hands it to :meth:`GuildMailingListEmail.import_from_text`, which
    parses it leniently (newlines/commas, optional 2nd column = label), skipping invalid
    tokens, addresses already on the list, and member-collisions. Flashes the outcome summary
    and returns to the Announcements tab.
    """
    from membership.models import GuildMailingListEmail

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    announcements_tab = f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=announcements"
    upload = request.FILES.get("import_file")
    if upload is None:
        messages.error(request, "Choose a CSV or text file to import.")
        return redirect(announcements_tab)

    raw_text = upload.read().decode("utf-8", errors="ignore")
    result = GuildMailingListEmail.import_from_text(guild, raw_text)
    if result.created_any:
        messages.success(request, result.summary)
    else:
        messages.error(request, result.summary)
    return redirect(announcements_tab)


# ── Space & Org Info page ────────────────────────────────────────────────────


def spaces(request: HttpRequest) -> HttpResponse:
    """Public Spaces page — the interactive map (tab 1) and the full space listings (tab 2).

    Public-read (no ``@login_required``), but occupant identity is
    doubly gated: a guest sees only occupancy *status* (a space reads "Occupied" with no
    name), while occupant names/cards render only for logged-in members AND only for
    occupants who opted in via ``Member.show_on_space_map`` (default off — see
    ``Space.visible_occupants``). Marker placement is admin-only via ``org_map_edit``.

    Both tabs render the same published :class:`~membership.models.Floorplan` set and share
    one Alpine component, so the chosen floor follows you between them. Until a floor is
    published, the legacy single-image lightbox stands in for the map and there is nothing
    to list — the page then shows only that fallback.
    """
    page = OrgInfoPage.load()
    return render(
        request,
        "hub/spaces.html",
        {
            **_get_hub_context(request),
            **_space_map_context(request),
            # Only the legacy fallback image is still read here; the prose moved to the wiki.
            "page": page,
            "can_edit": _viewing_as_admin(request),
            # ?tab=listings deep-links the second tab; anything else is the map.
            "active_tab": "listings" if request.GET.get("tab") == "listings" else "map",
        },
    )


def help_page(request: HttpRequest) -> HttpResponse:
    """Public Help landing — category grid, search, Josh's reference blocks, FAQ, resources.

    Public-read for the same reason it always was: org-wide reference content, no member
    PII. Editing is admin-only via ``help_edit``. Every category card lists its published
    guides directly (one ``Prefetch`` into ``landing_articles`` — no per-category queries);
    uncategorized published guides render in the permanent "All guides" fallback list, so
    nothing vanishes between migrate and seed. ``legacy_anchor_map`` covers the old
    ``/help/#slug`` deep links — filtered to targets that exist and are published,
    resolved to full article URLs for the inline redirect JS.
    """
    from membership.help_content import LEGACY_SLUG_MAP, UNLISTED_SLUGS

    if not SiteConfiguration.load().help_page_enabled:
        return redirect("hub_home")

    page = OrgInfoPage.load()
    org_ct = ContentType.objects.get_for_model(OrgInfoPage)
    live_targets = {
        a.slug: a
        for a in WikiArticle.objects.published()
        .filter(slug__in=set(LEGACY_SLUG_MAP.values()))
        .select_related("category")
    }
    legacy_anchor_map = {
        old: live_targets[new].get_absolute_url() for old, new in LEGACY_SLUG_MAP.items() if new in live_targets
    }
    # Guided-tours aside card (Spec C §6.5) — authenticated members only; the page
    # itself is public-read, so no @login_required here.
    from core.tours import help_card_rows

    member = getattr(request.user, "member", None) if request.user.is_authenticated else None
    tour_rows = help_card_rows(member) if member is not None else None
    return render(
        request,
        "hub/help.html",
        {
            **_get_hub_context(request),
            "page": page,
            "categories": (
                HelpCategory.objects.with_published_counts()
                .nonempty()
                .landing_ranked()
                .prefetch_related(
                    Prefetch(
                        "articles",
                        queryset=(
                            WikiArticle.objects.published()
                            .exclude(slug__in=UNLISTED_SLUGS)
                            # get_absolute_url reads article.category — join it here so
                            # the card links stay inside the single prefetch query.
                            .select_related("category")
                            .order_by("sort_order", "pk")
                        ),
                        to_attr="landing_articles",
                    )
                )
            ),
            "uncategorized": (
                WikiArticle.objects.published()
                .filter(category__isnull=True)
                .exclude(slug__in=UNLISTED_SLUGS)
                .order_by("sort_order", "pk")
            ),
            "legacy_anchor_map": legacy_anchor_map,
            "tour_rows": tour_rows,
            "faq_items": page.faq_items.all(),
            "links": page.links.all(),
            "can_edit": _viewing_as_admin(request),
            "org_ct_id": org_ct.pk,
        },
    )


def help_category(request: HttpRequest, category_slug: str) -> HttpResponse:
    """Public category browse — the published guides in one category, in ``(sort_order, pk)`` order.

    Admins additionally see the category's drafts, flagged with a Draft badge. Unlisted
    guides never appear here (their canonical URL is the only way in, by design).
    """
    from membership.help_content import UNLISTED_SLUGS

    if not SiteConfiguration.load().help_page_enabled:
        return redirect("hub_home")

    category = get_object_or_404(HelpCategory, slug=category_slug)
    articles = category.articles.filter(is_published=True).exclude(slug__in=UNLISTED_SLUGS).order_by("sort_order", "pk")
    is_admin = _viewing_as_admin(request)
    drafts = (
        category.articles.filter(is_published=False).order_by("sort_order", "pk")
        if is_admin
        else WikiArticle.objects.none()
    )
    return render(
        request,
        "hub/help_category.html",
        {
            **_get_hub_context(request),
            "category": category,
            "articles": articles,
            "drafts": drafts,
            "can_edit": is_admin,
        },
    )


def help_article(request: HttpRequest, category_slug: str, article_slug: str) -> HttpResponse:
    """Public article page — resolved by article slug alone (globally unique via the page constraint).

    Missing → 404. Unpublished → 404 unless the viewer is an admin (who sees a Draft
    banner). A stale ``category_slug`` (recategorized guide, hand-typed URL) 301s to the
    canonical URL, so old article links never break when a guide moves categories.
    Unlisted articles resolve normally here — the URL is the only way in, by design.
    """
    if not SiteConfiguration.load().help_page_enabled:
        return redirect("hub_home")

    article = WikiArticle.objects.filter(slug=article_slug).select_related("category").first()
    if article is None:
        raise Http404("No guide with that slug.")
    is_admin = _viewing_as_admin(request)
    if not article.is_published and not is_admin:
        raise Http404("No guide with that slug.")
    if category_slug != article.url_category_segment:
        return redirect(article.get_absolute_url(), permanent=True)
    siblings = (
        list(article.category.articles.filter(is_published=True).order_by("sort_order", "pk"))
        if article.category
        else []
    )
    return render(
        request,
        "hub/help_article.html",
        {
            **_get_hub_context(request),
            "article": article,
            "toc": article.toc(),
            "related": article.related_for_display(),
            "previous_article": article.previous_in_category(),
            "next_article": article.next_in_category(),
            "siblings": siblings,
            "has_other_siblings": any(s.pk != article.pk for s in siblings),
            "can_edit": is_admin,
        },
    )


def help_search(request: HttpRequest) -> HttpResponse:
    """Public help search — plain GET ``?q=``, per-term AND across title/body/category name.

    The view builds ``(article, snippet)`` pairs via ``search_snippet``; empty ``q``
    renders the prompt state with the category list as suggestions.
    """
    if not SiteConfiguration.load().help_page_enabled:
        return redirect("hub_home")

    q = request.GET.get("q", "").strip()
    results = [(article, article.search_snippet(q)) for article in WikiArticle.objects.search(q)]
    return render(
        request,
        "hub/help_search.html",
        {
            **_get_hub_context(request),
            "q": q,
            "results": results,
            "categories": HelpCategory.objects.with_published_counts().nonempty().landing_ranked(),
        },
    )


def _org_info_edit_context(
    request: HttpRequest,
    page: OrgInfoPage,
    *,
    form: OrgInfoPageForm | None = None,
    faq_formset: BaseInlineFormSet[Any, Any, Any] | None = None,
    link_formset: BaseInlineFormSet[Any, Any, Any] | None = None,
    article_formset: BaseInlineFormSet[Any, Any, Any] | None = None,
    category_formset: BaseModelFormSet[Any, Any] | None = None,
    active_tab: str | None = None,
) -> dict[str, Any]:
    """Build the render context for the Space & Org Info editor (Content / Map / FAQ & Links / …).

    The main form covers Content + Map; the FAQ, Links, Articles, and Categories formsets each
    save via their own endpoint (they can't nest inside the main form), so they render unbound
    here unless the caller passes a bound one back in — the invalid-save re-render path, which
    keeps field errors visible and the admin's edits intact. ``active_tab`` tells the template
    which tab to open (it wins over the ``?tab=`` query param).
    """
    from hub.forms import HelpCategoryFormSet, OrgFAQItemFormSet, OrgLinkFormSet, WikiArticleFormSet
    from membership.help_content import ARTICLES

    ctx = _get_hub_context(request)
    return {
        **ctx,
        "page": page,
        # Slugs owned by the seed pipeline — the Articles tab flags these rows with an
        # overwrite warning (a deploy's seed_help_center refreshes their text in place).
        "seeded_slugs": {article["slug"] for article in ARTICLES},
        "form": form if form is not None else OrgInfoPageForm(instance=page),
        "faq_formset": faq_formset if faq_formset is not None else OrgFAQItemFormSet(instance=page, prefix="faq"),
        "link_formset": link_formset if link_formset is not None else OrgLinkFormSet(instance=page, prefix="links"),
        "article_formset": (
            article_formset if article_formset is not None else WikiArticleFormSet(instance=page, prefix="articles")
        ),
        "category_formset": (
            category_formset if category_formset is not None else HelpCategoryFormSet(prefix="categories")
        ),
        "is_admin": _viewing_as_admin(request),
        "active_tab": active_tab,
    }


@login_required
def help_edit(request: HttpRequest) -> HttpResponse:
    """Edit the Help page (GET + main-form POST). Admin only.

    Content and Map are in the single main form; FAQ and Links save via their own endpoints.
    One editor still covers both because ``OrgInfoPage`` is one row: the Map tab here is only
    the *legacy* fallback image, while live marker placement lives in ``org_map_edit``.
    """
    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    page = OrgInfoPage.load()
    if request.method == "POST":
        form = OrgInfoPageForm(request.POST, request.FILES, instance=page)
        if form.is_valid():
            form.save()
            messages.success(request, "Help page updated.")
            return redirect("hub_help")
        return render(request, "hub/org_info_edit.html", _org_info_edit_context(request, page, form=form))
    return render(request, "hub/org_info_edit.html", _org_info_edit_context(request, page))


@login_required
@require_POST
def org_info_faq_save(request: HttpRequest) -> HttpResponse:
    """Save the org-info FAQ rows from their own form on the FAQ & Links tab. Admin only."""
    from hub.forms import OrgFAQItemFormSet

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    page = OrgInfoPage.load()
    formset = OrgFAQItemFormSet(request.POST, request.FILES, instance=page, prefix="faq")
    if formset.is_valid():
        formset.save()
        messages.success(request, "FAQ saved.")
        return redirect(f"{reverse('hub_help_edit')}?tab=faq")
    return render(
        request,
        "hub/org_info_edit.html",
        _org_info_edit_context(request, page, faq_formset=formset, active_tab="faq"),
    )


@login_required
@require_POST
def org_info_links_save(request: HttpRequest) -> HttpResponse:
    """Save the org-info Links rows from their own form on the FAQ & Links tab. Admin only."""
    from hub.forms import OrgLinkFormSet

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    page = OrgInfoPage.load()
    formset = OrgLinkFormSet(request.POST, instance=page, prefix="links")
    if formset.is_valid():
        formset.save()
        messages.success(request, "Links saved.")
        return redirect(f"{reverse('hub_help_edit')}?tab=faq")
    return render(
        request,
        "hub/org_info_edit.html",
        _org_info_edit_context(request, page, link_formset=formset, active_tab="faq"),
    )


@login_required
@require_POST
def help_articles_save(request: HttpRequest) -> HttpResponse:
    """Save the Help guides from their own form on the Articles tab. Admin only."""
    from hub.forms import WikiArticleFormSet

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    page = OrgInfoPage.load()
    formset = WikiArticleFormSet(request.POST, instance=page, prefix="articles")
    if formset.is_valid():
        formset.save()
        messages.success(request, "Help guides saved.")
        return redirect(f"{reverse('hub_help_edit')}?tab=articles")
    return render(
        request,
        "hub/org_info_edit.html",
        _org_info_edit_context(request, page, article_formset=formset, active_tab="articles"),
    )


@login_required
@require_POST
def help_categories_save(request: HttpRequest) -> HttpResponse:
    """Save the help-center categories from their own form on the Categories tab. Admin only.

    Valid → save + redirect back to the tab. Invalid → re-render the editor with the *bound*
    formset and the Categories tab active, so field errors show inline and no edit is lost.
    """
    from hub.forms import HelpCategoryFormSet

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    formset = HelpCategoryFormSet(request.POST, prefix="categories")
    if formset.is_valid():
        formset.save()
        messages.success(request, "Categories saved.")
        return redirect(f"{reverse('hub_help_edit')}?tab=categories")
    page = OrgInfoPage.load()
    return render(
        request,
        "hub/org_info_edit.html",
        _org_info_edit_context(request, page, category_formset=formset, active_tab="categories"),
    )


@login_required
@require_POST
def org_info_floorplan_delete(request: HttpRequest) -> HttpResponse:
    """Clear the floor-plan image and return to the editor's Map tab. Admin only."""
    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    page = OrgInfoPage.load()
    if page.floorplan_image:
        page.floorplan_image.delete(save=True)
        messages.success(request, "Floor plan removed.")
    return redirect(f"{reverse('hub_help_edit')}?tab=map")


@login_required
def guild_announcement_edit(request: HttpRequest, pk: int, announcement_pk: int) -> HttpResponse:
    """Edit an existing announcement from a modal on the Announcements tab. Editor only.

    GET (HTMX) renders the prefilled form into the modal body. POST validates and, on success,
    swaps the updated row back in (``hx-swap-oob``), fires a success toast, and tells the shared
    modal to close (it has no auto-close on ``htmx:after-request`` — the close must be driven
    from the server). ``published_at`` and ``author`` are never touched on edit.
    """
    from hub.forms import GuildAnnouncementForm
    from membership.models import GuildAnnouncement

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    announcement = get_object_or_404(GuildAnnouncement, pk=announcement_pk, guild=guild)

    if request.method == "POST":
        form = GuildAnnouncementForm(request.POST, instance=announcement, guild=guild)
        if form.is_valid():
            # Editing never re-sends, so persist only the editable copy. The post-time
            # send_email toggle and discord_channel picker aren't on the edit form, so a
            # blank value there must not clobber the originally-chosen send options.
            form.save(commit=False)
            announcement.save(update_fields=["title", "body", "expires_at"])
            response = render(
                request,
                "hub/partials/_guild_announcement_row.html",
                {"guild": guild, "a": announcement, "oob": True},
            )
            # One response carries three things: the OOB row swap (body), the success toast
            # (HX-Trigger), and the modal-close event. trigger_toast owns HX-Trigger, so the
            # close-modal event rides HX-Trigger-After-Settle to avoid clobbering the toast.
            trigger_toast(response, "Announcement updated.", "success")
            response["HX-Trigger-After-Settle"] = json.dumps({"close-modal": f"edit-ann-{announcement.pk}"})
            return response
        # Invalid: re-render the modal form with field errors, modal stays open (no close trigger).
        return render(
            request,
            "hub/partials/guild_announcement_edit_form.html",
            {"guild": guild, "announcement": announcement, "form": form},
        )

    form = GuildAnnouncementForm(instance=announcement, guild=guild)
    return render(
        request,
        "hub/partials/guild_announcement_edit_form.html",
        {"guild": guild, "announcement": announcement, "form": form},
    )


@login_required
def guild_meeting_notes(request: HttpRequest, pk: int) -> HttpResponse:
    """Legacy list URL — the meeting-notes list is now an in-page tab on the guild editor.

    Keeps the editor-only gate (so non-staff still get a 403) and then redirects to the tab.
    """
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=meeting_notes")


@login_required
def guild_meeting_note_edit(request: HttpRequest, pk: int, note_pk: int | None = None) -> HttpResponse:
    """Add (no ``note_pk``) or edit a meeting note plus its attachment formset. Editor only."""
    from hub.forms import GuildMeetingNoteAttachmentFormSet, GuildMeetingNoteForm
    from membership.models import GuildMeetingNote

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    note = get_object_or_404(GuildMeetingNote, pk=note_pk, guild=guild) if note_pk is not None else GuildMeetingNote()

    if request.method == "POST":
        form = GuildMeetingNoteForm(request.POST, instance=note)
        formset = GuildMeetingNoteAttachmentFormSet(request.POST, request.FILES, instance=note, prefix="att")
        if form.is_valid() and formset.is_valid():
            note = form.save(commit=False)
            note.guild = guild
            if note.created_by_id is None:
                note.created_by = request.user
            note.save()
            formset.instance = note
            formset.save()
            messages.success(request, "Meeting notes saved.")
            return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=meeting_notes")
    else:
        form = GuildMeetingNoteForm(instance=note)
        formset = GuildMeetingNoteAttachmentFormSet(instance=note, prefix="att")

    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/guild_meeting_note_edit.html",
        {
            **ctx,
            "guild": guild,
            "note": note,
            "form": form,
            "attachment_formset": formset,
            "notes_scope": guild.name,
            "notes_back_url": f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=meeting_notes",
            "notes_back_label": f"{guild.name} · Meeting Notes",
        },
    )


@login_required
@require_POST
def guild_meeting_note_delete(request: HttpRequest, pk: int, note_pk: int) -> HttpResponse:
    """Delete a meeting note (attachments cascade). POST only, editor only."""
    from membership.models import GuildMeetingNote

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    get_object_or_404(GuildMeetingNote, pk=note_pk, guild=guild).delete()
    messages.success(request, "Meeting notes deleted.")
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=meeting_notes")


@login_required
def guild_events(request: HttpRequest, pk: int) -> HttpResponse:
    """Legacy list URL — the events list is now an in-page tab on the guild editor.

    Keeps the editor-only gate (so non-staff still get a 403) and then redirects to the tab.
    """
    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=events")


def _event_edit_url(request: HttpRequest, event: CommunityEvent) -> str | None:
    """The composer this viewer can open for ``event``, or None when they may not edit it.

    The one rule the public event page and Manage Events share: nobody :func:`can_edit_event`
    refuses gets a link; the guild's own composer for whoever passes ``can_edit_guild`` on
    its guild (its leadership, admins), the Calendar's for everyone else it admits, such as a
    Calendar Administrator on a guild event, whom the guild composer would refuse.
    """
    if not can_edit_event(request, event):
        return None
    if event.guild is not None and _can_edit_guild(request, event.guild):
        return reverse("hub_guild_event_edit", args=[event.guild.pk, event.pk])
    return reverse("hub_event_edit", args=[event.pk])


def _event_delete_confirm_message(event: CommunityEvent) -> str:
    """Consequence copy for the delete confirm modal, varying by publish state.

    A draft taken down after its announcement went out (#831) was announced; the
    announcement stays where it was posted, so the copy must not promise otherwise.
    A started series is ended, not removed (#1781), so its copy says what stays.
    """
    if event.delete_ends_series:
        return (
            "This series has already started, so the dates that have begun stay on the calendar "
            "and in Google Calendar with their RSVPs. Every date still to come is removed, and it "
            "comes off Discord. This can't be undone."
        )
    if event.moderation_state == CommunityEvent.ModerationState.PUBLISHED:
        message = (
            "Members will no longer see it on the calendar, and it will be removed from "
            "Google Calendar and Discord. This can't be undone."
        )
    elif event.channel_announced_at is not None:
        message = (
            "It was announced before it was unpublished; the announcement stays where it was "
            "posted, but the event itself is gone for good. This can't be undone."
        )
    else:
        message = "It'll be removed before it's ever announced. This can't be undone."
    if event.is_recurring:
        message += " This removes the whole series."
    return message


def _event_deleted_message(ended: bool) -> str:
    """The flash after Delete: an ended series says its past dates stayed (#1781)."""
    return "Series ended. The dates that have begun stay on the calendar." if ended else "Event deleted."


def _event_photo_context() -> dict[str, Any]:
    """The photo field's byte cap and its hint — one copy for all three composers.

    The hero field and the gallery manager's own context (the photo to crop, the routes
    they post to) comes from ``event_media_views.event_media_context`` beside this.
    """
    return {
        "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
        "photo_upload_hint": (
            "Optional. It fronts the event page and rides along on the Discord post. "
            f"Max {settings.MAX_UPLOAD_IMAGE_BYTES / (1024 * 1024):.0f} MB."
        ),
    }


def _skip_dates_context(event: CommunityEvent, url: str) -> dict[str, Any]:
    """The composer's Skipped Dates card (#1760), for a saved repeating event; nothing for any other.

    Built before a POST binds the composer form, which writes the posted repeat onto the
    instance: the card lists the series as saved, the one its Skip and Restore act on.
    """
    from hub.forms import SKIP_STRETCH_FORM_ID, EventSkipDatesForm

    if event.pk is None or not event.is_recurring:
        return {}
    return {
        "skip_dates_url": url,
        "skip_dates_rows": event.skip_card_dates(),
        "skip_stretch_form": EventSkipDatesForm(event=event, auto_id="skip_%s"),
        "skip_stretch_form_id": SKIP_STRETCH_FORM_ID,
    }


def _skip_dates_post(request: HttpRequest, event: CommunityEvent, composer_url: str) -> HttpResponse:
    """Skip or restore what the Skipped Dates card posted, then go back to the composer.

    Saves at once and on its own: the composer's other fields are not part of this post. The
    event re-pushes to Google and Discord itself when it is live; nobody is told.
    """
    from hub.forms import EventSkipDatesForm

    user: User = request.user  # type: ignore[assignment]  # callers are @login_required
    form = EventSkipDatesForm(request.POST, event=event)
    if form.is_valid():
        messages.success(request, form.save(by=user))
    else:
        messages.error(request, form.refusal)
    return redirect(composer_url)


def _event_guild_choices(request: HttpRequest, event: CommunityEvent) -> QuerySet[Guild]:
    """The guilds this request may file ``event`` under.

    ``editable_meeting_scopes`` is the one answer to "which guilds may this request edit"
    (an admin: all of them; a lead or staffer: their own), so the picker invents no role
    test of its own (#505 constraint). A member holding no such authority may still propose
    an event for any active guild, exactly as today: that is what the review queue is for.

    The event's **own** guild is always in the list, deactivated or not. Deactivating a guild
    keeps its rows by design, so events on one exist; leaving it out of the queryset makes
    every save of such an event fail on "Select a valid choice" with no way out, because a
    guild meeting cannot be blanked either.
    """
    scopes, has_authority = editable_meeting_scopes(request)
    allowed = Q(is_active=True)
    if has_authority:
        allowed &= Q(pk__in=[scope.pk for scope in scopes])
    if event.guild_id is not None:
        allowed |= Q(pk=event.guild_id)
    return Guild.objects.filter(allowed).order_by("name")


@login_required
def guild_event_edit(request: HttpRequest, pk: int, event_pk: int | None = None) -> HttpResponse:
    """Add (no ``event_pk``) or edit a guild event. Editor only.

    Edit/delete fetch the event **scoped to this guild** so a lead of guild A cannot
    mutate guild B's event by supplying B's ``event_pk`` with A's ``pk``. Creating a new
    event announces it once; editing does not re-announce.
    """
    from hub.forms import CommunityEventForm
    from membership.models import CommunityEvent

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    event = get_object_or_404(CommunityEvent, pk=event_pk, guild=guild) if event_pk is not None else CommunityEvent()
    is_new = event.pk is None
    skip_dates = _skip_dates_context(
        event, reverse("hub_guild_event_skip_dates", args=[guild.pk, event.pk]) if event.pk else ""
    )

    # Passing this gate already proves lead/staff/admin authority here, but the audience and
    # kind questions ask the one question in `membership/permissions.py` (#505 constraint),
    # not a role test this view invents.
    _, can_choose_audience = editable_meeting_scopes(request)
    # An admin opening a guild event from Manage Events lands here, so the quiet publish
    # follows the same gate as on the Calendar's composer.
    can_publish_quietly = can_administer_events(request)

    if request.method == "POST":
        form = CommunityEventForm(
            request.POST,
            request.FILES,
            instance=event,
            guild=guild,
            can_choose_audience=can_choose_audience,
            can_publish_quietly=can_publish_quietly,
        )
        if form.is_valid():
            event = form.save(commit=False)
            form.apply_hero_crop_to_instance(event)
            event.guild = guild
            if is_new:
                event.created_by = request.user
            event.save_edit()
            event.add_gallery_images(form.gallery_files)
            # The form's flags are what the page told the editor a save would do: a new or
            # still-SCHEDULED event routes through schedule_or_go_live (a future publish_at
            # parks it, a cleared/back-dated one publishes now: no strand); a live event only
            # re-pushes to Google and Discord (never re-announces).
            if form.saves_announce:
                event.schedule_or_go_live(actor=request.user, announce=form.announces)
            elif form.announced:
                event.push_to_google(actor=request.user)
                event.push_to_discord(actor=request.user)
            if event.moderation_state == CommunityEvent.ModerationState.SCHEDULED:
                messages.success(request, f"Event scheduled for {event.publish_at_display}.")
            else:
                messages.success(request, "Event saved.")
            return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=events")
    else:
        form = CommunityEventForm(
            instance=event,
            guild=guild,
            can_choose_audience=can_choose_audience,
            can_publish_quietly=can_publish_quietly,
        )

    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/community_event_edit.html",
        {
            **ctx,
            "guild": guild,
            "event": event,
            "form": form,
            "cancel_url": f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=events",
            "google_sync_enabled": _google_sync_enabled(),
            "delete_url": reverse("hub_guild_event_delete", args=[guild.pk, event.pk]) if event.pk else None,
            "delete_confirm_message": _event_delete_confirm_message(event) if event.pk else None,
            **_event_photo_context(),
            **event_media_context(event),
            **skip_dates,
        },
    )


@login_required
@require_POST
def guild_event_skip_dates(request: HttpRequest, pk: int, event_pk: int) -> HttpResponse:
    """Skip or restore dates of a guild's repeating event (#1760). POST only, editor only, fetched guild-scoped."""
    from membership.models import CommunityEvent

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    event = get_object_or_404(CommunityEvent, pk=event_pk, guild=guild)
    if not can_edit_event(request, event):
        return HttpResponse("Forbidden", status=403)
    return _skip_dates_post(request, event, reverse("hub_guild_event_edit", args=[guild.pk, event.pk]))


@login_required
@require_POST
def guild_event_delete(request: HttpRequest, pk: int, event_pk: int) -> HttpResponse:
    """Delete a guild event. POST only, editor only, fetched guild-scoped."""
    from membership.models import CommunityEvent

    guild = get_object_or_404(Guild, pk=pk)
    forbidden = _require_can_edit_guild(request, guild)
    if forbidden is not None:
        return forbidden
    event = get_object_or_404(CommunityEvent, pk=event_pk, guild=guild)
    messages.success(request, _event_deleted_message(event.delete_or_end()))
    return redirect(f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=events")


#: The one line both review paths say on submit, so a "Can create events" holder and a member
#: proposing under the approval policy hear the same promise.
_PROPOSAL_SUBMITTED_MESSAGE = (
    "Thanks — your event was submitted for review. You'll get a note when a lead or admin responds."
)


def _safe_next_url(request: HttpRequest) -> str | None:
    """The same-host ``next`` the form posted, or None when it posted none or an unsafe one."""
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return None


def _events_tab_or_next(request: HttpRequest) -> HttpResponse:
    """Land on the calendar's Events tab, or on the same-host ``next`` the form posted.

    The event actions (delete, retry sync, photo delete) are posted from several pages (the
    Events tab, the composer, the event page, Manage Events), so each form says where to
    come back to.
    """
    return redirect(_safe_next_url(request) or (reverse("hub_community_calendar") + "?tab=events"))


def _event_edit_mode(request: HttpRequest, event: CommunityEvent) -> EventCreateMode | None:
    """Which composer an existing event opens in, or None when the request may not edit it.

    The author of their own open proposal resubmits it (``REVIEW``) unless they also
    administer events; everyone else :func:`can_edit_event` admits gets the full composer
    (``DIRECT``), which is what an admin editing a pending row has always had. A guild's
    own leadership is ``DIRECT`` too, and :func:`event_edit` sends them on to the guild
    composer.
    """
    if not can_edit_event(request, event):
        return None
    if is_own_open_proposal(request, event) and not can_administer_events(request):
        return EventCreateMode.REVIEW
    return EventCreateMode.DIRECT


def _event_composer_kwargs(request: HttpRequest, event: CommunityEvent, *, review_first: bool) -> dict[str, Any]:
    """The :class:`CommunityEventForm` kwargs for this request's composer mode.

    The full composer asks both opening questions; the review-first one asks them the way
    the propose page does, only of a request with lead or staff authority somewhere (#505).
    "Publish without announcing to members" is offered to whoever administers events; the
    form itself drops it from a review-first composer.
    """
    if review_first:
        _, can_choose_audience = editable_meeting_scopes(request)
    else:
        can_choose_audience = True
    return {
        "can_choose_audience": can_choose_audience,
        "guild_choices": _event_guild_choices(request, event),
        "review_first": review_first,
        "can_publish_quietly": can_administer_events(request),
    }


def _save_as_the_page_promised(
    request: HttpRequest, event: CommunityEvent, form: CommunityEventForm, *, is_new: bool
) -> None:
    """The full composer's save: persist, then do what the Save button said (see guild_event_edit).

    A new or still-SCHEDULED event routes through ``schedule_or_go_live`` (a future
    ``publish_at`` parks it, a cleared or back-dated one publishes now), quietly when the
    admin ticked "Publish without announcing to members"; a live event only
    re-pushes to Google and Discord, never re-announces; a pending one just saves.
    """
    from membership.models import CommunityEvent

    user: User = request.user  # type: ignore[assignment]  # callers are @login_required
    if is_new:
        event.created_by = user
    event.save_edit()
    if form.saves_announce:
        event.schedule_or_go_live(actor=user, announce=form.announces)
    elif form.announced:
        event.push_to_google(actor=user)
        event.push_to_discord(actor=user)
    if event.moderation_state == CommunityEvent.ModerationState.SCHEDULED:
        messages.success(request, f"Event scheduled for {event.publish_at_display}.")
    else:
        messages.success(request, "Event saved.")


@login_required
def event_edit(request: HttpRequest, event_pk: int | None = None) -> HttpResponse:
    """The Calendar's event composer: ``/events/add/`` and ``/events/<pk>/edit/``.

    Adding needs :func:`can_create_events`, editing :func:`can_edit_event`; 403 otherwise.
    In ``DIRECT`` mode (an admin or a Calendar Administrator) a save announces, schedules or
    re-pushes exactly as before. In ``REVIEW`` mode (a "Can create events" holder adding an
    event, or the author of their own open proposal) the form is review-first and a save
    enters the review queue, so a reviewer's approval is what announces it. A guild's own
    leadership edits its event in the guild composer instead: this one's guild picker would
    let a lead move the event out of their own reach.
    """
    from membership.models import CommunityEvent

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    if event_pk is None:
        event = CommunityEvent()
        mode = event_create_mode(request)
    else:
        event = get_object_or_404(CommunityEvent, pk=event_pk)
        mode = _event_edit_mode(request, event)
        if mode == EventCreateMode.DIRECT and event.guild_id is not None and not can_administer_events(request):
            return redirect(reverse("hub_guild_event_edit", args=[event.guild_id, event.pk]))
    if mode is None:
        return HttpResponse("Forbidden", status=403)
    is_new = event.pk is None
    review_first = mode == EventCreateMode.REVIEW
    cancel_url = reverse("hub_community_calendar") + "?tab=events"
    skip_dates = _skip_dates_context(event, reverse("hub_event_skip_dates", args=[event.pk]) if event.pk else "")
    form_kwargs = _event_composer_kwargs(request, event, review_first=review_first)

    if request.method == "POST":
        form = CommunityEventForm(request.POST, request.FILES, instance=event, **form_kwargs)
        if form.is_valid():
            event = form.save(commit=False)
            form.apply_hero_crop_to_instance(event)
            if review_first:
                # Always the approval path, whatever SiteConfiguration.member_event_policy
                # says: the policy governs members without the grant (the propose page),
                # while the grant promises a review, so an OPEN policy must
                # not let a holder's event publish itself.
                event.propose(
                    by=user,
                    guild=form.cleaned_data["guild"],
                    policy=SiteConfiguration.MemberEventPolicy.APPROVAL,
                    editing=not is_new,
                    event_type=form.resolved_event_type(),
                )
                messages.success(request, _PROPOSAL_SUBMITTED_MESSAGE)
            else:
                _save_as_the_page_promised(request, event, form, is_new=is_new)
            # An unsaved event's gallery rode the form (checked in its clean); a saved one's
            # posts straight to the gallery routes, so this list is empty on an edit.
            event.add_gallery_images(form.gallery_files)
            return redirect(cancel_url)
    else:
        form = CommunityEventForm(instance=event, **form_kwargs)

    ctx = _get_hub_context(request)
    # Deleting is an administrator's action (event_delete); an author withdraws from the Calendar.
    can_delete = event.pk is not None and can_administer_events(request)
    return render(
        request,
        "hub/community_event_edit.html",
        {
            **ctx,
            "event": event,
            "form": form,
            "cancel_url": cancel_url,
            "google_sync_enabled": _google_sync_enabled(),
            "delete_url": reverse("hub_event_delete", args=[event.pk]) if can_delete else None,
            "delete_confirm_message": _event_delete_confirm_message(event) if can_delete else None,
            **_event_photo_context(),
            **event_media_context(event),
            **skip_dates,
        },
    )


@login_required
def calendar_entry_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """The event composer over an event made in Google Calendar: ``/calendar/entries/<pk>/edit/`` (#1953).

    For whoever :func:`can_edit_calendar_entry` lets in, 403 otherwise. Opening it reads the
    event from Google and writes nothing; saving makes it a portal event
    (:func:`hub.google_takeover.take_over`) and announces nothing. An event someone already
    saved here opens as that portal event instead.
    """
    from hub.google_takeover import AlreadyTakenOver, portal_event_for
    from membership.models import CalendarEvent

    entry = CalendarEvent.objects.select_related("guild", "feed").filter(pk=pk).first()
    if entry is None:
        # The daily refresh, or someone's save, replaced the row since the page with this link was drawn.
        messages.info(request, "That event has changed since. Open it again from the Calendar.")
        return redirect(reverse("hub_community_calendar") + "?tab=events")
    if not can_edit_calendar_entry(request, entry):
        return HttpResponse("Forbidden", status=403)
    taken = portal_event_for(entry)
    if taken is not None:
        return _open_taken_over(request, taken)
    try:
        return _google_event_composer(request, entry)
    except AlreadyTakenOver as exc:
        return _open_taken_over(request, exc.event)


def _google_event_composer(request: HttpRequest, entry: CalendarEvent) -> HttpResponse:
    """Open the composer on ``entry`` as Google has it now, or save it (see :func:`calendar_entry_edit`).

    When Google cannot be read or does not take the save, the page says so and keeps what was typed.
    """
    from hub.google_takeover import OriginalUnavailable, draft_event, read_original, take_over
    from membership.models import CommunityEvent

    guild = entry.guild  # only a guild's own calendar sets one on a row this view serves
    done_url = (
        reverse("hub_guild_detail", args=[guild.slug])
        if guild is not None
        else reverse("hub_community_calendar") + "?tab=events"
    )
    refusal = ""
    form: CommunityEventForm | None
    try:
        original = read_original(entry)
    except OriginalUnavailable as exc:
        refusal = str(exc)
        event = CommunityEvent(rrule=_posted_repeat_rule(request))
        # Opening it leaves nothing to fill a form in with; a save keeps the form as posted.
        form = _google_event_form(request, event, guild, refusal) if request.method == "POST" else None
    else:
        event = draft_event(entry, original)
        form = _google_event_form(request, event, guild, original=original)
        if request.method == "POST" and form.is_valid():
            event = form.save(commit=False)
            form.apply_hero_crop_to_instance(event)
            try:
                take_over(entry, original, event, by=cast(User, request.user))
            except OriginalUnavailable as exc:
                # Rolled back: the page goes back to an event with no row of its own.
                event = draft_event(entry, original)
                form = _google_event_form(request, event, guild, str(exc), original=original)
            else:
                event.add_gallery_images(form.gallery_files)
                messages.success(request, "Event saved.")
                return redirect(done_url)
    return render(
        request,
        "hub/community_event_edit.html",
        {
            **_get_hub_context(request),
            "guild": guild,
            "event": event,
            "form": form,
            "from_google": True,
            "google_refusal": refusal,
            "cancel_url": done_url,
            "google_sync_enabled": _google_sync_enabled(),
            **_event_photo_context(),
            **event_media_context(event),
        },
    )


def _google_event_form(
    request: HttpRequest,
    event: CommunityEvent,
    guild: Guild | None,
    refusal: str = "",
    *,
    original: Original | None = None,
) -> CommunityEventForm:
    """The composer's form over a Google-made ``event``, holding what was posted; ``refusal`` is why it was not saved.

    ``original``, when it could be read, says what must stay as it is there (guests, mostly).
    """
    scope: dict[str, Any] = (
        {"guild": guild} if guild is not None else {"guild_choices": _event_guild_choices(request, event)}
    )
    if original is not None:
        scope |= {"audience_hold": original.audience_hold, "schedule_hold": original.schedule_hold}
    posted = (request.POST, request.FILES) if request.method == "POST" else ()
    form = CommunityEventForm(*posted, instance=event, can_choose_audience=True, from_google=True, **scope)
    if refusal:
        form.add_error(None, refusal)
    return form


def _open_taken_over(request: HttpRequest, event: CommunityEvent) -> HttpResponse:
    """Send the editor of a Google-made event on to the portal event it already became (#1953)."""
    messages.info(request, "This event is now edited in the portal. Here it is, with the latest changes.")
    return redirect(reverse("hub_event_edit", args=[event.pk]))


def _posted_repeat_rule(request: HttpRequest) -> str:
    """The stored rule the composer's repeat picker posted back, or ``""`` for none or one that does not parse."""
    from hub.forms import EventRepeatForm

    form = EventRepeatForm(request.POST)
    form.is_valid()
    return form._repeat_stored_rule()


@login_required
@require_POST
def event_skip_dates(request: HttpRequest, event_pk: int) -> HttpResponse:
    """Skip or restore dates of a repeating event from the Calendar's composer (#1760). POST only; :func:`can_edit_event`, else 403."""
    from membership.models import CommunityEvent

    event = get_object_or_404(CommunityEvent, pk=event_pk)
    if not can_edit_event(request, event):
        return HttpResponse("Forbidden", status=403)
    return _skip_dates_post(request, event, reverse("hub_event_edit", args=[event.pk]))


@login_required
def event_send_toggles(request: HttpRequest) -> HttpResponse:
    """The event editor's reminder toggles, re-rendered with the times for the start being typed.

    Pure arithmetic on the posted start, repeat and announce time: it reads no event and
    writes nothing, so signing in is the only gate.
    """
    from hub.forms import EventSendTogglesForm

    form = EventSendTogglesForm(request.GET)
    rows = form.send_rows()
    return render(
        request,
        "hub/partials/_event_send_toggles.html",
        {"send_rows": rows, "in_review": form.cleaned_data.get("in_review", False)},
    )


@login_required
def event_repeat(request: HttpRequest) -> HttpResponse:
    """The event editor's Repeats picker, re-drawn for the start and picker being typed (#1780).

    Pure arithmetic on the posted start and picker, like :func:`event_send_toggles`: it reads
    no event and writes nothing, so signing in is the only gate.
    """
    from hub.forms import EventRepeatForm

    return render(request, "hub/partials/_event_repeat_field.html", {"picker": EventRepeatForm(request.GET).picker()})


@login_required
@require_POST
def event_delete(request: HttpRequest, event_pk: int) -> HttpResponse:
    """Delete an event. POST only, for an admin or a Calendar Administrator; honours ``next``."""
    from membership.models import CommunityEvent

    if not can_administer_events(request):
        return HttpResponse("Forbidden", status=403)
    event = get_object_or_404(CommunityEvent, pk=event_pk)
    messages.success(request, _event_deleted_message(event.delete_or_end()))
    return _events_tab_or_next(request)


@login_required
@require_POST
def event_photo_delete(request: HttpRequest, event_pk: int) -> HttpResponse:
    """POST only — clear an event's photo (the ``image_field`` component's delete endpoint).

    One endpoint for all three composers rather than one each, because who may clear the
    photo is simply who may edit the event: :func:`can_edit_event`, the same helper the
    composer, the Edit affordance and the QR download ask, which admits the admin and guild
    surfaces plus the author of a proposal still in the review loop.

    Clearing the field and saving it (rather than ``photo.delete()``) leaves the storage
    sweep to the model's own save, so a removed photo and a replaced one are cleaned up by
    the same line of code.
    """
    from membership.models import CommunityEvent

    event = get_object_or_404(CommunityEvent, pk=event_pk)
    if not can_edit_event(request, event):
        return HttpResponse("Forbidden", status=403)
    if event.photo:
        event.photo = ""
        event.save(update_fields=["photo"])
        messages.success(request, "Photo removed.")
    return _events_tab_or_next(request)


# --- Member event proposals + reviewer queue --------------------------------


@dataclass(frozen=True)
class _ReviewScope:
    """A requester's event-review authority.

    ``can_review`` gates access at all; an ``is_admin`` reviewer covers every guild +
    site-wide, while a lead/staffer covers only their staffed ``guilds``. Built by
    :func:`_reviewer_guild_scope`; apply it via :meth:`scoped` / :meth:`pending`.
    """

    can_review: bool
    is_admin: bool = False
    guilds: Any = None  # a Guild queryset for a lead/staffer; None for an admin or forbidden

    def scoped(self, events: QuerySet) -> QuerySet:
        """Narrow a ``CommunityEvent`` queryset to what this scope may act on."""
        return events if self.is_admin else events.filter(guild__in=self.guilds)

    def pending(self) -> QuerySet:
        """The pending proposals visible to this scope — an empty set when it can't review."""
        from membership.models import CommunityEvent

        if not self.can_review:
            return CommunityEvent.objects.none()
        awaiting = (
            CommunityEvent.objects.awaiting_review().select_related("guild", "submitted_by").order_by("starts_at")
        )
        return self.scoped(awaiting)


def _reviewer_guild_scope(request: HttpRequest) -> _ReviewScope:
    """The requester's event-review authority (admin / capability / lead-scoped / none)."""
    if _viewing_as_admin(request):
        return _ReviewScope(can_review=True, is_admin=True)
    member = _get_member(request)
    if member is not None and member.has_admin_capability(AdminCapability.Capability.EVENTS_APPROVER):
        # A Calendar Administrator reviews every calendar proposal site-wide, like an admin.
        return _ReviewScope(can_review=True, is_admin=True)
    if member is not None and member.staffed_guilds.exists():
        return _ReviewScope(can_review=True, guilds=member.staffed_guilds)
    return _ReviewScope(can_review=False)


def propose_event_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """The old proposal edit URL: the Calendar's composer now opens an author's own open proposal.

    Kept as a redirect because every changes-requested email already sent links here;
    :func:`event_edit` decides who may open the row.
    """
    return redirect(reverse("hub_event_edit", args=[pk]))


@login_required
def propose_event(request: HttpRequest) -> HttpResponse:
    """Member "Propose an event" page: a new proposal under the member-event policy.

    The policy decides the outcome: ``DISABLED`` → off to Host a Class, where a member's
    own session belongs; ``OPEN`` → publish immediately; ``APPROVAL`` → submit to the
    review queue. Editing a proposal happens in the Calendar's composer
    (:func:`event_edit`), which opens an author's own open proposal review-first.
    """
    from hub.forms import CommunityEventForm
    from membership.models import CommunityEvent

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    policy = SiteConfiguration.load().member_event_policy
    if policy == SiteConfiguration.MemberEventPolicy.DISABLED:
        messages.info(request, "Members now run their own sessions as classes. Host a Class to get yours started.")
        return redirect("classes:teach_overview")
    event = CommunityEvent()

    cancel_url = reverse("hub_community_calendar") + "?tab=events"

    _, can_choose_audience = editable_meeting_scopes(request)
    guild_choices = _event_guild_choices(request, event)
    form_kwargs: dict[str, Any] = {
        "can_choose_audience": can_choose_audience,
        "guild_choices": guild_choices,
    }

    if request.method == "POST":
        form = CommunityEventForm(request.POST, request.FILES, instance=event, **form_kwargs)
        if form.is_valid():
            event = form.save(commit=False)
            form.apply_hero_crop_to_instance(event)
            published = event.propose(
                by=user,
                guild=form.cleaned_data.get("guild"),
                policy=policy,
                editing=False,
                event_type=form.resolved_event_type(),
            )
            event.add_gallery_images(form.gallery_files)
            if published:
                messages.success(request, "Your event is live on the Calendar.")
            else:
                messages.success(request, _PROPOSAL_SUBMITTED_MESSAGE)
            return redirect(cancel_url)
    else:
        form = CommunityEventForm(instance=event, **form_kwargs)

    ctx = _get_hub_context(request)
    # The same cut as the Calendar's Events tab: a published proposal is on the Calendar and a
    # draft (#831) is Manage Events' row, so neither is still in flight here.
    my_proposals = (
        CommunityEvent.objects.filter(submitted_by=user)
        .exclude(
            moderation_state__in=[
                CommunityEvent.ModerationState.PUBLISHED,
                CommunityEvent.ModerationState.DRAFT,
            ]
        )
        .select_related("guild")
        .order_by("-updated_at")
    )
    return render(
        request,
        "hub/propose_event.html",
        {
            **ctx,
            "event": event,
            "form": form,
            "policy": policy,
            "cancel_url": cancel_url,
            "my_proposals": my_proposals,
            **_event_photo_context(),
            **event_media_context(event),
        },
    )


@login_required
@require_POST
def event_withdraw(request: HttpRequest, pk: int) -> HttpResponse:
    """The proposer withdraws (deletes) their own not-yet-published proposal. POST only."""
    from membership.models import CommunityEvent

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    event = get_object_or_404(
        CommunityEvent,
        pk=pk,
        submitted_by=user,
        moderation_state__in=[
            CommunityEvent.ModerationState.PENDING,
            CommunityEvent.ModerationState.CHANGES_REQUESTED,
        ],
    )
    event.withdraw(by=user)
    messages.success(request, "Proposal withdrawn.")
    return redirect(reverse("hub_community_calendar") + "?tab=events")


@login_required
def event_review_queue(request: HttpRequest) -> HttpResponse:
    """The reviewer queue — pending proposals a lead or staffer can approve, send back, or decline.

    An admin or a Calendar Administrator reviews site-wide, and that review lives on Manage
    Events now (#831): they land on its Needs review chip, and every link to the queue (the
    ``event.submitted`` notification, the Calendar's review badge) keeps working. A guild's
    leadership reviews only its own guild's proposals and keeps this scoped queue.
    """
    from hub.event_lifecycle import NEEDS_REVIEW_KEY

    scope = _reviewer_guild_scope(request)
    if not scope.can_review:
        return HttpResponse("Forbidden", status=403)
    if scope.is_admin:
        return redirect(f"{reverse('hub_admin_events')}?status={NEEDS_REVIEW_KEY}")
    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/event_review_queue.html",
        {
            **ctx,
            "pending_events": scope.pending(),
            "decision_form": None,
            "open_decision_for": None,
            "open_decision_kind": "",
            "decision_note_value": "",
            "decision_note_error": "",
        },
    )


@login_required
@require_POST
def event_review_decision(request: HttpRequest, pk: int) -> HttpResponse:
    """Record a reviewer's decision (approve / request changes / decline) on a proposal.

    The one decision endpoint for the queue and for the per-event screen on Manage Events,
    which posts a same-host ``next`` to land back on itself; without one the queue is where a
    decision returns to. A missing note goes back to ``next`` with the error as a message, or
    re-renders the queue with the modal reopened on the error.
    """
    from hub.forms import EventDecisionForm
    from membership.models import CommunityEvent, InvalidEventTransition

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    scope = _reviewer_guild_scope(request)
    if not scope.can_review:
        return HttpResponse("Forbidden", status=403)

    # Fetch scoped to the reviewer's authority (a lead can only touch their guilds' events),
    # but NOT to a moderation state — a stale decision surfaces as a friendly "already
    # handled" via the model guard rather than a bare 404.
    event = get_object_or_404(scope.scoped(CommunityEvent.objects.all()), pk=pk)
    next_url = _safe_next_url(request)

    # Approve carries its decision in the query string (a plain confirm modal posts no
    # notes field); changes/decline post the decision + notes in the body.
    data = request.POST.copy()
    if not data.get("decision"):
        data["decision"] = request.GET.get("decision", "")
    form = EventDecisionForm(data)
    if not form.is_valid():
        kind = data.get("decision", "")
        note_error = " ".join(str(e) for e in form.errors.get("notes", []))
        if next_url is not None:
            messages.error(request, note_error or "That decision could not be recorded.")
            return redirect(next_url)
        return render(
            request,
            "hub/event_review_queue.html",
            {
                **_get_hub_context(request),
                "pending_events": scope.pending(),
                "decision_form": form,
                "open_decision_for": event.pk,
                "open_decision_kind": kind,
                "decision_note_value": data.get("notes", ""),
                "decision_note_error": note_error,
            },
        )

    decision = form.cleaned_data["decision"]
    notes = form.cleaned_data["notes"]
    try:
        if decision == "approve":
            event.approve(reviewer=user)
            messages.success(request, "Event approved and published.")
        elif decision == "changes":
            event.request_changes(reviewer=user, notes=notes)
            messages.success(request, "Sent back to the proposer for changes.")
        else:
            event.decline(reviewer=user, notes=notes)
            messages.success(request, "Proposal declined.")
    except InvalidEventTransition:
        messages.info(request, "That event was already handled.")
    return redirect(next_url or reverse("hub_event_review_queue"))


@login_required
@require_POST
def event_retry_sync(request: HttpRequest, pk: int) -> HttpResponse:
    """Re-push a single event to Google now (the "Retry sync now" button on a FAILED sync
    badge). For an admin or a Calendar Administrator; best-effort — records the outcome and
    reports the new sync state so someone who just fixed the Calendar ID / sharing doesn't
    wait up to 15 min for the cron. Honours ``next``.
    """
    from membership.models import CommunityEvent

    if not can_administer_events(request):
        return HttpResponse("Forbidden", status=403)
    event = get_object_or_404(CommunityEvent, pk=pk)
    event.push_to_google()
    event.push_to_discord()  # self-gates off / no-op for studio hours
    if event.sync_state == CommunityEvent.SyncState.SYNCED:
        messages.success(request, "Event synced to Google Calendar.")
    elif event.sync_state == CommunityEvent.SyncState.FAILED:
        messages.error(request, f"Sync failed: {event.sync_error}")
    else:
        messages.info(request, event.sync_error or "Sync is still pending.")
    return _events_tab_or_next(request)


def _feedback_page(
    request: HttpRequest,
    *,
    form: BetaFeedbackForm,
    open_request_pk: int | None,
    reply_form: FeedbackCommentForm | None = None,
) -> HttpResponse:
    """Render the Feedback page: the form, then the viewer's requests, each with its thread and reply box.

    ``reply_form`` is a refused reply, rendered bound on the row ``open_request_pk`` names.
    """
    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    rows = [
        (
            item,
            reply_form
            if reply_form is not None and item.pk == open_request_pk
            else FeedbackCommentForm(auto_id=f"id_reply_{item.pk}_%s"),
        )
        for item in FeedbackRequest.objects.sent_by(user)
    ]
    return render(
        request,
        "hub/beta_feedback.html",
        {**_get_hub_context(request), "form": form, "feedback_rows": rows, "open_request_pk": open_request_pk},
    )


@login_required
def beta_feedback(request: HttpRequest) -> HttpResponse:
    """Feedback page: send a bug report, feature request or feedback, and follow your requests (#693).

    A valid send saves a :class:`core.models.FeedbackRequest` and emails the Webmasters, then
    lands back here with ``?sent=<pk>`` so the new request renders open (a boosted redirect drops
    the ``#request-<pk>`` fragment, so the query string carries it). The "Your requests" section
    lists only the viewer's own requests, each with its comment thread and a reply box.
    """
    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User

    if request.method == "POST":
        form = BetaFeedbackForm(request.POST, request.FILES)
        if form.is_valid():
            feedback_request = form.submit(user=user)
            messages.success(request, "Thanks! You can follow it below.")
            return redirect(_feedback_request_url(feedback_request))
    else:
        form = BetaFeedbackForm.preselected(request.GET.get("category", ""))

    sent = request.GET.get("sent", "")
    return _feedback_page(request, form=form, open_request_pk=int(sent) if sent.isdigit() else None)


def _feedback_request_url(feedback_request: FeedbackRequest) -> str:
    """The Feedback page with ``feedback_request``'s row open, by query string and fragment."""
    return f"{reverse('hub_beta_feedback')}?sent={feedback_request.pk}#{feedback_request.anchor}"


@login_required
@require_POST
def feedback_comment(request: HttpRequest, pk: int) -> HttpResponse:
    """Post the sender's reply, with photos, on one of their own requests; the Webmasters are told.

    Only the sender may: any other account's post is a 404, as if the request did not exist.
    A refused reply renders the Feedback page with that row open and the reply kept.
    """
    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    feedback_request = get_object_or_404(FeedbackRequest, pk=pk, user=user)
    reply_form = FeedbackCommentForm(request.POST, request.FILES, auto_id=f"id_reply_{pk}_%s")
    if not reply_form.is_valid():
        return _feedback_page(
            request, form=BetaFeedbackForm(), open_request_pk=feedback_request.pk, reply_form=reply_form
        )
    feedback_request.add_comment(
        author=user, body=reply_form.cleaned_data["body"], photos=reply_form.cleaned_data["photos"]
    )
    messages.success(request, "Sent. Past Lives will see your reply.")
    return redirect(_feedback_request_url(feedback_request))


@login_required
@require_http_methods(["GET"])
def tab_detail(request: HttpRequest) -> HttpResponse:
    """My Tab (#1490 part 3): the member's credit on top, then their tab while tab billing is on.

    Every signed in member reaches it whatever the My Tab switch says, so a gift code always has
    somewhere to go; the switch decides only whether the bill shows.
    """
    from billing.forms import RedeemCodeForm
    from billing.gift_certificates import is_selling
    from billing.models import Credit

    member = _get_member(request)
    ctx = _get_hub_context(request)

    if member is None:
        messages.info(request, "Your account is not linked to a membership.")
        return render(request, "hub/tab_detail.html", {**ctx, "credit": None, "tab": None, "entries": []})

    page = {
        **ctx,
        "credit": Credit.objects.summary_for(member),
        "credit_lines": Credit.objects.recent_for(member),
        "redeem_form": RedeemCodeForm(),
        "selling_gift_certificates": is_selling(),
        "tab": None,
        "entries": [],
    }
    if not is_on("my_tab"):
        return render(request, "hub/tab_detail.html", page)

    tab, _created = Tab.objects.get_or_create(member=member)
    entries = tab.entries.pending().select_related("product__guild").order_by("-created_at")

    return render(request, "hub/tab_detail.html", {**page, **_tab_charge_context(tab), "entries": entries})


def _tab_charge_context(tab: Tab) -> dict[str, Any]:
    """My Tab's next charge panel (#1490 part 7): when it runs and what credit and the card will pay.

    ``charge_preview`` is None while billing is off or nothing is pending, and the panel hides.
    """
    next_charge_at = BillingSettings.load().next_charge_at()
    preview = tab.charge_preview() if next_charge_at is not None else None
    if preview is not None and not preview.pending_cents:
        preview = None
    return {"tab": tab, "next_charge_at": next_charge_at, "charge_preview": preview}


@login_required
@require_POST
def tab_use_credit(request: HttpRequest) -> HttpResponse:
    """Tick or untick Use my credit on My Tab's next charge (#1490 part 7); re-renders the panel.

    The box posts ``use_credit`` only when ticked, so a post without it turns credit off for the
    member's own tab. ``bill_tabs`` reads the choice when it makes the charge.
    """
    member = _get_member(request)
    if member is None or not is_on("my_tab"):
        raise Http404
    tab, _created = Tab.objects.get_or_create(member=member)
    tab.use_credit = "use_credit" in request.POST
    tab.save(update_fields=["use_credit", "updated_at"])
    return render(request, "hub/partials/_tab_next_charge.html", _tab_charge_context(tab))


@login_required
@require_POST
def tab_redeem_code(request: HttpRequest) -> HttpResponse:
    """Redeem a Code on My Tab (#1490 part 3): check a typed code, then add what it holds to the member's credit.

    The first press shows the amount and who it is from; the second, with the same code, redeems
    it and reloads My Tab. Anything refused re-renders the modal body with the reason.
    """
    from billing.exceptions import GiftCodeError
    from billing.forms import RedeemCodeForm
    from billing.gift_certificates import RedeemPreview, preview_code, redeem
    from billing.models import dollars_label

    member = _get_member(request)
    if member is None:
        raise Http404
    form = RedeemCodeForm(request.POST)
    preview: RedeemPreview | None = None
    if form.is_valid():
        try:
            if form.confirms_shown_code:
                line = redeem(member, form.cleaned_data["code"])
                messages.success(request, f"{dollars_label(line.amount)} added to your credit.")
                response = HttpResponse(status=204)
                response["HX-Redirect"] = reverse("hub_tab_detail")
                return response
            preview = preview_code(member, form.cleaned_data["code"])
        except GiftCodeError as error:
            form.add_error("code", str(error))
    return render(request, "hub/partials/_credit_redeem_form.html", {"redeem_form": form, "redeem_preview": preview})


@login_required
@require_POST
def void_tab_entry(request: HttpRequest, entry_pk: int) -> HttpResponse:
    """Remove a pending tab entry. Only the owning member can remove their own entries."""
    from billing.models import TabEntry as TabEntryModel

    member = _get_member(request)
    if member is None:  # pragma: no cover — defensive; signal auto-creates Member on User creation
        return HttpResponse(status=404)

    entry = get_object_or_404(TabEntryModel, pk=entry_pk, tab__member=member)

    try:
        entry.void(user=request.user, reason="Removed by member")  # type: ignore[arg-type]
    except ValueError as e:
        response = HttpResponse(status=400)
        trigger_toast(response, str(e), "error")
        return response

    response = HttpResponse(status=204)
    trigger_toast(response, "Charge removed.", "success")
    return response


@login_required
def tab_history(request: HttpRequest) -> HttpResponse:
    """Tab History page — shows past billing charges with expandable details."""
    if not is_on("my_tab"):
        messages.info(request, "My Tab isn't available right now.")
        return redirect("home")

    member = _get_member(request)
    ctx = _get_hub_context(request)

    if member is None:
        messages.info(request, "Your account is not linked to a membership.")
        return render(request, "hub/tab_history.html", {**ctx, "charges": []})

    tab, _created = Tab.objects.get_or_create(member=member)
    charges = tab.charges.exclude(status=TabCharge.Status.PENDING).order_by("-created_at").prefetch_related("entries")

    return render(request, "hub/tab_history.html", {**ctx, "charges": charges})


# FOG-native community events render under this source. Reuses the existing --hub-blue
# brand token (not a new color) so they read distinctly from classes/orientation/guild.
_COMMUNITY_CALENDAR_COLOR = "#3d8bd4"


def _calendar_legend_guilds(
    all_events: list[Any], guilds_with_calendars: list[Any], guild: "Guild | None"
) -> list[Any]:
    """Guilds that get a legend/filter toggle for the current calendar view.

    The Community Calendar (``guild=None``) gives a Whose chip to every guild that owns
    any item in the window, its own events included (#512 part 2), unioned with every
    configured-feed guild so a returning member's saved toggle persists with no events
    this window. A guild page's Whose is that guild alone, always (#512 part 3): its
    calendar is the Calendar filtered to it. Sorted by name for a stable legend order.
    """
    if guild is not None:
        return [guild]
    owners = {e.guild for e in all_events if e.guild is not None}
    return sorted(set(guilds_with_calendars) | owners, key=lambda g: g.name)


def _get_calendar_context(
    request: HttpRequest,
    week_offset: int = 0,
    month_offset: int = 0,
    event_page: int = 1,
    guild: "Guild | None" = None,
) -> dict[str, Any]:
    """Build context for both the full calendar page and the HTMX partial.

    The window, the grid and the paginated lists come from :func:`hub.calendar_window.calendar_window_context`;
    this adds the Community Calendar's and a guild calendar's own sources and legend.

    Args:
        week_offset: Weeks relative to the current week (negative = past, positive = future).
        month_offset: 4-week chunks relative to the current window (negative = past, positive = future).
        event_page: 1-based page number for the event list (PAGE_SIZE events per page).
    """
    from core.models import CalendarFeed
    from membership.models import CalendarEvent, Guild

    # Fetch only events covering the navigated week and 4-week window
    window = calendar_window(week_offset, month_offset)
    fetch_from, fetch_to = window.fetch_from, window.fetch_to

    # One day wider than the window on each side: the database compares local dates, and a
    # legacy all-day row stored at UTC midnight belongs to its UTC date (calendar_day), the
    # day after its local one. The trim below drops whatever the wider read adds.
    events_qs = CalendarEvent.objects.filter(
        start_dt__date__gte=fetch_from - timedelta(days=1), start_dt__date__lte=fetch_to + timedelta(days=1)
    )
    # A guild's own feed shows only on its guild calendar, never on the shared one (#1719).
    events_qs = events_qs.filter(guild=guild) if guild is not None else events_qs.on_shared_calendar()
    # Echo de-dup: hide the iCal copy of any event or class date FOG itself pushed to Google
    # (the daily read re-imports it as a CalendarEvent whose UID matches a stored
    # google_ical_uid), so nothing of ours shows twice on the calendar.
    from hub.calendar_service import our_feed_rows

    events_qs = events_qs.exclude(our_feed_rows())
    # CalendarEvent rows, optionally merged with synthetic guild entries (classes/orientations)
    # that duck-type CalendarEvent — hence the Any element type.
    all_events: list[Any] = list(events_qs.select_related("guild", "feed").order_by("start_dt"))
    # Merge FOG-native synthetic entries (they aren't CalendarEvent rows) into BOTH the
    # community calendar (all events) and a guild calendar (that guild's events), then
    # re-sort by start so they interleave with the iCal/class/orientation entries.
    from hub.calendar_entries import MAKERSPACE_LEGEND_KEY, calendar_tab_entries, community_event_entries, what_chips

    # All four kinds (#512), and a guild page is the same calendar filtered to its guild (part 3).
    # Classes are built live from their sessions, so the daily materialized class rows leave the
    # grid and a session never shows twice.
    all_events = [e for e in all_events if e.source != CalendarEvent.Source.CLASSES]
    synthetic = [
        *community_event_entries(fetch_from, fetch_to, guild=guild),
        *calendar_tab_entries(
            fetch_from,
            fetch_to,
            reservations=features_for(request)["equipment"].is_on,
            name_reservers=request.user.is_authenticated,
            guild=guild,
        ),
    ]
    all_events = sorted(
        [e for e in [*all_events, *synthetic] if window.covers(calendar_day(e))], key=lambda e: e.start_dt
    )

    guilds_with_calendars = (
        list(Guild.objects.filter(is_active=True, calendar_url__gt="").order_by("name")) if guild is None else []
    )
    calendar_feeds = list(CalendarFeed.objects.filter(ical_url__gt=""))

    # Colour is whose (#512): each guild's own, Makerspace for the guild-less, a feed's for its rows.
    source_colors: dict[str, str] = {MAKERSPACE_LEGEND_KEY: _COMMUNITY_CALENDAR_COLOR}
    for feed in calendar_feeds:
        source_colors[f"feed-{feed.pk}"] = feed.color

    legend_guilds = _calendar_legend_guilds(all_events, guilds_with_calendars, guild)
    for g in legend_guilds:
        source_colors[str(g.pk)] = g.calendar_color

    # The Google-sync flag stays admin-only and gated by both sync switches (the same
    # contract as the wordy badge), so it renders on the calendar list only for a
    # manager when sync is on — never for a plain member.
    sync_flag_visible = _google_sync_enabled() and _viewing_as_admin(request)

    # A guild's own feed shows on no Events tab (#1719), so its leads edit those events from here (#1953).
    from hub.google_takeover import editable_entry_pks

    editable = editable_entry_pks(request, all_events, guild) if guild is not None else set()

    return {
        **calendar_window_context(
            all_events, window, week_offset=week_offset, month_offset=month_offset, event_page=event_page
        ),
        "sync_flag_visible": sync_flag_visible,
        "google_editable_pks": editable,
        "legend_guilds": legend_guilds,
        "calendar_feeds": calendar_feeds,
        "source_colors": source_colors,
        # The kind icon on each chip, the kind on each list line and the Whose, What and Google
        # chip groups (#512): the Calendar tab and every guild page.
        "calendar_kinds": True,
        "has_makerspace_items": guild is None and any(e.guild is None for e in all_events),
        "what_chips": what_chips(reservations=features_for(request)["equipment"].is_on),
    }


@login_required
@ensure_csrf_cookie
def home(request: HttpRequest) -> HttpResponse:
    """Member Home / Dashboard — the post-login landing page.

    Reads the logged-in member's upcoming items, joined-guild announcements, guild
    shortcuts, and profile-completeness from the ``hub.home`` service. An unlinked
    account (a User with no ``Member``) renders a friendly "not linked yet" state and
    skips the personalized blocks — the hub's established graceful-``None`` pattern.

    ``@ensure_csrf_cookie``: this is the native app's post-login landing page (``/``
    redirects here), and it is where ``static/js/native-push.js`` runs to register the
    device's FCM token. That registration POSTs to ``/push/fcm/register/`` with the CSRF
    token read from the ``csrftoken`` cookie. Django only sets that cookie when a view
    uses it, so without this the WebView had no cookie and every registration POST was
    rejected ("CSRF cookie not set"), leaving native push silently broken. Forcing the
    cookie here (it persists for the rest of the session) lets the token register.
    """
    from hub.home import HomeBanner

    member = _get_member(request)
    tabs = home_tabs(request)
    tab = request.GET.get("tab", "")
    # A tour (?tour=, Show Me Around and Help's Guided Tours) points at My Home's blocks, which the other tabs lack.
    home_tab = "mine" if request.GET.get("tour") else (tab if tab in tabs else tabs[0])
    # The Spotlight messages ticker (#889, #935) shows to everyone who sees Home, linked to a membership or not.
    ctx = {
        **_get_hub_context(request),
        "home_banner": HomeBanner.load(dj_timezone.now()),
        "home_tab": home_tab,
        "home_has_tabs": len(tabs) > 1,
        "home_tabs": tabs,
    }
    if home_tab in ("admin", "officers"):
        from hub.admin_home import greeting
        from hub.admin_home_views import admin_tab_context
        from hub.officer_home import officer_tab_context

        name = member.greeting_name if member is not None else cast(User, request.user).get_short_name()
        tab_ctx = (
            admin_tab_context(request, name)
            if home_tab == "admin"
            else officer_tab_context(request, greeting(name, dj_timezone.now()))
        )
        return _private_no_store(render(request, "hub/home.html", {**ctx, "member": member, **tab_ctx}))
    if member is None:
        return _private_no_store(render(request, "hub/home.html", {**ctx, "member": None}))
    from hub.door_code import DoorCodeView, DoorCodeForm
    from hub.home import build_home_context

    door_code = DoorCodeView.for_request(request)
    door_code_form = (
        DoorCodeForm(initial={"door_code": door_code.code}) if door_code is not None and door_code.can_change else None
    )
    return _private_no_store(
        render(
            request,
            "hub/home.html",
            {
                **ctx,
                "member": member,
                **build_home_context(member),
                "door_code": door_code,
                "door_code_form": door_code_form,
            },
        )
    )


def home_tabs(request: HttpRequest) -> list[str]:
    """The Home tabs this viewer gets, the default first: Admin (#1360), Guild Officers (#1359), My Home.

    Admin is an admin by the effective role; Guild Officers is ``hq.access.runs_hq``, an admin or an ACTIVE member
    who leads or staffs a guild, read on every request (one query for a member who is not an admin). Both read the
    effective role, so View As as a member shows that member's tabs. One tab means no row.
    """
    from hq.access import runs_hq

    tabs = []
    if _viewing_as_admin(request):
        tabs.append("admin")
    if runs_hq(request):
        tabs.append("officers")
    tabs.append("mine")
    return tabs


def _private_no_store(response: HttpResponse) -> HttpResponse:
    """Keep Home out of every cache, the browser's Back and bfcache included (#813).

    Home carries the door code. On a shared computer, Back after signing out would otherwise
    show the last member's page again. Set on every Home response, not only when the tile
    shows, because the whole page is one person's and the rule then has nothing to drift.
    """
    patch_cache_control(response, private=True, no_store=True)
    return response


def community_calendar(request: HttpRequest) -> HttpResponse:
    """Community Calendar page — a Calendar grid tab + an Events list/authoring tab.

    The Events tab is a member-readable upcoming-events list; an admin or a Calendar
    Administrator additionally gets ``+ Add`` / Edit / Delete controls (``events_can_manage``,
    :func:`can_administer_events`, the gate those controls' own views ask).
    """
    from django.core.paginator import Paginator

    from hub.calendar_entries import calendar_subscribe_links, upcoming_calendar_events
    from hub.google_takeover import editable_entry_pks
    from membership.models import CommunityEvent

    ctx = _get_hub_context(request)
    cal_ctx = _get_calendar_context(request)

    # No default_filters_json here: the Community Calendar persists *disabled*
    # filters client-side, so every legend key — including ones added later —
    # defaults to visible without a seeded enabled-list.
    cal_ctx["events_url"] = reverse("hub_community_calendar_events")

    can_manage = can_administer_events(request)
    # The Events tab lists exactly what the grid shows — every feed / general / class
    # event plus every published community event — not just the FOG-native ones (that
    # was the "missing events" bug). Paginated with the hub's standard Paginator.
    events_paginator = Paginator(upcoming_calendar_events(), CALENDAR_PAGE_SIZE)
    cal_ctx["events_page_obj"] = events_paginator.get_page(request.GET.get("events_page", 1))
    cal_ctx["events_can_manage"] = can_manage
    # The Events tab alone offers Edit on a Google-made event here; the grid's own lists offer none (#1953).
    cal_ctx["events_tab_google_pks"] = editable_entry_pks(request, cal_ctx["events_page_obj"])
    # Managers only: site-wide events parked in SCHEDULED are invisible on the public list and
    # aren't in my_proposals (a direct create sets created_by, not submitted_by), so a
    # manager could never find them to edit/cancel — surface them in their own section.
    cal_ctx["scheduled_events"] = (
        CommunityEvent.objects.scheduled().site_wide().select_related("guild").order_by("publish_at")
        if can_manage
        else CommunityEvent.objects.none()
    )

    site_config = SiteConfiguration.load()
    policy = site_config.member_event_policy
    cal_ctx["member_can_propose"] = policy != SiteConfiguration.MemberEventPolicy.DISABLED
    # A Calendar Administrator or a "Can create events" holder gets the same "+ Add event"
    # button as an admin, whatever the policy says; the composer decides what a save does.
    cal_ctx["can_create_events"] = can_create_events(request)
    cal_ctx["google_sync_enabled"] = _google_sync_enabled()
    # The Subscribe menu: the makerspace's Member/Public Google Calendars in both link forms
    # (webcal for Apple Calendar, Google's add link), one row per configured calendar.
    cal_ctx["calendar_subscribe_links"] = calendar_subscribe_links(site_config)

    # Reviewer queue link + count, and the member's own in-flight proposals (Screen A′).
    scope = _reviewer_guild_scope(request)
    cal_ctx["can_review"] = scope.can_review
    cal_ctx["review_pending_count"] = scope.pending().count()
    if request.user.is_authenticated:
        # A published proposal is on the Calendar, and one unpublished to a draft (#831) is
        # Manage Events' row, not the proposer's any more: neither is "in flight" here.
        cal_ctx["my_proposals"] = (
            CommunityEvent.objects.filter(submitted_by=request.user)
            .exclude(
                moderation_state__in=[
                    CommunityEvent.ModerationState.PUBLISHED,
                    CommunityEvent.ModerationState.DRAFT,
                ]
            )
            .select_related("guild")
            .order_by("-updated_at")
        )
    else:
        cal_ctx["my_proposals"] = CommunityEvent.objects.none()
    return render(
        request,
        "hub/community_calendar.html",
        {**ctx, **cal_ctx, **page_setups(request, AdminCapability.Capability.EVENT_CREATOR)},
    )


def calendar_events_partial(request: HttpRequest) -> HttpResponse:
    """HTMX partial — returns calendar event HTML straight from the database.

    Sources are refreshed once each morning by the ``sync_all_sources`` cron, so this
    view never fetches upstream — it just reads the stored ``CalendarEvent`` rows.
    """
    try:
        week_offset = max(-52, min(52, int(request.GET.get("week_offset", 0))))
        month_offset = max(-24, min(24, int(request.GET.get("month_offset", 0))))
        event_page = max(1, int(request.GET.get("page", 1)))
    except (ValueError, TypeError):
        week_offset = 0
        month_offset = 0
        event_page = 1
    cal_ctx = _get_calendar_context(request, week_offset=week_offset, month_offset=month_offset, event_page=event_page)
    cal_ctx["events_url"] = reverse("hub_community_calendar_events")
    return render(request, "hub/partials/calendar_content.html", cal_ctx)


@login_required
def guild_calendar_events_partial(request: HttpRequest, pk: int) -> HttpResponse:
    """HTMX partial — calendar grid/list scoped to one guild (its iCal events plus the
    guild's CMS classes and orientation slots). Drives the Guild Calendar tab's nav."""
    guild = get_object_or_404(Guild, pk=pk)
    try:
        week_offset = max(-52, min(52, int(request.GET.get("week_offset", 0))))
        month_offset = max(-24, min(24, int(request.GET.get("month_offset", 0))))
        event_page = max(1, int(request.GET.get("page", 1)))
    except (ValueError, TypeError):
        week_offset = 0
        month_offset = 0
        event_page = 1
    cal_ctx = _get_calendar_context(
        request, week_offset=week_offset, month_offset=month_offset, event_page=event_page, guild=guild
    )
    cal_ctx["events_url"] = reverse("hub_guild_calendar_events", args=[guild.pk])
    return render(request, "hub/partials/calendar_content.html", cal_ctx)


@login_required
def calendar_export_ics(request: HttpRequest) -> HttpResponse:
    """Download a combined iCal file of the shared calendar's upcoming events (guild feeds stay off, #1719)."""
    from membership.models import CalendarEvent, CommunityEvent

    from hub.calendar_service import our_feed_rows

    now = dj_timezone.now()
    horizon = now + timedelta(days=90)
    # Echo de-dup: exclude the iCal re-import of any event or class date FOG pushed to Google
    # (matched by the stored google_ical_uid), so the export never carries one of ours twice.
    events = (
        CalendarEvent.objects.on_shared_calendar()
        .filter(start_dt__gte=now, start_dt__lte=horizon)
        .exclude(our_feed_rows())
        .select_related("guild")
        .order_by("start_dt")
    )

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Past Lives Makerspace//Calendar//EN",
        "X-WR-CALNAME:Past Lives Calendar",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        *ical_timezone_lines(),
    ]

    # Synced rows build their VEVENT from CalendarEvent.ics_vevent_lines, the lines the single
    # entry .ics (calendar_entry_ics) uses, so the two never drift.
    for evt in events:
        lines += evt.ics_vevent_lines()

    # FOG-native events build their VEVENT from the shared CommunityEvent.ics_vevent_lines
    # (same lines the per-event .ics uses, so the two never drift). A recurring series
    # emits ONE VEVENT carrying an RRULE the subscriber expands itself. Only PUBLISHED
    # events export (pending/declined proposals never leave FOG).
    for ev in CommunityEvent.objects.published().upcoming().with_skips().select_related("guild"):
        lines += ev.ics_vevent_lines(ev.starts_at)

    lines.append("END:VCALENDAR")
    ical_content = "\r\n".join(lines) + "\r\n"

    response = HttpResponse(ical_content, content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="past-lives-calendar.ics"'
    return response


@login_required
def calendar_entry_ics(request: HttpRequest, pk: int) -> HttpResponse:
    """The single entry ``.ics`` for a synced calendar row: Home's Add to my calendar for a Council Meeting (#1513).

    Signed in members only, like the calendar the row sits on. The Google echo of a portal event is never offered
    here (``hub.officer_home``), so a row this serves is one the feed alone knows.
    """
    from membership.models import CalendarEvent

    entry = get_object_or_404(CalendarEvent, pk=pk)
    response = HttpResponse(entry.ics_document(), content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="calendar-entry-{entry.pk}.ics"'
    return response


def _is_guest_account(request: HttpRequest) -> bool:
    """Whether a guest account (``Member.Status.GUEST``, #654) is signed in: the public event page treats it as a
    signed-out visitor, since it is not a member (``core.middleware.GUEST_EVENT_URL_NAMES`` lets it reach the page)."""
    member = _get_member(request) if request.user.is_authenticated else None
    return member is not None and member.status == Member.Status.GUEST


def _from_hq(request: HttpRequest) -> bool:
    """Whether the HQ's RSVP card opened this event page (``?from=hq``, ``hq.models.HQ_MARKER``)."""
    from hq.models import HQ_MARKER

    return request.GET.get("from") == HQ_MARKER


def _event_page_query(request: HttpRequest, date_query: str) -> str:
    """The query an event page's own forms and links carry back to it: the ``?date=`` (or nothing), plus the HQ
    marker when the RSVP card opened the page, so an RSVP made from the HQ lands back on a page with its way back.

    Args:
        request: The request for the event page or one of its posts.
        date_query: ``CommunityEvent.date_query`` for the date the page shows, ``""`` for a one-off.

    Returns:
        ``date_query`` with ``from=hq`` added when the request carries it.
    """
    from hq.models import HQ_MARKER

    if not _from_hq(request):
        return date_query
    return f"{date_query}{'&' if date_query else '?'}from={HQ_MARKER}"


def event_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """The public detail page for a Community Event — the canonical link a QR/flyer/signage
    resolves to. **No login required** so a scanned code opens for anyone.

    Only PUBLISHED events have a page; a pending/changes-requested/declined proposal (or an
    unknown pk) 404s identically via the themed ``404.html`` — no unreviewed proposal ever
    leaks onto a scannable URL, and a missing event never reveals its title.
    """
    from membership.models import CommunityEvent

    event = get_object_or_404(CommunityEvent.objects.published().select_related("guild", "area"), pk=pk)
    return _render_event_page(request, event)


def _render_event_page(
    request: HttpRequest, event: CommunityEvent, *, guest_form: EventGuestRSVPForm | None = None
) -> HttpResponse:
    """Render the public event page: the GET, and a guest RSVP that did not validate (#831).

    "Who's coming" is a people count for everyone (party sizes summed) and, for a signed-in
    member, the member names with everyone else folded into "and N guests", so a guest's name
    never reaches other members. A hidden member (#614) is left out of the names and the
    count, except to themselves; a guest row has no member, so the exclusion keeps it.
    ``guest_form`` is the bound form the guest POST hands back with its errors; the GET renders
    a blank one for an anonymous visitor and the party size select for a member.

    The page's going band (#831, part 5) reads the count against ``rsvp_goal`` through
    ``CommunityEvent.rsvp_goal_percent``; Manage links an administrator to the event's
    Manage Events screen, on the member surface like Edit.

    Opened from the HQ's RSVP card (``?from=hq``), the page leads with a way back to the hub the
    viewer may open that is linked to the event (``EventHub.objects.back_from_event``, by the
    effective role); its own forms keep the marker (``_event_page_query``). Without the marker the
    page is unchanged, and the canonical, QR and share links never carry it (``public_url``).
    """
    from hq.models import EventHub
    from hub.calendar_entries import google_calendar_event_url

    ctx = _get_hub_context(request)
    on_member_surface = getattr(request, "surface", "members") == "members"
    edit_url = _event_edit_url(request, event)
    can_edit = on_member_surface and edit_url is not None
    can_manage = on_member_surface and can_administer_events(request)
    is_recurring = event.is_recurring
    # A guest account sees the page a signed-out visitor sees: the count, never the member names, and the guest form
    # (with its honeypot and rate limit) rather than the members' one tap RSVP.
    viewer_is_member = request.user.is_authenticated and not _is_guest_account(request)
    member = _get_member(request) if viewer_is_member else None
    hidden_rsvp = Q(member__hide_from_directory=True)
    if member is not None:
        hidden_rsvp &= ~Q(member=member)
    rsvps = list(event.rsvps.select_related("member").exclude(hidden_rsvp))
    viewer_rsvp = next((rsvp for rsvp in rsvps if member is not None and rsvp.member_id == member.pk), None)
    member_rsvps = [rsvp for rsvp in rsvps if not rsvp.is_guest]
    people_count = sum(rsvp.party_size for rsvp in rsvps)
    # The page speaks about one date: the one the link names, or else the next. Add to
    # calendar puts the event in the viewer's own calendar from that date. Its link back is the
    # plain page, which opens on the next date, because a series' entries carry it for every
    # date. Subscribing to the whole makerspace calendar lives on the Community Calendar.
    start = EventDateForm(request.GET).occurrence_start(event)
    date_query = event.date_query(start)
    google_event_url = google_calendar_event_url(event, start, request.build_absolute_uri(request.path))
    hq_back_hub = (
        EventHub.objects.back_from_event(event, admin=_viewing_as_admin(request)) if _from_hq(request) else None
    )
    if guest_form is None:
        guest_form = EventGuestRSVPForm()
    member_form = EventMemberRSVPForm(initial={"party_size": viewer_rsvp.party_size if viewer_rsvp else 1})
    return render(
        request,
        "hub/event_detail.html",
        {
            **ctx,
            "event": event,
            "can_edit": can_edit,
            "edit_url": edit_url,
            "can_manage": can_manage,
            "is_recurring": is_recurring,
            "when": event.when_display_for(start),
            "google_event_url": google_event_url,
            "ics_url": reverse("hub_event_ics", args=[event.pk]) + date_query,
            "date_query": date_query,
            "page_query": _event_page_query(request, date_query),
            "hq_back_hub": hq_back_hub,
            # An event that has already ended is still viewable; show an honest "already taken
            # place" note. A series is ongoing until its end date passes (#1781).
            "show_past_note": event.has_ended,
            "rsvps": rsvps,
            "member_rsvps": member_rsvps,
            "people_count": people_count,
            "goal_percent": event.rsvp_goal_percent(people_count),
            # Everyone coming who is not named: guests, and the people a member brings.
            "unnamed_count": people_count - len(member_rsvps),
            "viewer_rsvp": viewer_rsvp,
            "viewer_rsvped": viewer_rsvp is not None,
            "member_form": member_form,
            "guest_form": guest_form,
            # A guest just RSVPed: the page says so from the URL, with no session to carry it.
            "guest_going": not viewer_is_member and request.GET.get("going") == "1",
            "viewer_is_member": viewer_is_member,
        },
    )


@login_required
@require_POST
def event_rsvp(request: HttpRequest, pk: int) -> HttpResponse:
    """Toggle the signed-in member's RSVP to a published event, then refresh the Discord embed.

    Thin orchestration: the toggle and the best-effort Discord refresh are model methods. An
    unlinked account or a finished non-recurring event is turned away with a friendly message
    (the same "already taken place" gate the page shows), never a 500. The member goes back to
    the date the page was showing (``?date=`` on the form's action). A bare POST is the one
    tap; ``party_size`` sizes the RSVP and ``update`` resizes one the member already has
    (``EventMemberRSVPForm``).
    """
    from membership.models import CommunityEvent, EventRSVP

    event = get_object_or_404(CommunityEvent.objects.published(), pk=pk)
    date_query = event.date_query(EventDateForm(request.GET).occurrence_start(event))
    page = reverse("hub_event_detail", args=[pk]) + _event_page_query(request, date_query)
    member = _get_member(request)
    if member is None:
        messages.error(request, "Connect your Past Lives account to RSVP.")
        return redirect(page)
    if event.rsvps_closed:
        messages.info(request, "This event has already taken place.")
        return redirect(page)
    form = EventMemberRSVPForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Pick how many people are coming, 1 to {MAX_RSVP_PARTY_SIZE}.")
        return redirect(page)
    party_size = form.cleaned_data["party_size"]
    if form.cleaned_data["update"] and event.set_member_party_size(member, party_size):
        messages.success(request, f"Updated: {party_size} {'person' if party_size == 1 else 'people'} coming.")
    elif event.toggle_rsvp(member, source=EventRSVP.Source.HUB, party_size=party_size):
        messages.success(request, "You're on the list. See you there.")
    else:
        messages.success(request, "You're no longer on the list.")
    event.refresh_discord_announcement()
    return redirect(page)


#: The guest RSVP's rate limit, keyed by ``core.abuse_limits.client_rate_key``: a cost ceiling
#: per address on an unauthenticated write. Everyone on the shop wifi shares one address, so
#: the caps leave room for a table of people signing up on their phones at once.
_GUEST_RSVP_SCOPE = "event_guest_rsvp"
_GUEST_RSVP_HOURLY_LIMIT = 10
_GUEST_RSVP_DAILY_LIMIT = 30


@require_POST
def event_rsvp_guest(request: HttpRequest, pk: int) -> HttpResponse:
    """Count me in on the public event page for someone with no account (#831, part 4).

    No login, like the page: a scanned flyer leads here. The order is the cheap refusals first
    (an unpublished event 404s, a signed-in member goes back to the page, where their RSVP is the
    member one tap and never a guest row, an ended event is turned away with the page's own
    note; a signed-in guest account is no member, so it RSVPs here like a signed-out visitor), then
    one rate limit attempt per POST whatever follows, then the honeypot (a filled one is
    answered exactly like a success and writes nothing), then the form. A valid form upserts
    the guest by email (``EventGuestRSVPForm.save``: an email that is a member's already on the
    list resizes that member's RSVP instead) and refreshes the Discord embed; the
    redirect carries ``?going=1`` so the page's "You're on the list" state needs no session.
    An invalid form re-renders the page with its errors.
    """
    from core.abuse_limits import client_rate_key, record_keyed_attempt
    from membership.models import CommunityEvent

    event = get_object_or_404(CommunityEvent.objects.published().select_related("guild", "area"), pk=pk)
    page_query = _event_page_query(request, event.date_query(EventDateForm(request.GET).occurrence_start(event)))
    page = reverse("hub_event_detail", args=[pk]) + page_query
    if request.user.is_authenticated and not _is_guest_account(request):
        return redirect(page)
    if event.rsvps_closed:
        messages.info(request, "This event has already taken place.")
        return redirect(page)
    allowed, reason = record_keyed_attempt(
        _GUEST_RSVP_SCOPE,
        client_rate_key(request),
        hourly_limit=_GUEST_RSVP_HOURLY_LIMIT,
        daily_limit=_GUEST_RSVP_DAILY_LIMIT,
    )
    if not allowed:
        logger.warning("Guest RSVP rate limited (%s) for event %s", reason, event.pk)
        messages.error(request, "Too many sign-ups from this connection. Try again in an hour.")
        return redirect(page)
    going_page = f"{page}{'&' if page_query else '?'}going=1"
    form = EventGuestRSVPForm(request.POST)
    if form.honeypot_tripped:
        return redirect(going_page)
    if not form.is_valid():
        return _render_event_page(request, event, guest_form=form)
    form.save(event)
    event.refresh_discord_announcement()
    return redirect(going_page)


def event_ics(request: HttpRequest, pk: int) -> HttpResponse:
    """The single-event ``.ics`` for the public page's "Add to calendar" button.

    Public (no login) so a flyer scanner can add it to their own calendar; PUBLISHED-only,
    like the page it belongs to. It starts on the date the page was showing (``?date=``).
    """
    from membership.models import CommunityEvent

    event = get_object_or_404(CommunityEvent.objects.published(), pk=pk)
    start = EventDateForm(request.GET).occurrence_start(event)
    response = HttpResponse(event.ics_document(start), content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="event-{event.pk}.ics"'
    return response


def event_qr(request: HttpRequest, pk: int, fmt: str) -> HttpResponse:
    """Download a published event's public-page QR as SVG (default) or PNG.

    Editor-gated via the shared ``can_edit_event`` check (so it and the "Edit event"
    affordance never drift). An anonymous or non-editor request gets 403 — the download is
    an editor convenience; the public artifact is the page itself.
    """
    from membership.models import CommunityEvent
    from membership.permissions import can_edit_event

    event = get_object_or_404(CommunityEvent.objects.published(), pk=pk)
    if not can_edit_event(request, event):
        return HttpResponse("You don't have access to this event.", status=403)
    if fmt == "svg":
        resp = HttpResponse(event.qr_svg(), content_type="image/svg+xml")
    elif fmt == "png":
        resp = HttpResponse(event.qr_png_bytes(), content_type="image/png")
    else:
        raise Http404
    resp["Content-Disposition"] = f'attachment; filename="event-{event.pk}-qr.{fmt}"'
    return resp


def event_flyer(request: HttpRequest, pk: int) -> HttpResponse:
    """The printable one-page flyer for a Community Event, beside its public page (Print, then Save as PDF).

    Seen by whoever may see the event: a published event's flyer is public, like its page, and an
    unpublished one only by those who may edit the event (``can_edit_event``), so the composer can
    print it before publishing. Anyone else, and an unknown pk, gets the same themed 404 the page
    gives, so an unreviewed proposal never shows on a guessed URL. The sheet itself is
    ``hub/partials/_event_flyer_sheet.html``, which the HQ's Event flyer and sharing page also shows.
    """
    from membership.models import CommunityEvent
    from membership.permissions import can_edit_event

    event = get_object_or_404(CommunityEvent.objects.select_related("area"), pk=pk)
    if not event.is_published and not can_edit_event(request, event):
        raise Http404("No such event.")
    return render(request, "hub/event_flyer.html", {"event": event, "qr_svg": event.qr_svg()})


@require_POST
@login_required
def view_as_set(request: HttpRequest) -> JsonResponse:
    """Set the session view-as role.

    Body: ``{"role": "admin"}``. Unknown role names and roles the user does
    not actually hold are rejected so the session can never carry junk or
    grant privileges above what the user already has.
    """
    try:
        payload = json.loads(request.body or b"{}")
        role = payload["role"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid request"}, status=400)

    if role not in ALL_ROLES:
        return JsonResponse({"error": f"Unknown role '{role}'"}, status=400)

    view_as = request.view_as  # type: ignore[attr-defined]
    is_admin = view_as.has_actual("admin")
    if not is_admin and not view_as.has_actual(role):
        return JsonResponse({"error": "Cannot view as a role you don't have"}, status=403)

    request.session[SESSION_ROLE_KEY] = role

    return JsonResponse({"role": role})


def _coerce_enabled(raw: object) -> bool:
    """Coerce a posted ``enabled`` value into a bool, accepting JSON bools, ints, and strings.

    The dropdown posts a real JSON boolean, but tolerate ``1``/``"true"``/``"on"`` etc.
    so a hand-crafted client can't slip through with a truthy string that Python would
    otherwise treat as always-``True``.
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@require_POST
@login_required
def view_as_capability_set(request: HttpRequest) -> JsonResponse:
    """Grant or revoke one of the CURRENT admin's OWN admin capabilities.

    Body: ``{"capability": "billing_approver", "enabled": true}``. Lets a full admin
    self-grant or self-revoke a scoped duty (e.g. Billing Administrator) straight from
    the "View As" dropdown without visiting their member-edit page. This is a REAL grant,
    not a preview — a full ``fog_role=admin`` must still opt into each capability to
    receive its notifications and actions, so self-granting is meaningful.

    SECURITY: gated on the caller's ACTUAL admin role (``view_as.has_actual(ROLE_ADMIN)``),
    never the view-as *effective* role — a session view-as preview can neither grant this
    access nor let a non-admin through (a non-admin, or an admin previewing down, gets 403).
    The capability is validated against ``AdminCapability.Capability.values`` (else 400) and
    only ever applied to the caller's OWN linked member; no target member id is accepted.
    Financials (#1892) keeps its own rule: 403 with the reason when the caller may not change it.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is None or not view_as.has_actual(ROLE_ADMIN):
        return JsonResponse({"error": "Admin access required."}, status=403)

    try:
        payload = json.loads(request.body or b"{}")
        capability = payload["capability"]
        enabled = _coerce_enabled(payload["enabled"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid request"}, status=400)

    if capability not in AdminCapability.Capability.values:
        return JsonResponse({"error": f"Unknown capability '{capability}'"}, status=400)

    member = _get_member(request)
    if member is None:
        return JsonResponse({"error": "No member on this account."}, status=403)

    try:
        member.set_admin_capability(capability, enabled, granted_by=cast(User, request.user))
    except financials.FinancialsGrantError as exc:
        return JsonResponse({"error": str(exc)}, status=403)

    return JsonResponse({"ok": True, "capability": capability, "enabled": enabled})


@require_POST
@login_required
def view_as_instructor_set(request: HttpRequest) -> JsonResponse:
    """Grant or revoke the CURRENT admin's OWN Instructor permission.

    Body: ``{"enabled": true}``. The same unified Instructor permission the member edit
    Permissions tab grants (public instructor page + teaching access), applied to the
    caller's own member straight from the "View As" dropdown — a REAL change, not a
    preview. Revoking leaves existing classes untouched, and re-granting mints the same
    public page slug back, so the toggle is safely reversible.

    SECURITY: gated exactly like :func:`view_as_capability_set` — on the caller's ACTUAL
    admin role (``view_as.has_actual(ROLE_ADMIN)``), never the view-as *effective* role,
    and only ever applied to the caller's OWN linked member; no target member id is accepted.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is None or not view_as.has_actual(ROLE_ADMIN):
        return JsonResponse({"error": "Admin access required."}, status=403)

    try:
        payload = json.loads(request.body or b"{}")
        enabled = _coerce_enabled(payload["enabled"])
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid request"}, status=400)

    member = _get_member(request)
    if member is None:
        return JsonResponse({"error": "No member on this account."}, status=403)

    if enabled:
        member.grant_instructor(by=cast(User, request.user))
    else:
        member.revoke_instructor(by=cast(User, request.user))

    return JsonResponse({"ok": True, "enabled": enabled})


@fog_admin_required
def voting_overview(request: HttpRequest) -> HttpResponse:
    """Voting → Overview tab — current-cycle pool stats and live vote leaders (read-only)."""
    from plfog.dashboard import dashboard_callback

    ctx = _get_hub_context(request)
    ctx = dashboard_callback(request, ctx)
    ctx.update(get_cycle_context())
    ctx["active_tab"] = "atglance"
    return render(request, "hub/admin/voting_overview.html", ctx)


@fog_admin_required
def voting_history(request: HttpRequest) -> HttpResponse:
    """Voting → Funding History tab — the list of past funding snapshots, newest first."""
    ctx = _get_hub_context(request)
    ctx["snapshots"] = FundingSnapshot.objects.order_by("-snapshot_at")
    ctx["active_tab"] = "history"
    return render(request, "hub/admin/voting_history.html", ctx)


@fog_admin_required
def voting_history_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """Voting → Funding History detail — the immutable per-member audit for one snapshot."""
    from membership.vote_analyzer import build_analyzer_context

    snapshot = get_object_or_404(FundingSnapshot, pk=pk)
    ctx = _get_hub_context(request)
    ctx.update(build_analyzer_context(list(snapshot.raw_votes), snapshot=snapshot, get_params=request.GET))
    ctx["active_tab"] = "history"
    return render(request, "hub/admin/voting_history_detail.html", ctx)


@fog_admin_required
def voting_snapshots(request: HttpRequest) -> HttpResponse:
    """Voting → Snapshots tab — the live (draft) analyzer plus the Take-snapshot form."""
    from membership.vote_analyzer import build_analyzer_context, serialize_live_votes

    ctx = _get_hub_context(request)
    ctx.update(build_analyzer_context(serialize_live_votes(), snapshot=None, get_params=request.GET))
    ctx["active_tab"] = "snapshots"
    return render(request, "hub/admin/voting_snapshots.html", ctx)


@fog_admin_required
def voting_settings(request: HttpRequest) -> HttpResponse:
    """Voting → Settings tab — edit the VotingSettings singleton (full-page form + messages)."""
    from hub.forms import VotingSettingsForm
    from membership.models import VotingSettings

    settings_obj = VotingSettings.load()
    form = VotingSettingsForm(request.POST or None, instance=settings_obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Voting settings saved.")
        return redirect("hub_admin_voting_settings")

    ctx = _get_hub_context(request)
    ctx["active_tab"] = "settings"
    ctx["form"] = form
    return render(request, "hub/admin/voting_settings.html", ctx)


@fog_admin_required
@require_POST
def voting_results_draft(request: HttpRequest, pk: int) -> HttpResponse:
    """Open this snapshot's results announcement in the composer (the banner's Draft announcement).

    POST only, so a link preview or a stray GET never creates a draft. Drafts are shared, so the
    model returns the snapshot's open results draft whoever made it (the one the snapshot job made
    on its own, usually) and every admin's click reopens that one; only when none is open is a new
    one made. Results that already went out, or a snapshot with nothing to announce, come back to
    the snapshot's page with the reason.
    """
    from membership.models import NoResultsToAnnounceError, ResultsAlreadySentError

    snapshot = get_object_or_404(FundingSnapshot, pk=pk)
    try:
        draft = snapshot.draft_results_announcement(cast(User, request.user))
    except (ResultsAlreadySentError, NoResultsToAnnounceError) as exc:
        messages.error(request, str(exc))
        return redirect("hub_admin_voting_history_detail", pk=snapshot.pk)
    return redirect("hub_compose_resume", draft_pk=draft.pk)


@fog_admin_required
@require_POST
def voting_snapshot_take(request: HttpRequest) -> HttpResponse:
    """Commit a snapshot from the current live vote state, then open the new record.

    Filters on the Snapshots tab are analysis-only — the commit always captures
    the full unfiltered live state. Only title and minimum_pool carry over.
    """
    from membership.vote_analyzer import parse_minimum_pool

    title = request.POST.get("title", "").strip()
    minimum_pool = parse_minimum_pool(request.POST.get("minimum_pool"))

    snapshot = FundingSnapshot.take(title=title, minimum_pool=minimum_pool, actor=request.user)
    if snapshot is None:
        messages.warning(request, "No votes yet — nothing to snapshot.")
        return redirect("hub_admin_voting_snapshots")

    messages.success(request, f"Snapshot '{snapshot.cycle_label}' created — ${snapshot.funding_pool} pool.")
    return redirect("hub_admin_voting_history_detail", pk=snapshot.pk)


@fog_admin_required
@require_POST
def voting_snapshot_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Hard-delete a snapshot (and its Airtable mirror), log who did it, and return to Funding History.

    Refused while the snapshot's results announcement is queued (:attr:`FundingSnapshot.deletion_blocker`).
    """
    snapshot = get_object_or_404(FundingSnapshot, pk=pk)
    blocker = snapshot.deletion_blocker
    if blocker:
        messages.error(request, blocker)
        return redirect("hub_admin_voting_history_detail", pk=snapshot.pk)
    cycle_label = snapshot.cycle_label
    snapshot.delete_by(request.user)
    messages.success(request, f"Deleted snapshot '{cycle_label}'.")
    return redirect("hub_admin_voting_history")


@dataclass(frozen=True)
class PersonRow:
    """A uniform row for the person-centric Manage Members list.

    Both sources — :class:`~membership.models.Member` rows (every one now has a
    user) and ``User`` rows with no Member ("Non-member user") — collapse into this
    so the template renders one table without branching on type.
    """

    name: str
    email: str
    status_display: str  # "" for non-member users (they have no member status)
    role_display: str  # "" for non-member users
    class_count: int  # 0 for non-member users
    classes_url: str  # "" when there are no classes
    actions_url: str  # a member's Actions menu, fetched when it opens; "" for non-member users
    is_member: bool
    badge_label: str  # "" = no pill (a signed-in member)
    badge_modifier: str  # "neutral" / "danger"
    email_gap_label: str = ""  # only populated for the Missing-email report
    menu: MemberMenu | None = None  # a non-member user's Email and Edit, built with the row


def _person_status_badge(*, is_member: bool, has_signed_in: bool) -> tuple[str, str]:
    """The (label, hub-pill modifier) for a person's sign-in status badge."""
    if not is_member:
        return ("Non-member user", "danger")
    if has_signed_in:
        return ("Signed in", "ok")
    return ("Hasn't signed in yet", "neutral")


def _user_primary_email(user: User) -> str:
    """The user's primary allauth EmailAddress — NEVER the User.email mirror.

    Uses the list-view ``_primary_emailaddresses`` prefetch when present (avoids an
    N+1), else a single targeted query. Returns "" when no primary row exists.
    """
    prefetched = getattr(user, "_primary_emailaddresses", None)
    if prefetched is not None:
        return prefetched[0].email if prefetched else ""
    primary = EmailAddress.objects.filter(user_id=user.pk, primary=True).first()
    return primary.email if primary else ""


def _member_person_row(member: Member) -> PersonRow:
    """Build the uniform list row for a Member (prefetch ``user`` to avoid N+1)."""
    user = member.user
    has_signed_in = bool(user and user.last_login)
    badge_label, badge_modifier = ("", "") if has_signed_in else ("Hasn't signed in yet", "neutral")
    classes_url = (
        f"{reverse('classes:admin_classes')}?instructor={member.pk}" if getattr(member, "class_count", 0) else ""
    )
    return PersonRow(
        name=member.full_legal_name or member.staff_label or "—",
        email=member.primary_email or "—",
        status_display=member.get_status_display(),
        role_display=member.role_label,
        class_count=getattr(member, "class_count", 0),
        classes_url=classes_url,
        actions_url=reverse("hub_member_actions", args=[member.pk]),
        is_member=True,
        badge_label=badge_label,
        badge_modifier=badge_modifier,
        email_gap_label=member.email_gap_label if hasattr(member, "email_gap") else "",
    )


def _nonmember_person_row(user: User) -> PersonRow:
    """Build the uniform list row for a User with no Member ("Non-member user")."""
    email = _user_primary_email(user)
    return PersonRow(
        name=user.get_full_name() or user.username or "—",
        email=email or "—",
        status_display="",
        role_display="",
        class_count=0,
        classes_url="",
        actions_url="",
        is_member=False,
        badge_label="Non-member user",
        badge_modifier="danger",
        menu=MemberMenu.for_user(user, email=email),
    )


class _PersonRowList:
    """A sliceable, countable sequence of :class:`PersonRow` for ``Paginator``.

    Members (ordered by name) come first, then non-member users (ordered by email),
    and ``Paginator`` pages over the union without materializing the whole thing —
    only the requested slice is turned into rows.
    """

    def __init__(self, members_qs: Any, nonmembers_qs: Any) -> None:
        self._members = members_qs
        self._nonmembers = nonmembers_qs
        self._member_count = members_qs.count()
        self._nonmember_count = nonmembers_qs.count()

    def count(self) -> int:
        return self._member_count + self._nonmember_count

    def __len__(self) -> int:
        return self.count()

    def __getitem__(self, item: slice) -> list[PersonRow]:
        start, stop, _step = item.indices(self.count())
        rows: list[PersonRow] = []
        if start < self._member_count:
            member_stop = min(stop, self._member_count)
            rows.extend(_member_person_row(m) for m in self._members[start:member_stop])
        nm_start = max(0, start - self._member_count)
        nm_stop = max(0, stop - self._member_count)
        if nm_stop > nm_start:
            rows.extend(_nonmember_person_row(u) for u in self._nonmembers[nm_start:nm_stop])
        return rows


def _primary_email_prefetch(relation: str) -> Prefetch:
    """A Prefetch of just the primary EmailAddress rows under ``relation``.

    ``to_attr="_primary_emailaddresses"`` is the hook ``Member.primary_email`` and
    :func:`_user_primary_email` both read, so the email column never hits the DB
    per-row and never reads the ``User.email`` mirror.
    """
    return Prefetch(
        relation,
        queryset=EmailAddress.objects.filter(primary=True),
        to_attr="_primary_emailaddresses",
    )


@fog_admin_required
def admin_members(request: HttpRequest) -> HttpResponse:
    """Person-centric Manage Members list — members + non-member users, unioned.

    Members (every one provisioned → has a user) are listed first, then ``User``
    rows with no Member ("Non-member user", superusers excluded so the owner's admin
    login isn't listed). Member-only filters (status/role/type/email) narrow to
    members and hide non-member users; search matches both.
    """
    from django.core.paginator import Paginator

    from membership.forms import AddMemberForm, InviteMemberForm

    ctx = _get_hub_context(request)
    status_filter = request.GET.get("status", "active")
    role_filter = request.GET.get("role", "")
    type_filter = request.GET.get("type", "")
    email_filter = request.GET.get("email", "")
    agreement_filter = request.GET.get("agreement", "")
    search = request.GET.get("q", "").strip()

    members = (
        Member.objects.select_related("user", "membership_plan")
        .annotate(class_count=Count("taught_classes", distinct=True))
        .prefetch_related(_primary_email_prefetch("user__emailaddress_set"))
        .order_by("full_legal_name")
    )
    if status_filter and status_filter != "all":
        members = members.filter(status=status_filter)
    if role_filter:
        members = members.filter(fog_role=role_filter)
    if type_filter:
        members = members.filter(member_type=type_filter)
    if agreement_filter == "accepted":
        # Version-aware, so this and "missing" stay complements. Counting an older edition as
        # accepted would put a member owing a re-accept in both lists at once.
        members = members.accepted_current_agreement()
    elif agreement_filter == "missing":
        # The version-aware one: a member who accepted an older edition owes an acceptance and has
        # to appear here, or the list disagrees with the prompt they are actually being shown.
        members = members.owes_agreement()
    if search:
        members = members.filter(
            Q(full_legal_name__icontains=search)
            | Q(preferred_name__icontains=search)
            | Q(user__email__icontains=search)
            | Q(discord_handle__icontains=search)
        )

    missing_count = members.missing_email().count()  # emailless within the current filters
    if email_filter == "missing":
        members = members.missing_email()  # page rows now carry has_email + email_gap

    # Non-member users join the list only when no member-only filter is narrowing it.
    # The default status ("active") and "all" are non-narrowing so the default view
    # shows everyone; any other status, or a role/type/missing-email/agreement filter, hides
    # them (they have no such fields). Search still matches their email.
    member_only_filter_active = bool(
        role_filter
        or type_filter
        or email_filter == "missing"
        or agreement_filter
        or status_filter not in ("", "all", "active")
    )
    nonmembers = User.objects.none()
    if not member_only_filter_active:
        nonmembers = (
            User.objects.filter(member__isnull=True, is_superuser=False)
            .prefetch_related(_primary_email_prefetch("emailaddress_set"))
            .order_by("email", "username")
        )
        if search:
            nonmembers = nonmembers.filter(
                Q(emailaddress__email__icontains=search) | Q(username__icontains=search)
            ).distinct()

    person_list: Any = _PersonRowList(members, nonmembers)
    paginator = Paginator(person_list, 50)
    page = paginator.get_page(request.GET.get("page", 1))
    return render(
        request,
        "hub/admin/members.html",
        {
            **ctx,
            "page": page,
            # An admin previewing a lower role sees no Actions menu here (#1889): that role has no such page.
            "shows_member_actions": _viewing_as_admin(request),
            "status_filter": status_filter,
            "role_filter": role_filter,
            "type_filter": type_filter,
            "email_filter": email_filter,
            "agreement_filter": agreement_filter,
            "missing_count": missing_count,
            "member_only_filter_active": member_only_filter_active,
            "search": search,
            "status_choices": Member.Status.choices,
            "role_choices": Member.FogRole.choices,
            "type_choices": Member.MemberType.choices,
            "invite_form": InviteMemberForm(),
            "add_form": AddMemberForm(),
            **_invites_panel_context(),
        },
    )


def _member_orientation_rows(member: Member) -> list[dict[str, Any]]:
    """The Orientations tab's rows: completed bookings and hand-entered records, newest first.

    One shape for both so the template renders one list: the type (its owner reads off
    it), the day it happened (the slot's day for a booking, ``completed_on`` for a
    record), who ran it, and ``record`` set only for a record, the one kind the tab can
    remove (the dashboard's toggle owns a booking's completion).
    """
    rows: list[dict[str, Any]] = [
        {
            "orientation_type": booking.orientation_type,
            "completed_on": dj_timezone.localtime(booking.slot.starts_at).date(),
            "oriented_by": booking.oriented_by,
            "record": None,
            "remove_url": "",
        }
        for booking in member.orientation_bookings.completed().select_related(
            "slot", "oriented_by", "orientation_type__guild", "orientation_type__equipment"
        )
    ]
    rows.extend(
        {
            "orientation_type": record.orientation_type,
            "completed_on": record.completed_on,
            "oriented_by": record.oriented_by,
            "record": record,
            "remove_url": reverse("hub_admin_member_orientation_record_remove", args=[member.pk, record.pk]),
        }
        for record in member.orientation_records.with_related()
    )
    rows.sort(key=lambda row: row["completed_on"], reverse=True)
    return rows


def _render_member_edit(request: HttpRequest, member: Member, form: MemberAdminEditForm) -> HttpResponse:
    """Render the member edit page with every tab's context (the Details form bound or not)."""
    from core.events import settings_matrix

    orientation_form = OrientationRecordForm(member)
    user = member.user
    has_signed_in = bool(user and user.last_login)
    status_label, status_modifier = _person_status_badge(is_member=True, has_signed_in=has_signed_in)
    email_rows = (
        _email_rows(
            user,
            owner_pk=member.pk,
            set_primary="hub_admin_member_email_set_primary",
            toggle="hub_admin_member_email_toggle_verified",
            remove="hub_admin_member_email_remove",
        )
        if user
        else []
    )
    # Permissions tab: capability toggles (always) + this member's notification matrix
    # (only when they have a linked account to hold preferences on).
    cap_form = MemberCapabilitiesForm(
        initial=MemberCapabilitiesForm.initial_for(member), financials_locked=not financials.may_change(request.user)
    )
    notif_matrix = notif_channels = notif_channel_labels = notif_page_channels = None
    if user is not None:
        notif_matrix = settings_matrix.build_matrix(user)
        notif_page_channels = settings_matrix.page_editable_channels(notif_matrix)
        notif_channels = [(c, settings_matrix.CHANNEL_LABELS[c]) for c in settings_matrix.visible_channels(user)]
        notif_channel_labels = {channel.value: label for channel, label in notif_channels}

    agreement = member.agreement_acceptance
    guild_roles = member.guild_roles()
    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/admin/member_edit.html",
        {
            **ctx,
            "is_member": True,
            "member": member,
            "agreement": agreement,
            "form": form,
            # Read only: the member's Leadership Directory tabs and lines, edited on the editor (#564).
            "leadership_listings": LeadershipListing.objects.on_tabs_for(member),
            # The Badges toggles under it (#650): each gives or takes its badge at once.
            "badge_toggles": MemberBadgesForm(member).toggles(),
            "capabilities_form": cap_form,
            "password_sign_in_form": PasswordSignInForm(member),
            "instructor_description": Member.INSTRUCTOR_PERMISSION_DESCRIPTION,
            # Guild Roles (#968): every guild they lead or staff, each staff row's rename form, and the
            # Add to a Guild and Make Guild Lead pickers. The switches post to the Staff tab's own endpoint.
            "guild_roles": guild_roles,
            "staff_title_forms": [GuildStaffTitleForm(row) for roles in guild_roles for row in roles.staff],
            "guild_staff_form": MemberGuildStaffForm(member),
            "guild_lead_form": MemberGuildLeadForm(member),
            "notif_matrix": notif_matrix,
            "notif_page_channels": notif_page_channels,
            "notif_channels": notif_channels,
            "notif_channel_labels": notif_channel_labels,
            "person_name": member.full_legal_name or member.staff_label or "Member",
            "primary_email": member.primary_email,
            "has_signed_in": has_signed_in,
            "has_user": member.user_id is not None,
            "status_label": status_label,
            "status_modifier": status_modifier,
            "email_rows": email_rows,
            "email_add_form": _email_add_form(member),
            "email_add_url": reverse("hub_admin_member_email_add", args=[member.pk]),
            "send_login_invite_url": reverse("hub_admin_member_send_login_invite", args=[member.pk]),
            "orientation_rows": _member_orientation_rows(member),
            "orientation_form": orientation_form,
            "orientation_record_url": reverse("hub_admin_member_orientation_record", args=[member.pk]),
        },
    )


@fog_admin_required
def admin_member_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Hub-native tabbed edit page for a single Member (Details, Permissions, Notifications, Orientations, Emails).

    Three independent save forms, dispatched by a hidden ``form_id``: the Details form
    (role + profile), the Permissions capability toggles, and the Notifications tab's
    matrix (so an admin can edit a member's notification preferences for them). The
    Orientations tab's record and remove actions post to their own views and come back here.
    """
    member = get_object_or_404(Member, pk=pk)
    permissions_url = f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=permissions"

    if request.method == "POST":
        form_id = request.POST.get("form_id")
        if form_id == "capabilities":
            cap_form = MemberCapabilitiesForm(
                request.POST,
                initial=MemberCapabilitiesForm.initial_for(member),
                financials_locked=not financials.may_change(request.user),
            )
            if cap_form.is_valid():
                try:
                    member.sync_admin_capabilities(cap_form.selected(), granted_by=cast(User, request.user))
                except financials.FinancialsGrantError as exc:
                    messages.error(request, f"Nothing was saved. {exc}")
                else:
                    messages.success(request, "Saved admin capabilities.")
            return redirect(permissions_url)
        if form_id == "notifications":
            target = member.user
            if target is not None:
                return _save_notifications(request, target, permissions_url, actor=cast(User, request.user))
            return redirect(permissions_url)
        form = MemberAdminEditForm(request.POST, instance=member)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.save()
            # The field the admin changed wins: a new Status with the role left alone is not
            # overridden by the role the page pre-selected (#654).
            status_only = "status" in form.changed_data and "role" not in form.changed_data
            obj.apply_admin_role(
                form.cleaned_data["role"], keep_status=status_only, granted_by=cast(User, request.user)
            )
            display = obj.full_legal_name or obj.primary_email or f"member #{obj.pk}"
            messages.success(request, f"Saved {display}.")
            return redirect("hub_admin_members")
    else:
        form = MemberAdminEditForm(instance=member)
    return _render_member_edit(request, member, form)


@fog_admin_required
@require_POST
def admin_member_teaching_set(request: HttpRequest, pk: int) -> HttpResponse:
    """Grant or revoke the Instructor permission from the member edit Permissions tab.

    Grants/revokes the public instructor page AND teaching access together (the unified
    Instructor toggle). Full-page POST + Django message, matching this page's sibling actions.
    ``action`` must be ``grant`` or ``revoke``; anything else is a 400 (never
    reachable from the UI). Revoke's consequences are named in the confirm modal.
    """
    member = get_object_or_404(Member, pk=pk)
    action = request.POST.get("action", "")
    if action not in ("grant", "revoke"):
        return HttpResponseBadRequest("Unknown action.")
    # The account that pressed it is named in the permission row (#1361), a superuser with no
    # member record included.
    admin = cast(User, request.user)
    display = member.staff_label or member.full_legal_name or f"member #{member.pk}"
    if action == "grant":
        member.grant_instructor(by=admin)
        messages.success(request, f"Made {display} an instructor (public page + teaching access).")
    else:
        member.revoke_instructor(by=admin)
        messages.success(request, f"Removed instructor access for {display}.")
    return redirect(f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=permissions")


@fog_admin_required
@require_POST
def admin_member_password_sign_in(request: HttpRequest, pk: int) -> HttpResponse:
    """Turn password sign in on, change it, or turn it off, from the member edit Permissions tab (#1659).

    ``action=off`` (from the confirm modal) turns it off; anything else saves the section's form
    through :meth:`Member.set_password_sign_in`. A refused form comes back to the tab as messages,
    like the page's other full page POSTs.
    """
    member = get_object_or_404(Member.objects.select_related("user"), pk=pk)
    url = f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=permissions#password-sign-in"
    admin = cast(User, request.user)
    display = member.staff_label or member.full_legal_name or f"member #{member.pk}"
    if request.POST.get("action") == "off":
        member.turn_off_password_sign_in(by=admin)
        messages.success(request, f"Turned off password sign in for {display}. They sign in with login codes.")
        return redirect(url)
    was_on = member.may_sign_in_with_password
    form = PasswordSignInForm(member, request.POST)
    if not form.is_valid():
        _flash_form_errors(request, form)
        return redirect(url)
    member.set_password_sign_in(
        password=form.cleaned_data["password"], shared_device=form.cleaned_data["shared_device"], by=admin
    )
    messages.success(
        request,
        f"Saved password sign in for {display}." if was_on else f"Turned on password sign in for {display}.",
    )
    return redirect(url)


def _member_permissions_url(member: Member) -> str:
    return f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=permissions#guild-roles"


def _flash_form_errors(request: HttpRequest, form: BaseForm) -> None:
    """Each distinct error of a refused form as one message, for the full page POSTs that redirect back."""
    for error in dict.fromkeys(str(message) for field_errors in form.errors.values() for message in field_errors):
        messages.error(request, error)


@fog_admin_required
@require_POST
def admin_member_guild_staff_add(request: HttpRequest, pk: int) -> HttpResponse:
    """Add the member to any active guild's staff from their Permissions tab (#968).

    The same :meth:`Guild.add_staff` the Staff tab runs, so both pages show the same rows. With
    only Class Reviewer on, it turns that on for an existing staff member or adds them titled
    "Class Reviewer". A new Class Reviewer is emailed what it does (#1163); nothing else is sent.
    """
    member = get_object_or_404(Member, pk=pk)
    form = MemberGuildStaffForm(member, request.POST)
    if not form.is_valid():
        _flash_form_errors(request, form)
        return redirect(_member_permissions_url(member))
    guild = form.cleaned_data["guild"]
    staff = guild.add_staff(
        member,
        role=form.cleaned_data["role"] or "",
        custom_title=form.cleaned_data["custom_title"],
        class_reviewer=form.cleaned_data["class_reviewer"],
        granted_by=cast(User, request.user),
    )
    messages.success(request, _staff_added_message(member, guild, staff))
    return redirect(_member_permissions_url(member))


@fog_admin_required
@require_POST
def admin_member_guild_staff_edit(request: HttpRequest, pk: int, staff_pk: int) -> HttpResponse:
    """Change one of the member's staff rows to another role or custom title (#968)."""
    member = get_object_or_404(Member, pk=pk)
    staff = get_object_or_404(GuildStaffMembership.objects.select_related("guild"), pk=staff_pk, member=member)
    old_title = staff.display_title
    form = GuildStaffTitleForm(staff, request.POST)
    if not form.is_valid():
        _flash_form_errors(request, form)
        return redirect(_member_permissions_url(member))
    staff.retitle(form.cleaned_data["role"] or "", form.cleaned_data["custom_title"])
    messages.success(
        request, f"{member.staff_label} is now {staff.display_title} of {staff.guild.name} (was {old_title})."
    )
    return redirect(_member_permissions_url(member))


@fog_admin_required
@require_POST
def admin_member_guild_staff_remove(request: HttpRequest, pk: int, staff_pk: int) -> HttpResponse:
    """Remove one of the member's staff rows, exactly as the guild Staff tab's Remove does (#968)."""
    member = get_object_or_404(Member, pk=pk)
    staff = get_object_or_404(GuildStaffMembership.objects.select_related("guild"), pk=staff_pk, member=member)
    messages.success(request, _remove_staff(staff.guild, staff, changed_by=cast(User, request.user)))
    return redirect(_member_permissions_url(member))


@fog_admin_required
@require_POST
def admin_member_guild_lead_set(request: HttpRequest, pk: int) -> HttpResponse:
    """Make the member a guild's lead from their Permissions tab (#968).

    Runs :meth:`Guild.assign_lead`, replacing any lead (the picker names them) and flashing its
    warnings, as the Staff tab's Replace lead does.
    """
    member = get_object_or_404(Member, pk=pk)
    form = MemberGuildLeadForm(member, request.POST)
    if not form.is_valid():
        _flash_form_errors(request, form)
        return redirect(_member_permissions_url(member))
    guild = form.cleaned_data["guild"]
    previous = guild.guild_lead
    warnings = guild.assign_lead(member, changed_by=cast(User, request.user))
    message = f"{member.staff_label} is now the lead of {guild.name}."
    if previous is not None:
        message += f" {previous.staff_label} is no longer its lead."
    messages.success(request, message)
    for warning in warnings:
        messages.warning(request, warning)
    _flash_hidden_times(request, guild, previous, member)
    return redirect(_member_permissions_url(member))


@fog_admin_required
@require_POST
def admin_member_guild_lead_clear(request: HttpRequest, pk: int, guild_pk: int) -> HttpResponse:
    """Remove the member as lead of a guild they lead (#968); a guild they do not lead is a 404."""
    member = get_object_or_404(Member, pk=pk)
    guild = get_object_or_404(Guild, pk=guild_pk, guild_lead=member)
    guild.clear_lead(changed_by=cast(User, request.user))
    messages.success(request, f"{member.staff_label} is no longer the lead of {guild.name}.")
    _flash_hidden_times(request, guild, member, None)
    return redirect(_member_permissions_url(member))


@fog_admin_required
@require_POST
def admin_member_orientation_record(request: HttpRequest, pk: int) -> HttpResponse:
    """Record an orientation the member completed outside the booking flow (issue #465).

    Full-page POST + Django message + redirect to the Orientations tab, matching the
    page's sibling actions. A refused form comes back to the tab with the reason as a
    message: this URL is POST only, so re-rendering the page here would strand its other
    forms (none carry an explicit action) on a URL that refuses them. Silent by design:
    no email, no Discord, one activity row with the acting admin as actor.
    """
    member = get_object_or_404(Member, pk=pk)
    orientations_url = f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=orientations"
    form = OrientationRecordForm(member, request.POST)
    if not form.is_valid():
        for error in dict.fromkeys(str(message) for field_errors in form.errors.values() for message in field_errors):
            messages.error(request, error)
        return redirect(orientations_url)
    record = form.save(recorded_by=cast(User, request.user))
    messages.success(request, f"Recorded the {record.orientation_type.name} orientation for {member.staff_label}.")
    return redirect(orientations_url)


@fog_admin_required
@require_POST
def admin_member_orientation_record_remove(request: HttpRequest, pk: int, record_pk: int) -> HttpResponse:
    """Remove a hand-entered orientation record from the member edit Orientations tab.

    Only a record is removable here; a booking's completion is the dashboard's toggle.
    The gates close again at once. Silent like recording: one activity row, nothing sent.
    """
    member = get_object_or_404(Member, pk=pk)
    record = get_object_or_404(OrientationRecord.objects.with_related(), pk=record_pk, member=member)
    name = record.orientation_type.name
    record.remove(removed_by=cast(User, request.user))
    messages.success(request, f"Removed the {name} orientation record for {member.staff_label}.")
    return redirect(f"{reverse('hub_admin_member_edit', args=[member.pk])}?tab=orientations")


@fog_admin_required
def admin_user_edit(request: HttpRequest, user_pk: int) -> HttpResponse:
    """Edit page for a non-member User — same tabbed shell, "non-member user" mode.

    Details is read-only identity (no ``MemberAdminEditForm``); the Emails tab
    manages the user's allauth ``EmailAddress`` rows via the user-keyed endpoints.
    A user who actually has a Member is bounced to the member edit page so the two
    routes never disagree about which page owns a person.
    """
    user = get_object_or_404(User, pk=user_pk)
    member = Member.objects.filter(user=user).first()
    if member is not None:
        return redirect("hub_admin_member_edit", pk=member.pk)

    has_signed_in = bool(user.last_login)
    status_label, status_modifier = _person_status_badge(is_member=False, has_signed_in=has_signed_in)
    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/admin/member_edit.html",
        {
            **ctx,
            "is_member": False,
            "target_user": user,
            "person_name": user.get_full_name() or user.username,
            "primary_email": _user_primary_email(user),
            "has_signed_in": has_signed_in,
            "has_user": True,
            "status_label": status_label,
            "status_modifier": status_modifier,
            "email_rows": _email_rows(
                user,
                owner_pk=user.pk,
                set_primary="hub_admin_user_email_set_primary",
                toggle="hub_admin_user_email_toggle_verified",
                remove="hub_admin_user_email_remove",
            ),
            "email_add_form": _user_email_add_form(user),
            "email_add_url": reverse("hub_admin_user_email_add", args=[user.pk]),
        },
    )


@fog_admin_required
@require_POST
def admin_member_send_login_invite(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — email a not-signed-in member a first-time sign-in link.

    Calls the Phase-1 ``Member.send_login_invite`` (a distinct path from the
    "already a member" invite guard). From the member's page (HTMX) it returns 204 + a
    toast either way. A form that posts a same-host ``next`` (Site Activity's New Members
    tab, #1115) is sent back there with the same words as a message, so its row shows
    the stamp.
    """
    member = get_object_or_404(Member, pk=pk)
    message, level = _send_login_invite(member)
    if next_url := _safe_next_url(request):
        messages.add_message(request, messages.SUCCESS if level == "success" else messages.ERROR, message)
        return redirect(next_url)
    response = HttpResponse(status=204)
    trigger_toast(response, message, level)
    return response


def _send_login_invite(member: Member) -> tuple[str, str]:
    """Send ``member`` their sign-in link and stamp the welcome ledger when it left; (message, toast level)."""
    from core.events.channels import Channel

    try:
        result = member.send_login_invite()
    except ValueError as exc:
        return str(exc), "error"
    # "Did not raise" is not "was sent": core.email.send runs best_effort=True, so a
    # provider rejection is logged FAILED and swallowed. Reporting success there would
    # show a green toast for an email that never left, and — because this button targets
    # exactly the welcome automation's candidate set — the stamp below would drop the
    # member from that automation for good.
    if not any(channel is Channel.EMAIL for _, channel in result.delivered):
        return f"Could not send the login invite to {member.primary_email}.", "error"
    # Stamp the ledger so tomorrow's 6 AM run does not send the same person the same email.
    member.record_welcome_sent()
    return f"Login invite sent to {member.primary_email}.", "success"


def _email_rows(user: User, *, owner_pk: int, set_primary: str, toggle: str, remove: str) -> list[dict[str, Any]]:
    """A user's allauth EmailAddress rows (primary first) with per-row action URLs.

    Shared by the member-keyed and user-keyed edit pages so the Emails tab renders
    one list regardless of whether the person is a Member or a non-member User.
    """
    return [
        {
            "obj": ea,
            "set_primary_url": reverse(set_primary, args=[owner_pk, ea.pk]),
            "toggle_url": reverse(toggle, args=[owner_pk, ea.pk]),
            "remove_url": reverse(remove, args=[owner_pk, ea.pk]),
        }
        for ea in EmailAddress.objects.filter(user=user).order_by("-primary", "email")
    ]


def _email_add_form(member: Member, data: Any = None) -> Any:
    """AddEmailAliasForm bound to the member's user, or None if no linked user."""
    if member.user_id is None:
        return None
    from membership.forms import AddEmailAliasForm

    return AddEmailAliasForm(data, user=member.user)


def _user_email_add_form(user: User, data: Any = None) -> Any:
    """AddEmailAliasForm bound to a non-member User."""
    from membership.forms import AddEmailAliasForm

    return AddEmailAliasForm(data, user=user)


def _apply_alias_action(request: HttpRequest, user: User, email_pk: int, action: Any) -> None:
    """Run an ``email_aliases`` mutation on one of the user's addresses and flash it."""
    alias = get_object_or_404(EmailAddress, pk=email_pk, user=user)
    for level, msg in action(alias):
        getattr(messages, level)(request, msg)


def _email_member_or_redirect(pk: int) -> tuple[Member | None, HttpResponse | None]:
    """Fetch the member for an email action; redirect back to edit if no linked user."""
    member = get_object_or_404(Member, pk=pk)
    if member.user_id is None:
        return None, redirect("hub_admin_member_edit", pk=member.pk)
    return member, None


@fog_admin_required
@require_POST
def admin_member_email_add(request: HttpRequest, pk: int) -> HttpResponse:
    """POST-only — add a verified, non-primary email alias to a member from the hub edit page."""
    from membership import email_aliases

    member, early = _email_member_or_redirect(pk)
    if member is None:
        return cast(HttpResponse, early)

    form = _email_add_form(member, request.POST)
    if form.is_valid():
        for level, msg in email_aliases.add_alias(member.user, form.cleaned_data["email"]):
            getattr(messages, level)(request, msg)
    else:
        # AddEmailAliasForm has a single required ``email`` field, so an invalid
        # form always carries an email error.
        messages.error(request, form.errors["email"][0])
    return redirect("hub_admin_member_edit", pk=member.pk)


@fog_admin_required
@require_POST
def admin_member_email_remove(request: HttpRequest, pk: int, email_pk: int) -> HttpResponse:
    """POST-only — remove an email alias from a member (with the lock-out safety rules)."""
    from membership import email_aliases

    member, early = _email_member_or_redirect(pk)
    if member is None:
        return cast(HttpResponse, early)

    _apply_alias_action(request, cast(User, member.user), email_pk, email_aliases.remove_alias)
    return redirect("hub_admin_member_edit", pk=member.pk)


@fog_admin_required
@require_POST
def admin_member_email_set_primary(request: HttpRequest, pk: int, email_pk: int) -> HttpResponse:
    """POST-only — promote a verified alias to the member's primary email."""
    from membership import email_aliases

    member, early = _email_member_or_redirect(pk)
    if member is None:
        return cast(HttpResponse, early)

    _apply_alias_action(request, cast(User, member.user), email_pk, email_aliases.set_primary)
    return redirect("hub_admin_member_edit", pk=member.pk)


@fog_admin_required
@require_POST
def admin_member_email_toggle_verified(request: HttpRequest, pk: int, email_pk: int) -> HttpResponse:
    """POST-only — flip the verified flag on a member's email alias."""
    from membership import email_aliases

    member, early = _email_member_or_redirect(pk)
    if member is None:
        return cast(HttpResponse, early)

    _apply_alias_action(request, cast(User, member.user), email_pk, email_aliases.toggle_verified)
    return redirect("hub_admin_member_edit", pk=member.pk)


def _email_user_or_redirect(user_pk: int) -> tuple[User | None, HttpResponse | None]:
    """Fetch the non-member User for an email action; bounce to member edit if linked."""
    user = get_object_or_404(User, pk=user_pk)
    member = Member.objects.filter(user=user).first()
    if member is not None:
        return None, redirect("hub_admin_member_edit", pk=member.pk)
    return user, None


@fog_admin_required
@require_POST
def admin_user_email_add(request: HttpRequest, user_pk: int) -> HttpResponse:
    """POST-only — add a verified, non-primary alias to a non-member User."""
    from membership import email_aliases

    user, early = _email_user_or_redirect(user_pk)
    if user is None:
        return cast(HttpResponse, early)

    form = _user_email_add_form(user, request.POST)
    if form.is_valid():
        for level, msg in email_aliases.add_alias(user, form.cleaned_data["email"]):
            getattr(messages, level)(request, msg)
    else:
        messages.error(request, form.errors["email"][0])
    return redirect("hub_admin_user_edit", user_pk=user.pk)


@fog_admin_required
@require_POST
def admin_user_email_remove(request: HttpRequest, user_pk: int, email_pk: int) -> HttpResponse:
    """POST-only — remove an alias from a non-member User (with the lock-out safety rules)."""
    from membership import email_aliases

    user, early = _email_user_or_redirect(user_pk)
    if user is None:
        return cast(HttpResponse, early)

    _apply_alias_action(request, user, email_pk, email_aliases.remove_alias)
    return redirect("hub_admin_user_edit", user_pk=user.pk)


@fog_admin_required
@require_POST
def admin_user_email_set_primary(request: HttpRequest, user_pk: int, email_pk: int) -> HttpResponse:
    """POST-only — promote a verified alias to a non-member User's primary email."""
    from membership import email_aliases

    user, early = _email_user_or_redirect(user_pk)
    if user is None:
        return cast(HttpResponse, early)

    _apply_alias_action(request, user, email_pk, email_aliases.set_primary)
    return redirect("hub_admin_user_edit", user_pk=user.pk)


@fog_admin_required
@require_POST
def admin_user_email_toggle_verified(request: HttpRequest, user_pk: int, email_pk: int) -> HttpResponse:
    """POST-only — flip the verified flag on a non-member User's email alias."""
    from membership import email_aliases

    user, early = _email_user_or_redirect(user_pk)
    if user is None:
        return cast(HttpResponse, early)

    _apply_alias_action(request, user, email_pk, email_aliases.toggle_verified)
    return redirect("hub_admin_user_edit", user_pk=user.pk)


def _invites_panel_context() -> dict[str, Any]:
    """Split the invites card into its default rows and the collapsed expired ones.

    ``invites`` are what show by default (pending + recently-accepted); ``expired_invites``
    are un-accepted invites past the expiry window, hidden behind a count so the panel
    isn't a wall of dead invites. Both derive from the one ``for_management_panel`` query,
    partitioned in Python via the cheap ``is_expired`` property (no extra DB hits).
    """
    from core.models import Invite

    panel = list(Invite.objects.for_management_panel())
    return {
        "invites": [invite for invite in panel if not invite.is_expired],
        "expired_invites": [invite for invite in panel if invite.is_expired],
    }


def _render_invites_panel(request: HttpRequest) -> HttpResponse:
    """Render the swappable outstanding-invites panel with a fresh queryset."""
    return render(request, "hub/admin/_invites_panel.html", _invites_panel_context())


@fog_admin_required
@require_POST
def admin_member_invite(request: HttpRequest) -> HttpResponse:
    """Send a single invite (HTMX) — re-renders the invites panel plus a toast.

    Reuses InviteMemberForm for validation and Invite.create_and_send for the work.
    On success returns the refreshed panel (200, swaps #invites-list); on a validation
    error or a create_and_send ValueError returns 204 so HTMX makes no swap and the
    form stays open, carrying the message as an error toast.
    """
    from core.models import Invite
    from membership.forms import InviteMemberForm

    form = InviteMemberForm(request.POST)
    if not form.is_valid():
        response = HttpResponse(status=204)
        trigger_toast(response, str(form.errors["email"][0]), "error")
        return response

    email = form.cleaned_data["email"]
    try:
        Invite.create_and_send(email=email, invited_by=request.user)
    except ValueError as exc:
        response = HttpResponse(status=204)
        trigger_toast(response, str(exc), "error")
        return response

    response = _render_invites_panel(request)
    trigger_toast(response, f"Invite sent to {email}.", "success")
    return response


@fog_admin_required
@require_POST
def admin_member_create(request: HttpRequest) -> HttpResponse:
    """Create a member directly (HTMX), no invite and no email.

    Mirrors the invite flow's gating and POST-only shape. On a valid form the member
    is created and we hand the browser a full navigation back to the members list
    (``HX-Redirect``) carrying a success message, so the new person shows up in the
    table straight away. On a validation error we re-render just the form partial
    (200, swaps itself) so the typed values and field errors survive.
    """
    from membership.forms import AddMemberForm

    form = AddMemberForm(request.POST)
    if not form.is_valid():
        return render(request, "hub/admin/_add_member_form.html", {"add_form": form})

    member = form.create_member()
    messages.success(request, f"Added {member.staff_label} to the roster.")
    response = HttpResponse(status=204)
    response["HX-Redirect"] = reverse("hub_admin_members")
    return response


@fog_admin_required
@require_POST
def admin_invite_resend(request: HttpRequest, pk: int) -> HttpResponse:
    """Re-fire the invite email for an un-accepted invite (HTMX) — refreshed panel + toast."""
    from core.models import Invite

    invite = get_object_or_404(Invite, pk=pk)
    if not invite.is_pending:
        response = HttpResponse(status=204)
        trigger_toast(response, "That invite was already accepted.", "error")
        return response

    invite.send_invite_email()
    response = _render_invites_panel(request)
    trigger_toast(response, f"Invite resent to {invite.email}.", "success")
    return response


@fog_admin_required
@require_POST
def admin_invite_revoke(request: HttpRequest, pk: int) -> HttpResponse:
    """Revoke an un-accepted invite (full-page POST from confirm_modal) — redirect + message."""
    from core.models import Invite

    invite = get_object_or_404(Invite, pk=pk)
    email = invite.email
    try:
        invite.revoke()
        messages.success(request, f"Revoked the invite for {email}.")
    except ValueError as exc:
        messages.error(request, str(exc))
    return redirect("hub_admin_members")


@fog_admin_required
@require_POST
def admin_invite_clear_expired(request: HttpRequest) -> HttpResponse:
    """Revoke every expired invite at once (HTMX) — refreshed panel + toast."""
    from core.models import Invite

    count = Invite.objects.clear_expired()
    response = _render_invites_panel(request)
    noun = "invite" if count == 1 else "invites"
    trigger_toast(response, f"Cleared {count} expired {noun}.", "success")
    return response


def _legacy_instructor_sync_status() -> tuple[list[dict[str, object]], int]:
    """Return instructor match stats for Manage CMS.

    For each member with an instructor slug, count how many ClassOfferings came
    from the legacy CMS (legacy_cms_id set) and have that member linked as instructor.
    """
    from classes.models import ClassOffering

    from membership.models import Member as MemberModel

    rows = []
    for member in MemberModel.objects.filter(instructor_slug__gt="").order_by("full_legal_name"):
        matched = ClassOffering.objects.filter(legacy_cms_id__gt="").for_instructor(member).count()
        rows.append(
            {
                "instructor": member,
                "matched": matched,
            }
        )
    # Also count unmatched offerings (has legacy_cms_id but nobody listed as its instructor)
    unmatched = ClassOffering.objects.filter(legacy_cms_id__gt="", instructor_rows__isnull=True).count()
    return rows, unmatched


# The Monthly Update page's submit buttons (``action``, hub/monthly_update_views.py), also how Site
# Settings knows a stale release form posted to it (#922, #1778).
_RELEASE_ACTIONS = frozenset({"announce_preview", "announce_send", "announce_test"})


def _discord_editor_querysets() -> tuple[Any, Any]:
    """Querysets backing the Discord tab's emoji map (D2) and per-guild role table (D3)."""
    from membership.models import DiscordGuildEmoji

    return DiscordGuildEmoji.objects.all(), Guild.objects.filter(is_active=True).order_by("name")


def _automation_jobstate_queryset() -> Any:
    """State rows for every registry job: an always on job (``bill_tabs``) binds a row too, for its
    frequency, though its form has no toggle (#1427). Seeds any missing rows first so the formset
    always has one to bind (feeds pattern; the panel is always in the DOM). A retired job's row
    stays out, because it has no card to post it."""
    from core.models import ScheduledJobState
    from core.scheduled_jobs import JOBS_BY_KEY

    ScheduledJobState.objects.sync_registry()
    return ScheduledJobState.objects.filter(task_key__in=list(JOBS_BY_KEY))


def _feature_switch_queryset() -> Any:
    """State rows for every registry feature, seeding any that are missing first so the formset
    always has a row to bind (the Automations pattern; the panel is always in the DOM).

    A retired feature's row stays in the table but has no card, so it stays out of the formset:
    bound but never posted, it would fail as a required field and block Save (#1171).
    """
    from core.features import FEATURES_BY_KEY
    from core.models import FeatureSwitch

    FeatureSwitch.objects.sync_registry()
    return FeatureSwitch.objects.filter(feature_key__in=FEATURES_BY_KEY)


def _build_feature_rows(formset: Any, bound_add: FeatureAccessAddForm | None = None) -> list[dict[str, Any]]:
    """Pair every registry feature with its bound form, matched by ``feature_key`` and never by
    position, so Manage Features loops once. ``is_on`` is precomputed because the template needs
    the CURRENT saved state for the muted styling, which a bound form's raw data does not give.

    Each row also carries its chosen people (#1815) and, while its saved state is Admins and chosen
    people, the add form whose picker lists every active member not yet chosen. ``bound_add`` is a
    refused add, shown again with its error on its own card. Two queries for the people and the
    member list, and the member list only when some feature is in that state.
    """
    from core.features import FEATURES, FeatureState
    from core.models import FeatureAccess
    from membership.forms import member_picker_labels

    forms_by_key = {form.instance.feature_key: form for form in formset.forms}
    people: dict[str, list[Any]] = {}
    for access in FeatureAccess.objects.select_related("member"):
        people.setdefault(access.feature_key, []).append(access)
    saved = {key: form.instance.state for key, form in forms_by_key.items()}
    labels: dict[str, Member] = {}
    if FeatureState.CHOSEN in saved.values():
        labels = member_picker_labels(Member.objects.active().without_hidden().order_by("full_legal_name", "pk"))
    rows: list[dict[str, Any]] = []
    for feature in FEATURES:
        form = forms_by_key.get(feature.key)
        # Admins and chosen people is not muted: the feature is in use, by the people on the card.
        is_on = form is not None and form.instance.state in (FeatureState.ON, FeatureState.CHOSEN)
        chosen = people.get(feature.key, [])
        add_form = None
        if saved.get(feature.key) == FeatureState.CHOSEN:
            if bound_add is not None and bound_add.feature_key == feature.key:
                add_form = bound_add
            else:
                taken = {access.member_id for access in chosen}
                add_form = FeatureAccessAddForm(
                    feature_key=feature.key,
                    labels={label: member for label, member in labels.items() if member.pk not in taken},
                )
        rows.append({"feature": feature, "form": form, "is_on": is_on, "people": chosen, "add_form": add_form})
    return rows


def _unmatched_row_errors(formset: Any, key_field: str) -> list[str]:
    """The errors of every bound row that matched no card, so a hidden row never blocks Save unseen.

    The cards match rows by registry key, so a row posted with a pk that no longer exists (a page
    left open while the row was removed) binds a new, keyless instance and sits under no card.

    Args:
        formset: the Features or Automations formset.
        key_field: the instance field the cards match on (``feature_key`` or ``task_key``).

    Returns:
        Each such row's messages, in row order; empty for an unbound or clean formset.
    """
    return [
        message
        for form in formset.forms
        if not getattr(form.instance, key_field)
        for messages in form.errors.values()
        for message in messages
    ]


def _save_feature_formset(formset: Any, user: User) -> None:
    """Save a valid Features formset through :meth:`FeatureSwitch.save_change`, which stamps who
    changed each row and logs a state change: the question somebody always asks afterwards."""
    for row in formset.save(commit=False):
        row.save_change(by=user)


def _build_automation_rows(formset: Any) -> list[dict[str, Any]]:
    """Pair every registry job with its bound form (matched by ``task_key``, never by position —
    §11 #4), its frequency menu when it has one, and its latest run, so the Automations page loops once."""
    from core.models import ScheduledTaskRun
    from core.scheduled_jobs import SCHEDULED_JOBS

    forms_by_key = {form.instance.task_key: form for form in formset.forms}
    latest = ScheduledTaskRun.objects.latest_per_task()
    rows: list[dict[str, Any]] = []
    for job in SCHEDULED_JOBS:
        form = forms_by_key.get(job.key)
        frequency = form["cadence"] if form is not None and "cadence" in form.fields else None
        rows.append({"job": job, "form": form, "frequency": frequency, "last_run": latest.get(job.key)})
    return rows


def _persist_automation_toggles(request: HttpRequest) -> None:
    """Persist the Automations page's toggle edits that ride along a Run-now POST (Decision 7):
    clicking Run now must not silently discard an unsaved toggle flip.

    Saves ONLY the per-job jobstate formset and writes no other setting. The bill_tabs confirm
    modal posts only ``run_job`` + csrf (no management form), so the ``jobstates-TOTAL_FORMS`` marker is absent and this is a
    no-op; a Run now from the page posts its form and we persist just its toggles. Never blocks
    or messages."""
    if "jobstates-TOTAL_FORMS" not in request.POST:
        return
    formset = ScheduledJobStateFormSet(request.POST, queryset=_automation_jobstate_queryset(), prefix="jobstates")
    if formset.is_valid():
        formset.save()


def _handle_run_job(request: HttpRequest) -> HttpResponse:
    """Run one scheduled job now (Decision 1/4/7). Resolves the job from the registry — an unknown
    key errors with no dispatch — persists any unsaved toggle edits first, then runs the command
    with NO ``--force`` inside ``record_run``. A raising command becomes a FAILED run + an error
    message, never a 500. A job that refuses while switched off leaves no run and says so (#1943)."""
    from django.core.management import call_command

    from core.scheduled_jobs import JOBS_BY_KEY, JobSwitchedOffError, Trigger, record_run

    key = request.POST.get("run_job", "")
    redirect_url = reverse("hub_admin_automations")
    job = JOBS_BY_KEY.get(key)
    if job is None:
        messages.error(request, f"Unknown automation '{key}'.")
        return redirect(redirect_url)

    _persist_automation_toggles(request)
    try:
        with record_run(job.key, trigger=Trigger.MANUAL, actor=request.user if request.user.is_authenticated else None):
            call_command(job.command)
        messages.success(request, f"Ran {job.name}.")
    except JobSwitchedOffError as exc:
        messages.warning(request, str(exc))
    except Exception as exc:  # noqa: BLE001 — surface any command failure as a message, never a 500
        messages.error(request, f"Ran {job.name} — failed: {exc}")
    return redirect(redirect_url)


@fog_admin_required
def admin_member_agreement(request: HttpRequest) -> HttpResponse:
    """The Member Agreement page (#922, once a Site Settings tab): enforce it, its URL and its edition.

    Saves :class:`hub.forms.MemberAgreementSettingsForm` alone, so no other setting is touched; an
    invalid save re-renders with the errors and what was typed.
    """
    config = SiteConfiguration.load()
    form = MemberAgreementSettingsForm(request.POST if request.method == "POST" else None, instance=config)
    if form.is_valid():
        form.save()
        messages.success(request, "Member Agreement saved.")
        return redirect("hub_admin_member_agreement")
    active = Member.objects.active()
    return render(
        request,
        "hub/admin/member_agreement.html",
        {
            **_get_hub_context(request),
            "form": form,
            "active_members_count": active.count(),
            # The figure printed directly above the version field, so it has to mean "accepted the
            # edition named there"; otherwise setting a version reports the re-consent as already done.
            "accepted_members_count": active.accepted_current_agreement().count(),
        },
    )


def _render_manage_features(
    request: HttpRequest, form: Any, formset: Any, bound_add: FeatureAccessAddForm | None = None
) -> HttpResponse:
    return render(
        request,
        "hub/admin/manage_features.html",
        {
            **_get_hub_context(request),
            "form": form,
            "feature_formset": formset,
            "feature_rows": _build_feature_rows(formset, bound_add),
            "unmatched_row_errors": _unmatched_row_errors(formset, "feature_key"),
        },
    )


@fog_admin_required
def admin_manage_features(request: HttpRequest) -> HttpResponse:
    """Manage Features (#922, once Site Settings' Features tab): the feature cards and the flat switches.

    One Save posts both :class:`hub.forms.ManageFeaturesForm` and the ``features`` formset, and
    either one invalid saves neither, so the page re-renders with every typed value and its errors.
    A card in the Admins and chosen people state also lists its chosen people (#1815), added and
    removed by :func:`admin_feature_people_add` and :func:`admin_feature_people_remove`.
    """
    config = SiteConfiguration.load()
    queryset = _feature_switch_queryset()
    if request.method == "POST":
        form = ManageFeaturesForm(request.POST, instance=config)
        formset = FeatureSwitchFormSet(request.POST, queryset=queryset, prefix="features")
        if form.is_valid() and formset.is_valid():
            form.save()
            _save_feature_formset(formset, cast(User, request.user))  # fog_admin_required: never anonymous
            messages.success(request, "Features saved.")
            return redirect("hub_admin_features")
    else:
        form = ManageFeaturesForm(instance=config)
        formset = FeatureSwitchFormSet(queryset=queryset, prefix="features")
    return _render_manage_features(request, form, formset)


def _feature_or_404(key: str) -> Any:
    from core.features import FEATURES_BY_KEY

    feature = FEATURES_BY_KEY.get(key)
    if feature is None:
        raise Http404("No such feature.")
    return feature


@fog_admin_required
@require_POST
def admin_feature_people_add(request: HttpRequest, key: str) -> HttpResponse:
    """Add the member picked on a feature's Manage Features card to its chosen people (#1815).

    A name that matches nobody renders Manage Features again (200) with the error on that card.
    """
    from core import feature_access
    from core.models import FeatureAccess
    from membership.forms import member_picker_labels

    feature = _feature_or_404(key)
    taken = set(FeatureAccess.objects.filter(feature_key=key).values_list("member_id", flat=True))
    labels = member_picker_labels(
        Member.objects.active().without_hidden().exclude(pk__in=taken).order_by("full_legal_name", "pk")
    )
    add_form = FeatureAccessAddForm(request.POST, feature_key=key, labels=labels)
    if not add_form.is_valid():
        config = SiteConfiguration.load()
        formset = FeatureSwitchFormSet(queryset=_feature_switch_queryset(), prefix="features")
        return _render_manage_features(request, ManageFeaturesForm(instance=config), formset, add_form)
    member = add_form.cleaned_data["member"]
    feature_access.grant(key, member, by=cast(User, request.user))
    messages.success(request, f"{member.staff_label} can use {feature.name} now.")
    return redirect("hub_admin_features")


@fog_admin_required
@require_POST
def admin_feature_people_remove(request: HttpRequest, key: str, member_pk: int) -> HttpResponse:
    """Take one member off a feature's chosen people, after the card's confirm (#1815).

    They lose the feature on their next request while it stays in the Admins and chosen people state.
    """
    from core import feature_access

    feature = _feature_or_404(key)
    member = get_object_or_404(Member, pk=member_pk)
    if feature_access.revoke(key, member, by=cast(User, request.user)):
        messages.success(request, f"{member.staff_label} no longer has {feature.name}.")
    return redirect("hub_admin_features")


@fog_admin_required
def admin_automations(request: HttpRequest) -> HttpResponse:
    """The Automations page (#922, once a Site Settings tab): every scheduled job, its switch and Run now.

    Save writes the job switches and nothing else. Run now is handled first, like it always was,
    and keeps the switches typed beside it (:func:`_persist_automation_toggles`).
    """
    queryset = _automation_jobstate_queryset()
    if request.method == "POST":
        if "run_job" in request.POST:
            return _handle_run_job(request)
        formset = ScheduledJobStateFormSet(request.POST, queryset=queryset, prefix="jobstates")
        if formset.is_valid():
            formset.save()
            messages.success(request, "Automations saved.")
            return redirect("hub_admin_automations")
    else:
        formset = ScheduledJobStateFormSet(queryset=queryset, prefix="jobstates")
    return render(
        request,
        "hub/admin/automations.html",
        {
            **_get_hub_context(request),
            "jobstate_formset": formset,
            "automation_rows": _build_automation_rows(formset),
            "unmatched_row_errors": _unmatched_row_errors(formset, "task_key"),
        },
    )


@fog_admin_required
def admin_manage_cms(request: HttpRequest) -> HttpResponse:
    """Manage CMS (#922, once Site Settings' CMS tab): the instructor discount code switches and
    the instructor match table.

    Save writes :class:`hub.forms.ManageCmsForm` alone.
    """
    config = SiteConfiguration.load()
    form = ManageCmsForm(request.POST if request.method == "POST" else None, instance=config)
    if form.is_valid():
        form.save()
        messages.success(request, "CMS settings saved.")
        return redirect("hub_admin_cms")
    instructor_sync_rows, legacy_cms_unmatched = _legacy_instructor_sync_status()
    return render(
        request,
        "hub/admin/manage_cms.html",
        {
            **_get_hub_context(request),
            "form": form,
            "config": config,
            "instructor_sync_rows": instructor_sync_rows,
            "legacy_cms_unmatched": legacy_cms_unmatched,
        },
    )


@fog_admin_required
def admin_automation_history(request: HttpRequest, key: str) -> HttpResponse:
    """Every run of one automation, each with the actions it took (#898), plus admins' clicks."""
    from django.core.paginator import Paginator

    from core.models import AutomationAction, ScheduledTaskRun
    from core.scheduled_jobs import JOBS_BY_KEY
    from membership.models import DISCORD_REMOVAL_TASK_KEY, DiscordRemoval

    if key not in JOBS_BY_KEY:
        raise Http404(f"No automation '{key}'.")
    # Two lists, one pager: ?list=other pages the actions outside a run, the default pages the runs.
    showing_other = request.GET.get("list") == "other"
    rows = (
        AutomationAction.objects.filter(task_key=key, run__isnull=True).select_related("member", "actor")
        if showing_other
        else ScheduledTaskRun.objects.history_for(key)
    )
    context = {
        "job": JOBS_BY_KEY[key],
        "page": Paginator(rows, 50 if showing_other else 25).get_page(request.GET.get("page")),
        "showing_other": showing_other,
        "base_params": "list=other" if showing_other else "",
        "open_removals": (
            DiscordRemoval.objects.open().select_related("member").order_by("warn_on", "pk")
            if key == DISCORD_REMOVAL_TASK_KEY
            else None
        ),
    }
    return render(request, "hub/admin/automation_history.html", context)


@fog_admin_required
@require_POST
def admin_discord_removal_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """Keep a queued person on the Discord: an admin's special agreement (#898)."""
    from membership.models import DISCORD_REMOVAL_TASK_KEY, DiscordRemoval, RemovalNotOpenError

    try:
        removal = DiscordRemoval.objects.cancel_locked(pk, by=request.user)
    except DiscordRemoval.DoesNotExist as exc:
        raise Http404(f"No removal {pk}.") from exc
    except RemovalNotOpenError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Cancelled. {removal.subject} stays on the Discord.")
    return redirect("hub_admin_automation_history", key=DISCORD_REMOVAL_TASK_KEY)


# The Site Settings fields that drive the pinned #important-info Discord post; changing any
# of them on save re-syncs the post in place.
_INFO_POST_FIELDS = frozenset({"discord_info_channel_id", "discord_info_message_id", "discord_info_links_content"})


def _sync_info_post_if_changed(request: HttpRequest, form: SiteSettingsForm) -> None:
    """Push the #important-info pinned post after a save that touched its fields.

    Runs only when one of :data:`_INFO_POST_FIELDS` actually changed (an unrelated tab's
    save never calls Discord). A Discord failure surfaces loudly as an admin-facing error
    message — the local content is already saved, so the admin can just hit Save again.
    """
    from core.integrations.discord_channel import DiscordChannelError

    from hub.discord_info_post import sync_info_post

    if not _INFO_POST_FIELDS & set(form.changed_data):
        return
    try:
        sync_info_post()
    except DiscordChannelError as exc:
        messages.error(
            request,
            f"Settings saved, but updating the pinned #important-info Discord post failed: {exc}",
        )


def _save_site_settings(
    request: HttpRequest, config: Any, feed_queryset: Any, active_tab: str
) -> tuple[HttpResponse | None, SiteSettingsForm, Any, Any, Any]:
    """Bind + save the settings form, calendar formset, and (Discord tab only) the emoji
    map + per-guild role formsets. Returns ``(redirect_or_none, form, feed_formset,
    emoji_formset, role_formset)``.

    The Discord formsets are bound + validated + saved ONLY when the Discord tab posted
    (``submitted_tab == "discord"``) so saving any other tab never requires the Discord
    management forms; on a Discord validation error the bound formsets are returned so no
    typed value is lost.
    """
    emoji_queryset, role_queryset = _discord_editor_querysets()
    is_discord = request.POST.get("submitted_tab") == "discord"
    form = SiteSettingsForm(request.POST, request.FILES, instance=config)
    feed_formset = CalendarFeedFormSet(request.POST, queryset=feed_queryset, prefix="feeds")
    if is_discord:
        emoji_formset = DiscordGuildEmojiFormSet(request.POST, queryset=emoji_queryset, prefix="emoji")
        role_formset = GuildRoleFormSet(request.POST, queryset=role_queryset, prefix="guildroles")
    else:
        emoji_formset = DiscordGuildEmojiFormSet(queryset=emoji_queryset, prefix="emoji")
        role_formset = GuildRoleFormSet(queryset=role_queryset, prefix="guildroles")

    discord_ok = (emoji_formset.is_valid() and role_formset.is_valid()) if is_discord else True
    if (
        form.is_valid()
        and feed_formset.is_valid()
        and discord_ok
        and form.check_discord_role_ids(role_formset if is_discord else None)
    ):
        form.save()
        _sync_info_post_if_changed(request, form)
        instances = feed_formset.save(commit=False)
        for obj in feed_formset.deleted_objects:
            obj.delete()
        for inst in instances:
            # Skip blank "+ Add" rows the user never filled in.
            if not inst.name and not inst.ical_url:
                continue
            inst.save()
        if is_discord:
            emoji_instances: list[Any] = emoji_formset.save(commit=False)
            for emoji_obj in emoji_formset.deleted_objects:
                emoji_obj.delete()
            for emoji_inst in emoji_instances:
                # Skip blank "+ Add" rows the user never filled in.
                if not emoji_inst.emoji:
                    continue
                emoji_inst.save()
            role_formset.save()
        messages.success(request, "Site settings saved.")
        target_tab = request.POST.get("submitted_tab", active_tab)
        return (
            redirect(f"{reverse('hub_admin_site_settings')}?tab={target_tab}"),
            form,
            feed_formset,
            emoji_formset,
            role_formset,
        )
    _report_failed_save(request, form, is_discord=is_discord)
    return None, form, feed_formset, emoji_formset, role_formset


def _report_failed_save(request: HttpRequest, form: SiteSettingsForm, *, is_discord: bool) -> None:
    """Put a failed save's errors where they will be seen.

    The page shows no form level errors, so each one (a hidden guild's clashing Discord role
    id, #1148) goes out as a message; then an error on a Discord field behind another tab is
    pointed out (:func:`_point_to_hidden_discord_error`).
    """
    for error in form.non_field_errors():
        messages.error(request, str(error))
    _point_to_hidden_discord_error(request, form, is_discord=is_discord)


def _point_to_hidden_discord_error(request: HttpRequest, form: SiteSettingsForm, *, is_discord: bool) -> None:
    """Say so when a save failed on a Discord field while another tab was showing.

    The page re-renders on the tab that was showing, so the error would otherwise sit unseen.
    """
    if not is_discord and any(name.startswith("discord_") for name in form.errors):
        messages.error(request, "Nothing was saved. Fix the highlighted field on the Discord tab.")


_SITE_SETTINGS_TABS = frozenset({"brand", "general", "calendar", "emails", "discord"})

# The Site Settings tabs that became their own pages (#922), by tab key, each with its page's URL name.
_MOVED_SETTINGS_TABS = {
    "features": "hub_admin_features",
    "member-agreement": "hub_admin_member_agreement",
    "automations": "hub_admin_automations",
    "legacy-cms": "hub_admin_cms",
}


def _resolve_site_settings_tab(request: HttpRequest) -> tuple[str, HttpResponse | None]:
    """The Site Settings tab to render, plus a redirect that pre-empts rendering at all.

    ``?tab=slideshow`` is an old bookmark: the Slideshow admin is its own page now, so it
    302s there rather than silently landing on General. ``?tab=announcements`` is another
    (#922): that tab moved onto the Email Members page, and its ``&draft=release`` onto the
    Release Update page. So are the four tabs in :data:`_MOVED_SETTINGS_TABS`, each now its own
    page. Those redirect on GET only; a POST is :func:`_moved_settings_post`'s.

    Args:
        request: The current request.

    Returns:
        ``(tab, None)`` to render that tab, or ``(tab, redirect)`` to send the admin elsewhere.
    """
    tab = request.GET.get("tab", "general")
    if tab == "slideshow":
        return tab, redirect("hub_admin_slideshow")
    # GET only: a form loaded from the old URL still posts to it, and that POST must reach the release
    # hand-off or the settings save in admin_site_settings rather than turn into a GET and lose its input.
    if tab == "announcements" and request.method == "GET":
        return tab, redirect(
            "hub_email_members_release" if request.GET.get("draft") == "release" else "hub_announcements"
        )
    if tab in _MOVED_SETTINGS_TABS and request.method == "GET":
        return tab, redirect(_MOVED_SETTINGS_TABS[tab])
    return (tab if tab in _SITE_SETTINGS_TABS else "general"), None


def _moved_settings_post(request: HttpRequest) -> HttpResponse | None:
    """Hand a POST from a Site Settings page loaded before its tabs moved on to the page that owns it now.

    The 307 keeps the method and the body, so the new page saves or runs what was sent; read here
    as a settings save it would drop every field Site Settings no longer has. Release actions go to
    the Release Update page (#920), Run now to Automations, and a save from a moved tab to that tab's page (#922). ``submitted_tab`` names the
    tab that was showing; the page's own ``?tab=`` stands in when it is missing.

    Returns:
        The 307 redirect, or ``None`` when the POST is Site Settings' own.
    """
    action = request.POST.get("action")
    if action in _RELEASE_ACTIONS:
        return redirect("hub_email_members_release", preserve_request=True)
    if "run_job" in request.POST:
        return redirect("hub_admin_automations", preserve_request=True)
    tab = request.POST.get("submitted_tab") or request.GET.get("tab", "")
    if tab in _MOVED_SETTINGS_TABS:
        return redirect(_MOVED_SETTINGS_TABS[tab], preserve_request=True)
    return None


@fog_admin_required
def admin_site_settings(request: HttpRequest) -> HttpResponse:
    """Admin site settings — edit the SiteConfiguration singleton and its calendar feeds.

    Tabs: ``brand`` (organization name, logo, and color), ``general``, ``calendar``, ``emails``
    and ``discord``. The Calendar tab owns a ``CalendarFeedFormSet`` so admins can add/remove iCal
    feeds inline. The release update composer that was the Announcements tab is
    :func:`email_members_release` now (#922), and the Features, Member Agreement, Automations and
    CMS tabs are their own pages (:data:`_MOVED_SETTINGS_TABS`).
    """
    from core.events.email_catalogue import build_email_catalogue
    from core.models import CalendarFeed

    config = SiteConfiguration.load()
    active_tab, moved = _resolve_site_settings_tab(request)
    if moved is not None:
        return moved

    feed_queryset = CalendarFeed.objects.all()

    if request.method == "POST":
        handed_on = _moved_settings_post(request)
        if handed_on is not None:
            return handed_on
        response, form, feed_formset, emoji_formset, role_formset = _save_site_settings(
            request, config, feed_queryset, active_tab
        )
        if response is not None:
            return response
    else:
        form = SiteSettingsForm(instance=config)
        feed_formset = CalendarFeedFormSet(queryset=feed_queryset, prefix="feeds")
        emoji_queryset, role_queryset = _discord_editor_querysets()
        emoji_formset = DiscordGuildEmojiFormSet(queryset=emoji_queryset, prefix="emoji")
        role_formset = GuildRoleFormSet(queryset=role_queryset, prefix="guildroles")

    return render(
        request,
        "hub/admin/site_settings.html",
        {
            **_get_hub_context(request),
            "form": form,
            "email_catalogue": build_email_catalogue(),
            "feed_formset": feed_formset,
            "emoji_formset": emoji_formset,
            "role_formset": role_formset,
            "active_tab": active_tab,
            "classes_color_field": form["classes_calendar_color"],
            "sync_classes_field": form["sync_classes_enabled"],
            "config": config,
            "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
        },
    )


@fog_admin_required
@require_POST
def admin_brand_logo_delete(request: HttpRequest) -> HttpResponse:
    """Clear the uploaded brand logo; the built in mark takes over everywhere."""
    from core.models import SiteConfiguration

    config = SiteConfiguration.load()
    if config.org_logo:
        config.org_logo.delete(save=True)
        messages.success(request, "Logo removed.")
    return redirect(f"{reverse('hub_admin_site_settings')}?tab=brand")


def _render_slideshow_page(
    request: HttpRequest,
    *,
    settings_form: SlideshowSettingsForm | None = None,
    zone_formset: Any = None,
    slide_formset: Any = None,
) -> HttpResponse:
    """Render ``/manage/slideshow/``, reusing any BOUND form/formset passed in.

    One render path for the page view and both editor save views, so a failed save
    re-renders with the admin's typed values and field errors instead of redirecting and
    discarding every row they just added.

    Args:
        request: The current request.
        settings_form: A bound Automatic Slides form to re-render, or ``None`` for a fresh one.
        zone_formset: A bound zones formset to re-render, or ``None`` for a fresh one.
        slide_formset: A bound slides formset to re-render, or ``None`` for a fresh one.

    Returns:
        The rendered Slideshow admin page.
    """
    from core.models import SiteConfiguration
    from membership.models import SlideshowSlide, SlideshowZone

    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/admin/slideshow.html",
        {
            **ctx,
            "settings_form": settings_form or SlideshowSettingsForm(instance=SiteConfiguration.load()),
            "zone_formset": zone_formset or SlideshowZoneFormSet(queryset=SlideshowZone.objects.all(), prefix="zones"),
            "slide_formset": slide_formset
            or SlideshowSlideFormSet(queryset=SlideshowSlide.objects.all(), prefix="slides"),
        },
    )


@fog_admin_required
def hub_admin_slideshow(request: HttpRequest) -> HttpResponse:
    """The Slideshow admin: screens, slides, and what builds itself.

    Its own page (and its own Admin Tools tile) rather than a Site Settings tab — it is the
    only tab that managed its own models through two sibling forms, and it outgrew a tab.
    """
    from core.models import SiteConfiguration

    if request.method == "POST":
        form = SlideshowSettingsForm(request.POST, instance=SiteConfiguration.load())
        if form.is_valid():
            form.save()
            messages.success(request, "Slideshow settings saved.")
            return redirect("hub_admin_slideshow")
        messages.error(request, "Couldn't save the slideshow settings — check the highlighted fields.")
        return _render_slideshow_page(request, settings_form=form)
    return _render_slideshow_page(request)


@fog_admin_required
@require_POST
def admin_slideshow_zones_save(request: HttpRequest) -> HttpResponse:
    """Save the Slideshow page's Zones editor (its own form, a sibling of the others)."""
    from membership.models import SlideshowZone

    formset = SlideshowZoneFormSet(request.POST, queryset=SlideshowZone.objects.all(), prefix="zones")
    if not formset.is_valid():
        messages.error(request, "Couldn't save the zones — check the highlighted fields.")
        return _render_slideshow_page(request, zone_formset=formset)
    instances = formset.save(commit=False)
    for obj in formset.deleted_objects:
        obj.delete()
    for inst in instances:
        # Skip a blank "+ Add" row the user never filled in.
        if not inst.name:
            continue
        inst.save()
    messages.success(request, "Zones saved.")
    return redirect("hub_admin_slideshow")


@fog_admin_required
@require_POST
def admin_slideshow_slides_save(request: HttpRequest) -> HttpResponse:
    """Save the Slideshow page's Slides editor (its own multipart form, a sibling of the others)."""
    from membership.models import SlideshowSlide

    formset = SlideshowSlideFormSet(request.POST, request.FILES, queryset=SlideshowSlide.objects.all(), prefix="slides")
    if not formset.is_valid():
        messages.error(request, "Couldn't save the slides — check the highlighted fields.")
        return _render_slideshow_page(request, slide_formset=formset)
    instances = formset.save(commit=False)
    for obj in formset.deleted_objects:
        obj.delete()
    for inst in instances:
        # Skip a blank "+ Add" row (no title, image, or announcement).
        if not (inst.title or inst.image or inst.announcement_id):
            continue
        inst.save()
    messages.success(request, "Slides saved.")
    return redirect("hub_admin_slideshow")


# ── Interactive space map ────────────────────────────────────────────────────


@dataclass(frozen=True)
class _MapReviewScope:
    """A requester's authority over space requests.

    ``can_review`` gates the queue at all; an ``is_admin`` reviewer sees every lease and
    cubby ask, while a guild lead/staffer sees only cubby asks for spaces their guilds
    sublet. Mirrors :class:`_ReviewScope` on the events queue.
    """

    can_review: bool
    is_admin: bool = False
    guilds: Any = None  # a Guild queryset for a lead/staffer; None for an admin or forbidden

    def scoped(self, requests: SpaceRequestQuerySet) -> SpaceRequestQuerySet:
        """Narrow a ``SpaceRequest`` queryset to what this scope may act on.

        Callers gate on ``can_review`` before they get here (the queue and the decision
        endpoint both 403 first), exactly like ``_ReviewScope.scoped``.
        """
        return requests.for_scope(True if self.is_admin else self.guilds)

    def pending(self) -> SpaceRequestQuerySet:
        """The pending requests visible to this scope — empty when it can't review."""
        from membership.models import SpaceRequest

        if not self.can_review:
            return cast(SpaceRequestQuerySet, SpaceRequest.objects.none())
        awaiting = (
            SpaceRequest.objects.pending()
            .select_related("requester", "space", "space__sublet_guild", "hotspot")
            .order_by("created_at")
        )
        return self.scoped(awaiting)


def _map_reviewer_scope(request: HttpRequest) -> _MapReviewScope:
    """The requester's space-request review authority (admin / capability / lead-scoped / none)."""
    if _viewing_as_admin(request):
        return _MapReviewScope(can_review=True, is_admin=True)
    member = _get_member(request) if request.user.is_authenticated else None
    if member is not None and member.has_admin_capability(AdminCapability.Capability.SPACE_APPROVER):
        # A Space & Cubby Administrator reviews every space request site-wide, like an admin.
        return _MapReviewScope(can_review=True, is_admin=True)
    if member is not None and member.staffed_guilds.exists():
        return _MapReviewScope(can_review=True, guilds=member.staffed_guilds)
    return _MapReviewScope(can_review=False)


def _space_map_context(request: HttpRequest) -> dict[str, Any]:
    """Everything the read map + its accessible list need, in a fixed number of queries.

    Published floors with their markers prefetched (``for_map`` kills the per-marker
    Space/Guild lookups), plus the viewer's own open requests so a marker, its detail
    panel, and its list row can all show the same "pending" state.
    """
    from membership.models import Floorplan, MapHotspot, SpaceRequest

    floorplans = list(
        Floorplan.objects.published().prefetch_related(Prefetch("hotspots", queryset=MapHotspot.objects.for_map()))
    )
    member = _get_member(request) if request.user.is_authenticated else None
    my_requests: list[Any] = []
    if member is not None:
        my_requests = list(SpaceRequest.objects.pending().filter(requester=member).select_related("space", "hotspot"))
    scope = _map_reviewer_scope(request)
    return {
        "floorplans": floorplans,
        "pending_space_ids": [r.space_id for r in my_requests],
        "my_space_requests": my_requests,
        "map_can_review": scope.can_review,
        "map_review_pending_count": scope.pending().count(),
    }


def _hotspot_detail_context(request: HttpRequest, hotspot: Any) -> dict[str, Any]:
    """Viewer-specific state for one marker's detail panel.

    Answers the three questions the CTA branches on: is there already an open request,
    is the viewer allowed to make one, and (if not) why not — so the panel can offer a
    log-in link or an explanation instead of a dead disabled button.

    Also builds ``occupant_cards``: the Member occupants who opted in to the map
    (``Member.show_on_space_map``, via ``visible_occupants``), for the panel's
    "Who Works Here" cards. Only an authenticated member viewer gets cards — for a
    guest the list is empty, matching the members-only gate on occupant names.
    """
    from hub.forms import SpaceRequestForm
    from membership.models import SpaceRequest

    member = _get_member(request) if request.user.is_authenticated else None
    open_request = None
    if member is not None and hotspot.space_id:
        open_request = SpaceRequest.objects.pending().filter(requester=member, space_id=hotspot.space_id).first()
    is_active_member = member is not None and member.status == Member.Status.ACTIVE
    can_request = hotspot.is_requestable and is_active_member and open_request is None
    return {
        "hotspot": hotspot,
        "open_request": open_request,
        "viewer_is_member": member is not None,
        # Opted-in Member occupants only, and only for a member viewer — guests get [].
        "occupant_cards": (
            [t for t in hotspot.visible_occupants if isinstance(t, Member)] if member is not None else []
        ),
        "viewer_is_active": is_active_member,
        "can_request": can_request,
        # The in-modal pencil editor is admin-only — the same gate as the "Edit the map" link
        # on the Spaces page and the placement editor (``org_map_edit`` → ``_require_admin``).
        "can_edit_map": _viewing_as_admin(request),
        # Always an unbound form when a request is possible, so the panel renders the
        # field through components/form_field.html rather than hand-rolled markup.
        "request_form": (SpaceRequestForm(hotspot=hotspot, member=cast(Member, member)) if can_request else None),
        "request_form_open": False,
    }


def map_hotspot_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """HTMX GET — one marker's detail panel, rendered into the shared modal body.

    Public-read, exactly like the map it opens from — occupant names and cards inside
    the panel are gated to member viewers and opted-in occupants (see ``spaces``).
    """
    from membership.models import MapHotspot

    hotspot = get_object_or_404(MapHotspot.objects.for_map(), pk=pk)
    return render(request, "hub/partials/_space_detail.html", _hotspot_detail_context(request, hotspot))


@login_required
@require_POST
def space_request_create(request: HttpRequest, pk: int) -> HttpResponse:
    """A member asks for the space behind marker ``pk``. HTMX POST from the detail panel.

    On success the response carries three swaps so the marker, the detail panel, and the
    accessible list row can never disagree about whether a request is pending.
    """
    from hub.forms import SpaceRequestForm
    from membership.models import MapHotspot

    hotspot = get_object_or_404(MapHotspot.objects.for_map(), pk=pk)
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)

    form = SpaceRequestForm(request.POST, hotspot=hotspot, member=member)
    if not form.is_valid():
        ctx = _hotspot_detail_context(request, hotspot)
        return render(
            request,
            "hub/partials/_space_detail.html",
            {**ctx, "can_request": True, "request_form": form, "request_form_open": True},
        )
    space_request = form.save()

    ctx = _hotspot_detail_context(request, hotspot)
    response = render(
        request,
        "hub/partials/_space_detail.html",
        {
            **ctx,
            "swap_marker": True,
            "pending_space_ids": [hotspot.space_id],
            "my_space_requests": [space_request],
        },
    )
    trigger_toast(response, "Request sent — you'll hear back soon.", "success")
    return response


@login_required
@require_POST
def space_request_withdraw(request: HttpRequest, pk: int) -> HttpResponse:
    """The requester pulls back their own pending ask. POST only, full-page redirect."""
    from membership.models import InvalidSpaceRequestTransition, SpaceRequest

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    member = _get_member(request)
    if member is None:
        return HttpResponse("Forbidden", status=403)
    space_request = get_object_or_404(SpaceRequest, pk=pk, requester=member)
    try:
        space_request.withdraw(by=user)
        messages.success(request, "Request withdrawn.")
    except InvalidSpaceRequestTransition:
        messages.info(request, "That request was already handled.")
    return redirect("hub_spaces")


@login_required
def space_request_review_queue(request: HttpRequest) -> HttpResponse:
    """The reviewer queue — space requests a lead/admin can approve or decline."""
    scope = _map_reviewer_scope(request)
    if not scope.can_review:
        return HttpResponse("Forbidden", status=403)
    ctx = _get_hub_context(request)
    return render(
        request,
        "hub/space_request_review_queue.html",
        {
            **ctx,
            "pending_requests": scope.pending(),
            **page_setups(request, AdminCapability.Capability.SPACE_APPROVER),
            "open_decision_for": None,
            "decision_note_value": "",
            "decision_note_error": "",
        },
    )


@login_required
@require_POST
def space_request_review_decision(request: HttpRequest, pk: int) -> HttpResponse:
    """Record a reviewer's decision (approve / decline) on a space request."""
    from hub.forms import SpaceRequestDecisionForm
    from membership.models import InvalidSpaceRequestTransition, SpaceRequest

    user: User = request.user  # type: ignore[assignment]  # @login_required guarantees User
    scope = _map_reviewer_scope(request)
    if not scope.can_review:
        return HttpResponse("Forbidden", status=403)

    # Scoped to the reviewer's authority but NOT to a state — a stale decision surfaces
    # the model guard as a friendly "already handled", never a bare 404.
    space_request = get_object_or_404(scope.scoped(SpaceRequest.objects.all()), pk=pk)

    # Approve carries its decision in the query string (the confirm modal posts no note);
    # decline posts the decision plus its required note in the body.
    data = request.POST.copy()
    if not data.get("decision"):
        data["decision"] = request.GET.get("decision", "")
    form = SpaceRequestDecisionForm(data)
    if not form.is_valid():
        return render(
            request,
            "hub/space_request_review_queue.html",
            {
                **_get_hub_context(request),
                "pending_requests": scope.pending(),
                "open_decision_for": space_request.pk,
                "decision_note_value": data.get("notes", ""),
                "decision_note_error": " ".join(str(e) for e in form.errors.get("notes", [])),
            },
        )

    try:
        if form.cleaned_data["decision"] == "approve":
            space_request.approve(reviewer=user)
            messages.success(request, "Request approved.")
        else:
            space_request.decline(reviewer=user, notes=form.cleaned_data["notes"])
            messages.success(request, "Request declined.")
    except InvalidSpaceRequestTransition:
        messages.info(request, "That request was already handled.")
    return redirect("hub_space_request_review_queue")


def _org_map_edit_context(request: HttpRequest, *, selected: Any = None) -> dict[str, Any]:
    """Render context for the admin placement editor (Floors + Placement tabs).

    Both formsets save through their own endpoint (the FAQ/Links idiom), so both are
    unbound here. ``selected`` is the floor whose markers the Placement tab is editing —
    the first floor unless the query string names another.
    """
    from hub.forms import FloorplanFormSet, MapHotspotFormSet
    from membership.models import Floorplan, MapHotspot, Space

    floors = list(Floorplan.objects.all().prefetch_related("hotspots"))
    if selected is None and floors:
        requested = request.GET.get("floor", "")
        selected = next((f for f in floors if str(f.pk) == requested), floors[0])
    ctx = _get_hub_context(request)
    return {
        **ctx,
        "floors": floors,
        "selected_floor": selected,
        "floor_formset": FloorplanFormSet(queryset=Floorplan.objects.all(), prefix="floors"),
        "hotspot_formset": (MapHotspotFormSet(instance=selected, prefix="markers") if selected is not None else None),
        "hotspots": (list(MapHotspot.objects.for_map().filter(floorplan=selected)) if selected is not None else []),
        "space_count": Space.objects.count(),
        "max_upload_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
    }


@login_required
def org_map_edit(request: HttpRequest) -> HttpResponse:
    """The admin's map editor — upload floors, then drop each space onto one. Admin only."""
    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    return render(request, "hub/org_map_edit.html", _org_map_edit_context(request))


@login_required
@require_POST
def org_map_floors_save(request: HttpRequest) -> HttpResponse:
    """Save the Floors tab's rows from their own form. Admin only."""
    from hub.forms import FloorplanFormSet
    from membership.models import Floorplan

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    formset = FloorplanFormSet(request.POST, request.FILES, queryset=Floorplan.objects.all(), prefix="floors")
    if formset.is_valid():
        formset.save()
        messages.success(request, "Floors saved.")
    else:
        messages.error(request, "Couldn't save the floors — check the highlighted fields.")
    return redirect(f"{reverse('hub_org_map_edit')}?tab=floors")


@login_required
@require_POST
def org_map_floor_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete one floor and the markers on it. Admin only.

    A floor with markers can't go through the formset's plain DELETE-flip without an
    admin realising the cascade, so the editor routes it here from a confirm modal.
    """
    from membership.models import Floorplan

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    floor = get_object_or_404(Floorplan, pk=pk)
    floor.delete()
    messages.success(request, f"{floor.name} deleted.")
    return redirect(f"{reverse('hub_org_map_edit')}?tab=floors")


@login_required
@require_POST
def map_hotspots_save(request: HttpRequest) -> HttpResponse:
    """Save the Placement tab's marker rows. Admin only.

    Structural fields only — the formset never carries ``x/y/w/h``, so saving here can
    never move a marker an admin just dragged (that is ``map_hotspot_position``'s job).
    """
    from hub.forms import MapHotspotFormSet
    from membership.models import Floorplan

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    floor = get_object_or_404(Floorplan, pk=request.POST.get("floor_id") or 0)
    formset = MapHotspotFormSet(request.POST, instance=floor, prefix="markers")
    if formset.is_valid():
        formset.save()
        messages.success(request, "Markers saved.")
    else:
        messages.error(request, "Couldn't save the markers — check the highlighted fields.")
    return redirect(f"{reverse('hub_org_map_edit')}?tab=placement&floor={floor.pk}")


@login_required
@require_POST
def map_hotspot_position(request: HttpRequest, pk: int) -> HttpResponse:
    """JSON endpoint — store ONE marker's dragged position. Admin only.

    Mirrors ``hub_hero_adjust``: a permission-gated JSON POST that writes only the
    coordinate columns. Bounds live in :class:`MapHotspotPositionForm`, so an
    off-the-edge drag comes back as a 400 the editor shows as an error toast.
    """
    from hub.forms import MapHotspotPositionForm
    from membership.models import MapHotspot

    if not _viewing_as_admin(request):
        return JsonResponse({"error": "Forbidden"}, status=403)
    hotspot = get_object_or_404(MapHotspot, pk=pk)
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Send a JSON body."}, status=400)
    form = MapHotspotPositionForm(payload, hotspot=hotspot)
    if not form.is_valid():
        return JsonResponse({"error": form.error_message()}, status=400)
    form.apply()
    return JsonResponse(
        {
            "status": "ok",
            "x": float(hotspot.x),
            "y": float(hotspot.y),
            "w": float(hotspot.w) if hotspot.w is not None else None,
            "h": float(hotspot.h) if hotspot.h is not None else None,
        }
    )


def _push_space_status_to_airtable(space: Any) -> bool:
    """Push a Space's status to Airtable. Returns ``False`` when the push failed.

    Airtable is the system of record for ``Space.status``, so a local status change must be
    written back or the next pull reverts it. ``sync_space_to_airtable`` already swallows its
    own errors (Airtable is a secondary store), so a failure surfaces as ``None`` while sync is
    enabled; the extra try/except guards the unlikely case of it raising anyway. Either way the
    caller keeps the local change — an Airtable outage never fails the request.
    """
    from airtable_sync.service import sync_space_to_airtable

    try:
        record_id = sync_space_to_airtable(space)
    except Exception:
        logger.exception("Airtable push crashed for space %s", space.space_id)
        return False
    if settings.AIRTABLE_SYNC_ENABLED and record_id is None:
        logger.error("Airtable push returned no record for space %s", space.space_id)
        return False
    return True


@login_required
@require_POST
def map_hotspot_status(request: HttpRequest, pk: int) -> HttpResponse:
    """JSON endpoint — set the status of the Space behind marker ``pk``. Admin only.

    The edit map's click-to-set-status control. Writes ``Space.status`` locally, then pushes
    back to Airtable (the system of record). An Airtable outage keeps the local change and
    returns a non-fatal warning rather than 500ing — the marker recolors either way, and the
    value may revert on the next pull. Facility/info markers have no space and are rejected.
    """
    from membership.models import MapHotspot, Space

    if not _viewing_as_admin(request):
        return JsonResponse({"error": "Forbidden"}, status=403)
    hotspot = get_object_or_404(MapHotspot.objects.select_related("space"), pk=pk)
    space = hotspot.space
    if space is None:
        return JsonResponse({"error": "This marker has no space to set a status on."}, status=400)
    target = request.POST.get("status", "")
    if target not in Space.Status.values:
        return JsonResponse({"error": "Unknown status."}, status=400)
    space.status = target
    space.save(update_fields=["status"])
    airtable_ok = _push_space_status_to_airtable(space)
    payload: dict[str, Any] = {
        "status": "ok",
        "space_status": space.status,
        "availability_class": space.status,
        "status_display": space.get_status_display(),
    }
    if not airtable_ok:
        payload["warning"] = "Saved here, but the Airtable push failed — it may revert on the next sync."
    return JsonResponse(payload)


def _render_marker_editor(request: HttpRequest, hotspot: Any, form: Any, *, new_marker: Any = None) -> HttpResponse:
    """Render the click-a-tile modal form. ``new_marker`` appends its tile to the map (OOB)."""
    return render(
        request,
        "hub/partials/_marker_edit_form.html",
        {"hotspot": hotspot, "form": form, "new_marker": new_marker},
    )


def _apply_marker_status(request: HttpRequest, space: Any, target: str) -> None:
    """Set a space's status from the marker modal and push it to Airtable (the system of record).

    A no-op when the status hasn't changed. An Airtable outage keeps the local change and warns the
    admin rather than failing the save — same posture as ``map_hotspot_status``.
    """
    if space.status == target:
        return
    space.status = target
    space.save(update_fields=["status"])
    if not _push_space_status_to_airtable(space):
        messages.warning(request, "Status saved here, but the Airtable push failed — it may revert on the next sync.")


@login_required
def map_hotspot_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Open or save one marker's editor — the map's click-a-tile modal. Admin only.

    GET returns the modal form. A valid POST saves the marker's fields and, for a space-bound
    marker, applies the chosen status; it answers with the re-rendered tile (an ``hx-swap-oob``
    replacement so the map recolors and relabels) and an ``HX-Trigger`` that closes the modal. An
    invalid POST re-renders the form with its errors so the modal stays open. Coordinates are never
    touched here — dragging owns them (``map_hotspot_position``).
    """
    from hub.forms import MapHotspotEditForm
    from membership.models import MapHotspot

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    hotspot = get_object_or_404(MapHotspot.objects.select_related("space", "floorplan"), pk=pk)
    if request.method != "POST":
        return _render_marker_editor(request, hotspot, MapHotspotEditForm(instance=hotspot))
    form = MapHotspotEditForm(request.POST, instance=hotspot)
    if not form.is_valid():
        return _render_marker_editor(request, hotspot, form)
    hotspot = form.save()
    if hotspot.space_id and form.cleaned_data["status"]:
        _apply_marker_status(request, hotspot.space, form.cleaned_data["status"])
    response = render(request, "hub/partials/_editor_marker.html", {"h": hotspot, "oob_swap": "true"})
    response["HX-Trigger"] = "close-marker-edit"
    return response


def _render_space_detail_editor(request: HttpRequest, hotspot: Any, form: Any) -> HttpResponse:
    """Render the trimmed in-modal marker editor into the space-detail modal body (#space-detail-body)."""
    return render(request, "hub/partials/_space_detail_edit.html", {"hotspot": hotspot, "form": form})


@login_required
def map_hotspot_inline_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """Open or save the in-modal editor for one marker on the public Spaces map. Admin only.

    Item 9's routine-edit path: an admin edits a marker's status, guild link, label and
    description straight from the space-detail popup, without opening the full placement editor.
    Same admin gate as that editor (``_require_admin``) — a non-admin gets a 403 on both GET and
    POST. GET renders the trimmed :class:`~hub.forms.SpaceDetailEditForm` into the modal body. A
    valid POST saves the marker's guild/label/description, then (for a space-bound marker) applies
    the chosen status through the SAME ``_apply_marker_status`` path the placement editor uses —
    writing ``Space.status`` and pushing to Airtable (the system of record). It answers with the
    re-rendered detail panel (so the modal shows the new values) carrying ``swap_marker``, which
    ships an ``hx-swap-oob`` copy of the marker tile and its list row so the map recolours and
    relabels live. An invalid POST re-renders the edit form with its errors, so the modal stays in
    edit mode. Only ever edits marker ``pk``; price/size/kind/shape/space are never touched
    (Airtable-owned or structural), and coordinates stay with the drag endpoint.
    """
    from hub.forms import SpaceDetailEditForm
    from membership.models import MapHotspot

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    hotspot = get_object_or_404(MapHotspot.objects.select_related("space", "floorplan"), pk=pk)
    if request.method != "POST":
        return _render_space_detail_editor(request, hotspot, SpaceDetailEditForm(instance=hotspot))
    form = SpaceDetailEditForm(request.POST, instance=hotspot)
    if not form.is_valid():
        return _render_space_detail_editor(request, hotspot, form)
    hotspot = form.save()
    if hotspot.space_id and form.cleaned_data["status"]:
        _apply_marker_status(request, hotspot.space, form.cleaned_data["status"])
    ctx = _hotspot_detail_context(request, hotspot)
    response = render(
        request,
        "hub/partials/_space_detail.html",
        {**ctx, "swap_marker": True, "pending_space_ids": [], "my_space_requests": []},
    )
    trigger_toast(response, "Space updated.", "success")
    return response


@login_required
@require_POST
def map_hotspot_create(request: HttpRequest) -> HttpResponse:
    """Drop a new marker on a floor and open its editor. Admin only.

    The map-first "+ Add a marker": creates a centred info pin, then answers with the editor form
    (into the modal) plus an ``hx-swap-oob`` copy of the new tile appended to the drawn canvas. The
    admin sets its kind, linked space, and label in the modal, and drags it into place.
    """
    from hub.forms import MapHotspotEditForm
    from membership.models import Floorplan, MapHotspot

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    floor = get_object_or_404(Floorplan, pk=request.POST.get("floor_id") or 0)
    hotspot = MapHotspot.objects.create(
        floorplan=floor,
        kind=MapHotspot.Kind.INFO,
        shape=MapHotspot.Shape.PIN,
        label="New marker",
        x=Decimal("50.00"),
        y=Decimal("50.00"),
    )
    return _render_marker_editor(request, hotspot, MapHotspotEditForm(instance=hotspot), new_marker=hotspot)


@login_required
@require_POST
def map_hotspot_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete one marker from the map. Admin only.

    The modal's Delete: removes the marker and answers with an ``hx-swap-oob`` delete for its tile
    plus an ``HX-Trigger`` that closes the modal. The floor and its other markers are untouched.
    """
    from membership.models import MapHotspot

    forbidden = _require_admin(request)
    if forbidden is not None:
        return forbidden
    hotspot = get_object_or_404(MapHotspot, pk=pk)
    hotspot.delete()
    response = render(request, "hub/partials/_editor_marker_deleted.html", {"pk": pk})
    response["HX-Trigger"] = "close-marker-edit"
    return response
