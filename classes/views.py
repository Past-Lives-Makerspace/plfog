"""Views for the Classes app — admin tabs, public portal, instructor profile pages."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import datetime, timedelta
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, NotRequired, TypedDict, cast

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import (
    Count,
    Exists,
    Max,
    Min,
    OuterRef,
    Prefetch,
    ProtectedError,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    prefetch_related_objects,
)
from django.db.models.functions import Coalesce, NullIf, TruncDate
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponsePermanentRedirect,
    JsonResponse,
    QueryDict,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractUser, User

    from billing.credit_spend import CreditSpend
    from billing.models import GiftCertificate
    from classes.forms import PaymentRefundForm, RegistrationMoveForm
    from core.integrations.eventbrite import ListingCheck
    from membership.models import Member

from hub.toast import trigger_toast
from hub.tutorial import TutorialStep
from hub.permission_setup_views import page_setups
from hub.view_as import classes_review_access_required, registration_refund_authority_required

from classes.access import (
    ADMIN_SHELL,
    ROLE_GUILD,
    ROLE_INSTRUCTOR,
    TEACH_SHELL,
    ClassAccess,
    leads_or_staffs,
    class_access,
    class_screen_required,
)
from classes.emails import (
    emit_instructor_new_registration,
    reminded_names,
    send_admin_registration_notification,
    send_class_review_decision,
    send_class_welcome_email,
    send_class_welcome_email_test,
    send_guild_lead_review_reminder,
    send_registration_confirmation,
    send_waitlist_joined_confirmation,
)
from classes.composer import (
    COMPOSER_STEPS,
    STEP_COUNT,
    anchor_steps,
    clamp_step,
    error_summary,
    first_unready_step,
    step_for_field,
    step_marks,
)
from classes.composer_saves import accepts_class_edit, accepts_new_class, save_class_edit, save_new_class
from classes.grouping import CatalogGroup, admin_group_rows, catalog_key, grouped_catalog
from classes.lifecycle import ADMIN_FACETS, INSTRUCTOR_FACETS, facet_rows, resolve_facet
from classes import checkout_visits, class_images, lifecycle_actions
from classes.exceptions import PlacesTakenError
from classes.pricing import CHOICE_PARAM, EVENTBRITE_REFUSAL, STANDARD_KEY
from classes.authoring_api import QUESTION_ANSWERED
from classes.questions import prefill_answers
from classes.table import prepare_table, table_search
from classes.forms import (
    CategoryForm,
    CheckoutCountForm,
    ClassCancelForm,
    ClassGuildMoveForm,
    ClassOfferingForm,
    ClassRoomForm,
    ClassReviewDecisionForm,
    ClassSaleForm,
    ClassSessionFormSet,
    ClassSettingsForm,
    ClassShareAccessForm,
    LiveClassSessionFormSet,
    DiscountCodeForm,
    DiscountCodeReassignForm,
    InstructorDiscountCodeForm,
    TeachClassOfferingForm,
    EventbriteListingCheckForm,
    EventbritePublishedSwitchForm,
    EventbriteSubmitForm,
    TeachPublishedClassForm,
    TeachWelcomeEmailForm,
    TeachingPageSettingsForm,
    BaseInstructorResourceFormSet,
    InstructorResourceFormSet,
    FinishRegistrationForm,
    RegistrationForm,
    RegistrationQuestionForm,
    RegistrationDateRangeForm,
    parse_gallery_focus,
    build_class_faq_formset,
)
from classes.models import (
    CAPACITY_CONSUMING_REGISTRATION_STATUSES,
    READINESS_MIN_DESCRIPTION_CHARS,
    WENT_BACK_CANCEL_REASON,
    Category,
    CategoryInUse,
    CheckoutCount,
    ClassApproval,
    ClassImage,
    ClassInstructor,
    ClassNotReadyError,
    ClassOffering,
    ClassPriceOption,
    ClassRecord,
    ClassSession,
    ClassSettings,
    LifecycleRefused,
    CmsActivity,
    FoldedClass,
    DiscountCode,
    InstructorResource,
    PastStudentOptOut,
    ReadinessItem,
    Registration,
    RegistrationAnswer,
    RegistrationQuestion,
    Waiver,
    flexible_window_has_ended,
    readiness_items,
)
from core.abuse_limits import client_rate_key, record_keyed_attempt
from core.htmx import wants_fragment
from core.integrations.eventbrite import EVENTBRITE_RULE_PARTS, EventbriteClient, EventbriteSync, fee_breakdown
from core.models import SiteConfiguration
from core.urls_util import book_absolute_url
from core.visit_source import stamp_if_blank, stamp_visit_source
from membership.services.room_clashes import RoomTakenError

logger = logging.getLogger(__name__)

_ViewFunc = Callable[..., HttpResponse]

# Timeframe windows for the public catalog's "When" filter. Keys are the raw
# GET values; values are the horizon in days. "all"/absent/unknown → no upper
# bound (all upcoming). Kept in one named place so the three magic numbers
# don't scatter across the view and templates.
WITHIN_DAYS = {"30": 30, "90": 90, "180": 180}

#: Delete Question on an answered question (#1808); the API says the same first sentence (#1793).
QUESTION_HAS_ANSWERS_ON_PAGE = (
    f"{QUESTION_ANSWERED} Retire it instead: edit it and uncheck Active, which keeps its answers and stops asking it."
)

#: How long a browser may keep a redirect whose target follows a class's state (#1260): a day.
STATE_REDIRECT_MAX_AGE = 86400

# Soft, non-blocking suggestion shown after a class submits with fewer than three
# gallery photos. The hard requirement (own hero image plus at least one gallery
# photo) lives on the model as ``ClassOffering.has_submittable_image``; this is
# only encouragement to add more.
_PHOTO_NUDGE_MESSAGE = "Classes with 3 or more photos get more sign-ups — consider adding a few more."


def _browsable_classes() -> Any:
    """Published, non-private classes still open for booking, soonest first.

    Delegates the date gate to ``ClassOffering.objects.bookable()``: flexible
    classes always qualify; a dated class (single or series) drops off the
    instant its first session starts, so a part-finished series is never listed.
    """
    return (
        ClassOffering.objects.bookable()
        .listed()  # a No longer offered class leaves the catalog and Class Type pages (#1260)
        .select_related("category", "class_record")
        .prefetch_related("sessions", "instructor_rows", "also_listed_under", "price_options")
    )


def _bookable_run_options(offering: Any) -> list[Any]:
    """Date-sets of this class still open for registration, including the current run.

    Powers the register-page dropdown for switching runs. Returns an empty list
    unless there's an actual choice (more than one open run in the group). A run past
    its registration cutoff is not offered. Each returned offering carries a
    ``spots_left`` attribute for its label.
    """
    same_class = (
        Q(class_record_id=offering.class_record_id)
        if offering.class_record_id
        else Q(grouping_key=offering.grouping_key)
    )
    runs = list(
        ClassOffering.objects.registration_open()
        .filter(same_class)
        .select_related("class_record")
        .prefetch_related("sessions")
    )
    if len(runs) <= 1:
        return []
    run_spots = ClassOffering.objects.filter(pk__in=[r.pk for r in runs]).spots_remaining_map()
    for run in runs:
        run.spots_left = run_spots.get(run.pk, run.capacity)
    return runs


def registration_closed_message(offering: Any) -> str:
    """The one sentence the register view and the class page share for a class past its cutoff."""
    return f"Registration has closed. Sign-ups end {offering.registration_cutoff_hours} hours before class starts."


def _coerce_dollars_to_cents(raw: str | None) -> int:
    """Parse a form-submitted dollar amount into cents. Empty/invalid → 0."""
    if not raw:
        return 0
    try:
        return int(round(float(raw) * 100))
    except (TypeError, ValueError):
        return 0


def _apply_browse_filters(qs: Any, request: HttpRequest) -> Any:
    """Apply all GET-param browse filters to the class listing queryset."""
    slug = request.GET.get("category", "").strip()
    # A class also listed under a Class Type (#1375) shows under it and its guild, once.
    if slug:
        qs = qs.listed_under(slug=slug)

    guild_slug = request.GET.get("guild", "").strip()
    if guild_slug:
        qs = qs.listed_under(guild__slug=guild_slug)

    instructor_slugs = [s for s in request.GET.getlist("instructor") if s]
    if instructor_slugs:
        # Every class the person is listed on (#686); two picked slugs on one class join it twice.
        qs = qs.filter(instructors__instructor_slug__in=instructor_slugs).distinct()

    min_price = _coerce_dollars_to_cents(request.GET.get("min_price"))
    max_price = _coerce_dollars_to_cents(request.GET.get("max_price"))
    in_range = Q()
    if min_price > 0:
        in_range &= Q(price_cents__gte=min_price)
    if max_price > 0:
        in_range &= Q(price_cents__lte=max_price)
    if in_range:
        # A class with price options is found by any one of its prices (#1842).
        options = ClassPriceOption.objects.filter(in_range, class_offering=OuterRef("pk"), removed_at__isnull=True)
        qs = qs.filter(in_range | Exists(options))

    if request.GET.get("upcoming") == "1":
        qs = qs.exclude(first_session_at__isnull=True)

    within = request.GET.get("within", "").strip()
    if within in WITHIN_DAYS:
        horizon = timezone.now() + timedelta(days=WITHIN_DAYS[within])
        # Keep flexible/undated classes in every window — they mirror bookable()'s
        # own rule that a flexible class always qualifies (it has no fixed date to
        # fall outside the window). A bare `first_session_at__lte` would silently
        # drop them, since bookable() annotates first_session_at as NULL for them.
        qs = qs.filter(Q(first_session_at__lte=horizon) | Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE))

    return qs


def public_list(request: HttpRequest) -> HttpResponse:
    """Public portal — hero + sticky category filter + grouped class cards."""
    return _catalog(request, class_type=None)


def _catalog(request: HttpRequest, *, class_type: Category | None) -> HttpResponse:
    """The catalog, or one Class Type's page of it when ``class_type`` is given.

    Supports HTMX partial swaps: when the request carries an ``HX-Request``
    header, returns just the results grid so the filter form can update the
    page in place without a full reload. The querystring is the source of
    truth for filter state; ``hx-push-url`` keeps the URL shareable. Any filter
    beyond the page number (and a Class Type page's own category) marks the
    page ``is_filtered``, which search engines are told to leave out (#1259).
    """
    filters = set(request.GET) - {"page"}
    if class_type is not None:
        filters.discard("category")
    settings_obj = ClassSettings.load()

    from membership.models import Guild

    selected_category_slug = request.GET.get("category", "").strip()
    # Resolve the guild behind ?guild=<slug> for the active-filter heading and empty state.
    # Fail-soft, mirroring the raw ?category= filter: an unknown slug leaves selected_guild
    # None (the filter still yields zero rows → generic empty copy) rather than 404-ing.
    selected_guild_slug = request.GET.get("guild", "").strip()
    selected_guild = Guild.objects.filter(slug=selected_guild_slug).first() if selected_guild_slug else None
    selected_instructor_slugs = [s for s in request.GET.getlist("instructor") if s]
    upcoming_only = request.GET.get("upcoming") == "1"
    selected_within = request.GET.get("within", "all")
    selected_within_days = WITHIN_DAYS.get(selected_within)

    classes_qs = _apply_browse_filters(_browsable_classes(), request)
    catalog_groups = grouped_catalog(classes_qs)

    # Category chips and per-category counts always reflect the unfiltered
    # universe of browsable classes so users can see what else is out there.
    # Counts are per class (#1260) so they match the collapsed cards rather than
    # the raw, deduplicated offering rows.
    keys_by_category: dict[int, set[str]] = {}
    for offering in _browsable_classes():
        # Its own Class Type and each it is also listed under (#1375); a set, so a class counts once.
        for category_id in {offering.category_id, *(extra.pk for extra in offering.also_listed_under.all())}:
            keys_by_category.setdefault(category_id, set()).add(catalog_key(offering))
    category_counts: dict[int, int] = {cat_id: len(keys) for cat_id, keys in keys_by_category.items()}
    # Show every class type in the catalog, even those with no bookable classes right
    # now, so members can see the full range of guilds. Zero-class types get a count of
    # 0 (reflected in the "Class Types" hero stat and the class-type filter dropdown).
    # Mirror the demo gate from ClassOfferingQuerySet.public(): when demo classes are
    # hidden, hide demo-slug class types too. The old "count > 0" filter hid them only
    # as a side effect (they had zero bookable classes), so listing all categories
    # unconditionally would leak [DEMO] class types into the public catalog.
    category_qs = Category.objects.all()
    if not SiteConfiguration.load().display_demo_classes:
        category_qs = category_qs.exclude(slug__startswith="demo-")
    categories = list(category_qs)
    for cat in categories:
        cat.class_count = category_counts.get(cat.id, 0)  # type: ignore[attr-defined]

    # Instructors-for-filter: members who teach at least one browsable class.
    from membership.models import Member as MemberModel

    instructors_for_filter = list(
        MemberModel.objects.filter(taught_classes__in=_browsable_classes(), instructor_slug__gt="")
        .distinct()
        .order_by("full_legal_name")
    )

    paginator = Paginator(catalog_groups, 25)
    page_obj = paginator.get_page(request.GET.get("page", 1))

    # Attach per-date seat counts to the members shown on this page in one query,
    # so each date row can display its own "N left" without an N+1.
    page_member_pks = [member.pk for group in page_obj for member in group.members]
    spots_map = ClassOffering.objects.filter(pk__in=page_member_pks).spots_remaining_map()
    for group in page_obj:
        for member in group.members:
            member.spots_left = spots_map.get(member.pk, member.capacity)

    # Strip 'page' from the querystring so pagination links can append it cleanly.
    filter_qs = request.GET.copy()
    filter_qs.pop("page", None)
    filter_querystring = filter_qs.urlencode()

    # Same querystring minus 'within' — powers the empty-state "Show all upcoming"
    # escape, which widens the timeframe while preserving every other filter.
    no_within = filter_qs.copy()
    no_within.pop("within", None)
    filter_querystring_no_within = no_within.urlencode()

    active_filter_count = sum(
        1
        for v in (
            selected_instructor_slugs,
            request.GET.get("min_price"),
            request.GET.get("max_price"),
            upcoming_only,
        )
        if v
    )

    # HTMX partial: return just the results grid so the filter form can swap
    # in place without rerendering hero + filter chrome. Computed once so the
    # OOB hero-count block renders only on HTMX responses (never as a stray
    # duplicate inside the embedded include on a full page load).
    is_htmx = wants_fragment(request)

    context = {
        "settings_obj": settings_obj,
        "site_config": SiteConfiguration.load(),
        "categories": categories,
        # The Class Type links under the filters (#1261): only types with a class to book, since a
        # Class Type page lists only those; the same rule as ``Category.with_classes_to_book``.
        "class_type_links": [cat for cat in categories if cat.class_count],  # type: ignore[attr-defined]
        "selected_category_slug": selected_category_slug,
        "selected_guild_slug": selected_guild_slug,
        "selected_guild": selected_guild,
        "selected_instructor_slugs": selected_instructor_slugs,
        "instructors_for_filter": instructors_for_filter,
        "min_price": request.GET.get("min_price", ""),
        "max_price": request.GET.get("max_price", ""),
        "upcoming_only": upcoming_only,
        "selected_within": selected_within,
        "selected_within_days": selected_within_days,
        "active_filter_count": active_filter_count,
        "page_obj": page_obj,
        "paginator": paginator,
        "filter_querystring": filter_querystring,
        "filter_querystring_no_within": filter_querystring_no_within,
        "is_htmx": is_htmx,
        # The hero "Classes" tile is driven by paginator.count (see the template);
        # Guilds and Instructors both reflect the full browsable universe so they
        # stay stable while the live "Classes" count tracks the current filter.
        "total_instructors": len(instructors_for_filter),
        "total_categories": len(categories),
        "class_type": class_type,
        "is_filtered": bool(filters),
    }

    if is_htmx:
        return render(request, "classes/public/_list_results.html", context)
    return render(request, "classes/public/list.html", context)


def public_category(request: HttpRequest, slug: str) -> HttpResponse:
    """Public category landing — same layout as list, pre-filtered."""
    category = get_object_or_404(Category, slug=slug)
    mutable_get = request.GET.copy()
    mutable_get["category"] = category.slug
    request.GET = mutable_get  # type: ignore[assignment]  # .copy() returns a mutable QueryDict; stub types the attr immutable
    return _catalog(request, class_type=category)


def _class_detail_context(request: HttpRequest, offering: ClassOffering) -> dict[str, Any]:
    """Everything ``classes/public/detail.html`` reads that does not depend on who is looking.

    Shared by the public detail page and both class previews (the login-gated
    owner/admin one and the token-authorized reviewer one), so a preview shows
    exactly the page a member will see: the sign-up rail, the schedule, other
    dates of the same class, related classes and the hero-placement widget's
    content-type ids. Keys that depend on the viewer's role (``can_edit_offering``,
    ``edit_url``, ``is_admin``, ``is_instructor``) are the caller's.

    Args:
        request: The current request, used only for the category edit permission.
        offering: The class being rendered; ``category`` and ``sessions`` should be
            fetched already.

    Returns:
        The template context, ready to be extended with the viewer-specific keys.
    """
    from membership.permissions import can_edit_category as can_edit_category_perm

    now = timezone.now()
    # A flexible class has no schedule to show, whatever session rows it still carries (a
    # class saved before #545 may hold one standing in for its window), so the page never
    # reads them. A series is its full set of dates; a single class is its one date. Show
    # every session for a series (so a started one still reads as the N-session series it
    # is, with past dates marked) and just the dated session for a single.
    if offering.is_flexible:
        upcoming_sessions: list[Any] = []
        schedule_sessions: list[Any] = []
    else:
        upcoming_sessions = list(offering.sessions.filter(starts_at__gte=now).order_by("starts_at"))
        schedule_sessions = list(offering.sessions.order_by("starts_at")) if offering.is_series else upcoming_sessions

    # Other dates this same class is offered on, so the visitor can switch dates
    # without hunting through the catalog. Only runs still open for registration are
    # shown (a started run and one past its cutoff are dropped), and each keeps its own seats.
    # Since #1260 the list is every open run of the class, this one included, each with its own Register.
    sibling_offerings: list[Any] = []
    if offering.class_record_id:
        sibling_offerings = list(
            ClassOffering.objects.registration_open()
            .filter(class_record_id=offering.class_record_id)
            .select_related("category", "class_record")
            .prefetch_related("sessions", "instructor_rows", "price_options")
        )
        sib_spots = ClassOffering.objects.filter(pk__in=[s.pk for s in sibling_offerings]).spots_remaining_map()
        for sibling in sibling_offerings:
            sibling.spots_left = sib_spots.get(sibling.pk, sibling.capacity)

    # Only classes you could still sign up for — never surface a run whose dates
    # have already passed. ``bookable()`` drops any dated class once its first
    # session begins (and keeps flexible, arrange-with-instructor ones), already
    # ordered soonest-first.
    related_offerings = list(
        ClassOffering.objects.bookable()
        .filter(category=offering.category)
        .exclude(class_record_id=offering.class_record_id)
        .select_related("class_record")
        .prefetch_related("instructor_rows", "price_options")[:3]
    )

    # If the class has NO specific image, it falls back to the category image.
    has_no_class_image = not offering.image
    can_edit_category = bool(
        has_no_class_image and offering.category.hero_image and can_edit_category_perm(request, offering.category)
    )

    return {
        "offering": offering,
        "offering_ct_id": ContentType.objects.get_for_model(ClassOffering).pk,
        "category_ct_id": ContentType.objects.get_for_model(Category).pk,
        "can_edit_category": can_edit_category,
        "settings_obj": ClassSettings.load(),
        "site_config": SiteConfiguration.load(),
        "upcoming_sessions": upcoming_sessions,
        "schedule_sessions": schedule_sessions,
        # The sign-up rail keys off this; an undefined name is false in a template,
        # which is how every preview once read "Registration closed".
        "is_bookable": offering.is_bookable,
        # The cutoff (hours before the first session): the rail reads these three to say when
        # registration closes, or that it has.
        "registration_open": offering.registration_open,
        "registration_closes_at": offering.registration_closes_at,
        "registration_cutoff_hours": offering.registration_cutoff_hours,
        "now": now,
        "spots_remaining": offering.spots_remaining,
        # With price options a class can have a spot left and no option small enough for it (#1842).
        "fewest_places": offering.fewest_places,
        "related_offerings": related_offerings,
        "sibling_offerings": sibling_offerings,
        # Each date has its own price, and the rail shows only the soonest one's (#1898).
        "dates_differ_in_price": len({sibling.sale_price_label for sibling in sibling_offerings}) > 1,
        # The single run layout: a preview always speaks for the run it previews. The class page
        # switches to the several dates layout in ``_render_class_page``.
        "several_dates": False,
        "next_run": offering,
        # The class's Search title and description, else the generated ones (#1261); a preview shows them too.
        "class_search_title": offering.class_record.page_title(offering),
        "class_search_description": offering.class_record.page_description(offering),
        # A preview is never indexed; the class page sets these from its class (#1260).
        "class_indexable": False,
        "class_state": "",
        "canonical_path": "",
        "class_json_ld": None,
        # The flexible block (#545): the template holds the copy, these hold the facts. The
        # instructor's name is read off the row in the template, so a spec can anchor on it.
        "is_flexible": offering.is_flexible,
        "has_flexible_window": offering.has_flexible_window,
        "flexible_heading": "Flexible Date Range" if offering.has_flexible_window else "Flexible Scheduling",
        "flexible_window_label": offering.flexible_window_label,
        "flexible_window_ended": offering.flexible_window_ended,
        "flexible_ends_on": offering.flexible_ends_on,
    }


def _class_page_edit_url(request: HttpRequest, offering: ClassOffering) -> str:
    """Where the class page's Edit button goes: the class's Overview, the screen the editor's Cancel returns to.

    The Overview carries every section of the class (registrations, Eventbrite, emails) and its own
    Edit, so the page leads there first rather than straight into the editor. Guild staff on a
    class they do not teach have no Overview (``_leave_class_url``), so they still go to the editor.
    """
    access = class_access(request, offering)
    if access is not None and access.can_view_overview:
        return reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
    return reverse("classes:teach_class_edit", kwargs={"pk": offering.pk})


def public_class_detail(request: HttpRequest, slug: str) -> HttpResponse:
    """A class's one permanent page (#1260), or an old run address sent on to it.

    ``slug`` is a class's address first; ``ClassRecord.page_run`` picks the run it is built from.
    It lists every open date with its own Register and how many times the class was taught. A
    Retired class 301s to its Class Type page. A folded class's old address 301s to the class it
    joined (#1617). A slug that is no class's is an old run address: a published or archived run's
    301s to its class's page with the query string kept, and anything else is a 404, as before.
    """
    record = ClassRecord.objects.filter(slug=slug).first()
    if record is not None:
        offering = record.page_run()
        if offering is None:
            raise Http404("No public run of this class.")
        if record.is_retired_now():
            category_path = reverse("classes:public_category", kwargs={"slug": record.category.slug})
            return _state_redirect(category_path)
        return _render_class_page(request, offering, times_taught=record.times_taught())
    query = request.META.get("QUERY_STRING", "")
    folded = FoldedClass.objects.select_related("into").filter(slug=slug).first()
    if folded is not None:
        return _state_redirect(folded.into.public_path + (f"?{query}" if query else ""))
    offering = get_object_or_404(
        ClassOffering.objects.on_class_pages()
        .select_related("category", "area", "class_record")
        .prefetch_related("sessions", "instructor_rows"),
        slug=slug,
    )
    if offering.class_record_id:
        return _state_redirect(offering.public_path + (f"?{query}" if query else ""))
    return _render_class_page(request, offering, times_taught=0)


def _state_redirect(path: str) -> HttpResponsePermanentRedirect:
    """A 301 whose target follows the class's state (#1260), cached for a day, not for good.

    A browser keeps a bare 301 without limit, so a visitor who met a Retired class would never
    see it again once it is offered again.
    """
    response = HttpResponsePermanentRedirect(path)
    patch_cache_control(response, max_age=STATE_REDIRECT_MAX_AGE)
    return response


def _register_code_query(request: HttpRequest) -> str:
    """``discount_code=<code>`` for Register links and the date picker when a Discount QR brought one, else "" (#1452).

    Register only fills its code box with it, and its own validation still decides the price.
    """
    from urllib.parse import urlencode

    code = request.GET["discount_code"].strip() if "discount_code" in request.GET else ""
    return urlencode({"discount_code": code}) if code else ""


def _render_class_page(request: HttpRequest, offering: ClassOffering, *, times_taught: int) -> HttpResponse:
    """The public class page for ``offering``, the run whose content it shows."""
    from hub.view_as import ROLE_ADMIN
    from membership.permissions import can_edit_class

    view_as = getattr(request, "view_as", None)
    # is_admin reflects the *actual* role — used for banners/admin links on the page.
    is_admin = view_as is not None and view_as.has_actual(ROLE_ADMIN)

    member = getattr(request.user, "member", None)
    is_instructor = member is not None and offering.teaches(member)

    # One shared rule decides edit rights: an admin, the lead or staff of the
    # category's guild (FK only), or the instructor. view_as preview is honored.
    can_edit_offering = can_edit_class(request, offering)
    edit_url = _class_page_edit_url(request, offering) if can_edit_offering else None

    context = _class_detail_context(request, offering)
    context.update(
        {
            "can_edit_offering": can_edit_offering,
            "edit_url": edit_url,
            "is_admin": is_admin,
            "is_instructor": is_instructor,
            "view_as": view_as,
            "times_taught": times_taught,
            "register_query": _register_code_query(request),
            "meta_pixel_event": _meta_pixel_event("ViewContent", offering),
        }
    )
    # Several open dates (#1260): the page books through Upcoming Dates, and the soonest of them
    # speaks for the class in the hero and the rail.
    open_runs: list[ClassOffering] = context["sibling_offerings"]
    if len(open_runs) > 1:
        context["several_dates"] = True
        context["next_run"] = open_runs[0]
    # Search reads the class (#1260): indexed while it has a date to book (#1615, the sitemap's rule),
    # at the class's address, as one Course with a CourseInstance for each open date.
    record = offering.class_record
    context.update(
        {
            "class_state": record.state,
            "class_indexable": not record.no_longer_offered and record.has_date_to_book,
            "canonical_path": reverse("classes:public_class_detail", kwargs={"slug": record.slug}),
            "class_json_ld": record.course_json_ld(
                offering, open_runs, register_links=context["site_config"].class_registration_enabled
            ),
        }
    )
    return render(request, "classes/public/detail.html", context)


def legacy_class_page(request: HttpRequest, alias: str) -> HttpResponse:
    """An old classes.pastlives.space class link (``/class/<alias>``): 301 to that class here.

    The old site's address now serves this app, so Discord posts, flyers and search results
    that point at a Drupal class page land here. A class that is no longer listed, or never
    came across, answers 410 Gone (#1259): a redirect to the catalog reads to a search engine
    as a soft 404, and Gone tells it to drop the old page. A visitor still gets the themed
    not found page, with its way to the catalog.
    """
    offering = ClassOffering.objects.on_class_pages().for_legacy_alias(alias)
    if offering is None:
        return render(request, "404.html", status=410)
    return _state_redirect(offering.public_path)


def public_instructor(request: HttpRequest, slug: str) -> HttpResponse:
    """Public instructor profile: bio, photo, their classes to come and the classes they taught (#1261).

    Current Classes is one card per class with a date to come, at its soonest. Past Classes is
    every other class with a public run they teach: linked while its page is up (Scheduled with
    another instructor's date, or Between runs), plain text once Retired, whose page is gone.
    """
    from membership.models import Member as MemberModel

    instructor = get_object_or_404(MemberModel, instructor_slug=slug, status=MemberModel.Status.ACTIVE)
    now = timezone.now()
    upcoming_runs = (
        ClassOffering.objects.public()  # type: ignore[misc]  # django-stubs can't see annotate() aliases
        .for_instructor(instructor)
        .select_related("class_record", "category")
        .prefetch_related("sessions", "instructor_rows", "price_options")
        # ``next_session_at``, not ``first_session_at``: that name is the ``bookable()`` /
        # ``upcoming()`` contract (the earliest session ever) and the booking gates read it.
        .annotate(next_session_at=Min("sessions__starts_at", filter=Q(sessions__starts_at__gte=now)))
        .filter(Q(next_session_at__isnull=False) | Q(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE))
        .order_by("next_session_at", "title")
    )
    current_classes: list[ClassOffering] = []
    for run in upcoming_runs:  # one card per class: its soonest date
        if all(shown.class_record_id != run.class_record_id for shown in current_classes):
            current_classes.append(run)
    taught = ClassOffering.objects.on_class_pages().filter(class_record=OuterRef("pk"), instructors=instructor)
    past_classes = sorted(
        ClassRecord.objects.filter(Exists(taught))
        .exclude(pk__in=[run.class_record_id for run in current_classes])
        .select_related("category"),
        key=lambda record: (not record.is_indexable, record.title.lower()),
    )
    return render(
        request,
        "classes/public/instructor.html",
        {
            "instructor": instructor,
            "current_classes": current_classes,
            "past_classes": past_classes,
            "settings_obj": ClassSettings.load(),
            "site_config": SiteConfiguration.load(),
        },
    )


def _client_ip(request: HttpRequest) -> str:
    """Best-effort client IP, honoring X-Forwarded-For when behind a proxy."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def _registration_initial_for_user(user: "AbstractBaseUser | AnonymousUser | None") -> dict[str, str]:
    """Pre-fill values pulled from the logged-in user's Member record."""
    if not user or not user.is_authenticated:
        return {}
    user = cast("AbstractUser", user)
    member = getattr(user, "member", None)
    if member is None:
        return {"email": user.email or ""}
    name = (member.preferred_name or member.full_legal_name or user.get_full_name() or "").strip()
    first_name, _, last_name = name.partition(" ")
    return {
        "first_name": first_name or user.first_name or "",
        "last_name": last_name.strip() or user.last_name or "",
        "email": member.primary_email or user.email or "",
        "phone": member.phone or "",
        "pronouns": member.pronouns or "",
    }


def _cache_registration_to_profile(request: HttpRequest, registration: Registration) -> None:
    """Seed the logged-in user's profile from their registration answers (no-op for guests).

    Only ever called with the signed in person's own seat: a seat they bought for someone else holds that
    person, nothing to remember about them (#1671).
    """
    if not request.user.is_authenticated:
        return
    from core.models import UserProfile

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.cache_from_registration(registration)
    # Remember the custom-question answers so the next registration pre-fills them.
    answers = {a.question_id: a.answer_text for a in registration.custom_answers.all()}
    if answers:
        profile.set_custom_answers(answers)


def _register_prefill(
    request: HttpRequest, claim: Registration | None = None
) -> tuple[str, dict[int, str], bool, dict[str, Any]]:
    """Resolve the email + pre-fill inputs for the registration form.

    The email is who is registering, so it decides the price. On POST it comes from the
    submitted data. On GET it is ``?email=`` (sent by the price summary's HTMX refresh, which
    also lets a returning guest's saved answers pre-fill) or, failing that, the logged-in
    user's own address, so a member's first render already quotes their price. The refresh
    carries the code box as it stands, and that rides into the initial too. Returns
    ``(bound_email, custom_answers_initial, answers_prefilled, field_initial)`` — the field
    initial pre-fills standard fields from the logged-in user's Member record (GET only).
    """
    field_initial: dict[str, Any] = {}
    if request.method == "POST":
        bound_email = (request.POST.get("email") or "").strip()
    else:
        field_initial.update(_registration_initial_for_user(request.user))
        if claim is not None:
            field_initial["email"] = claim.email  # the address the claim link was sent to (#1842)
        bound_email = (request.GET["email"] if "email" in request.GET else field_initial.get("email", "")).strip()
        if bound_email:
            field_initial["email"] = bound_email
        if "discount_code" in request.GET:
            field_initial["discount_code"] = request.GET["discount_code"]
        if CHOICE_PARAM in request.GET:
            field_initial[CHOICE_PARAM] = request.GET[CHOICE_PARAM]
        if "gift_code" in request.GET:
            # Apply sends the typed code and every other refresh the applied one (#1490 part 4c).
            field_initial["gift_code"] = request.GET["gift_code"]
        # A refresh always carries the email, and an unticked box sends nothing, so on a refresh a missing
        # use_credit means unticked; a first render starts ticked (#1490 part 4).
        field_initial["use_credit"] = "use_credit" in request.GET or "email" not in request.GET
    custom_answers_initial, answers_prefilled = prefill_answers(request.user, bound_email)
    return bound_email, custom_answers_initial, answers_prefilled, field_initial


def _stale_claim_link_redirect(request: HttpRequest, offering: ClassOffering) -> HttpResponse | None:
    """Claim-link collision guard: bounce a stale ``?waitlist_token=`` click, or ``None``.

    A manually promoted person may still hold an un-clicked auto claim link. If
    their registration already holds a seat (CONFIRMED / PENDING), a stale claim
    click must never create a duplicate registration row — redirect to their
    self-serve page. A CANCELLED / REFUNDED registrant falls through to the
    register form: they were told they're out (removal email) and may
    legitimately sign up again.
    """
    waitlist_token = request.GET.get("waitlist_token", "")
    if not waitlist_token:
        return None
    claiming = Registration.objects.filter(self_serve_token=waitlist_token, class_offering=offering).first()
    if claiming is None or claiming.status not in (Registration.Status.CONFIRMED, Registration.Status.PENDING):
        return None
    messages.success(request, "Good news! You're already in this class.")
    return redirect("classes:my_registration", token=claiming.self_serve_token)


def _confirm_free_registration(
    request: HttpRequest, registration: Registration, spend: CreditSpend, *, session_id: str
) -> HttpResponse:
    """Nothing for a card to pay: confirm + email immediately, no Stripe round-trip.

    A $0 total, or one the signup's held credit covers whole (#1490 part 4), which is then what it paid.
    Confirmed under the row's lock and only as it was priced: still unpaid, on this option, holding the
    credit ``spend`` planned (#1842). Otherwise this request's hold goes back and the buyer checks again.
    """
    from billing.credit_spend import release_request_hold

    with transaction.atomic():
        ours = registration.is_at_checkout(session_id) and registration.holds_credit(spend.credit_cents)
        if ours:
            _mark_free_seat_confirmed(request, registration)
        else:
            release_request_hold(registration, spend)
    if not ours:
        return _moved_on(request, registration)
    checkout_visits.reach(request, registration.class_offering, CheckoutCount.Part.SIGNED_UP, signups=[registration])
    _announce_free_seat(registration)
    return redirect("classes:register_success", **registration.class_offering.register_kwargs)


def _confirm_free_order(request: HttpRequest, rows: list[Registration]) -> bool:
    """Confirm every seat of a group order nothing is left to pay on, then send their emails.

    All or none, under the rows' locks: False when any seat was let go or no longer holds its share of the
    credit, because the order was started again in another tab (#1842).
    """
    with transaction.atomic():
        ours = all(
            [row.is_at_checkout("") and row.holds_credit(row.credit_cents) for row in sorted(rows, key=lambda r: r.pk)]
        )
        if ours:
            for row in rows:
                _mark_free_seat_confirmed(request, row)
    if ours:
        for row in rows:
            _announce_free_seat(row)
    return ours


def _mark_free_seat_confirmed(request: HttpRequest, registration: Registration) -> None:
    """Write the confirm of a seat nothing is left to pay on.

    Attributes the confirmation to the acting user (registrant) so the audit
    feed records who confirmed, not "System".
    """
    registration._acting_user = (
        request.user
        if request.user.is_authenticated
        else (registration.member.user if registration.member and registration.member.user else None)
    )
    registration.status = Registration.Status.CONFIRMED
    registration.confirmed_at = timezone.now()
    registration.amount_paid_cents = registration.credit_cents
    # The code goes with the price it gave, whatever another tab wrote on the row since.
    registration.save(update_fields=["status", "confirmed_at", "amount_paid_cents", "discount_code"])
    if registration.discount_code_id:
        _bump_discount_use_count(registration.discount_code_id)
        _log_discount_redeemed(registration)


def _announce_free_seat(registration: Registration) -> None:
    """Send a confirmed free seat's emails and set up its account, once its confirm is saved."""
    send_registration_confirmation(registration)
    send_class_welcome_email(registration)
    emit_instructor_new_registration(registration)
    send_admin_registration_notification(registration)
    from classes.services.mailchimp_subscribe import subscribe_registration

    # Subscribe before account creation; the profile opt-in stamp is mirrored
    # afterwards, inside ensure_account_for_registration.
    subscribe_registration(registration)
    from core.services.guest_account import ensure_account_for_registration

    ensure_account_for_registration(registration)


RESTARTED_ORDER_CANCEL_REASON = "The buyer started their order again before paying."
ORDER_CLASS_FULL = (
    "This class just filled up, so these seats can't be booked. You can still join the waitlist yourself."
)


def _paid_landing(registration: Registration) -> str:
    """Where a payer lands after Checkout: the thank you page, which carries no link to the signup.

    The person taking the class keeps ``reg``. A buyer paying for someone else's seat (a gift or a
    booked group seat) never gets that person's token in a link, because it opens the page that can
    cancel their seat (#1490 part 6, #1671), so they land on the plain thank you.
    """
    path = reverse("classes:register_success", kwargs=registration.class_offering.register_kwargs)
    return path if registration.paid_by_someone_else else f"{path}?reg={registration.self_serve_token}"


def _refuses_signup(form: RegistrationForm, registration: Registration) -> bool:
    """Refuse, on the form, a signup that lands on a seat someone else paid for; False to resume as before.

    A seat bought for this person (a gift, or a seat in a group order, #1671) is the buyer's to pay
    for and the attendee's to keep: resuming it would show the attendee the buyer's checkout, so a
    second signup of their own is refused whoever sends it.
    """
    if not registration.paid_by_someone_else:
        return False
    first_name = form.cleaned_data["first_name"]
    form.add_error("email", f"{first_name} is already signed up for {registration.class_offering.title}.")
    return True


def _already_signed_up_message(registration: Registration) -> str:
    """What to tell someone whose second signup we just turned into their first one."""
    title = registration.class_offering.title
    if registration.status == Registration.Status.WAITLISTED:
        return f"You're already on the waitlist for {title}. We'll email you if a spot opens."
    if registration.status == Registration.Status.CONFIRMED:
        return f"You're already registered for {title}."
    return f"You already started signing up for {title}. Here's where you left off."


_SESSION_REGISTRATION_KEY = "classes_registration_pks"
# Enough for anyone signing up for a season of classes from one browser, and a ceiling
# so a bot cannot grow one session row without bound.
_SESSION_REGISTRATION_LIMIT = 50
# One resume link per registration per window, however many times the form is POSTed.
# Without it, anyone who knows an address could use this to mail-bomb its owner.
_RESUME_LINK_THROTTLE_SECONDS = 15 * 60
# The signups this browser has already reported to Meta as a Purchase, so a reload of the thank you
# page counts nothing twice. Same ceiling as the list above.
_SESSION_META_PURCHASES_KEY = "meta_pixel_purchases"
# The thank you page's query parameters that carry a token, taken off its address before Meta reads it.
_META_PURCHASE_DROP_PARAMS = ("reg", "session_id")


def _meta_pixel_event(
    name: str, offering: ClassOffering, *, drop_params: tuple[str, ...] = (), **extra: Any
) -> dict[str, Any]:
    """One Meta Pixel standard event about ``offering`` for ``includes/meta_pixel_event.html``.

    Only the class is described: its title and its run's id. Nothing about the person goes to Meta.
    """
    return {
        "name": name,
        "data": {"content_name": offering.title, "content_ids": [str(offering.pk)], "content_type": "product", **extra},
        "drop_params": list(drop_params),
    }


def _meta_purchase_event(request: HttpRequest, offering: ClassOffering) -> dict[str, Any] | None:
    """The Purchase for the seats this browser just booked on ``offering``, or None.

    The thank you page is a plain GET anyone can reload, so a booking counts once: the seats are the
    ones this browser made (``_remember_registration``) that hold a seat and were not reported before.
    The value is what the seats were booked for, credit and gift codes included (the same provisional
    ``amount_paid_cents`` the webhook settles). With the pixel off the session is left alone.
    """
    if not settings.META_PIXEL_ID or getattr(request, "surface", "members") != "public":
        return None
    reported = list(request.session.get(_SESSION_META_PURCHASES_KEY, []))
    rows = list(
        Registration.objects.filter(
            pk__in=request.session.get(_SESSION_REGISTRATION_KEY, []),
            class_offering=offering,
            status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES,
        ).exclude(pk__in=reported)
    )
    if not rows:
        return None
    request.session[_SESSION_META_PURCHASES_KEY] = [*reported, *(row.pk for row in rows)][-_SESSION_REGISTRATION_LIMIT:]
    return _meta_pixel_event(
        "Purchase",
        offering,
        drop_params=_META_PURCHASE_DROP_PARAMS,
        num_items=len(rows),
        value=sum(row.amount_paid_cents for row in rows) / 100,
        currency="USD",
    )


def _remember_registration(request: HttpRequest, registration: Registration) -> None:
    """Record that THIS browser created this registration.

    The register form authenticates nobody — the email address is typed, not proved —
    so the session is what separates the impatient second click from a stranger who
    happens to know someone's address. Stored server side (the default database session
    backend), so the browser holds an opaque session id and never the row ids.
    """
    remembered = [pk for pk in request.session.get(_SESSION_REGISTRATION_KEY, []) if pk != registration.pk]
    remembered.append(registration.pk)
    request.session[_SESSION_REGISTRATION_KEY] = remembered[-_SESSION_REGISTRATION_LIMIT:]


def _owns_registration(request: HttpRequest, registration: Registration) -> bool:
    """Whether this requester has proved the registration is theirs.

    Two proofs count. The browser created it, which is the double-click case and the
    reason that path stays frictionless. Or the requester is signed in as the member the
    row is linked to, which was proved by the login, not by typing an address.

    A typed email address is not a proof and never becomes one here. The claim-link flow
    is authenticated separately, by an unguessable token that only reaches the inbox.
    """
    if registration.pk in request.session.get(_SESSION_REGISTRATION_KEY, []):
        return True
    if not request.user.is_authenticated:
        return False
    member = getattr(request.user, "member", None)
    return member is not None and registration.member_id == member.pk


def _deflect_to_emailed_link(request: HttpRequest, registration: Registration) -> HttpResponse:
    """Answer an unproved resume request without confirming anything or touching the row.

    Nothing about the registration changes and no Stripe call is made: an unproved
    submitter must not be able to expire somebody's checkout, re-mint it at a different
    price, or rewrite the discount code on it. The self-serve token stays out of the
    response — handing it over would let anyone who knows an address open, and cancel,
    that person's booking.

    The link goes to the address on file instead, throttled so this cannot be turned
    into a mail bomb, and the reply says only what is true for any address at all. The
    password-reset shape: a stranger learns nothing, and a registrant who came back on a
    new device is one email away from their signup.
    """
    from django.core.cache import cache

    if cache.add(f"classes:resume-link:{registration.pk}", True, _RESUME_LINK_THROTTLE_SECONDS):
        from classes.emails import send_registration_resume_link

        send_registration_resume_link(registration)
    messages.info(
        request,
        "If you have already started signing up for this class, we just emailed that address "
        "a link to pick up where you left off.",
    )
    return redirect(registration.class_offering.public_path)


def _self_serve_redirect(request: HttpRequest, registration: Registration) -> HttpResponse:
    """The self-serve page plus a note saying where this signup stands.

    It is a status page, not a payment page: ``my_registration_pay`` only serves a
    CONFIRMED row that still owes a balance, so a PENDING row cannot pay from there.
    That is why this is the landing for signups with nothing to pay right now, and
    never the answer to an unusable Checkout Session.
    """
    messages.info(request, _already_signed_up_message(registration))
    return redirect("classes:my_registration", token=registration.self_serve_token)


def _resume_existing_registration(
    request: HttpRequest, registration: Registration, form: RegistrationForm
) -> HttpResponse:
    """Send a repeat registrant back into the signup they already have, never into a second one.

    Ownership is checked here rather than at the call sites, because every route into a
    resume has to pass it: the pre-save lookup, and the loser of a race that only learns
    another row exists when the constraint rejects its insert. An unproved requester is
    deflected before anything is read from Stripe or written anywhere.

    A PENDING row is unfinished business and goes to :func:`_resume_pending_checkout`.
    A CONFIRMED or WAITLISTED row has nothing to pay this minute, so it goes to the
    self-serve page with a note. A seat someone else paid for never reaches here: it is refused
    first (:func:`_refuses_signup`).
    """
    if not _owns_registration(request, registration):
        return _deflect_to_emailed_link(request, registration)
    if registration.status == Registration.Status.PENDING:
        # A row started before this browser had a source takes what it knows now (2026-12-29).
        stamp_if_blank(request, registration)
        return _resume_pending_checkout(request, registration, form)
    return _self_serve_redirect(request, registration)


def _resume_pending_checkout(request: HttpRequest, registration: Registration, form: RegistrationForm) -> HttpResponse:
    """Take an unfinished signup back to checkout, reusing its Stripe session only when that is honest.

    The stored session is reused only when Stripe still calls it ``open`` **and** its
    ``amount_total`` equals what this submission computes. The price is re-derived
    every time because it is not stable between visits: a discount code typed on the
    second attempt, a sale an admin flipped on, an auto-apply code that has since
    expired, or a membership that started all move it. Redirecting to the stored page
    regardless would charge the first visit's number without saying so.

    Anything else mints a fresh session **on the same row**. A second row is no longer
    available as a fallback, and nothing reaps a PENDING row yet, so an expired session
    would otherwise leave someone holding a seat they can neither pay for nor re-book.
    The stale session is expired once the row names the new one, so an old tab cannot pay the
    old price and Stripe's word that the old one closed never lets go of the signup (#1842).

    Two cases never mint. A session Stripe reports as already paid means the webhook is
    behind, and a second session would take the money twice. A Stripe we cannot reach
    is unknown, not permission to charge again; both land on the self-serve page.
    """
    from billing import stripe_utils

    session = None
    if registration.stripe_session_id:
        try:
            session = stripe_utils.retrieve_checkout_session(session_id=registration.stripe_session_id)
        except Exception:
            logger.exception(
                "Could not retrieve Checkout session for registration %s; leaving the signup as it stands.",
                registration.pk,
            )
            return _self_serve_redirect(request, registration)

    if session is not None and session["payment_status"] == "paid":
        messages.info(request, "We're finishing up your payment. Your confirmation email is on its way.")
        return redirect(_paid_landing(registration))

    stale_id = registration.stripe_session_id if session is not None and session["status"] == "open" else ""
    if not registration.holds_choice(form.choice):
        refusal = _change_picked_option(request, registration, form, session)
        if refusal is not None:
            return refusal
        session = None  # the old page sells the old option; the new one gets its own

    # The card part, with the credit as this submission plans it; the open page is still honest only when
    # it charges that and the row still holds that credit (#1490 part 4).
    spend = form.credit_spend()
    if session is not None and session["status"] == "open":
        unchanged = session["amount_total"] == spend.card_cents and registration.credit_cents == spend.credit_cents
        if unchanged and session["url"]:
            checkout_visits.reach(
                request, registration.class_offering, CheckoutCount.Part.PAYMENT, signups=[registration]
            )
            return redirect(session["url"])
    from billing.exceptions import CreditChangedError

    try:
        response = _start_registration_payment(request, form, registration, rollback_on_failure=False)
    except CreditChangedError as error:
        messages.error(request, str(error))
        return redirect(request.get_full_path())
    if stale_id:
        _close_replaced_checkout(registration, stale_id)
    return response


def _close_replaced_checkout(registration: Registration, session_id: str) -> None:
    """Close the page a repriced signup no longer waits on; one it still names, because this tab lost, stays open.

    Best effort, exactly as the orientation hold release treats it: the session's own expiry is the backstop,
    and the new session is what the registrant is being sent to.
    """
    from billing import stripe_utils

    registration.refresh_from_db(fields=["status", "stripe_session_id"])
    if registration.stripe_session_id == session_id and registration.status == Registration.Status.PENDING:
        return
    try:
        stripe_utils.expire_checkout_session(session_id=session_id)
    except Exception:
        logger.exception("Could not expire the stale Checkout session for registration %s.", registration.pk)


def _moved_on(request: HttpRequest, registration: Registration) -> HttpResponse:
    """Answer a tab whose signup another tab has since paid, changed or let go (#1842).

    A paid one shows where it stands. An unpaid one goes back to Register, the only page that can take it to
    payment, which starts on the option it holds now; one let go starts again there.
    """
    registration.refresh_from_db()
    query = request.GET.copy()
    query.pop("waitlist_token", None)  # the row left the waitlist, and its claim link only leads to its status page
    if registration.status == Registration.Status.CANCELLED:
        messages.info(request, "This signup was let go before it was paid. Sign up again below.")
    elif registration.status == Registration.Status.PENDING:
        what = "the option" if registration.option_name else "the details"
        messages.info(request, f"You changed this signup in another tab. Check {what} below, then continue.")
        if registration.option_name:
            query[CHOICE_PARAM] = str(registration.price_option_id or STANDARD_KEY)
    else:
        return _self_serve_redirect(request, registration)
    return redirect(f"{request.path}?{query.urlencode()}" if query else request.path)


def _change_picked_option(
    request: HttpRequest, registration: Registration, form: RegistrationForm, session: Any
) -> HttpResponse | None:
    """Put the option picked this time on an unpaid signup (#1842), or answer why it stays as it was.

    ``session`` is its Stripe session, None when it has none. The old page is closed once the row names its new
    one (:func:`_close_replaced_checkout`); paid before that, it still buys the option it was opened with
    (``classes.webhook_handlers._match_paid_option``). The new option's places are checked under the class's lock.
    """
    if session is not None and session["status"] == "complete":
        return _self_serve_redirect(request, registration)  # a bank payment still on its way
    if form.take_places(registration):
        return None
    if not registration.is_unchanged():
        return _moved_on(request, registration)
    messages.error(request, form.places_refusal())
    return redirect(request.get_full_path())


def _save_registration(form: RegistrationForm, offering: ClassOffering, email: str) -> tuple[Registration, bool]:
    """Create the registration, or hand back the one a concurrent POST already wrote.

    ``uq_registration_seat_email`` is the backstop for the race the pre-save lookup
    cannot see: two POSTs that both read "no signup yet" before either has written.
    The loser gets an IntegrityError, which is an outcome to handle, not a 500. The
    savepoint keeps the rest of the request usable afterwards.

    Args:
        form: A validated ``RegistrationForm`` ready to save.
        offering: The class being signed up for.
        email: The address the form validated, used to find the race winner.

    Returns:
        ``(registration, created)`` — ``created`` is False when the row came back
        from the race rather than from this request's insert.

    Raises:
        PlacesTakenError: When the class has price options and the last places went while the form
            was open; read under the class row's lock, so two buyers never share a place (#1842).
        IntegrityError: When the collision was not the seat constraint. Nothing
            else is swallowed.
    """
    try:
        with transaction.atomic():
            if form.choice is not None and not form.is_waitlist and not form.places_are_open(None):
                # A double click: the first one took the places, and this one belongs on its signup.
                first = offering.live_registration_for_email(email)
                if first is not None:
                    return first, False
                raise PlacesTakenError(form.places_refusal())
            registration = form.save()
            if form.choice is None:
                registration.count_people_if_options_came()
            return registration, True
    except IntegrityError:
        winner = offering.live_registration_for_email(email)
        if winner is None:
            raise
        return winner, False


def _claimed_waitlist_registration(request: HttpRequest, offering: ClassOffering) -> Registration | None:
    """The WAITLISTED row this request is claiming a spot for, or ``None``.

    ``send_waitlist_spot_available`` mails a link to the register form carrying
    ``?waitlist_token=<self_serve_token>``, and the form posts back to that same URL
    (no ``action``), so the token is on the POST as well as the GET. A claim is what
    tells the signup guard that this person's existing waitlist row is the thing being
    converted rather than a duplicate to bounce.
    """
    token = request.GET.get("waitlist_token", "").strip()
    if not token:
        return None
    return offering.registrations.filter(self_serve_token=token, status=Registration.Status.WAITLISTED).first()


def _own_option_claim(request: HttpRequest, claim: Registration | None) -> Registration | None:
    """``claim`` when it is a price option's and this person's own row (#1842), else None: an ordinary signup.

    What was agreed on the waitlist belongs to that row alone, so the link honours it only for the row's own
    address, in any letter case. A first look, with no address yet, is honoured: the link only ever reached that inbox.
    Whether its price still holds is :attr:`Registration.has_live_offer`.
    """
    if claim is None or not claim.option_name:
        return None
    sent = request.POST if request.method == "POST" else request.GET
    if "email" not in sent and request.method != "POST":
        return claim
    return claim if sent.get("email", "").strip().lower() == claim.email.lower() else None


def _convert_waitlist_claim(
    request: HttpRequest, form: RegistrationForm, registration: Registration
) -> HttpResponse | None:
    """Turn a claimed waitlist place into a real seat, on the row that was waiting.

    The claimant was told a spot opened and sent a link with a deadline. Their row moves
    WAITLISTED to PENDING before checkout so it holds the seat for the length of the
    payment, the way any other in-progress signup does; a free class confirms outright.
    No new row is written, which is what the seat constraint requires and what the old
    flow got wrong (it wrote a second row and left the waitlist row standing).

    WAITLISTED to PENDING dispatches nothing (``_dispatch_status_notification`` acts on
    CONFIRMED and REFUNDED only), so the claimant gets the checkout they asked for and
    no stray "you joined the waitlist" mail. If Stripe refuses, the row goes back to
    WAITLISTED and the error propagates: the claim is exactly where it started.

    Returns None when a price option's places are gone, so the page redraws with the reason (#1842).
    """
    # The claim link's token came from the registrant's inbox, which is proof enough to
    # hand this browser the row for the rest of its session.
    _remember_registration(request, registration)
    # The waiting row was made on an earlier visit; one with no source takes this browser's (2026-12-29).
    stamp_if_blank(request, registration)
    if form.choice is not None or registration.option_name:
        # The second is an option picked before the class went back to one price: it comes off here. Read under the class row's lock: a pair needs two places still open (#1842).
        if not form.take_places(registration, status=Registration.Status.PENDING):
            registration.refresh_from_db()
            if registration.status != Registration.Status.WAITLISTED:
                return _self_serve_redirect(request, registration)  # a second click: the first one took it
            form.add_error(None, ValidationError(form.places_refusal(), code=CheckoutCount.Reason.FULL))
            return None
    elif not registration.start_claim():
        registration.refresh_from_db()
        return _self_serve_redirect(request, registration)  # a second click: the first one took it
    from billing.exceptions import CreditChangedError

    try:
        return _start_registration_payment(request, form, registration, rollback_on_failure=False)
    except CreditChangedError as error:
        # The balance moved under the lock: back in the queue, nothing held, and the page redrawn.
        registration.return_to_waitlist()
        messages.error(request, str(error))
        return redirect(request.get_full_path())
    except Exception:
        # Stripe refused. Put them back in the queue rather than leaving a PENDING row
        # holding a seat nobody paid for and nothing reaps yet; the claim link still
        # works from WAITLISTED, so the next click can try again. Only while the row is
        # still PENDING: a free class confirms inside that call, and a failure in the
        # confirmation fan-out must not un-confirm a seat that was granted. Any credit the
        # row held goes back with it (#1490 part 4).
        registration.refresh_from_db()
        if registration.status == Registration.Status.PENDING:
            registration.return_to_waitlist()
        raise


def _joined_waitlist(request: HttpRequest, registration: Registration) -> HttpResponse:
    """Finish a waitlist signup: the confirmation email, the note, the self-serve page."""
    send_waitlist_joined_confirmation(registration)
    messages.success(
        request,
        f"You're on the waitlist for {registration.class_offering.title}. We'll email you if a spot opens.",
    )
    return redirect("classes:my_registration", token=registration.self_serve_token)


def _start_registration_payment(
    request: HttpRequest, form: RegistrationForm, registration: Registration, *, rollback_on_failure: bool = True
) -> HttpResponse:
    """Take a saved registration to payment, or straight to confirmed when it costs nothing.

    Args:
        request: The registration POST, used for the absolute return URLs.
        form: The validated form, which owns the discount arithmetic.
        registration: The row this signup is being paid for.
        rollback_on_failure: Delete the row when Stripe refuses. True for a row this
            request just created, where the row is half-built and nobody has seen it.
            False when minting a replacement session for a row that existed before this
            request: deleting that would throw away waivers, answers and the audit
            trail, so the error propagates and the row is left exactly as it was.

    Returns:
        A redirect to Stripe's hosted Checkout page, or to the confirmation page
        for a total of $0.
    """
    from billing.credit_spend import hold_for_registration
    from billing.exceptions import CreditChangedError, SignupMovedOnError

    offering = registration.class_offering
    final_price = form.compute_final_price_cents()
    # Captured before the new id overwrites it: it is part of the idempotency key.
    previous_session_id = registration.stripe_session_id
    # Re-stamped, not assumed, before either ending: a resumed signup can carry a code the first
    # attempt did not, and the row must name the code whose price it charges or confirms.
    registration.discount_code = form.validated_discount
    with transaction.atomic():
        ours = registration.is_at_checkout(previous_session_id)
        if ours:
            registration.save(update_fields=["discount_code"])
    if not ours:
        return _moved_on(request, registration)

    # Credit pays first, held on the row under the member's lock, so the card is asked only for the rest.
    try:
        spend = hold_for_registration(
            registration,
            form.credit_member,
            price_cents=final_price,
            shown_cents=form.credit_shown,
            certificate=form.gift_certificate,
            code_shown_cents=form.gift_shown,
        )
    except SignupMovedOnError:
        return _moved_on(request, registration)
    except CreditChangedError as error:
        if not rollback_on_failure:
            raise  # a row that existed before this request: its caller decides where it goes
        registration.delete_unpaid()
        messages.error(request, str(error))
        return redirect(request.get_full_path())

    if spend.card_cents == 0:
        return _confirm_free_registration(request, registration, spend, session_id=previous_session_id)

    # Paid class — kick off Stripe Checkout.
    from billing import stripe_utils

    visit_day = checkout_visits.checkout_metadata(request, offering)

    success_url = request.build_absolute_uri(_paid_landing(registration))
    cancel_url = (
        request.build_absolute_uri(reverse("classes:register_cancelled", kwargs=offering.register_kwargs))
        + f"?reg={registration.self_serve_token}"
    )

    try:
        checkout = stripe_utils.create_class_checkout_session(
            amount_cents=spend.card_cents,
            product_name=_checkout_product_name(registration),
            customer_email=registration.payer_email,
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={
                "registration_id": str(registration.pk),
                "class_slug": offering.slug,
                "kind": "class_registration",
                # What the credit paid and whose, so a payment landing after the hold was released can take it again.
                **_credit_metadata(form, spend),
                # Which option this page sells, so its payment buys that one whatever the row says by then (#1842).
                **registration.option_metadata(),
                # The day this visit opened the form, so its payment counts as Signed up there (#1937).
                **visit_day,
            },
            # The key has to change when the session being replaced changes, or Stripe
            # answers a re-mint with the very session we just expired. Keyed on the row,
            # the price and the session it supersedes: two concurrent POSTs replacing the
            # same stale session still share a key, so they share one new session rather
            # than leaving a second payable page open.
            idempotency_key=f"class-checkout-reg-{registration.pk}-{spend.card_cents}-{previous_session_id or 'first'}"
            + (f"-option-{registration.price_option_id or 'standard'}" if registration.option_name else "")
            # Stripe refuses a key it has seen with other metadata, and the day is metadata.
            + "".join(f"-visit-{day}" for day in visit_day.values()),
        )
    except Exception:
        if rollback_on_failure:
            registration.delete_unpaid()  # roll back the half-created registration
        raise

    if _attach_checkout(registration, checkout, replaces=previous_session_id, price_cents=final_price):
        checkout_visits.reach(request, offering, CheckoutCount.Part.PAYMENT, signups=[registration])
        return redirect(checkout["url"])
    return _moved_on(request, registration)


def _checkout_product_name(registration: Registration) -> str:
    """The one line the buyer reads on Stripe's page and receipt: the class, its option and its sale.

    A series is still ONE line item at the series price, so only its name gains a "(N-session series)" suffix.
    No loop, no fan-out: one Registration, one Checkout Session, one charge, one seat (Option A). "(Sale)" is a
    label too: the amount already carries the sale price.
    """
    offering = registration.class_offering
    name = offering.title
    if offering.is_series and offering.series_session_count > 1:
        name = f"{offering.title} ({offering.series_session_count}-session series)"
    if registration.option_name:
        name = f"{name}: {registration.option_summary}"
    return f"{name} (Sale)" if offering.sale_is_active else name


def _attach_checkout(registration: Registration, checkout: dict[str, Any], *, replaces: str, price_cents: int) -> bool:
    """Put a freshly opened Checkout on its signup, or close it when another tab got there first (#1842).

    Stripe answered with no lock held, so the row is read again under one: only the page of the option on the
    row may stay open. A page that will not close can still be paid; the webhook then reads the option it sold
    off its own metadata.
    """
    from billing import stripe_utils

    with transaction.atomic():
        if registration.is_at_checkout(replaces, checkout["id"]):
            registration.stripe_session_id = checkout["id"]
            registration.amount_paid_cents = price_cents  # provisional, credit included; webhook is canonical
            registration.save(update_fields=["stripe_session_id", "amount_paid_cents"])
            return True
    try:
        stripe_utils.expire_checkout_session(session_id=checkout["id"])
    except Exception:
        logger.exception("Could not close superseded Checkout %s of registration %s.", checkout["id"], registration.pk)
    return False


def _credit_metadata(form: RegistrationForm, spend: CreditSpend) -> dict[str, str]:
    """The Checkout metadata naming the credit this session was planned with ("0" for none) and whose it is.

    ``credit_cents`` is the member's part; a gift code's part rides as ``gift_cents`` and the code's
    certificate (#1490 part 4c). The payment webhook settles the row's hold against them, since a
    resume may have changed the hold after this session was minted.
    """
    metadata = {"credit_cents": str(spend.member_cents)}
    if spend.member_cents:
        metadata["credit_member_id"] = str(cast("Member", form.credit_member).pk)
    if spend.code_cents:
        metadata["gift_cents"] = str(spend.code_cents)
        metadata["gift_certificate_id"] = str(cast("GiftCertificate", form.gift_certificate).pk)
    return metadata


def _register_run(class_slug: str, pk: int) -> ClassOffering:
    """The public run ``pk`` of the class at ``class_slug``, or a 404 (#1260).

    A run whose class is not ``class_slug`` is a 404 too, so one run has one register address.
    """
    offering = get_object_or_404(
        ClassOffering.objects.public().select_related("category", "class_record").prefetch_related("price_options"),
        pk=pk,
    )
    if offering.register_kwargs["class_slug"] != class_slug:
        raise Http404("This run belongs to another class.")
    return offering


def register_old_address(request: HttpRequest, slug: str, route: str) -> HttpResponse:
    """A run's old register, success or cancelled address, moved for good to its class (#1260).

    The query string goes along unchanged: a waitlist claim link carries ``waitlist_token`` and
    Stripe returns an open Checkout with ``reg``, and dropping either loses the seat.
    """
    offering = get_object_or_404(
        ClassOffering.objects.on_class_pages().select_related("category", "class_record"), slug=slug
    )
    query = request.META.get("QUERY_STRING", "")
    target = reverse(f"classes:{route}", kwargs=offering.register_kwargs)
    # A POST (a form loaded before the move, sent after it) goes on as a 308, which keeps the
    # method and the body; a 301 would turn it into an empty GET.
    return HttpResponsePermanentRedirect(
        target + (f"?{query}" if query else ""), preserve_request=request.method == "POST"
    )


def _submit_registration(
    request: HttpRequest, form: RegistrationForm, *, existing: Registration | None, claim: Registration | None
) -> HttpResponse | None:
    """Act on a valid signup: convert a claim, start a new signup, or go back to the one already there.

    One signup per person per class. The impatient second click belongs on the page the first
    one was already taking them to, not on a second row eating a second seat. ``existing`` was
    resolved from the same (stripped) address the form cleans to, because the shape of the form
    depended on the answer; if the two ever disagreed, the constraint still catches the duplicate
    at the insert and ``_save_registration`` resumes from there.

    Several seats, or a seat for someone else (#1671), is a group order with its own path.

    Returns None when the form was refused after all (a seat someone else paid for, or seats gone
    by the time the order was written), so the page redraws with the reason.
    """
    offering = form.offering
    if form.is_group_order:
        return _start_group_order(request, form)
    if existing is not None and claim is not None and claim.pk == existing.pk and not form.is_waitlist:
        return _convert_waitlist_claim(request, form, existing)
    if existing is None:
        stamp_visit_source(request, form.instance)
        try:
            registration, created = _save_registration(form, offering, form.cleaned_data["email"])
        except PlacesTakenError as refusal:
            form.add_error(None, ValidationError(str(refusal), code=CheckoutCount.Reason.FULL))
            return None
        if created:
            # This browser made it, so this browser may resume it. Written before any Stripe
            # round trip, so a registrant who abandons checkout and clicks again still owns
            # the row they are coming back to.
            _remember_registration(request, registration)
            _cache_registration_to_profile(request, registration)
            if form.is_waitlist:
                # The form set status=WAITLISTED on save (see RegistrationForm.save), so the
                # WAITLIST_JOINED activity was logged at creation time.
                return _joined_waitlist(request, registration)
            return _start_registration_payment(request, form, registration)
        existing = registration
    if _refuses_signup(form, existing):
        return None
    return _resume_existing_registration(request, existing, form)


def _answer_signup(
    request: HttpRequest, form: RegistrationForm, *, existing: Registration | None, claim: Registration | None
) -> HttpResponse | None:
    """Act on a posted form (:func:`_submit_registration`), counting how far its visit got (#1937).

    Returns None when the form was refused, so the page redraws with the reason. A waitlist signup counts nothing.
    """
    if form.is_waitlist:
        return _submit_registration(request, form, existing=existing, claim=claim) if form.is_valid() else None
    offering = form.offering
    checkout_visits.reach(request, offering, CheckoutCount.Part.NEXT)
    response = _submit_registration(request, form, existing=existing, claim=claim) if form.is_valid() else None
    if response is None:
        checkout_visits.refuse(request, offering, form)
    else:
        checkout_visits.refuse_if_sent_back(request, offering, response)
    return response


def _posts_group_order(request: HttpRequest) -> bool:
    """Whether this POST is a group order (#1671): more than one Who's Coming? row, or one row for someone else.

    Read before the form exists, because a group order never resumes one signup. The form decides
    again from the validated rows (:attr:`RegistrationForm.is_group_order`).
    """
    from classes.forms import SEAT_ME, SEAT_PREFIX

    try:
        total = int(request.POST.get(f"{SEAT_PREFIX}-TOTAL_FORMS", 0))
    except ValueError:
        return False
    return total > 1 or (total == 1 and request.POST.get(f"{SEAT_PREFIX}-0-kind") != SEAT_ME)


def _quoted_seats(request: HttpRequest) -> int:
    """The seat count a price refresh carries (``?seats=``), else 1; the form caps it to what the class offers."""
    try:
        return max(1, int(request.GET.get("seats", 1)))
    except ValueError:
        return 1


def _release_own_unpaid_signups(request: HttpRequest, offering: ClassOffering) -> None:
    """Let go of the unpaid signups this browser started in this class before it starts an order again (#1671).

    Only rows this browser made (:func:`_remember_registration`) and only while still PENDING, so nothing
    anyone paid for and nothing another person started is touched. Their Checkout is expired best effort
    so an old tab cannot pay for seats that are no longer held; the expiry event that follows finds the
    rows already cancelled and does nothing.
    """
    from billing import stripe_utils

    rows = list(
        Registration.objects.filter(
            pk__in=request.session.get(_SESSION_REGISTRATION_KEY, []),
            class_offering=offering,
            status=Registration.Status.PENDING,
        )
    )
    for session_id in {row.stripe_session_id for row in rows if row.stripe_session_id}:
        try:
            stripe_utils.expire_checkout_session(session_id=session_id)
        except Exception:
            logger.exception("Could not expire Checkout session %s for a restarted order.", session_id)
    for row in rows:
        row.release_hold(reason=RESTARTED_ORDER_CANCEL_REASON)


def _start_group_order(request: HttpRequest, form: RegistrationForm) -> HttpResponse | None:
    """Write every seat of a group order (#1671) and take it to payment, or redraw when the seats are gone.

    The seats left are read again under the class row's lock, so two orders for the last seats cannot
    both be written; the loser redraws with how many are left and nothing reaches Stripe. A seat email
    somebody took since the form was checked is caught by ``uq_registration_seat_email`` the same way.
    """
    from classes.forms import SEAT_ALREADY_SEATED, seats_left_refusal

    offering = form.offering
    try:
        with transaction.atomic():
            locked = ClassOffering.objects.select_for_update().get(pk=offering.pk)
            spots = locked.spots_remaining
            if form.choice is not None and spots is not None and form.places_needed > spots:
                form.add_error(None, ValidationError(form.places_refusal(spots), code=CheckoutCount.Reason.FULL))
                return None
            if form.choice is None and spots is not None and form.seat_count > spots:
                form.add_error(None, ValidationError(seats_left_refusal(max(spots, 0)), code=CheckoutCount.Reason.FULL))
                return None
            rows = form.save_group_order(stamp=lambda registration: stamp_visit_source(request, registration))
            if form.choice is None:
                for row in rows:
                    row.count_people_if_options_came()
    except IntegrityError:
        taken = f"{SEAT_ALREADY_SEATED}. Check the people under Who's Coming?"
        form.add_error(None, ValidationError(taken, code=CheckoutCount.Reason.GUEST))
        return None
    for row in rows:
        _remember_registration(request, row)
        if not row.paid_by_someone_else:
            _cache_registration_to_profile(request, row)
    return _start_order_payment(request, form, rows)


def _delete_order(rows: list[Registration]) -> None:
    """Delete an order's rows that never reached a payment page: half built, and seen by nobody."""
    for row in rows:
        row.delete_unpaid()


def _order_moved_on(request: HttpRequest, rows: list[Registration]) -> HttpResponse:
    """Let go of what is left of a group order that was started again in another tab, holds and all (#1842)."""
    for row in rows:
        row.release_hold(reason=RESTARTED_ORDER_CANCEL_REASON)
    messages.info(request, "You started this order again in another tab. Check your seats, then continue.")
    return redirect(request.get_full_path())


def _start_order_payment(request: HttpRequest, form: RegistrationForm, rows: list[Registration]) -> HttpResponse:
    """Take a written group order to one Stripe Checkout, or confirm it outright when nothing is left to pay.

    A gift code and the buyer's credit cover as much of the order as they hold, split across the seats
    (:func:`billing.credit_spend.hold_for_order`). The Checkout names every seat with its own share of
    the charge and of the credit (:func:`classes.webhook_handlers.order_seats_metadata`), so the payment
    webhook settles each seat exactly once, and an abandoned Checkout releases every seat it held.
    """
    from billing import stripe_utils
    from billing.credit_spend import hold_for_order
    from billing.exceptions import CreditChangedError, SignupMovedOnError
    from classes.emails import send_order_receipt
    from classes.webhook_handlers import order_seats_metadata

    offering = form.offering
    price = form.compute_final_price_cents()
    try:
        spend, shares = hold_for_order(
            rows,
            form.credit_member,
            price_cents=price,
            shown_cents=form.credit_shown,
            certificate=form.gift_certificate,
            code_shown_cents=form.gift_shown,
        )
    except SignupMovedOnError:
        return _order_moved_on(request, rows)
    except CreditChangedError as error:
        _delete_order(rows)
        messages.error(request, str(error))
        return redirect(request.get_full_path())

    landing = reverse("classes:register_success", kwargs=offering.register_kwargs) + "?order=1"
    if spend.card_cents == 0:
        if not _confirm_free_order(request, rows):
            return _order_moved_on(request, rows)
        checkout_visits.reach(request, offering, CheckoutCount.Part.SIGNED_UP, signups=rows)
        send_order_receipt(rows, key=f"free:{rows[0].pk}")
        return redirect(landing)

    lead = rows[0]
    metadata = {
        "registration_id": str(lead.pk),
        "class_slug": offering.slug,
        "kind": "class_registration",
        "seats": order_seats_metadata(
            [
                (
                    share.registration.pk,
                    price - share.code_cents - share.member_cents,
                    share.member_cents,
                    share.code_cents,
                )
                for share in shares
            ]
        ),
    }
    if spend.member_cents:
        metadata["credit_member_id"] = str(cast("Member", form.credit_member).pk)
    if spend.code_cents:
        metadata["gift_certificate_id"] = str(cast("GiftCertificate", form.gift_certificate).pk)
    metadata.update(lead.option_metadata())  # every seat of an order has the one option (#1842)
    metadata.update(checkout_visits.checkout_metadata(request, offering))  # one visit, whatever the seats (#1937)
    try:
        checkout = stripe_utils.create_class_checkout_session(
            amount_cents=spend.card_cents,
            product_name=f"{offering.title}{f': {lead.option_summary}' if lead.option_name else ''} × {len(rows)}",
            customer_email=form.cleaned_data["email"],
            success_url=request.build_absolute_uri(landing),
            cancel_url=request.build_absolute_uri(
                reverse("classes:register_cancelled", kwargs=offering.register_kwargs)
            )
            + f"?order={lead.pk}",
            metadata=metadata,
            idempotency_key=f"class-checkout-order-{lead.pk}-{spend.card_cents}",
        )
    except Exception:
        _delete_order(rows)  # nobody saw these seats; a Stripe that refused leaves nothing held
        raise
    for row in rows:
        row.stripe_session_id = checkout["id"]
        row.amount_paid_cents = price  # provisional, credit included; the webhook books each seat's share
        row.save(update_fields=["stripe_session_id", "amount_paid_cents"])
    checkout_visits.reach(request, offering, CheckoutCount.Part.PAYMENT, signups=rows)
    return redirect(checkout["url"])


def register(request: HttpRequest, class_slug: str, pk: int) -> HttpResponse:
    """Public registration form — collects info, signs waivers, kicks off Stripe Checkout.

    A total of $0 after discounts (a 100% code or a legacy $0 row) confirms
    immediately and skips Stripe. Anything else redirects to a
    Stripe Checkout Session; the webhook handler flips the registration to
    CONFIRMED on success.
    """
    offering = _register_run(class_slug, pk)

    stale_claim = _stale_claim_link_redirect(request, offering)
    if stale_claim is not None:
        return stale_claim

    settings_obj = ClassSettings.load()

    # You can't join a class once it has started — a series can't be entered
    # part-way through. Send late arrivals back to the detail page with a note.
    if not offering.is_bookable:
        messages.info(request, "Registration has closed for this class — it has already started.")
        return redirect(offering.public_path)

    # The cutoff: a class this close to its first session takes no more sign-ups, and no
    # waitlist either. The hours are read off the row so the note matches the class page.
    # A valid waitlist claim goes through: the person is known, their seat was already in
    # the headcount when the class filled, and the claim link they were mailed must land.
    # Valid means a spot was offered and their time to claim it still runs (#1842); a link without
    # that is an ordinary signup on the row that was waiting: the cutoff, the seats and the prices of today.
    claim = _claimed_waitlist_registration(request, offering)
    offered = claim is not None and claim.has_live_offer
    if not offered and not offering.registration_open:
        messages.info(request, registration_closed_message(offering))
        return redirect(offering.public_path)

    # Site-wide kill switch (Manage Features). When class registration is
    # off, refuse sign-ups regardless of the hidden button (defense in depth).
    from core.models import SiteConfiguration

    site_config = SiteConfiguration.load()
    if not site_config.class_registration_enabled:
        messages.info(
            request,
            site_config.class_registration_disabled_note or "Online registration is currently unavailable.",
        )
        return redirect(offering.public_path)

    # The email runs first because who they are decides which form they get: a seat they
    # already hold, a claim link, or a fresh signup.
    own_claim = _own_option_claim(request, claim)
    bound_email, custom_answers_initial, answers_prefilled, initial = _register_prefill(request, own_claim)

    # Waitlist intent: ?waitlist=1 (offered when the class is sold out) routes
    # to the no-charge waitlist branch below. Forced on automatically when the
    # class has no spots left so we never hide the option from a registrant
    # who lands here from a stale link.
    #
    # Two people are the opposite of waitlist intent, and both have to be held out of
    # that branch. A claim link is here to take a seat that just opened. And a signup
    # this person ALREADY holds is not a waitlist candidate either: a second click on
    # the last seat sees `spots_remaining == 0` because of their own pending row, and
    # the waitlist form drops the discount field (``RegistrationForm.__init__``), so
    # the resumed price would come back undiscounted, read as a price rise, and
    # re-charge them at full freight with their code wiped off the row. Asking who
    # already holds a seat, before deciding, is what stops that. ``claim`` was resolved
    # above, ahead of the cutoff gate.
    #
    # Who's Coming? (#1671): a submit of several seats, or a seat for someone else, is a group order. It
    # never resumes one signup, so the buyer's own address decides nothing here; an unpaid order this
    # browser started before is let go first, so starting again is never refused as a seat already held.
    offers_seats = site_config.multi_seat_registration_enabled and claim is None
    group_post = offers_seats and request.method == "POST" and _posts_group_order(request)
    if group_post:
        _release_own_unpaid_signups(request, offering)
    # An option claim is this person's row even when they type their address in other letters (#1842).
    existing = own_claim
    if existing is None and bound_email and not group_post:
        existing = offering.live_registration_for_email(bound_email)
    # Their own row only changes the answer when it is one of the rows making the class
    # full. A WAITLISTED row consumes no seat, so somebody already queued is still told a
    # sold-out class is sold out, and their re-submit is still a waitlist submit.
    holds_seat = existing is not None and existing.consumes_seat
    # A flexible class answers None: no seat cap, so nothing to wait for, and ?waitlist=1 on
    # one (a stale link) registers normally (#545).
    spots = offering.spots_remaining
    # With price options the class is full to a buyer once not even its smallest option fits (#1842).
    is_waitlist = (
        not offered
        and not holds_seat
        and spots is not None
        and (request.GET.get("waitlist") == "1" or spots < offering.fewest_places)
    )
    if is_waitlist and group_post:
        # The class filled after Who's Coming? was drawn. The waitlist takes one person and has no
        # rows, so posting on would queue the buyer alone without asking.
        messages.error(request, ORDER_CLASS_FULL)
        checkout_visits.reach(request, offering, CheckoutCount.Part.NEXT, [CheckoutCount.Reason.FULL])
        return redirect(offering.register_path)

    form = RegistrationForm(
        request.POST or None,
        offering=offering,
        settings_obj=settings_obj,
        client_ip=_client_ip(request),
        initial=initial,
        is_waitlist=is_waitlist,
        holds_seat=holds_seat,
        user=request.user,
        custom_answers_initial=custom_answers_initial,
        # The price summary's refresh must land on this same page, claim token and all.
        refresh_params={name: request.GET[name] for name in ("waitlist", "waitlist_token") if name in request.GET},
        resuming=existing if existing is not None and existing.status == Registration.Status.PENDING else None,
        claim=own_claim if offered else None,
        gift_rate_key=client_rate_key(request),
        offers_seats=offers_seats and not is_waitlist,
        quote_seats=_quoted_seats(request),
    )

    if request.method == "POST":
        response = _answer_signup(request, form, existing=existing, claim=claim)
        if response is not None:
            return response

    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))

    run_options = _bookable_run_options(offering)

    return render(
        request,
        "classes/public/register.html",
        {
            "offering": offering,
            "form": form,
            "settings_obj": settings_obj,
            "site_config": SiteConfiguration.load(),
            # The one price engine, read for the email, toggle and code as the page has them.
            "quoted_price_cents": form.quoted_price_cents(),
            # The order's quote: the price a seat times the seats on the page (#1671).
            "quoted_total_cents": form.quoted_total_cents(),
            # Use my credit as the page stands: what comes off and what the card pays (#1490 part 4).
            "credit_quote": form.credit_quote(),
            "spots_remaining": offering.spots_remaining,
            "is_waitlist": is_waitlist,
            "upcoming_sessions": upcoming_sessions,
            "run_options": run_options,
            # A Discount QR's code rides along when the date picker switches runs (#1452).
            "register_query": _register_code_query(request),
            "answers_prefilled": answers_prefilled,
            # How far people get in this form (#1937); a waitlist visit is not one of them.
            "counts_visit": not is_waitlist,
            "checkout_field_reasons": checkout_visits.FIELD_REASONS,
            # The form opening for a seat starts a checkout; a re-shown POST or the waitlist does not.
            "meta_pixel_event": (
                _meta_pixel_event("InitiateCheckout", offering) if request.method == "GET" and not is_waitlist else None
            ),
        },
    )


#: How many counts one address may send in an hour and in a day: one visit sends about five, and a whole
#: makerspace shares an address (:func:`core.abuse_limits.client_rate_key`).
CHECKOUT_COUNT_HOURLY_LIMIT = 300
CHECKOUT_COUNT_DAILY_LIMIT = 1500


@require_POST
def checkout_count(request: HttpRequest, class_slug: str, pk: int) -> HttpResponse:
    """The register page saying which part of the form its visitor used (#1937), or why the browser refused Next.

    Open to whoever can open the form, so it takes only the parts and reasons :class:`CheckoutCountForm`
    knows, and only so many from one address. Answers with nothing to show. A crawler is answered the
    same and not counted.
    """
    if checkout_visits.is_crawler(request):
        return HttpResponse(status=204)
    allowed, _ = record_keyed_attempt(
        "checkout_count",
        client_rate_key(request),
        hourly_limit=CHECKOUT_COUNT_HOURLY_LIMIT,
        daily_limit=CHECKOUT_COUNT_DAILY_LIMIT,
    )
    if not allowed:
        return HttpResponse(status=429)
    form = CheckoutCountForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest()
    part, reasons = CheckoutCount.Part(form.cleaned_data["part"]), form.cleaned_data["reason"]
    checkout_visits.report(request, _register_run(class_slug, pk), part, map(CheckoutCount.Reason, reasons))
    return HttpResponse(status=204)


def register_success(request: HttpRequest, class_slug: str, pk: int) -> HttpResponse:
    """Landing page after successful checkout — webhook does the real work."""
    offering = _register_run(class_slug, pk)
    return render(
        request,
        "classes/public/register_success.html",
        {
            "offering": offering,
            # A group order's buyer lands here with ``order=1`` (#1671): everyone they added is emailed.
            "order": request.GET.get("order") == "1",
            "settings_obj": ClassSettings.load(),
            "site_config": SiteConfiguration.load(),
            "meta_pixel_event": _meta_purchase_event(request, offering),
        },
    )


def register_cancelled(request: HttpRequest, class_slug: str, pk: int) -> HttpResponse:
    """User backed out of Stripe Checkout — cancel the unpaid registration, or every seat of an unpaid order.

    The row stays, cancelled, as an expired checkout's does, so the Checkout page can list the abandoned cart
    (#1951). Its seat and any credit it held are free at once, and nobody is emailed, the waitlist included.

    A group order (#1671) comes back with ``order=<first seat's pk>`` rather than a token, since the
    first seat may be someone else's. Only a browser that made it may let it go, and every PENDING seat
    sharing its Checkout goes, each on its own so its seat change is pushed. The Checkout is expired
    first (best effort), so going Back to it cannot charge a card for seats already let go; a payment that
    lands anyway takes the seat again, or alerts the admins when the class filled meanwhile.
    """
    offering = _register_run(class_slug, pk)
    token = request.GET.get("reg", "").strip()
    if token:
        for row in Registration.objects.filter(
            self_serve_token=token,
            status=Registration.Status.PENDING,
            class_offering=offering,
        ):
            # Closed first, so browser Back to the Stripe page cannot pay for a signup that was let go.
            row.expire_checkout_session_best_effort()
            row.release_hold(reason=WENT_BACK_CANCEL_REASON, promote_waitlist=False)
    order = request.GET.get("order", "").strip()
    if order.isdigit() and int(order) in request.session.get(_SESSION_REGISTRATION_KEY, []):
        lead = Registration.objects.filter(pk=int(order), class_offering=offering).first()
        if lead is not None and lead.stripe_session_id:
            seats = list(
                Registration.objects.filter(
                    class_offering=offering,
                    status=Registration.Status.PENDING,
                    stripe_session_id=lead.stripe_session_id,
                )
            )
            if seats:
                seats[0].expire_checkout_session_best_effort()  # the order's one Checkout
            for seat in seats:
                seat.release_hold(reason=WENT_BACK_CANCEL_REASON, promote_waitlist=False)
    return render(
        request,
        "classes/public/register_cancelled.html",
        {
            "offering": offering,
            "settings_obj": ClassSettings.load(),
            "site_config": SiteConfiguration.load(),
        },
    )


def my_registration(request: HttpRequest, token: str) -> HttpResponse:
    """Self-serve registration page — no auth, identified by the unguessable token."""
    registration = get_object_or_404(
        Registration.objects.select_related("class_offering"),
        self_serve_token=token,
    )
    return _render_my_registration(request, registration)


def _render_my_registration(
    request: HttpRequest, registration: Registration, *, finish_form: FinishRegistrationForm | None = None
) -> HttpResponse:
    """The self-serve page, with the finish form while an Eventbrite seat is unsigned (#652)."""
    from classes.eventbrite_finish import eventbrite_offers_account, needs_finishing

    offering = registration.class_offering
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))
    class_cancelled = offering.status == ClassOffering.Status.CANCELLED
    can_self_cancel = (
        registration.status
        in {
            Registration.Status.PENDING,
            Registration.Status.CONFIRMED,
            Registration.Status.WAITLISTED,
        }
        and (not upcoming_sessions or upcoming_sessions[0].starts_at > timezone.now())
        and not class_cancelled
    )
    if finish_form is None and needs_finishing(registration):
        finish_form = FinishRegistrationForm(
            offering=offering,
            offers_account=eventbrite_offers_account(registration),
            asks_name=registration.is_gifted,
        )
    return render(
        request,
        "classes/public/my_registration.html",
        {
            "registration": registration,
            "offering": offering,
            "upcoming_sessions": upcoming_sessions,
            "can_self_cancel": can_self_cancel,
            "class_cancelled": class_cancelled,
            "paid_banner": request.GET.get("paid") == "1",
            "finish_form": finish_form,
            "settings_obj": ClassSettings.load(),
            "site_config": SiteConfiguration.load(),
        },
    )


@require_POST
def my_registration_finish(request: HttpRequest, token: str) -> HttpResponse:
    """Save an Eventbrite buyer's waivers, answers and account choice, or a gifted seat's name too (#1703)."""
    from classes.eventbrite_finish import eventbrite_offers_account, needs_finishing
    from classes.eventbrite_orders import AlreadyFinishedError, finish_registration

    registration = get_object_or_404(
        Registration.objects.select_related("class_offering"),
        self_serve_token=token,
    )
    if not needs_finishing(registration):
        return redirect("classes:my_registration", token=token)
    form = FinishRegistrationForm(
        request.POST,
        offering=registration.class_offering,
        offers_account=eventbrite_offers_account(registration),
        asks_name=registration.is_gifted,
    )
    if not form.is_valid():
        return _render_my_registration(request, registration, finish_form=form)
    try:
        finish_registration(registration, form, client_ip=_client_ip(request))
    except AlreadyFinishedError:
        return redirect("classes:my_registration", token=token)
    messages.success(request, "You're all set. Your waiver is signed.")
    return redirect("classes:my_registration", token=token)


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def stop_past_student_emails(request: HttpRequest, token: str) -> HttpResponse:
    """The no login stop page a past students email links to (#1042).

    The token signs the instructor and the address the email went to together
    (:func:`core.email_prefs.read_stop_token`). A GET or HEAD only shows a Stop emails button,
    so a mail scanner that opens links stops nothing; a POST records a
    :class:`PastStudentOptOut`, so that instructor's later past students sends skip the address
    and its account, and says so in one sentence. The POST is also the one click unsubscribe
    mail clients send from the ``List-Unsubscribe`` header (RFC 8058), which carries no CSRF
    token: the signed token is the authority, and all it can do is stop that instructor's
    emails to that one address. A link this site did not sign, or one naming an instructor no
    longer here, is a 404.
    """
    from classes.past_students import instructor_name
    from core.email_prefs import read_stop_token
    from membership.models import Member

    payload = read_stop_token(token)
    instructor = Member.objects.filter(pk=payload[0]).first() if payload is not None else None
    if payload is None or instructor is None:
        raise Http404("This link is not valid.")
    stopped = request.method == "POST"
    if stopped:
        PastStudentOptOut.objects.record(instructor=instructor, email=payload[1])
    return render(
        request, "classes/public/stop_emails.html", {"instructor_name": instructor_name(instructor), "stopped": stopped}
    )


def my_registration_cancel(request: HttpRequest, token: str) -> HttpResponse:
    """Self-cancel a registration; 48 hours or more before class the payment is refunded (#1450)."""
    from classes.exceptions import RegistrationStateError

    registration = get_object_or_404(Registration, self_serve_token=token)
    if request.method != "POST":
        return redirect("classes:my_registration", token=token)
    try:
        refund_cents = registration.cancel_by_registrant(
            actor=request.user if request.user.is_authenticated else None,
        )
    except RegistrationStateError as exc:
        messages.info(request, str(exc))
        return redirect("classes:my_registration", token=token)
    gift = registration.gift_or_none
    if gift is not None:
        # Someone else paid: the attendee is told who gets the money back, never how much (#1490 part 6, #1671).
        note = "This gift is cancelled." if registration.is_gift else "Your registration is cancelled."
        if refund_cents:
            note = f"{note} {gift.buyer_first_name} gets the refund."
    else:
        note = "Your registration is cancelled."
        if refund_cents:
            note = f"{note} You'll be refunded ${refund_cents / 100:,.2f}."
    messages.success(request, note)
    return redirect("classes:my_registration", token=token)


def my_registration_pay(request: HttpRequest, token: str) -> HttpResponse:
    """Token-rails pay page for a promoted registration's outstanding balance.

    GET renders the page and NEVER creates a Stripe session (mail-scanner
    prefetch must not mint Checkout sessions); a settled or inactive
    registration redirects to the self-serve page with a state-aware message.
    POST creates the Checkout session for the full balance and redirects to
    Stripe's hosted page.
    """
    from classes.forms import STRIPE_MIN_CHARGE_CENTS

    registration = get_object_or_404(
        Registration.objects.select_related("class_offering"),
        self_serve_token=token,
    )
    if not registration.is_unpaid:
        if registration.status in (Registration.Status.CANCELLED, Registration.Status.REFUNDED):
            messages.info(request, "This registration is no longer active.")
        else:
            messages.info(request, "Nothing owed. You're all set.")
        if registration.paid_by_someone_else:
            # The pay link is the buyer's; the attendee's page behind it can cancel their seat.
            return redirect(registration.class_offering.public_path)
        return redirect("classes:my_registration", token=token)
    offering = registration.class_offering
    balance = registration.balance_due_cents

    def _render_pay_page(under_minimum: bool) -> HttpResponse:
        return render(
            request,
            "classes/public/registration_pay.html",
            {
                "registration": registration,
                "offering": offering,
                "upcoming_sessions": list(
                    offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at")
                ),
                "balance_due_dollars": f"{balance / 100:.2f}",
                "payment_in_flight": bool(registration.stripe_session_id),
                "under_minimum": under_minimum,
                "settings_obj": ClassSettings.load(),
                "site_config": SiteConfiguration.load(),
            },
        )

    if request.method != "POST":
        return _render_pay_page(under_minimum=False)
    if balance < STRIPE_MIN_CHARGE_CENTS:
        return _render_pay_page(under_minimum=True)
    from billing import stripe_utils

    success_url = request.build_absolute_uri(
        _paid_landing(registration) if registration.paid_by_someone_else else registration.manage_path + "?paid=1"
    )
    cancel_url = request.build_absolute_uri(reverse("classes:my_registration_pay", kwargs={"token": token}))
    checkout = stripe_utils.create_class_checkout_session(
        amount_cents=balance,
        product_name=f"{offering.title} (balance)",
        customer_email=registration.payer_email,
        success_url=success_url,
        cancel_url=cancel_url,
        metadata={
            "registration_id": str(registration.pk),
            "class_slug": offering.slug,
            "kind": "class_payment_link",
        },
        idempotency_key=f"class-paylink-reg-{registration.pk}-{balance}",
    )
    registration.stripe_session_id = checkout["id"]
    registration.save(update_fields=["stripe_session_id"])
    return redirect(checkout["url"])


def _log_discount_redeemed(registration: Registration) -> None:
    """Append a DISCOUNT_CODE_REDEEMED activity row when a discount applied."""
    from classes import activity
    from classes.models import CmsActivity

    if not registration.discount_code_id:
        return
    activity.log(
        CmsActivity.Kind.DISCOUNT_CODE_REDEEMED,
        class_offering=registration.class_offering,
        registration=registration,
        payload={"code": registration.discount_code.code},  # type: ignore[union-attr]  # discount_code_id guard ensures non-None
    )


def _bump_discount_use_count(discount_code_id: int) -> None:
    """Atomic +1 on use_count — called on confirmed registration."""
    from django.db.models import F

    DiscountCode.objects.filter(pk=discount_code_id).update(use_count=F("use_count") + 1)


def admin_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator: only admins (via request.view_as) may access."""

    @wraps(view_func)
    @login_required
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        view_as = getattr(request, "view_as", None)
        if view_as is None or not view_as.is_admin:
            return HttpResponseForbidden("Admin access required.")
        return view_func(request, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def active_member_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator: any active logged-in member — guards the teaching front door.

    Exactly the pre-grant teaching gate: login → active Member or 403 → set
    ``request.teaching_member``. ``teach_overview``, ``teach_why`` and
    ``teach_become_instructor`` use this (not ``teaching_member_required``) so a member
    who cannot teach yet can still reach the page that explains teaching and turn it on.
    """

    @wraps(view_func)
    @login_required
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        from membership.models import Member as MemberModel

        assert request.user.is_authenticated  # @login_required guarantees a real User
        member = MemberModel.objects.filter(user=request.user, status=MemberModel.Status.ACTIVE).first()
        if member is None:
            return HttpResponseForbidden("An active member account is required to access the teaching portal.")
        request.teaching_member = member  # type: ignore[attr-defined]
        return view_func(request, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def teaching_member_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator: Teaching portal access, for active members who can teach.

    Non-members and inactive members keep the 403 (the tutorial can't fix an inactive
    account). An *active* member who cannot teach yet is 302'd to ``teach_overview``,
    which renders the Host a Class page for them, so a locked deep link
    (``teach/classes/new/``) lands on the explainer and its tutorial rather than a dead
    end. ``teach_overview`` itself is NOT behind this decorator, so the redirect can
    never loop.
    """

    @wraps(view_func)
    @login_required
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        from membership.models import Member as MemberModel

        assert request.user.is_authenticated  # @login_required guarantees a real User
        member = MemberModel.objects.filter(user=request.user, status=MemberModel.Status.ACTIVE).first()
        if member is None:
            return HttpResponseForbidden("An active member account is required to access the teaching portal.")
        if not member.can_create_classes:
            return redirect("classes:teach_overview")
        request.teaching_member = member  # type: ignore[attr-defined]
        return view_func(request, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def instructor_discount_codes_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator: gate instructor self-service discount codes behind the site flag.

    Layered under ``teaching_member_required`` — teaching access alone isn't enough
    while the site has instructor discount codes switched off (the default). A
    soft-launch kill switch is not an authorization failure, so a direct URL hit
    gets the same treatment as every other feature-flag gate (``tab_detail``,
    ``class_register``): an info message and a redirect, never a 403. The Classes
    admin discount views never pass through here — admins are unaffected.
    """

    @wraps(view_func)
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not SiteConfiguration.load().instructor_discount_codes_enabled:
            messages.info(request, "Discount codes are managed by admins. Ask an admin if you need one for your class.")
            return redirect("classes:teach_dashboard")
        return view_func(request, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def classes_admin_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator: Classes admin tabs are admin-only.

    Authorization checks the user's *actual* admin role (not the view-as
    preview) so an admin previewing as Instructor/Guest still reaches the
    admin pages when they navigate back. Instructors manage their own
    discount codes and registrations from the Teaching portal instead.
    """

    @wraps(view_func)
    @login_required
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        view_as = getattr(request, "view_as", None)
        if view_as is None or not view_as.has_actual("admin"):
            return HttpResponseForbidden("Classes admin access requires admin privileges.")
        return view_func(request, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def classes_registrations_access_required(view_func: _ViewFunc) -> _ViewFunc:
    """Decorator: the consolidated registrations list/export is open to admins and
    to instructors/guild-leads, who see only their own classes' registrations.

    Admins reach it via their actual admin role (preview-independent). Everyone
    else needs at least one class they can edit (``editable_by``) — a plain member
    with no classes is forbidden. Mutating a registration (cancel / move / refund)
    stays admin-only via ``classes_admin_access_required``.
    """

    @wraps(view_func)
    @login_required
    def wrapper(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        view_as = getattr(request, "view_as", None)
        if view_as is not None and view_as.has_actual("admin"):
            return view_func(request, *args, **kwargs)
        member = getattr(request.user, "member", None)
        if member is not None and ClassOffering.objects.editable_by(member).exists():
            return view_func(request, *args, **kwargs)
        return HttpResponseForbidden("You don't have access to registrations.")

    return wrapper  # type: ignore[return-value]


def _scoped_registrations(request: HttpRequest) -> QuerySet[Registration]:
    """Registrations this request may see.

    Admins see every registration; everyone else sees only
    those for classes they can edit (a class they instruct, or one in a guild
    they lead). Callers are gated by ``classes_registrations_access_required``,
    so a non-admin here always has a linked member.
    """
    qs = Registration.objects.select_related("class_offering", "member")
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual("admin"):
        return qs
    return qs.filter(class_offering__in=ClassOffering.objects.editable_by(request.user.member))


#: The fields the Registrations search box matches, shared by the page and its CSV export so
#: the file always holds the rows the list shows (#911).
REGISTRATION_SEARCH_FIELDS = [
    "first_name",
    "last_name",
    "email",
    "class_offering__title",
    # Where they came from (core.visit_source): search "craigslist" to see who came from it.
    "came_from_source",
    "came_from_campaign",
    "came_from_site",
]


def _filter_registrations(request: HttpRequest, qs: QuerySet[Registration]) -> QuerySet[Registration]:
    """Apply the optional ``status``, ``class``, ``instructor``, ``mine``, ``start`` and ``end`` GET filters.

    ``instructor`` mirrors the ``admin_classes`` pattern: validated as an int and
    silently ignored when bogus. ``mine=1`` narrows to registrations of classes the
    real logged-in user teaches or authored (via ``ClassOffering.hosted_by``). ``start``
    and ``end`` are the class date range (``RegistrationDateRangeForm``, #911); a range
    with an error filters nothing, and the page says why. The CSV export reuses this, so
    every filter, including ``mine`` and the range, applies there for free.
    """
    qs = RegistrationDateRangeForm(request.GET).apply(qs)
    status = request.GET.get("status", "")
    if status in Registration.Status.values:
        qs = qs.filter(status=status)
    raw_class = request.GET.get("class", "")
    if raw_class.isdigit():
        qs = qs.filter(class_offering_id=int(raw_class))
    raw_instructor = request.GET.get("instructor", "")
    if raw_instructor.isdigit():
        qs = qs.filter(class_offering__instructors=int(raw_instructor))
    if request.GET.get("mine", "") == "1":
        # "Mine" is defined once, on the queryset — reuse it via class_offering__in
        # rather than inlining a second copy of the Q. A memberless viewer gets
        # qs.none(): hosted_by(None) would match NULL-instructor/NULL-author classes
        # and leak their registrations (including through the CSV export).
        own_member = getattr(request.user, "member", None)
        qs = (
            qs.filter(class_offering__in=ClassOffering.objects.hosted_by(own_member))
            if own_member is not None
            else qs.none()
        )
    return qs


#: Host a Class's tutorial (#1295), one step per section of the Instructor Guide wiki page, drawn by
#: ``hub/partials/_tutorial.html`` like Give Tours'. Its last step's Become an Instructor turns teaching on.
HOST_A_CLASS_TUTORIAL = (
    TutorialStep(
        "Your Instructor Page",
        (
            "Your public instructor page shows your photo, bio and links.",
            "Edit them on the Instructor Profile tab of Manage My Classes.",
        ),
    ),
    TutorialStep(
        "Creating a Class",
        (
            "Press + New Class on the Overview tab and fill in your class.",
            "It saves as a draft until you send it for review.",
            "Show Me Around on the Overview walks you through it.",
        ),
    ),
    TutorialStep(
        "How Review Goes",
        (
            "Open your class on My Classes and press Submit for Review.",
            "It goes to its guild's lead when the guild has one, or to an admin when it has no guild lead, and is "
            "published once that reviewer approves it.",
            "A class sent back with a note shows on the Overview, under what needs your attention.",
        ),
    ),
)

#: The toast on the Teaching Overview after Become an Instructor (#1295).
BECAME_INSTRUCTOR_MESSAGE = "You're an Instructor now. Press + New Class to start your first class."
#: The toast for a Become an Instructor from someone who can already teach.
ALREADY_INSTRUCTOR_MESSAGE = "You can already host classes."


def _why_teach_context(member: Member) -> dict[str, Any]:
    """Context for the Host a Class page: state, the admin-edited copy, the example, the guide.

    A missing help-center seed must fail soft on the page (a placeholder line) but
    loudly in the logs: the page is the whole recruiting surface and must never 500
    or render an empty guide section with no explanation.

    ``example_url`` is None whenever the configured example class is missing,
    unpublished, or was never set. That is a real state the template renders around
    (no hero link, a catalog link instead of the showcase), not an oversight.
    """
    import logging

    from membership.models import WikiArticle

    article = WikiArticle.objects.published().filter(slug="instructor-orientation").first()
    if article is None:
        logging.getLogger(__name__).warning(
            "Instructor-orientation article is not seeded — run `manage.py seed_help_center`."
        )
    guide = WikiArticle.objects.published().filter(slug="become-an-instructor").select_related("category").first()
    settings_obj = ClassSettings.load()
    # One lookup carries everything the catalog card reads (category, instructor,
    # sessions), so rendering it costs no per-field queries. Filtering on status here
    # is what turns a draft or archived pick into "no example".
    example = None
    if settings_obj.example_class_id is not None:
        example = (
            ClassOffering.objects.filter(pk=settings_obj.example_class_id, status=ClassOffering.Status.PUBLISHED)
            .select_related("category", "class_record")
            .prefetch_related("sessions", "instructor_rows", "price_options")
            .first()
        )
    return {
        "member": member,
        "article": article,
        "guide": guide,
        # An instructor reads the page with Go to the Teaching Portal where the tutorial's confirm is.
        "can_teach": member.can_create_classes,
        "tutorial_steps": HOST_A_CLASS_TUTORIAL,
        # The page's words, edited on the classes Settings page. A blanked field hides
        # its section, so the template guards every one.
        "teach_page": settings_obj,
        "feature_cards": settings_obj.teach_page_feature_cards(),
        # Common Questions as an accordion: one item per heading in the sanitized HTML.
        # Empty when the admin wrote the section without headings; the template then
        # renders the whole field as one block.
        "faq_items": settings_obj.teach_page_faq_items(),
        "faq_intro_html": settings_obj.teach_page_faq_intro_html,
        "example_url": example.public_url if example is not None else None,
        "example_group": CatalogGroup(example) if example is not None else None,
        "catalog_url": book_absolute_url(reverse("classes:public_list")),
    }


@active_member_required
def teach_why(request: HttpRequest) -> HttpResponse:
    """The Host a Class page: the pitch, then the tutorial whose confirm turns teaching on (#1295).

    Open to every active member, instructors included, so an admin can link it and an
    instructor can still read the guide. Locked members reach it through
    ``teach_overview``; this permanent route is what links point at.
    """
    member: Member = request.teaching_member  # type: ignore[attr-defined]
    return render(request, "classes/teach/why_teach.html", _why_teach_context(member))


@active_member_required
@require_POST
def teach_become_instructor(request: HttpRequest) -> HttpResponse:
    """Become an Instructor, the tutorial's last step (#1295): teaching on, then the Teaching Overview with a toast.

    Self serve like Become a Tour Guide (#1278): ``Member.become_instructor`` grants it with the
    member as granter, so the grant email and the Discord Instructors role follow, and logs the
    Activity Log row; no admin is told. Guests and lapsed members never get here (the decorator's
    403). A member who can already teach, from a second tab or a double press, is told so and
    changes nothing.
    """
    member: Member = request.teaching_member  # type: ignore[attr-defined]
    messages.success(request, BECAME_INSTRUCTOR_MESSAGE if member.become_instructor() else ALREADY_INSTRUCTOR_MESSAGE)
    return redirect("classes:teach_overview")


@active_member_required
def teach_overview(request: HttpRequest) -> HttpResponse:
    """Teaching dashboard, or the Host a Class page for a member who cannot teach yet.

    The Teaching sidebar entry is universal now, so this route is the front door for
    the whole membership: a member who can teach gets their dashboard (drafts, classes
    awaiting review, recent sign-ups, waitlists), and everyone else gets the Host a
    Class page and its tutorial instead of a 403 or a redirect loop.
    """
    from billing import payouts

    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    if not teaching_member.can_create_classes:
        return render(request, "classes/teach/why_teach.html", _why_teach_context(teaching_member))
    my_classes = ClassOffering.objects.for_instructor(teaching_member)
    now = timezone.now()

    # Bounced drafts (a reviewer asked for changes or declined) lead the attention list
    # with the reviewer's note and a Fix and resubmit button; plain drafts follow; then
    # the classes in review, each carrying its stage badge. Every row is annotated so
    # the badge resolves with no per-row queries.
    # ``approvals`` is prefetched so a bounced row's note (the latest bouncing row) costs
    # no query per row.
    attention_base = my_classes.with_lifecycle_inputs().select_related("category__guild").prefetch_related("approvals")
    bounced = attention_base.filter(status=ClassOffering.Status.DRAFT, bounced=True).order_by("-updated_at")  # type: ignore[misc]  # django-stubs can't see annotate() aliases
    drafts = attention_base.filter(status=ClassOffering.Status.DRAFT, bounced=False).order_by("-updated_at")  # type: ignore[misc]  # django-stubs can't see annotate() aliases
    pending = attention_base.filter(status=ClassOffering.Status.PENDING).order_by("created_at")
    week_end = now + timedelta(days=7)
    upcoming_classes = (
        my_classes.filter(  # type: ignore[misc]  # django-stubs can't see annotate() aliases
            status=ClassOffering.Status.PUBLISHED,
            sessions__starts_at__gte=now,
            sessions__starts_at__lt=week_end,
        )
        .annotate(
            next_session_at=Min(
                "sessions__starts_at",
                filter=Q(sessions__starts_at__gte=now, sessions__starts_at__lt=week_end),
            )
        )
        .select_related("category")
        .distinct()
        .order_by("next_session_at")
    )
    waitlist_classes = (
        my_classes.annotate(  # type: ignore[misc]  # django-stubs can't see annotate() aliases
            waiting=Count(
                "registrations",
                filter=Q(registrations__status=Registration.Status.WAITLISTED),
            )
        )
        .filter(waiting__gt=0)
        .order_by("-waiting")
    )
    recent_registrations = (
        Registration.objects.filter(class_offering__instructors=teaching_member)
        .select_related("class_offering")
        .order_by("-registered_at")[:8]
    )

    bounced_rows = list(bounced)

    is_guild_lead = teaching_member.is_guild_lead
    # Not gated on is_guild_lead: a staff member marked Class Reviewer leads nothing and still
    # reviews (#816). The queryset itself is the gate, so plain staff and everyone else get none.
    guild_lead_pending = _guild_lead_review_queue(teaching_member)

    # A guild lead or Class Reviewer who teaches a PENDING class in their OWN guild is in two of the merged card's
    # queues at once: their review queue (where they can act) and their own "waiting on a
    # reviewer" list (where they can only watch). Show it once, in the queue that names the
    # action actually blocking it, and count distinct classes. This is display-only — it does
    # not change who may review what.
    lead_queue_pks = {item["offering"].pk for item in guild_lead_pending}
    pending_rows = [offering for offering in pending if offering.pk not in lead_queue_pks]

    stats = {
        "published": my_classes.filter(status=ClassOffering.Status.PUBLISHED).count(),
        # At a Glance's "awaiting review" is a plain count of this instructor's pending
        # classes, so it counts them all — the dedupe above is about what the card renders.
        "pending": pending.count(),
        "drafts": drafts.count(),
        "bounced": len(bounced_rows),
        "total_signups": Registration.objects.filter(
            class_offering__instructors=teaching_member, status=Registration.Status.CONFIRMED
        ).count(),
    }
    # The "Needs Your Attention" group's own count, matching the rows it renders.
    stats["attention"] = stats["drafts"] + stats["bounced"] + len(pending_rows)
    # The merged card's count: this instructor's own pipeline plus the guild-lead review
    # queue, which a lead sees whether or not they teach anything themselves. Distinct classes.
    stats["needs_attention"] = stats["attention"] + len(guild_lead_pending)

    from membership.models import AdminCapability

    return render(
        request,
        "classes/teach/overview.html",
        {
            "active_tab": "overview",
            "instructor": teaching_member,
            "bounced_classes": bounced_rows,
            "drafts": drafts,
            "pending_classes": pending_rows,
            "upcoming_classes": upcoming_classes,
            "waitlist_classes": waitlist_classes,
            "recent_registrations": recent_registrations,
            "has_classes": my_classes.exists(),
            "stats": stats,
            "is_guild_lead": is_guild_lead,
            "guild_lead_pending": guild_lead_pending,
            # Settings, Payouts nudge (#662): until this teacher finishes Stripe signup.
            "payouts_nudge": payouts.needs_nudge(teaching_member),
            # The Instructor Resources card (#765), last on the page; nothing renders when empty.
            "instructor_resources": list(InstructorResource.objects.all()),
            **page_setups(request, AdminCapability.INSTRUCTOR),
        },
    )


def _guild_lead_review_queue(member: Member) -> list[dict]:
    """Build the guild-lead review queue for ``member``'s teaching dashboard.

    Each entry pairs a pending class with the token of its undecided
    ``GUILD_LEAD`` approval so the panel can link straight to the tokenized
    review page — guild leads have no admin access, so the token is their door.
    Only the guild's lead and Class Reviewers get rows (#816,
    :meth:`ClassOfferingQuerySet.awaiting_guild_lead`). A class with no guild links its
    Admin gate and is marked ``guildless``, shown as "No guild yet" (#1804).
    """
    offerings = (
        ClassOffering.objects.awaiting_guild_lead(member)
        .select_related("category")
        .prefetch_related("approvals")
        .order_by("created_at")
    )
    # The queryset only yields classes holding the open gate their row links to.
    return [
        {"offering": offering, "token": offering.review_queue_gate.token, "guildless": offering.is_guildless}
        for offering in offerings
    ]


def _seats_taken_per_class() -> Coalesce:
    """:attr:`ClassOffering.seats_taken` for each class of a list: seat holders, in places (#1842)."""
    return Registration.objects.filter(status__in=CAPACITY_CONSUMING_REGISTRATION_STATUSES).places_per_class()


# The My Classes headers (templates/classes/teach/classes_list.html); any other ``sort`` falls
# back to newest created first.
TEACH_CLASSES_SORTABLE = frozenset(
    {"title", "category__name", "first_session", "lifecycle_order", "registration_count"}
)


@teaching_member_required
def teach_dashboard(request: HttpRequest) -> HttpResponse:
    """My classes — list view for the logged-in teaching member, faceted by lifecycle, sortable
    by its headers and paginated like the admin list."""
    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    base = (
        ClassOffering.objects.for_instructor(teaching_member)
        .with_lifecycle_inputs()
        # The quick Submit button on every draft row is gated on readiness; the annotations
        # keep that off the per-row path.
        .with_readiness_inputs()
        .select_related("category__guild")
        # The badge note reads the latest bouncing row; prefetching keeps that off the per-row path.
        .prefetch_related("approvals")
        # Seat-holders only: this renders as ``N/capacity``, and capacity is spent by exactly
        # these statuses (``ClassOffering.spots_remaining``), so a wider count would have the
        # list and the register page disagree about whether the class is full.
        # A subquery, so the sessions join behind the lifecycle inputs never inflates the tally.
        .annotate(registration_count=_seats_taken_per_class())
    )
    facet = resolve_facet(INSTRUCTOR_FACETS, request.GET.get("facet", "").strip())
    # The Date(s) column and its sort, the same annotations the admin list reads. They go on
    # the faceted rows only, so the chip counts over ``base`` stay plain counts.
    qs = facet.apply(base).annotate(  # type: ignore[arg-type]  # annotated queryset keeps its aliases
        first_session=Min("sessions__starts_at"),
        # The bookable() contract's name for the same fact, so minimum_signups_at_stake costs no query per row.
        first_session_at=Min("sessions__starts_at"),
        last_session=Max("sessions__starts_at"),
    )
    table = prepare_table(
        request,
        qs,
        search_fields=[],
        default_sort="created_at",
        default_dir="desc",
        sortable=TEACH_CLASSES_SORTABLE,
    )
    # Every link the page builds (facet chips, headers, page links) starts from the table's
    # normalized params plus the resolved facet, so sorting keeps the facet, a chip keeps the
    # sort, and a junk facet is never echoed.
    params = QueryDict(table["base_params"], mutable=True)
    params.pop("facet", None)

    def _params_with_facet(key: str) -> str:
        chip = params.copy()
        if key:
            chip["facet"] = key
        return chip.urlencode()

    table["base_params"] = _params_with_facet(facet.key)
    facets = facet_rows(INSTRUCTOR_FACETS, base, facet, lambda key: f"?{_params_with_facet(key)}")  # type: ignore[arg-type]
    return render(
        request,
        "classes/teach/classes_list.html",
        {
            **_personal_code_context(teaching_member),
            "active_tab": "my_classes",
            "instructor": teaching_member,
            "facets": facets,
            "selected_facet": facet,
            "has_any_classes": base.exists(),
            **table,
        },
    )


def _gift_class_giver(request: HttpRequest) -> tuple[Member, bool]:
    """Who may use Gift a Class, and whether they see every class (#1703).

    An actual admin with a member record gifts in any class; an active member who can teach
    gifts in their own. Everyone else is refused.

    Returns:
        The giver, and True when they may pick any class.

    Raises:
        PermissionDenied: The viewer may not gift a class.
    """
    from django.core.exceptions import PermissionDenied

    from membership.models import Member as MemberModel

    assert request.user.is_authenticated  # @login_required on gift_class guarantees a real User
    member = MemberModel.objects.filter(user=request.user, status=MemberModel.Status.ACTIVE).first()
    if member is None:
        raise PermissionDenied("An active member account is required to gift a class.")
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual("admin"):
        return member, True
    if member.can_create_classes:
        return member, False
    raise PermissionDenied("Only instructors and admins can gift a class.")


@login_required
@require_http_methods(["GET", "POST"])
def gift_class(request: HttpRequest) -> HttpResponse:
    """The Gift a Class modal's body (GET) and its submit (POST), one free seat at a time (#1703).

    A refusal (the class filled or closed, the person already has a seat) redraws the form with
    the reason under its field. A gift reloads the page with a success message.
    """
    from classes.exceptions import GiftRefusedError
    from classes.forms import GiftClassForm

    giver, sees_every_class = _gift_class_giver(request)
    form = GiftClassForm(request.POST or None, giver=giver, sees_every_class=sees_every_class)
    if request.method == "POST" and form.is_valid():
        offering: ClassOffering = form.cleaned_data["offering"]
        email: str = form.cleaned_data["email"]
        try:
            offering.gift_seat(email, giver=giver)
        except GiftRefusedError as refusal:
            form.add_error(refusal.field, str(refusal))
        else:
            messages.success(request, f"Gift sent to {email}. They'll add their name and sign the waiver.")
            response = HttpResponse(status=204)
            response["HX-Refresh"] = "true"
            return response
    return render(request, "classes/partials/gift_class_form.html", {"form": form})


def _sessions_json(
    request: HttpRequest, formset: Any, offering: ClassOffering | None, *, lock_started: bool = False
) -> str:
    """The session rows the inline scheduler starts from: the POST when re-rendering, else the saved rows.

    ``lock_started`` marks each saved session that has already started ``locked``, so the live
    class's scheduler offers no Remove on it (#1186); the formset refuses the change regardless.
    """
    started: set[str] = set()
    if lock_started and offering is not None and offering.pk:
        started = {
            str(pk) for pk in offering.sessions.filter(starts_at__lt=timezone.now()).values_list("pk", flat=True)
        }
    sessions_data: list[dict] = []
    if formset.is_bound:
        for i in range(int(request.POST.get("sessions-TOTAL_FORMS", "0"))):
            starts = request.POST.get(f"sessions-{i}-starts_at", "")
            ends = request.POST.get(f"sessions-{i}-ends_at", "")
            pk = request.POST.get(f"sessions-{i}-id", "")
            delete = request.POST.get(f"sessions-{i}-DELETE", "")
            # Either end kept: a half filled row is exactly what the failed save is reporting on,
            # and dropping it here would erase the value the error is about.
            if starts or ends:
                sessions_data.append(
                    {"id": pk, "starts_at": starts, "ends_at": ends, "DELETE": bool(delete), "locked": pk in started}
                )
    elif offering is not None and offering.pk:
        # Wall clock in the site's timezone: the scheduler reads these as local times and
        # posts them back as local times, so the UTC value here drifts seven hours a save.
        for s in offering.sessions.order_by("starts_at"):
            sessions_data.append(
                {
                    "id": s.pk,
                    "starts_at": timezone.localtime(s.starts_at).strftime("%Y-%m-%dT%H:%M"),
                    "ends_at": timezone.localtime(s.ends_at).strftime("%Y-%m-%dT%H:%M"),
                    "locked": str(s.pk) in started,
                }
            )
    return json.dumps(sessions_data)


def _composer_step(request: HttpRequest) -> int:
    """The step the composer asked to land on: ``?step=`` on GET, the hidden ``step`` input on POST."""
    source = request.POST if request.method == "POST" else request.GET
    return clamp_step(source.get("step"))


def _is_composer_post(request: HttpRequest) -> bool:
    """Whether this POST came from the composer rather than one of the smaller class forms.

    ``classes/_components/class_composer.html`` posts a hidden ``step``, the phase the page was
    on. The published light-edit form (``classes/teach/class_form_published.html``) posts hidden
    fields of its own, the CSRF token and the FAQ formset's management form, so the test is not
    that it has none: it is that none of them is named ``step``, and no other form in the
    project posts that name either.

    Presence is the test, not the value: the input's value is Alpine bound, so a page whose
    script never ran still posts ``step`` empty, and that is still the composer.

    A GET needs no guard of its own: ``request.POST`` is empty on one, so this is already False.
    """
    return "step" in request.POST


# A successful composer save leaves the class it saved on this session list. The next composer
# GET for that class takes it back off and stamps data-composer-draft-saved on the page, which is
# how static/js/composer_draft.js learns the browser held copy of what was typed is now redundant
# and forgets it (issue #368, item 3c). A session flag rather than a query parameter because not
# every save lands back on the composer: an admin publish goes to the class page. And a flag
# rather than comparing values, because the server normalises some of them: a price typed as 80
# comes back as 80.00, which is the same work saved, not a draft worth offering back.
#
# A LIST, not one pk, for exactly that reason: a save that never lands on a composer leaves its
# entry waiting, and a single slot would let the next such save overwrite it. The first class
# would then keep offering text it has already saved for as long as the session lasts (its price
# alone would force it, since 80.00 in comes back as 80). Capped, so a long session cannot grow
# the session record without bound; twenty unvisited saves is already far past real use.
COMPOSER_SAVED_SESSION_KEY = "composer_saved_pks"
COMPOSER_SAVED_LIMIT = 20


def _composer_saved_pks(request: HttpRequest) -> list[int]:
    """The classes saved but not yet seen again in a composer. Absent means none, not a bug."""
    return list(request.session.get(COMPOSER_SAVED_SESSION_KEY, []))


def _mark_composer_saved(request: HttpRequest, offering: ClassOffering) -> None:
    """Record that this class's composer work reached the database, for the next composer render."""
    pending = [pk for pk in _composer_saved_pks(request) if pk != offering.pk]
    pending.append(offering.pk)
    request.session[COMPOSER_SAVED_SESSION_KEY] = pending[-COMPOSER_SAVED_LIMIT:]


def _composer_draft_saved(request: HttpRequest, saved: ClassOffering | None) -> bool:
    """True on the first composer GET after this class was saved, and only that once.

    Read on a GET only. A failed save re-renders the composer from the POST, and the typed
    values are then held nowhere but this page and the browser's copy, so an entry left over
    from an earlier save must not reach that render and clear the copy.

    Taken off the list once read, so a later visit that types something new and then refreshes
    is offered its draft instead of having it cleared by a stale entry.
    """
    if saved is None or request.method != "GET":
        return False
    pending = _composer_saved_pks(request)
    if saved.pk not in pending:
        return False
    request.session[COMPOSER_SAVED_SESSION_KEY] = [pk for pk in pending if pk != saved.pk]
    return True


def _rendered_initial(form: Any, into: dict[str, str]) -> None:
    """Add every field of ``form`` at its saved value, as the string an unbound page would render.

    ``initial`` holds Python (a ``Decimal`` price, a category's pk, a date), and the browser
    compares strings, so each value goes back through the same two steps that build the
    ``value`` attribute on a GET: the field prepares it, the widget formats it. Hand converting
    the types instead is how a "saved" value stops matching its own rendering, which puts the
    field back in the copy as if it had been edited.
    """
    from django.forms import CheckboxSelectMultiple

    for bound in form:
        # A checked list (the Instructors rows, #686) is a set of checkboxes, which the browser
        # never keeps (composer_draft.js skips them), so it has no baseline to compare against.
        if isinstance(bound.field.widget, CheckboxSelectMultiple):
            continue
        rendered = bound.field.widget.format_value(bound.field.prepare_value(bound.initial))
        if isinstance(rendered, list | tuple):
            rendered = rendered[0] if rendered else ""
        # A textarea posts CRLF and reads back LF in the DOM, so a saved multi line
        # description would never match its own baseline without this.
        into[bound.html_name] = "" if rendered is None else str(rendered).replace("\r\n", "\n")


def _composer_draft_baseline(form: Any) -> str:
    """What the database holds for every control on the page, for a render that saved nothing.

    A refused save re-renders from the POST, so the page itself is unsaved work and the browser
    cannot read it as a baseline: everything matching the re-render would drop out of its copy
    on the next keystroke, and a refresh would return only the field last edited. It cannot
    treat the whole page as changed either, or Restore would put back fields nobody touched,
    over the top of whatever an admin has saved since. The saved values are the honest answer
    to both. Empty in create mode, where nothing is saved and the whole page is the work.

    The class's own fields only. The repeating rows (sessions, FAQ, gallery) are never kept in
    the first place, because a row is identified by its position and the position does not
    survive a save; ``static/js/composer_draft.js`` skips them at the source.
    """
    values: dict[str, str] = {}
    _rendered_initial(form, values)
    return json.dumps(values)


def _composer_draft_key(request: HttpRequest, saved: ClassOffering | None) -> str:
    """The ``localStorage`` key the in flight composer mirrors its typed fields into.

    Per signed in person, so a shared browser never offers one member's draft to the next, and
    per class, so a new class that has no row yet keeps its own copy.

    The portal used to be part of the key, because the admin composer and the instructor
    composer were two pages. They are one page now, so the segment is gone — and a copy typed
    before this shipped still lives under the old key. :func:`_composer_draft_legacy_keys` is
    what hands those forward.
    """
    return f"plfog.composer.v1.{request.user.pk}.{saved.pk if saved is not None else 'new'}"


def _composer_draft_legacy_keys(request: HttpRequest, saved: ClassOffering | None) -> str:
    """The pre-merge keys the browser should look under when the current key holds nothing.

    Both portals' keys, oldest first, space separated for the data attribute.
    ``static/js/composer_draft.js`` COPIES the first hit forward rather than moving it: code
    reverted to before the merge would look under the old key again and must still find it.
    The duplicate is self cleaning, because localStorage already drops anything older than a
    fortnight. A draft typed AFTER the deploy lives only under the new key, and that one
    reverted code cannot see; the loss is accepted and bounded by the same sweep.
    """
    row = saved.pk if saved is not None else "new"
    return " ".join(f"plfog.composer.v1.{request.user.pk}.{portal}.{row}" for portal in ("admin", "teach"))


def _composer_redirect(url_name: str, pk: int, request: HttpRequest) -> HttpResponse:
    """Back to the composer on the step the user was looking at, when the POST said which one."""
    url = reverse(url_name, kwargs={"pk": pk})
    if request.POST.get("step"):
        url = f"{url}?step={_composer_step(request)}"
    return redirect(url)


def _unready_redirect(url_name: str, offering: ClassOffering, items: Iterable[ReadinessItem]) -> HttpResponse:
    """Back to the composer on the first step still missing something, with the checklist showing.

    A readiness refusal names things on steps 1 to 3, and the POST came from the Review step
    (or from a list, with no step at all), so the landing step is read from the saved row,
    not from the POST. ``missing=1`` tells the composer to render the Still Missing notice
    on arrival; the toast alone dismisses itself before anyone has read it twice. ``items`` is
    the checklist the refusal was computed from (:attr:`ClassNotReadyError.items`), so one
    refusal reads readiness exactly once.
    """
    url = reverse(url_name, kwargs={"pk": offering.pk})
    return redirect(f"{url}?step={first_unready_step(items)}&missing=1")


def _taken_redirect(request: HttpRequest, offering: ClassOffering, exc: RoomTakenError) -> HttpResponse:
    """Back to the saved class's dates and Location, saying what is there, after a refused submit or publish (#1952)."""
    messages.error(request, exc.check.refusal)
    return redirect(f"{reverse('classes:teach_class_edit', kwargs={'pk': offering.pk})}?step={step_for_field('area')}")


def _warn_shared_room(request: HttpRequest, form: Any) -> None:
    """After a save that takes a Location something else leaves open to others, name it (#1952)."""
    if form.room_check is not None and form.room_check.shared:
        messages.warning(request, form.room_check.summary)


def _missing_context(items: Iterable[ReadinessItem], verb: str) -> dict[str, Any]:
    """The Still Missing notice: the failing readiness items and the verb (submit or publish) they block."""
    return {"missing_items": [item for item in items if not item.ok], "missing_verb": verb}


def _saved_row(form: Any, offering: ClassOffering | None) -> ClassOffering | None:
    """The row the composer chrome and previews read: re-read from the database after a failed POST.

    A bound ModelForm writes its raw values onto ``instance`` while validating, valid or not
    (``construct_instance`` runs from ``_post_clean``), so after a failed POST the in-memory
    row carries whatever was typed: a blank price, an empty title. The card frames, the
    readiness checklist, and the heading must show what is SAVED, so a bound form gets a
    fresh row. Unbound (a GET) and unsaved (create mode) rows pass through untouched.
    """
    if offering is None or not offering.pk or not form.is_bound:
        return offering
    return ClassOffering.objects.prefetch_related("gallery_images").get(pk=offering.pk)


def _leave_class_url(request: HttpRequest, offering: ClassOffering) -> str:
    """Where a class editing screen sends someone who is leaving it: Cancel, and a finished save.

    The class screen for anyone who has an Overview. The dashboard for guild staff on a class
    they do not teach, who under Ruling 12 have none (``_guild_access``, ``classes/access.py``)
    and whose ``teach_class_detail`` raises ``Http404``. Sending them there was a dead control on
    the way out and, after a save, a 404 on top of a write that had already landed.

    One helper for all three exits (the composer's Cancel, the live-class form's Cancel, and the
    redirect after a live-class save) so they cannot drift apart on a capability question.

    Requires ``request.class_access``, so it is for views behind ``@class_screen_required``.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if access.can_view_overview:
        return reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
    return reverse("classes:teach_dashboard")


def _composer_discounts_context(
    saved: ClassOffering | None, is_admin: bool, can_view_discount_codes: bool
) -> dict[str, Any]:
    """The Discounts step's rows for an instructor: the site wide codes that already apply.

    Admins get nothing extra: their step is the per class section, which reads
    ``offering.discount_codes`` itself. ``can_view_discount_codes`` is the viewer's capability
    on this class (:func:`_composer_context` resolves it), so a guild lead on a class they do
    not teach, who has it False on purpose, is handed nothing to read.
    """
    if is_admin or not can_view_discount_codes:
        return {}
    return {"composer_global_codes": DiscountCode.objects.site_wide_live()}


def _composer_context(
    request: HttpRequest,
    *,
    form: Any,
    formsets: dict[str, Any],
    offering: ClassOffering | None,
    is_admin: bool,
) -> dict[str, Any]:
    """Everything ``classes/_components/class_composer.html`` reads beyond the forms themselves.

    ``readiness()`` and ``review_pipeline()`` need a saved row, so the pipeline card, the tab
    marks, and the Review step's checklist are absent until the class has a pk; the template guards
    on these context keys, never on ``offering``. A failed POST lands on the first step with
    an error; otherwise the step comes from the request.

    ``?missing=1`` (set by :func:`_unready_redirect`) renders the Still Missing notice: the
    failing readiness items as a checklist, distinct from field errors. Pass ``offering``
    through :func:`_saved_row` first so everything here reads the saved state after a failed POST.
    """
    saved = offering if offering is not None and offering.pk else None
    summary = error_summary(form, formsets)
    error_step_numbers = [step.number for step, _labels in summary]
    readiness = saved.readiness() if saved is not None else None
    verb = "publish" if is_admin else "submit"
    # Only a draft can be refused, so only a draft shows the notice: a bookmarked or Back
    # navigated ?missing=1 on a class since submitted or published says nothing.
    is_draft = saved is not None and saved.status == ClassOffering.Status.DRAFT
    missing = readiness if is_draft and readiness is not None and request.GET.get("missing") else []
    if saved is not None:
        cancel_url = _leave_class_url(request, saved)
    else:
        cancel_url = reverse("classes:admin_classes" if is_admin else "classes:teach_dashboard")
    from membership.permissions import can_print_class_marketing

    is_published = saved is not None and saved.status == ClassOffering.Status.PUBLISHED
    marks = step_marks(readiness) if readiness is not None else {}
    # Who may read discount codes on this class. On edit it is the capability
    # ``class_screen_required`` resolved: an instructor's follows the master setting, and a
    # guild lead on a class they do not teach has it False on purpose (``_guild_access``), so
    # the Discounts step must not hand them the codes or a New Code link that dead ends. On create there is no class yet and the only person here is an
    # instructor starting their own, so the master setting is the whole answer.
    access: ClassAccess | None = getattr(request, "class_access", None)
    can_view_discount_codes = (
        access.can_view_discount_codes
        if access is not None
        else SiteConfiguration.load().instructor_discount_codes_enabled
    )
    # Who may change the Instructors list (#686) is the form's call, made where the form is built
    # (admins, and every instructor of the class); the template only follows it.
    can_edit_instructors = form.instructors_editable
    if saved is not None:
        # The card preview frames render the REAL catalog card three times (two widths on
        # the Photos step, the phone on the Review step) and each read offering.sessions.all; one prefetch
        # keeps that to a single sessions query however many frames there are.
        prefetch_related_objects([saved], "sessions", "price_options")
    return {
        "is_admin": is_admin,
        "offering": offering,
        "composer_can_edit_instructors": can_edit_instructors,
        # Delete in the composer's action bar (#816): the class page's own rule, so the two agree.
        "composer_can_delete": saved is not None and access is not None and _may_delete(access, saved),
        # The genuine CatalogGroup for this class, so the preview frames render exactly
        # the card the catalog would build. None until the class has a pk.
        "card_group": CatalogGroup(saved) if saved is not None else None,
        # A published class is finished, so every step carries the check; before then only the
        # steps that own a readiness item can earn one (step_marks).
        "composer_tabs": [
            {"step": step, "done": is_published or marks.get(step.number, False)} for step in COMPOSER_STEPS
        ],
        # The map's own count: every "how many steps" and "the last step" in the template reads it.
        "step_count": STEP_COUNT,
        "composer_can_view_discount_codes": can_view_discount_codes,
        "initial_phase": min(error_step_numbers) if error_step_numbers else _composer_step(request),
        "error_steps": error_step_numbers,
        "error_steps_json": json.dumps(error_step_numbers),
        "error_summary": summary,
        "anchor_steps_json": json.dumps(anchor_steps()),
        "pipeline": saved.review_pipeline() if saved is not None else None,
        "readiness": readiness,
        "cancel_url": cancel_url,
        "save_label": "Save" if is_published else "Save Draft",
        # Stamped on the description's live count (#425), so the browser paints the same minimum
        # the readiness rule enforces and no template or script carries the number itself.
        "description_min_chars": READINESS_MIN_DESCRIPTION_CHARS,
        # Draft persistence (issue #368, item 3c): the key the browser keeps the in flight
        # typing under, and the one shot signal that the database now has it.
        "composer_draft_key": _composer_draft_key(request, saved),
        "composer_draft_legacy_keys": _composer_draft_legacy_keys(request, saved),
        "composer_draft_saved": _composer_draft_saved(request, saved),
        # A bound form here means a save this view refused: every value on the page came from
        # the POST and none of it is in the database, so the browser must not read any of it
        # as a safe baseline. Every successful save redirects, so bound is exactly "unsaved",
        # and the saved values ride along for the browser to compare against instead.
        "composer_draft_unsaved": form.is_bound,
        "composer_draft_baseline": _composer_draft_baseline(form) if form.is_bound else "",
        # The Share & Print card shows the flyer button and QR downloads only when this
        # request may print them: published, or an admin looking at a draft.
        "can_print_marketing": saved is not None and can_print_class_marketing(request, saved),
        # A Discount Codes page's QR & Flyer lands here with ?qr_code= (#1452).
        "qr_code": _picked_share_code(request, saved),
        **_missing_context(missing, verb),
        **_composer_discounts_context(saved, is_admin, can_view_discount_codes),
        # The class's messages (#975), under Where Your Class Is.
        **_page_thread_context(request, saved, next_url=request.get_full_path()),
    }


def _render_teach_class_form(
    request: HttpRequest,
    *,
    form: TeachClassOfferingForm,
    formset: Any,
    teaching_member: Member,
    mode: str,
    offering: ClassOffering | None = None,
    faq_formset: Any = None,
    notice: str | None = None,
    with_hero: bool = True,
) -> HttpResponse:
    """Render the instructor composer. ``notice`` is a page level refusal that is not a form error.

    ``with_hero=False`` withholds the hero uploader. It is for a render that saves nothing: the
    uploader writes the instant a file is picked, through its own endpoint, so on a page headed
    "nothing here was saved" it is the one control that would still change the live class.
    """
    offering = _saved_row(form, offering)
    saved = offering if offering is not None and offering.pk else None
    return render(
        request,
        "classes/class_form.html",
        {
            "active_tab": "my_classes",
            "screen_shell": TEACH_SHELL,
            "instructor": teaching_member,
            "form": form,
            "formset": formset,
            "sessions_json": _sessions_json(request, formset, offering),
            "initial_forms": formset.initial_form_count() if hasattr(formset, "initial_form_count") else 0,
            "mode": mode,
            "faq_formset": faq_formset,
            "composer_notice": notice,
            # Inverted on purpose: the template guards on the withheld flag, so every caller
            # that never heard of it (the admin composer among them) keeps its hero uploader.
            "hero_field_withheld": not with_hero,
            **_composer_context(
                request,
                form=form,
                formsets={"sessions": formset, "faq": faq_formset},
                offering=offering,
                is_admin=False,
            ),
            **(_teach_gallery_context(saved, with_hero=with_hero) if saved is not None else {}),
        },
    )


@teaching_member_required
def teach_class_create(request: HttpRequest) -> HttpResponse:
    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    form = TeachClassOfferingForm(request.POST or None, request.FILES or None, teaching_member=teaching_member)
    formset = ClassSessionFormSet(request.POST or None, prefix="sessions")
    if (
        request.method == "POST"
        and form.is_valid()
        and formset.is_valid()
        and form.accepts_eventbrite_listing(cast("User", request.user))
    ):
        offering = form.save()
        formset.instance = offering
        formset.save()
        offering.apply_scheduling_model()
        offering.finalize_recurring_slug()
        try:
            offering.add_gallery_images(request.FILES.getlist("gallery_images"))
        except ValidationError as exc:
            _discard_half_created_offering(offering)
            form.add_error(None, exc.messages[0])
        else:
            _mark_composer_saved(request, offering)
            submit_now = request.POST.get("action") == "submit"
            if submit_now:
                refused = _submit_saved_draft(request, offering)
                if refused is not None:
                    return refused
            else:
                messages.success(request, "Draft saved.")
            return _composer_redirect("classes:teach_class_edit", offering.pk, request)
    return _render_teach_class_form(
        request,
        form=form,
        formset=formset,
        teaching_member=teaching_member,
        mode="create",
    )


@class_screen_required
def teach_class_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """The class composer on an existing class — one page for the admin and the instructor alike.

    Two bodies behind one door, because the two really are different forms: an admin edits
    every fact through :class:`ClassOfferingForm` and publishes from the last step, while the
    instructor and the guild's staff edit through :class:`TeachClassOfferingForm` and submit
    for review. ``can_edit`` is the door and ``can_administer`` picks the body; both come from
    the same capability set the endpoints behind the page are gated on.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_edit:
        raise Http404("This class is not editable by this viewer.")
    if access.can_administer:
        return _admin_composer(request, pk)
    return _instructor_composer(request, pk)


_UNPUBLISH_COPY = {
    False: (
        "Unpublish from Eventbrite?",
        "The event goes back to a draft on Eventbrite and nobody can buy a ticket there. You can submit it again later.",
        "Unpublish",
    ),
    True: (
        "Close sales on Eventbrite?",
        "Eventbrite keeps the page up while it holds orders, but nobody can buy a ticket there. "
        "Tickets already sold stay sold.",
        "Close sales",
    ),
}


def _eventbrite_tab_offering(request: HttpRequest) -> ClassOffering:
    """The class behind an Eventbrite tab request, for whoever may manage its Eventbrite (#725), else a 404."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_manage_eventbrite:
        raise Http404("This class's Eventbrite is not this viewer's to manage.")
    return request.class_offering  # type: ignore[attr-defined]


def _eventbrite_tab_can_act(offering: ClassOffering) -> bool:
    """The tab's actions need the site-wide switch on and the class live; otherwise it is read only."""
    return offering.status == ClassOffering.Status.PUBLISHED and EventbriteClient.from_settings().enabled


def _eventbrite_tab_action(request: HttpRequest) -> ClassOffering:
    """The class behind a tab action (submit, save, off), else a 404 while the tab is read only."""
    offering = _eventbrite_tab_offering(request)
    if not _eventbrite_tab_can_act(offering):
        raise Http404("Eventbrite is read only here: turned off site-wide, or the class is not live.")
    return offering


def _render_eventbrite_tab(
    request: HttpRequest,
    offering: ClassOffering,
    *,
    form: EventbriteSubmitForm | None = None,
    check: ListingCheck | None = None,
) -> HttpResponse:
    """The Eventbrite tab: badge, the rules and Validate, the fee worked at the class's price, Submit, and settings."""
    stage = offering.eventbrite_stage
    eventbrite_on = EventbriteClient.from_settings().enabled
    title, message, button = _UNPUBLISH_COPY[
        stage == offering.EventbriteStage.LISTED and offering.holds_eventbrite_orders
    ]
    return render(
        request,
        "classes/teach/class_eventbrite.html",
        {
            **_class_screen_context(request, offering, "eventbrite"),
            "stage": stage,
            "form": form or EventbriteSubmitForm(instance=offering),
            "check": check,
            "published_switch": EventbritePublishedSwitchForm()["published"],
            "unpublish_title": title,
            "unpublish_message": message,
            "unpublish_button": button,
            "off_url": reverse("classes:teach_class_eventbrite_off", kwargs={"pk": offering.pk}),
            "eventbrite_on": eventbrite_on,
            "can_act": eventbrite_on and offering.status == ClassOffering.Status.PUBLISHED,
            "refusal_lead": EventbriteSync.TAB_REFUSAL,
            "rules": EVENTBRITE_RULE_PARTS,
            # The price the Eventbrite ticket sells at (_ticket_body), a sale included.
            "fees": fee_breakdown(offering.sale_price_cents),
            "fees_on_sale": offering.sale_is_active,
            # Eventbrite has one price a ticket, so a class with price options waits for its own part (#1842).
            "options_refusal": EVENTBRITE_REFUSAL if offering.has_price_options else "",
            "fee_payers": ClassOffering.EventbriteFeePayer,
        },
    )


@class_screen_required
def teach_class_eventbrite(request: HttpRequest, pk: int) -> HttpResponse:
    """The Eventbrite tab on a live class (#725)."""
    return _render_eventbrite_tab(request, _eventbrite_tab_offering(request))


@require_POST
@class_screen_required
def teach_class_eventbrite_submit(request: HttpRequest, pk: int) -> HttpResponse:
    """Submit Listing to Eventbrite: the fee and category, the agreement, and the push, in one press."""
    offering = _eventbrite_tab_action(request)
    form = EventbriteSubmitForm(request.POST, instance=offering)
    if not form.is_valid():
        return _render_eventbrite_tab(request, offering, form=form)
    try:
        check = offering.submit_to_eventbrite(cast("User", request.user))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("classes:teach_class_eventbrite", pk=offering.pk)
    if check.problems:
        return _render_eventbrite_tab(request, offering, form=form, check=check)
    messages.success(request, f"Submitted to Eventbrite: {offering.eventbrite_sync_label}.")
    return redirect("classes:teach_class_eventbrite", pk=offering.pk)


@require_POST
@class_screen_required
def teach_class_eventbrite_settings(request: HttpRequest, pk: int) -> HttpResponse:
    """Save the fee and category on a class already on Eventbrite; the next tick sends them."""
    offering = _eventbrite_tab_action(request)
    form = EventbriteSubmitForm(request.POST, instance=offering)
    if not form.is_valid():
        return _render_eventbrite_tab(request, offering, form=form)
    form.save().mark_eventbrite_edit_saved()
    messages.success(request, "Eventbrite settings saved.")
    return redirect("classes:teach_class_eventbrite", pk=offering.pk)


@require_POST
@class_screen_required
def teach_class_eventbrite_off(request: HttpRequest, pk: int) -> HttpResponse:
    """Take the class off Eventbrite: unpublish (or close sales) through the usual end path."""
    offering = _eventbrite_tab_action(request)
    offering.take_off_eventbrite()
    messages.success(request, "Taken off Eventbrite.")
    return redirect("classes:teach_class_eventbrite", pk=offering.pk)


def _eventbrite_check(request: HttpRequest, offering: ClassOffering | None) -> HttpResponse:
    """The Eventbrite check (#725) on the text the page posted, as it is typed; nothing is saved."""
    check = EventbriteListingCheckForm(request.POST, offering=offering).listing_check()
    # The Eventbrite tab checks the saved class, so its fix is made in Edit (#725).
    lead = EventbriteSync.TAB_REFUSAL if "from_tab" in request.POST else EventbriteSync.RULES_REFUSAL
    return render(request, "classes/_components/eventbrite_check_result.html", {"check": check, "refusal_lead": lead})


@require_POST
@class_screen_required
def teach_class_eventbrite_check(request: HttpRequest, pk: int) -> HttpResponse:
    """The Eventbrite check on a saved class, for whoever may edit it (the composer's own door)."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_edit:
        raise Http404("This class is not editable by this viewer.")
    return _eventbrite_check(request, request.class_offering)  # type: ignore[attr-defined]


@require_POST
@teaching_member_required
def teach_new_class_eventbrite_check(request: HttpRequest) -> HttpResponse:
    """The Eventbrite check on the instructor composer's unsaved new class."""
    return _eventbrite_check(request, None)


@require_POST
@classes_admin_access_required
def admin_new_class_eventbrite_check(request: HttpRequest) -> HttpResponse:
    """The Eventbrite check on the admin composer's unsaved new class."""
    return _eventbrite_check(request, None)


def _class_room_check(request: HttpRequest, offering: ClassOffering | None) -> HttpResponse:
    """What else is at the Location on the dates the page shows (#1952), for the panel under it; nothing is saved."""
    check = ClassRoomForm(request.POST, offering=offering).check()
    return render(request, "hub/partials/_room_clash.html", {"check": check})


@require_POST
@class_screen_required
def teach_class_room_check(request: HttpRequest, pk: int) -> HttpResponse:
    """The clash check on a saved class, for whoever may edit it (the composer's own door)."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_edit:
        raise Http404("This class is not editable by this viewer.")
    return _class_room_check(request, request.class_offering)  # type: ignore[attr-defined]


@require_POST
@teaching_member_required
def teach_new_class_room_check(request: HttpRequest) -> HttpResponse:
    """The clash check on the instructor composer's unsaved new class."""
    return _class_room_check(request, None)


@require_POST
@classes_admin_access_required
def admin_new_class_room_check(request: HttpRequest) -> HttpResponse:
    """The clash check on the admin composer's unsaved new class."""
    return _class_room_check(request, None)


def _instructor_composer(request: HttpRequest, pk: int) -> HttpResponse:
    """The composer as the class's instructor (or its guild's staff) sees it."""
    teaching_member: Member = request.user.member
    offering = get_object_or_404(
        ClassOffering.objects.prefetch_related("gallery_images"),
        pk=pk,
    )
    if offering.status in {ClassOffering.Status.CANCELLED, ClassOffering.Status.ARCHIVED}:
        if request.method == "POST":
            return _render_closed_class_post(request, offering, teaching_member)
        messages.info(request, "Cancelled and archived classes can only be edited by an admin.")
        return redirect("classes:teach_dashboard")
    if offering.status == ClassOffering.Status.PUBLISHED:
        # Two kinds of POST arrive here. The light form below is one of them and saves as it
        # always has; a composer POST is a class published while its composer was open, and the
        # light form holds none of the fields it carries, so it comes back unsaved instead.
        if _is_composer_post(request):
            return _render_unsaved_composer_post(
                request, offering, teaching_member, notice=_PUBLISHED_WHILE_EDITING, with_hero=False
            )
        # A live class gets the light-edit form on the same URL: content only, no re-review.
        return _teach_published_class_edit(request, offering, teaching_member)
    form = TeachClassOfferingForm(
        request.POST or None,
        request.FILES or None,
        instance=offering,
        teaching_member=teaching_member,
        # The guild's staff edit the draft but never its instructors (#686): the form drops the
        # list for them, so a POST carrying one changes nothing.
        can_edit_instructors=offering.teaches(teaching_member),
    )
    formset = ClassSessionFormSet(request.POST or None, instance=offering, prefix="sessions")
    faq_formset = build_class_faq_formset(request.POST or None, offering)
    if (
        request.method == "POST"
        and form.is_valid()
        and formset.is_valid()
        and faq_formset.is_valid()
        and form.accepts_eventbrite_listing(cast("User", request.user), faq_formset)
        and form.accepts_room(formset)
        and _save_instructor_edit(form, formset, faq_formset)
    ):
        offering = form.instance  # type: ignore[assignment]  # django-stubs infers an annotated row type for offering
        _mark_composer_saved(request, offering)
        _warn_shared_room(request, form)
        submit_now = request.POST.get("action") == "submit"
        if submit_now and offering.status == ClassOffering.Status.DRAFT:
            refused = _submit_saved_draft(request, offering)
            if refused is not None:
                return refused
        elif offering.status == ClassOffering.Status.DRAFT:
            messages.success(request, "Draft saved.")
        else:
            messages.success(request, "Class updated.")
        return _composer_redirect("classes:teach_class_edit", offering.pk, request)
    return _render_teach_class_form(
        request,
        form=form,
        formset=formset,
        teaching_member=teaching_member,
        mode="edit",
        offering=offering,
        faq_formset=faq_formset,
    )


def _submit_saved_draft(request: HttpRequest, offering: ClassOffering) -> HttpResponse | None:
    """Submit the draft the composer just saved and say so; on a refusal, where to send the instructor instead.

    Everything typed is saved by now, so a refusal lands where the gap is, not on the POST's step.
    """
    try:
        offering.submit_for_review(cast("User", request.user))
    except ClassNotReadyError as exc:
        messages.error(request, exc.messages[0])
        return _unready_redirect("classes:teach_class_edit", offering, exc.items)
    except RoomTakenError as exc:
        return _taken_redirect(request, offering, exc)
    messages.success(request, _submitted_message(offering))
    if offering.needs_photo_nudge:
        messages.info(request, _PHOTO_NUDGE_MESSAGE)
    return None


def _save_instructor_edit(form: TeachClassOfferingForm, formset: Any, faq_formset: Any) -> bool:
    """Save an instructor's valid edit; False, the form saying why, when somebody took its Location first (#1952)."""
    try:
        with form.taking_room():
            offering = form.save()
            formset.save()
            offering.apply_scheduling_model()
            faq_formset.save()
    except RoomTakenError as exc:
        form.refuse_taken_room(exc.check)
        return False
    return True


_CLOSED_WHILE_EDITING = (
    "This class was {status} after you opened this page, so nothing here was saved. "
    "Cancelled and archived classes can only be edited by an admin. "
    "Copy anything you want to keep before you leave."
)

# The published race is the same loss with a different ending: the class is still the
# instructor's to edit, just through the shorter live-class form, so the notice points there
# rather than at an admin.
#
# The last sentence names Cancel deliberately, and must not be softened back to "reload this
# page". This page is the body of a POST, so a reload re-sends that POST, which still carries
# ``step``, which lands right back here. Every control on the page loops the same way: Save
# posts ``step`` again under a label that looks like it should work. Cancel is the only exit,
# because it is a link to the class page, where Edit is a GET.
_PUBLISHED_WHILE_EDITING = (
    "This class was published after you opened this page, so nothing here was saved. "
    "A live class is edited through a shorter form. "
    "Copy anything you want to keep, then press Cancel and open Edit again for the shorter form."
)


def _render_unsaved_composer_post(
    request: HttpRequest,
    offering: ClassOffering,
    teaching_member: Member,
    *,
    notice: str,
    with_hero: bool,
) -> HttpResponse:
    """A composer POST to a class whose status moved on since the page was rendered.

    Nothing is saved. The page comes back with every typed value still in its field and a
    notice at the top, so the work can be copied out instead of vanishing on a redirect.

    Args:
        request: The POST that lost the race; its data is rebound, never saved.
        offering: The class as the database now holds it.
        teaching_member: The instructor or guild staffer the composer renders for.
        notice: The page level explanation of what changed and what to do about it.
        with_hero: Whether to keep the hero uploader. Spelled at both call sites rather than
            defaulted, because it is the one control here that still writes to the class.
    """
    form = TeachClassOfferingForm(
        request.POST,
        request.FILES,
        instance=offering,
        teaching_member=teaching_member,
        can_edit_instructors=offering.teaches(teaching_member),
    )
    formset = ClassSessionFormSet(request.POST, instance=offering, prefix="sessions")
    faq_formset = build_class_faq_formset(request.POST, offering)
    return _render_teach_class_form(
        request,
        form=form,
        formset=formset,
        teaching_member=teaching_member,
        mode="edit",
        offering=offering,
        faq_formset=faq_formset,
        notice=notice,
        with_hero=with_hero,
    )


def _render_closed_class_post(request: HttpRequest, offering: ClassOffering, teaching_member: Member) -> HttpResponse:
    """A composer POST to a class cancelled or archived since the page was rendered.

    Keeps the hero uploader: a cancelled or archived class is off the catalog, its photo endpoint
    is closed to this member anyway (``_edit_photos_or_404``), and this render is unchanged from
    the one issue #385 shipped.
    """
    return _render_unsaved_composer_post(
        request,
        offering,
        teaching_member,
        notice=_CLOSED_WHILE_EDITING.format(status=offering.get_status_display().lower()),
        with_hero=True,
    )


def _save_published_edit(form: TeachPublishedClassForm, formset: Any, faq_formset: Any) -> bool:
    """Save a live class's valid edit; False, the form saying why, when somebody took its Location first (#1952)."""
    try:
        with form.taking_room():
            form.save()
            if formset is not None:
                formset.save()
            faq_formset.save()
    except RoomTakenError as exc:
        form.refuse_taken_room(exc.check)
        return False
    return True


def _teach_published_class_edit(request: HttpRequest, offering: ClassOffering, teaching_member: Member) -> HttpResponse:
    """The published class edit page: every field, plus FAQ and gallery, with no re-review (#1067).

    Reached only through ``teach_class_edit``, so the capability set has already admitted the
    instructor or the guild's staff. Saves with one Save button and no submit: nothing to review.
    The class's own instructors also change its dates here (#1186): the session scheduler on a
    dated class, the window on a flexible one. A save that moved, added or removed a date tells
    every registrant and the guild lead (:meth:`ClassOffering.announce_new_dates`). The guild's
    staff get the page without the dates, and a session field they post is never read.
    """
    from membership.permissions import can_print_class_marketing

    # The class's own instructors may add a partner (#686) and change the dates (#1186); the
    # guild's staff save the list untouched and never bind the sessions.
    is_own_class = offering.teaches(teaching_member)
    # Read before the form binds: validating writes the posted window onto ``offering``.
    dates_before = offering.date_lines if request.method == "POST" else []
    data = request.POST or None
    form = TeachPublishedClassForm(
        data,
        instance=offering,
        can_edit_instructors=is_own_class,
        can_edit_dates=is_own_class,
        teaching_member=teaching_member,
    )
    # A POST that carries no scheduler (one from before #1186, or a crafted one) leaves the dates alone.
    binds_sessions = request.method != "POST" or "sessions-TOTAL_FORMS" in request.POST
    formset = (
        LiveClassSessionFormSet(data, instance=offering, prefix="sessions")
        if is_own_class and not offering.is_flexible and binds_sessions
        else None
    )
    faq_formset = build_class_faq_formset(data, offering)
    # Both exits, resolved once: the template has no ClassAccess of its own, and a save that
    # landed must not return the saver to a 404 that reads as the save having failed.
    leave_url = _leave_class_url(request, offering)
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    # Run it again lives on the class screen behind the same check as its button, so the hint
    # links it only for a viewer who both reaches that screen and holds the button there. A
    # guild staffer with the reviewer grant reaches the screen without the button.
    run_again_url = (
        reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
        if _may_run_again(access) and access.can_view_overview
        else ""
    )
    if (
        request.method == "POST"
        and form.is_valid()
        and (formset is None or formset.is_valid())
        and faq_formset.is_valid()
        and form.accepts_eventbrite_listing(cast("User", request.user), faq_formset)
        and form.accepts_registration_close(formset)
        and form.accepts_room(formset)
        and _save_published_edit(form, formset, faq_formset)
    ):
        saved = form.instance
        _warn_shared_room(request, form)
        saved.mark_eventbrite_edit_saved()
        if saved.announce_new_dates(dates_before, actor=cast("User", request.user)):
            messages.success(request, "Class updated. Everyone signed up is getting the new dates by email.")
        else:
            messages.success(request, "Class updated.")
        # An instructor who took themselves off the list no longer opens this class, so the
        # class screen would answer a save that landed with a 404; the dashboard is theirs.
        if is_own_class and not saved.teaches(teaching_member):
            return redirect("classes:teach_dashboard")
        return redirect(leave_url)
    return render(
        request,
        "classes/teach/class_form_published.html",
        {
            "active_tab": "my_classes",
            "instructor": teaching_member,
            "form": form,
            "formset": formset,
            "faq_formset": faq_formset,
            "offering": offering,
            # Named as the composer names it, because it is the same control answering the
            # same question on the sibling screen.
            "cancel_url": leave_url,
            "run_again_url": run_again_url,
            # A live class is where the flyer and QR unlock, and this is the only teach
            # page a live class lands on, so the Share & Print card renders here.
            "can_print_marketing": can_print_class_marketing(request, offering),
            # A Discount Codes page's QR & Flyer lands here with ?qr_code= (#1452).
            "qr_code": _picked_share_code(request, offering),
            "sessions": list(offering.sessions.order_by("starts_at")),
            # The dated class's scheduler, for its own instructors only; a session that has
            # already started is locked there.
            "sessions_json": _sessions_json(request, formset, offering, lock_started=True) if formset else "[]",
            "initial_forms": formset.initial_form_count() if formset is not None else 0,
            "is_own_class": is_own_class,
            "registrant_count": offering.active_registration_count,
            # Read from the row as saved, never the bound form's instance, which a failed POST has overwritten.
            "registration_chips": (
                ClassOffering.objects.get(pk=offering.pk).registration_status_chips()
                if "registration_cutoff_enabled" in form.fields
                else []
            ),
            **_teach_gallery_context(offering),
        },
    )


@class_screen_required
def teach_class_duplicate_run(request: HttpRequest, pk: int) -> HttpResponse:
    """Offer this class on another set of dates — clones it as a grouped draft run."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not _may_run_again(access):
        raise Http404("Another date-set of this class is not this viewer's to make.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    if request.method == "POST":
        run = offering.duplicate_as_new_run()
        messages.success(
            request,
            f"This is a new run of {run.title}. Add its dates below, then submit it for review. "
            "Everything else came across from the original.",
        )
        # Straight to the Dates step: the one thing a new run is missing.
        return redirect(f"{reverse('classes:teach_class_edit', kwargs={'pk': run.pk})}?step=3")
    return redirect("classes:teach_class_edit", pk=offering.pk)


@class_screen_required
@require_POST
def teach_class_submit(request: HttpRequest, pk: int) -> HttpResponse:
    """The quick Submit for review on Manage My Classes and the class page: DRAFT to PENDING.

    A refusal lands in the composer on the first step still missing something, with the
    checklist showing. A class that is no longer a draft (a double click, say) lands on its
    class page with a message; nothing here lands silently on the list.

    One of the three per-class routes with no admin twin: submitting is the instructor's own
    move, so ``can_submit`` holds it and nobody else — not an admin, not the guild's lead.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_submit:
        raise Http404("This class is not this viewer's to submit.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    try:
        lifecycle_actions.submit(offering, cast("User", request.user))
    except ClassNotReadyError as exc:
        messages.error(request, exc.messages[0])
        return _unready_redirect("classes:teach_class_edit", offering, exc.items)
    except RoomTakenError as exc:
        return _taken_redirect(request, offering, exc)
    except LifecycleRefused as exc:
        messages.info(request, str(exc))
        return redirect("classes:teach_class_detail", pk=offering.pk)
    messages.success(request, _submitted_message(offering))
    if offering.needs_photo_nudge:
        messages.info(request, _PHOTO_NUDGE_MESSAGE)
    return redirect("classes:teach_dashboard")


def _submitted_message(offering: ClassOffering) -> str:
    """The honest submit message, naming who actually reviews first (create, edit, and submit paths)."""
    return f"Submitted “{offering.title}” for review by {offering.first_gate_label}."


@teaching_member_required
def teach_registrations(request: HttpRequest) -> HttpResponse:
    """Every sign-up across the classes this member teaches, grouped by class.

    This page lists waitlisted people on purpose: its checkboxes hand a selection to the
    announcement composer, and ``can_receive_class_announcement`` reaches a waitlisted
    registrant. So the rows here are a wider set than the per-class roster's, and the
    header cannot be one number without lying about one of them.

    It used to be a ``Count("registrations")`` over every row ever written (cancelled ones
    included), and then briefly ``len(rows)``, which rolled seat-holders and the queue into
    a single "13 registrations" on the very class every other surface reads as 10. The
    header now names its two numbers separately, off the model's own properties, so it has
    nothing left to disagree with.
    """
    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    show_cancelled = _roster_shows_cancelled(request)
    hidden_statuses = [Registration.Status.CANCELLED, Registration.Status.REFUNDED]
    offerings = ClassOffering.objects.for_instructor(teaching_member).order_by("-created_at")
    class_groups = []
    cancelled_registration_count = 0
    for offering in offerings:
        regs = (
            Registration.objects.filter(class_offering=offering)
            # ``member__user``, not just ``member``: every row asks
            # ``can_receive_class_announcement`` to decide whether it gets an email checkbox,
            # and that reads ``member.user``. Stopping at ``member`` makes it one query a row.
            .select_related("member__user")
            .prefetch_related("custom_answers__question")
            .order_by("-registered_at")
        )
        rows = list(regs)
        cancelled_registration_count += sum(1 for row in rows if row.status in hidden_statuses)
        # Counted off the rows already fetched, not off ``offering.seats_taken`` and
        # ``offering.waitlisted_count``. Those properties are a COUNT each, and this loop runs
        # once per class the member has ever taught, so asking them here is 2N round trips for
        # numbers already sitting in memory. ``rows`` is still every status at this point, so
        # the Python count is the same number the properties return, and
        # ``it_agrees_with_the_per_class_surfaces_on_the_same_class`` is what holds it to that.
        seats_taken = sum(row.places for row in rows if row.status in CAPACITY_CONSUMING_REGISTRATION_STATUSES)
        waitlist_count = sum(1 for row in rows if row.status == Registration.Status.WAITLISTED)
        if not show_cancelled:
            rows = [row for row in rows if row.status not in hidden_statuses]
        class_groups.append(
            {
                "offering": offering,
                "registrations": rows,
                # Two counts that each say what they count, never a total of the two.
                "seats_taken": seats_taken,
                "waitlist_count": waitlist_count,
                # No emailable row means no tick boxes, so the email footer would be a button
                # that can only ever answer "tick someone first" with nobody to tick.
                "can_email_any": any(row.can_receive_class_announcement for row in rows),
            }
        )
    return render(
        request,
        "classes/teach/registrations.html",
        {
            "active_tab": "registrations",
            "instructor": teaching_member,
            "class_groups": class_groups,
            "show_cancelled": show_cancelled,
            "cancelled_registration_count": cancelled_registration_count,
        },
    )


@teaching_member_required
@require_POST
def teach_registrations_email(request: HttpRequest) -> HttpResponse:
    """Hand the ticked students on the Registrations tab to the announcement composer.

    This used to send a plain email of its own. Every other class-email surface routes to the
    composer, so this one does too: it validates the selection and redirects to a compose page
    already scoped to that class, with exactly those students pre-checked. A rejected selection
    bounces back to the tab with the reason.
    """
    from django.http import QueryDict

    from classes.forms import RosterSelectionForm

    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    form = RosterSelectionForm(request.POST, teaching_member=teaching_member)
    if not form.is_valid():
        messages.error(request, form.error_message)
        return redirect("classes:teach_registrations")
    if form.dropped_notice:
        # Part of the selection cannot be reached from the composer. Say who, rather than
        # handing over a shorter list than the instructor ticked without a word.
        messages.warning(request, form.dropped_notice)

    params = QueryDict(mutable=True)
    params["audience"] = f"class:{form.offering.pk}"
    params["lock"] = "1"
    params.setlist("recipients", form.recipient_tokens)
    if form.needs_waitlist:
        # Without this the composer's roster is confirmed registrants only, and a ticked
        # waitlisted student would have no checkbox for the pre-selection to land on.
        params["include_waitlist"] = "1"
    return redirect(f"{reverse('hub_compose')}?{params.urlencode()}")


def _picked_share_code(request: HttpRequest, offering: ClassOffering | None) -> DiscountCode | None:
    """The code ``?qr_code=`` asks Share & Print to open with (#1452), when it is live on ``offering``, else ``None``.

    A link that went stale (the code switched off since) opens the plain card rather than failing.
    """
    raw = request.GET["qr_code"].strip().upper() if "qr_code" in request.GET else ""
    if offering is None or not raw:
        return None
    return offering.share_discount_codes().filter(code=raw).first()


def _qr_flyer_menus(member: Member, codes: Iterable[DiscountCode | None]) -> dict[int, list[ClassOffering]]:
    """Each live class or instructor code's QR & Flyer menu (#1452): ``member``'s running classes it works on.

    The rule is the model's (:meth:`DiscountCodeQuerySet.runs_each_works_on`); a code with no
    entry gets no action, an empty list a disabled one with its reason.
    """
    runs = (
        ClassOffering.objects.for_instructor(member)
        .still_running()
        .prefetch_related("sessions")
        .order_by("title", "pk")
    )
    pks = [code.pk for code in codes if code is not None]
    return DiscountCode.objects.filter(pk__in=pks).runs_each_works_on(runs)


def _made_code(request: HttpRequest, codes: Iterable[DiscountCode]) -> DiscountCode | None:
    """The code ``?made=`` names among ``codes``, the one New Code just saved (#1452), else ``None``."""
    raw = request.GET["made"] if "made" in request.GET else ""
    return next((code for code in codes if str(code.pk) == raw), None)


def _personal_code_context(member: Member) -> dict[str, Any]:
    """The personal code card's one key (#1065): ``member``'s personal code while it works, else ``None``.

    Every caller sits behind ``teaching_member_required``, so ``member`` can teach. One who
    still has no personal code (a grant that bypassed ``Member.save``, a bulk ``update``) is
    given one here on their first view: the one GET that writes, idempotently. An admin who
    switches the code off or leaves it unapproved hides the card: a code that would be
    refused at checkout is not one to hand out. Should every attempt to make one lose a race,
    the page still renders, without the card, and the failure is logged; the next view tries
    again.
    """
    try:
        code = DiscountCode.objects.ensure_personal_for(member)
    except IntegrityError:
        logger.exception("Could not make a personal discount code for member %s", member.pk)
        return {"personal_code": None}
    return {"personal_code": code if code.is_active and code.is_approved else None}


@teaching_member_required
def teach_discount_codes(request: HttpRequest) -> HttpResponse:
    """Discount codes for the Teaching portal, open to every instructor whatever the site flag says (#1065).

    Always: the instructor's personal code, then every active, approved code
    :meth:`DiscountCodeQuerySet.listed_for_instructor` gives (site wide, their running classes'
    own codes, their own instructor codes), read only, minus any they made themselves while
    the flag is on, which list under Your Codes instead. Admins manage those from the Classes
    admin.

    With ``instructor_discount_codes_enabled`` on, the codes they made follow, editable (keyed
    off the ``created_by`` audit FK, inactive ones included so they can be fixed). With it off,
    nothing here creates a code; the page says to ask an admin instead.
    """
    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    assert request.user.is_authenticated  # @teaching_member_required guarantees a real User
    config = SiteConfiguration.load()
    manages_codes = config.instructor_discount_codes_enabled
    personal = _personal_code_context(teaching_member)
    working_codes = (
        DiscountCode.objects.listed_for_instructor(teaching_member)
        .live()
        .exclude(is_personal=True, instructor=teaching_member)  # the card shows it
        .select_related("class_offering", "instructor")
        .order_by("code")
    )
    if manages_codes:
        # The codes they made list under Your Codes, with their controls; never twice.
        working_codes = working_codes.exclude(created_by=request.user)
    own_codes = list(
        DiscountCode.objects.filter(created_by=request.user)
        .select_related("class_offering", "instructor")
        .order_by("code")
        if manages_codes
        else DiscountCode.objects.none()
    )
    working = list(working_codes)
    qr_menus = _qr_flyer_menus(teaching_member, [personal["personal_code"], *working, *own_codes])
    return render(
        request,
        "classes/teach/discount_codes.html",
        {
            "active_tab": "my_discount_codes",
            "instructor": teaching_member,
            **personal,
            "working_codes": working,
            "manages_codes": manages_codes,
            "own_codes": own_codes,
            # QR & Flyer on every live code aimed at their classes (#1452), and the one just made.
            "qr_menus": qr_menus,
            "made_code": _made_code(request, [code for code in own_codes if code.pk in qr_menus]),
        },
    )


@teaching_member_required
@instructor_discount_codes_required
def teach_discount_code_create(request: HttpRequest) -> HttpResponse:
    """An instructor makes a code for their own classes, live at once (#1184).

    ``InstructorDiscountCodeForm`` holds the scope to a class they teach or to all their
    classes; ``?class=`` (from a class's Discounts tab) preselects that class and the save
    goes back to the tab it came from.
    """
    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    form = InstructorDiscountCodeForm(
        request.POST or None, teaching_member=teaching_member, initial_class=request.GET.get("class")
    )
    came_from = form.initial_offering
    if request.method == "POST" and form.is_valid():
        code = form.save()
        messages.success(request, "Code is live.")
        # ?made= puts "Make a QR or flyer with it" over the list it lands on (#1452).
        if came_from is not None:
            return redirect(f"{reverse('classes:teach_class_discount_codes', args=[came_from.pk])}?made={code.pk}")
        return redirect(f"{reverse('classes:teach_discount_codes')}?made={code.pk}")
    return render(
        request,
        "classes/teach/discount_code_form.html",
        {
            "active_tab": "my_discount_codes",
            "instructor": teaching_member,
            "form": form,
            "mode": "create",
            "scoped_to": came_from,
        },
    )


@teaching_member_required
@instructor_discount_codes_required
def teach_discount_code_edit(request: HttpRequest, pk: int) -> HttpResponse:
    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]
    # Instructors may only edit codes they created; site-wide / admin codes are
    # read-only here (scoping to created_by makes a foreign code 404, not just hidden).
    code = get_object_or_404(DiscountCode, pk=pk, created_by=request.user)
    form = InstructorDiscountCodeForm(request.POST or None, instance=code, teaching_member=teaching_member)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Discount code updated.")
        return redirect("classes:teach_discount_codes")
    return render(
        request,
        "classes/teach/discount_code_form.html",
        {"active_tab": "my_discount_codes", "instructor": teaching_member, "form": form, "code": code, "mode": "edit"},
    )


@teaching_member_required
@instructor_discount_codes_required
def teach_discount_code_delete(request: HttpRequest, pk: int) -> HttpResponse:
    # Only the instructor who created a code may delete it; site-wide / admin codes 404.
    code = get_object_or_404(DiscountCode, pk=pk, created_by=request.user)
    if request.method == "POST":
        code.delete()
        messages.success(request, "Discount code deleted.")
    return redirect("classes:teach_discount_codes")


def _class_screen_context(request: HttpRequest, offering: ClassOffering, subtab: str) -> dict[str, Any]:
    """Everything the merged per-class screen reads, whichever tab and whichever shell.

    ``screen_shell`` is what ``classes/_components/class_screen_base.html`` extends.
    ``ExtendsNode`` resolves it at render time and an unset variable becomes ``''``, which
    raises ``TemplateSyntaxError`` — a missing shell is a 500, not a degraded page — so every
    render path on the screen comes through here, the bound-invalid-form re-renders included.

    ``instructor`` is the VIEWING member, not the class's. The teaching shell reads it for the
    "View public profile" link and the admin shell ignores it; Django renders a missing
    variable as empty rather than raising, so a teach-shell render that left it out would lose
    that link silently rather than loudly.

    ``active_tab`` lights the portal strip, where the admin's whole-catalog "Classes" tab and
    the instructor's own "My Classes" tab are now two rows of one strip and so need two keys.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    viewer = getattr(request.user, "member", None)
    return {
        "active_tab": "classes" if access.can_administer else "my_classes",
        "active_subtab": subtab,
        "access": access,
        "screen_shell": access.shell,
        "instructor": viewer,
        "offering": offering,
        "can_edit_now": _class_is_editable_now(access, offering),
        "guild_grants_access": (access.role == ROLE_GUILD and viewer is not None and leads_or_staffs(viewer, offering)),
        **_class_workspace_counts(offering),
    }


def _class_is_editable_now(access: ClassAccess, offering: ClassOffering) -> bool:
    """Whether the Edit button belongs in this class's header for this viewer.

    Capability first, then the class's own state, and the state half is not the same question
    for both: an admin edits anything that is not archived or cancelled, while the instructor
    and the guild's staff edit a class still on its way to the catalog or still ahead of its
    dates. That is exactly what ``teach_class_edit`` will let each of them do, so the button
    and the page it opens agree.
    """
    if not access.can_edit:
        return False
    if access.can_administer:
        return offering.status not in {ClassOffering.Status.ARCHIVED, ClassOffering.Status.CANCELLED}
    open_to_review = offering.status in {ClassOffering.Status.DRAFT, ClassOffering.Status.PENDING}
    return open_to_review or offering.lifecycle == ClassOffering.Lifecycle.UPCOMING


def _administered_class(request: HttpRequest) -> ClassOffering:
    """The class, once this request is confirmed to hold the admin capability on it.

    ``class_screen_required`` is admission to the screen and nothing more: a reviewer and a
    guild lead both get through it. Every lifecycle action behind the screen — approve,
    archive, restore, unpublish, remind, duplicate, delete — asserts its own capability as
    well, and this is where the ones that want ``can_administer`` do it (delete asks
    :func:`_may_delete`, because since #526 the instructor holds it on a draft; remind and
    duplicate ask :func:`_may_remind_or_duplicate`, because since #816 the instructor holds
    those too). Cancelling
    and deleting are not undone by a revert, so the endpoint carries the same answer the
    button does rather than trusting the button.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_administer:
        raise Http404("This class action is not this viewer's to take.")
    return request.class_offering  # type: ignore[attr-defined,no-any-return]


def _may_run_again(access: ClassAccess) -> bool:
    """Whether this viewer may spin up another date-set of the class.

    ``can_administer`` is the admin row and ``can_submit`` is the instructor's alone, so the
    pair is exactly the union of the two views this replaces — an admin, or the class's own
    instructor — with no third party let in. A guild lead or a reviewer gets neither the
    button nor the endpoint.
    """
    return access.can_administer or access.can_submit


def _may_remind_or_duplicate(access: ClassAccess) -> bool:
    """Whether this viewer may click Remind lead or Duplicate on the class page (#816).

    The same pair as :func:`_may_run_again`: an admin, or the class's own instructor
    (``can_submit`` is the instructor's row alone). A guild lead or staffer who does not
    teach the class and is not an admin gets neither the button nor the endpoint. These two
    are deliberately outside :func:`_administered_class`, which keeps guarding the admin
    lifecycle actions (approve, archive, restore, unpublish, delete).
    """
    return access.can_administer or access.can_submit


def _may_delete(access: ClassAccess, offering: ClassOffering) -> bool:
    """Whether this viewer may hard-delete this class right now.

    ``can_delete`` is the capability (the admin and instructor rows carry it); the state
    half is here so the button and the endpoint answer the same question. An admin deletes
    any class, an instructor only a draft of their own: once it is submitted it is in a
    reviewer's hands (Withdraw is the way back), and once it is live it is cancelled, not
    deleted, so registrants are told. A bounced draft is still a draft. The registrations
    guard is not here: it is a refusal with a message, not a 404, because a taken-back draft
    can carry sign-ups and the person clicking deserves to be told why.
    """
    if not access.can_delete:
        return False
    if access.can_administer:
        return True
    return offering.status == ClassOffering.Status.DRAFT


def _cancel_refund_context(request: HttpRequest, offering: ClassOffering) -> dict[str, Any]:
    """The Cancel class box's Refund all line (#1613): offered to whoever may refund this class, while one is paid."""
    from hub.view_as import has_class_refund_authority

    if not offering.paid_registration_count or not has_class_refund_authority(request, offering):
        return {"cancel_can_refund": False}
    from classes.templatetags.classes_tags import cents_as_dollars

    refundable, _left = offering.paid_seat_refunds()
    count = len(refundable)
    noun = "student" if count == 1 else "students"
    return {
        "cancel_can_refund": True,
        "cancel_refund_label": f"Refund all {count} paid {noun} ({cents_as_dollars(offering.refund_all_cents)})",
    }


def _render_class_overview(
    request: HttpRequest,
    offering: ClassOffering,
    *,
    cancel_form: ClassCancelForm | None = None,
    sale_form: ClassSaleForm | None = None,
) -> HttpResponse:
    """The per-class Overview: pipeline, facts, sessions, and the action row by capability.

    The Cancel class and sale modals are server-rendered inline; a bound,
    invalid form re-renders the page with that modal open and the error inside it. Those
    re-renders are the paths most likely to be missed, which is why they all land here rather
    than assembling context of their own.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    return render(
        request,
        "classes/teach/class_overview.html",
        {
            **_class_screen_context(request, offering, "overview"),
            "lifecycle": offering.lifecycle,
            "pipeline": offering.review_pipeline(),
            "cancel_form": cancel_form or ClassCancelForm(),
            "sale_form": sale_form or ClassSaleForm(instance=offering),
            # Only the Archive button reads it, and only an admin is offered one.
            "archive_blocker": offering.archive_blocker if access.can_administer else "",
            "paid_registration_count": offering.paid_registration_count,
            **_cancel_refund_context(request, offering),
            "can_duplicate_run": _may_run_again(access),
            "can_delete_now": _may_delete(access, offering),
            # The codes that work on this class, read only, for its instructor whatever the site
            # flag says (#1065); ``None`` hides the section from admins, reviewers and guild leads.
            "class_codes": (
                DiscountCode.objects.honoured_on(offering)
                .live()
                .select_related("class_offering", "instructor")
                .order_by("code")
                if access.role == ROLE_INSTRUCTOR
                else None
            ),
            **_page_thread_context(
                request, offering, next_url=reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
            ),
        },
    )


def _page_thread_context(request: HttpRequest, offering: ClassOffering | None, *, next_url: str) -> dict[str, Any]:
    """The Messages card on an instructor's class page (#975), for whoever has a side on the thread.

    A send lands on ``next_url``: the page's own address, never the POST endpoint a refused
    form re-rendered it under. A class not yet saved has no thread.
    """
    side = offering.message_side(request.user) if offering is not None and offering.pk else None
    if offering is None or side is None:
        return {"class_thread": None}
    return _class_thread_context(request, offering, side=side, next_url=next_url)


def _save_sale(request: HttpRequest, offering: ClassOffering) -> ClassSaleForm | None:
    """Apply the sale modal's POST: ``action=off`` ends the sale without validation; anything
    else validates through :class:`ClassSaleForm` and switches the sale on.

    Returns the bound, invalid form when the caller must re-render the page with the modal
    open, and ``None`` once the change is applied and its message queued.
    """
    if request.POST.get("action") == "off":
        offering.turn_sale_off()
        messages.success(request, "Sale is off.")
        return None
    was_active = offering.sale_is_active
    form = ClassSaleForm(request.POST, instance=offering)
    if not form.is_valid():
        return form
    form.save()
    messages.success(request, "Sale updated." if was_active else "Sale is on. Members see it now.")
    return None


@class_screen_required
def teach_class_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """The per-class Overview, for every population that holds it.

    The offering is re-read through :func:`_class_screen_offering` rather than reusing the
    decorator's plain row: this page joins the instructor, the category's guild and the
    sessions and counts the registrations, and without that it is an N+1 per session row.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_view_overview:
        raise Http404("This class has no Overview for this viewer.")
    return _render_class_overview(request, _class_screen_offering(pk))


@class_screen_required
@require_POST
def teach_class_sale(request: HttpRequest, pk: int) -> HttpResponse:
    """The Put This Class On Sale modal: turn a sale on, change it, or turn it off."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_sale:
        raise Http404("Sales on this class are not this viewer's to set.")
    offering = _class_screen_offering(pk)
    form = _save_sale(request, offering)
    if form is not None:
        return _render_class_overview(request, offering, sale_form=form)
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
@require_POST
def teach_class_eventbrite_sync(request: HttpRequest, pk: int) -> HttpResponse:
    """The admin's Sync to Eventbrite button on the Eventbrite tab (#713, moved there by #725): push the listing now.

    Only an admin, and only once the class has a listing to sync; back on the tab, the badge
    reads the outcome.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    offering = get_object_or_404(ClassOffering, pk=pk)
    if not access.can_administer or offering.eventbrite_sync_state == ClassOffering.EventbriteSyncState.IDLE:
        raise Http404("This class has no Eventbrite listing for this viewer to sync.")
    offering.sync_eventbrite_listing()
    return redirect("classes:teach_class_eventbrite", pk=offering.pk)


@class_screen_required
@require_POST
def teach_class_withdraw(request: HttpRequest, pk: int) -> HttpResponse:
    """Take back a submission in review: the class goes back to draft, reviewers stop seeing it."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_submit:
        raise Http404("Only the class's own instructor withdraws its submission.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    try:
        offering.withdraw_submission(actor=cast("User", request.user))
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, "Submission withdrawn.")
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
@require_POST
def teach_class_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    """Cancel a live class with a reason: registrants are emailed, every member gets the bell row.

    Refused for a guild lead and for a reviewer, and for an admin previewing a lower role —
    :meth:`ClassOffering.cancel` mails every registrant, guests with no account included, and
    nothing about that is undone by a revert.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_cancel:
        raise Http404("This class is not this viewer's to cancel.")
    offering = _class_screen_offering(pk)
    form = ClassCancelForm(request.POST)
    if not form.is_valid():
        return _render_class_overview(request, offering, cancel_form=form)
    from hub.view_as import has_class_refund_authority, has_refund_authority

    try:
        cancelled = lifecycle_actions.cancel(
            offering,
            cast("User", request.user),
            form.cleaned_data["reason"],
            refund_ticked=form.cleaned_data["refund_paid"],
            may_refund=has_class_refund_authority(request, offering),
            full_refunder=has_refund_authority(request),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("classes:teach_class_detail", pk=offering.pk)
    message = "Class cancelled. Everyone registered has been told."
    if cancelled.refunded:
        message += " Their refunds are on the way."
    elif cancelled.had_paid and not access.can_administer:
        message += " An admin will handle refunds."
    messages.success(request, message)
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
@require_POST
def teach_class_unpublish(request: HttpRequest, pk: int) -> HttpResponse:
    """The instructor takes their live class out of the catalog, while nobody is signed up (#1186).

    Back to draft, needing review again to go live (:meth:`ClassOffering.unpublish`). A class
    with sign ups is refused with a pointer to Cancel class, which tells the people booked.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_submit:
        raise Http404("Only the class's own instructor takes it out of the catalog.")
    offering = _class_screen_offering(pk)
    try:
        offering.take_out_of_catalog(actor=cast("User", request.user))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("classes:teach_class_detail", pk=offering.pk)
    messages.success(request, f"{offering.title} is back to draft and out of the catalog. Submit it again to go live.")
    return redirect("classes:teach_class_detail", pk=offering.pk)


def _refunds_prefetch() -> Prefetch:
    """Refunds prefetch with the issuer joined — the card/history templates read initiated_by names."""
    from billing.models import PaymentRefund

    return Prefetch("refunds", queryset=PaymentRefund.objects.select_related("initiated_by"))


def _annotated_registrations(offering: ClassOffering) -> QuerySet[Registration]:
    """Every registration on one class, annotated and joined for the shared row partial.

    ``promoted_email_sent`` is one ``Exists()`` subquery on the event spine's
    delivery ledger (the ``reg:{pk}:promoted`` period) so the "No email sent yet"
    chip costs no per-row query.

    **Deliberately unfiltered.** This is the base anything fetching one *known* row
    renders through — above all :func:`_registration_row_response`, which re-fetches
    the row an htmx action has just changed. A cancel or a refund moves that row out
    of the roster's status filter, so filtering here would make ``.get(pk=...)`` raise
    ``Registration.DoesNotExist`` and turn the roster's most-used action into a 500.
    The filtering belongs in :func:`_roster_registrations`, where the toggle lives.
    """
    from django.db.models import CharField, Exists, Value
    from django.db.models.functions import Cast, Concat

    from core.models import EventDelivery

    promoted_delivery = EventDelivery.objects.filter(
        event_key="waitlist_promoted",
        period=Concat(Value("reg:"), Cast(OuterRef("pk"), output_field=CharField()), Value(":promoted")),
    )
    return (
        offering.registrations.select_related("member", "gifted_by")
        .prefetch_related("custom_answers__question", _refunds_prefetch())
        .annotate(
            promoted_email_sent=Exists(promoted_delivery),
            has_liability_waiver=Exists(Waiver.objects.filter(registration=OuterRef("pk"), kind=Waiver.Kind.LIABILITY)),
        )
        .order_by("-registered_at")
    )


def _roster_registrations(offering: ClassOffering, *, include_cancelled: bool) -> QuerySet[Registration]:
    """The rows the Registrations tab lists: the people holding a seat, newest first.

    Seat-holders only, so the tab and the ``N/capacity`` counts read the same set.
    WAITLISTED rows are left out because the Waitlist tab is theirs, with its own
    ordering and its own actions; before this they appeared on both tabs at once.
    CANCELLED and REFUNDED rows join them when ``include_cancelled`` is set, which is
    what the tab's Show cancelled toggle asks for.

    Args:
        offering: The class whose roster is being listed.
        include_cancelled: Widen the roster to cancelled and refunded rows too.

    Returns:
        The annotated roster queryset, filtered to the statuses that should be listed.
    """
    statuses = list(CAPACITY_CONSUMING_REGISTRATION_STATUSES)
    if include_cancelled:
        statuses += [Registration.Status.CANCELLED, Registration.Status.REFUNDED]
    return _annotated_registrations(offering).filter(status__in=statuses)


def _roster_cancelled_count(offering: ClassOffering) -> int:
    """How many rows the roster is holding back — the number the toggle has to state.

    A roster that quietly omits people is its own support ticket, so the toggle reads
    "Show 3 cancelled" rather than offering an unlabelled switch.
    """
    return offering.registrations.filter(
        status__in=[Registration.Status.CANCELLED, Registration.Status.REFUNDED]
    ).count()


def _roster_shows_cancelled(request: HttpRequest) -> bool:
    """Whether this request asked for the cancelled rows (``?show_cancelled=1``).

    Same boolean-parameter shape as the admin class list's ``?mine=1``; anything other
    than ``1`` is off, so junk is never echoed back as a filter.
    """
    return request.GET.get("show_cancelled", "") == "1"


def _claim_email_will_fire(offering: ClassOffering) -> bool:
    """Whether removing a seat-holder right now would fire an auto claim-link email.

    True only when the removal frees a seat that leaves ``spots_remaining > 0``
    after the cancel (an over-full class can free a seat and still be full) AND an
    un-notified WAITLISTED row exists. Computed once per page for the remove
    modals' conditional copy.
    """
    if offering.is_flexible:
        return False  # no cap, so promote_next_from_waitlist never fires (#545)
    if offering.has_price_options:
        return False  # it depends on whose seat is freed: _claim_email_needs_places (#1842)
    held = offering.seats_taken
    if held - 1 >= offering.capacity:
        return False
    return offering.registrations.filter(
        status=Registration.Status.WAITLISTED, waitlist_notified_at__isnull=True
    ).exists()


def _claim_email_needs_places(offering: ClassOffering) -> int | None:
    """In a class with price options, how many places a removal must free for a claim email to go out (#1842).

    The smallest option among the people waiting and not yet told, less what is open and not already
    offered; the remove modal compares it with the seat it would free. None when nobody is waiting, and
    for every class :func:`_claim_email_will_fire` answers for.
    """
    if offering.is_flexible or not offering.has_price_options:
        return None
    waiting = offering.registrations.filter(status=Registration.Status.WAITLISTED, waitlist_notified_at__isnull=True)
    smallest = waiting.aggregate(places=Min("places"))["places"]
    if smallest is None:
        return None
    unclaimed = offering.capacity - offering.seats_taken - offering.outstanding_waitlist_claims()
    return max(1, smallest - unclaimed)


def _registration_move_form(request: HttpRequest, offering: ClassOffering) -> "RegistrationMoveForm | None":
    """The roster tab's audience-scoped move-student form, or ``None`` for viewers who can't move.

    Actual admins (preview-independent) may move a student into any upcoming
    class; the class's own instructor only into other bookable classes they
    instruct. Everyone else (guild leads reach rosters via ``editable_by``)
    gets no move affordance. ``auto_id=False`` because the same form renders
    once per roster row — auto ids would collide across the per-row modals.
    """
    from classes.forms import RegistrationMoveForm

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual("admin"):
        return RegistrationMoveForm(current=offering, auto_id=False)
    member = getattr(request.user, "member", None)
    if member is not None and offering.teaches(member):
        return RegistrationMoveForm(current=offering, instructor=member, auto_id=False)
    return None


def _teach_registrations_context(request: HttpRequest, offering: ClassOffering) -> dict[str, Any]:
    """Shared context for the roster (registrations) tabs and the ``refund-done`` table partial."""
    from hub.view_as import has_class_refund_authority, has_refund_authority

    move_form = _registration_move_form(request, offering)
    show_cancelled = _roster_shows_cancelled(request)
    return {
        "offering": offering,
        "registrations": _roster_registrations(offering, include_cancelled=show_cancelled),
        "show_cancelled": show_cancelled,
        "cancelled_registration_count": _roster_cancelled_count(offering),
        # The table partial's empty state reads this, and teach_class_registrations_table
        # serves that partial on its own, so it cannot come from the page context alone.
        # On the full roster page this repeats the number _class_workspace_counts already put
        # in the context; it is the same property read twice, so the two cannot disagree.
        "waitlist_count": offering.waitlisted_count,
        "viewer_has_refund_authority": has_class_refund_authority(request, offering),
        "viewer_may_choose_share": has_refund_authority(request),
        "share_sent_registration_ids": offering.registration_ids_with_sent_share(),
        "can_manage": True,
        "can_move": move_form is not None,
        "move_form": move_form,
        "claim_email_will_fire": _claim_email_will_fire(offering),
        "claim_email_needs_places": _claim_email_needs_places(offering),
    }


def _waitlist_context(request: HttpRequest, offering: ClassOffering) -> dict[str, Any]:
    """Shared context for the waitlist tabs (teach + admin) with the action modals' inputs."""
    waitlist_registrations = list(
        offering.registrations.filter(status=Registration.Status.WAITLISTED)
        .select_related("member", "discount_code")
        .order_by("registered_at")
    )
    return {
        "offering": offering,
        "waitlist_registrations": waitlist_registrations,
        "can_manage": True,
        "spots_remaining": offering.spots_remaining,
    }


@class_screen_required
def teach_class_registrations(request: HttpRequest, pk: int) -> HttpResponse:
    """The class roster."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_view_registrations:
        raise Http404("This class's roster is not open to this viewer.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    from membership.models import AnnouncementDraft

    # The class's scheduled emails (#1724); the template shows them to whoever has its Send Email button.
    scheduled_emails = list(
        AnnouncementDraft.objects.scheduled().filter(class_offering=offering).select_related("author__member")
    )
    return render(
        request,
        "classes/teach/class_registrations.html",
        {
            **_class_screen_context(request, offering, "registrations"),
            **_teach_registrations_context(request, offering),
            "scheduled_emails": scheduled_emails,
        },
    )


@class_screen_required
def teach_class_registrations_table(request: HttpRequest, pk: int) -> HttpResponse:
    """The registrations table alone — re-fetched by the ``refund-done`` refresh container."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_view_registrations:
        raise Http404("This class's roster is not open to this viewer.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    return render(
        request,
        "classes/teach/partials/class_registrations_table.html",
        _teach_registrations_context(request, offering),
    )


@class_screen_required
def teach_class_waitlist(request: HttpRequest, pk: int) -> HttpResponse:
    """The class waitlist, in order, with the promote and notify actions."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_view_waitlist:
        raise Http404("This class's waitlist is not open to this viewer.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    return render(
        request,
        "classes/teach/class_waitlist.html",
        {
            **_class_screen_context(request, offering, "waitlist"),
            **_waitlist_context(request, offering),
        },
    )


@class_screen_required
def teach_class_discount_codes(request: HttpRequest, pk: int) -> HttpResponse:
    """This class's discount codes, its instructor's (#764) and the global ones that also apply to it.

    The tab itself is conditional for an instructor (the site flag), and
    ``can_view_discount_codes`` already carries that flag, so the page and the tab strip
    read one answer.
    """
    from membership.permissions import can_print_class_marketing

    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_view_discount_codes:
        if access.role == ROLE_INSTRUCTOR:
            # The instructor leg follows the site flag, and a soft-launch kill switch is not an
            # authorization failure: same info message and redirect every other flag gate gives.
            messages.info(request, "Discount codes are managed by admins. Ask an admin if you need one for your class.")
            return redirect("classes:teach_dashboard")
        raise Http404("Discount codes on this class are not open to this viewer.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    codes = DiscountCode.objects.honoured_on(offering).select_related("instructor").order_by("code")
    if access.role == ROLE_INSTRUCTOR:
        # An instructor sees the codes that work, plus their own to fix (#1065).
        codes = codes.filter(Q(is_active=True, is_approved=True) | Q(created_by=request.user))
    rows = list(codes)
    can_print = can_print_class_marketing(request, offering)
    # QR & Flyer (#1452): on each code Share & Print may print, for a viewer who may edit the class.
    share_code_ids = set(offering.share_discount_codes().values_list("pk", flat=True)) if access.can_edit else set()
    return render(
        request,
        "classes/teach/class_discount_codes.html",
        {
            **_class_screen_context(request, offering, "discount_codes"),
            "codes": rows,
            "share_code_ids": share_code_ids,
            "can_print_marketing": can_print,
            "made_code": _made_code(request, [code for code in rows if code.pk in share_code_ids])
            if can_print
            else None,
        },
    )


@class_screen_required
def teach_class_emails(request: HttpRequest, pk: int) -> HttpResponse:
    """Author the per-class welcome email. Editable by the instructor, the guild's staff, or an admin."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_view_emails:
        raise Http404("This class's welcome email is not open to this viewer.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    form = TeachWelcomeEmailForm(request.POST or None, instance=offering)
    if request.method == "POST" and form.is_valid():
        offering = form.save()
        if "send_test" in request.POST:
            send_class_welcome_email_test(offering, request.user.email)
            messages.success(request, f"Saved — and sent a test to {request.user.email}.")
        else:
            messages.success(request, "Welcome email saved.")
        return redirect("classes:teach_class_emails", pk=offering.pk)
    return render(
        request,
        "classes/teach/class_emails.html",
        {
            **_class_screen_context(request, offering, "emails"),
            "form": form,
        },
    )


@teaching_member_required
def teach_profile(request: HttpRequest) -> HttpResponse:
    """The portal's Instructor Profile tab: the three things the public instructor page shows.

    Photo, bio and links are editable right here, so an instructor never has to leave the portal
    to finish their public page. The same fields stay editable on the hub Profile settings — this
    is a second door, not a move. Validation lives in the forms; a rejected photo saves everything
    else rather than throwing the bio away.
    """
    from classes.emails import _absolute_url
    from hub.forms import InstructorContactFormSet, InstructorProfileForm
    from membership.models import MemberContact

    teaching_member: Member = request.teaching_member  # type: ignore[attr-defined]

    def build_formset(data: Any = None) -> Any:
        """The member's instructor-page links only — the tab shows one list, not all contacts."""
        return InstructorContactFormSet(
            data,
            instance=teaching_member,
            queryset=MemberContact.objects.filter(member=teaching_member, show_on_instructor_page=True),
            prefix="contacts",
        )

    if request.method == "POST":
        form = InstructorProfileForm(request.POST, request.FILES, instance=teaching_member)
        formset = build_formset(request.POST)
        contacts_ok = formset.is_valid()
        if form.is_valid() and contacts_ok:
            form.save()
            formset.save()
            messages.success(request, "Instructor profile updated.")
            return redirect("classes:teach_profile")
        if form.has_only_photo_errors and contacts_ok:
            # A rejected photo (too large / not an image) must never discard the bio edit.
            form.save_keeping_existing_photo()
            formset.save()
            messages.warning(request, f"Your profile was saved, but the new photo wasn't: {form.photo_error}")
            return redirect("classes:teach_profile")
    else:
        form = InstructorProfileForm(instance=teaching_member)
        formset = build_formset()

    public_url = (
        _absolute_url(reverse("classes:public_instructor", kwargs={"slug": teaching_member.instructor_slug}))
        if teaching_member.instructor_slug
        else ""
    )
    return render(
        request,
        "classes/teach/profile.html",
        {
            "active_tab": "profile",
            "instructor": teaching_member,
            "form": form,
            "contact_formset": formset,
            "public_profile_url": public_url,
            "profile_settings_url": reverse("hub_user_settings") + "?tab=profile",
            "max_upload_image_bytes": settings.MAX_UPLOAD_IMAGE_BYTES,
            "photo_upload_hint": (
                "This is your member photo. It shows on your public instructor page and next to "
                "your name in the member directory. Max "
                f"{settings.MAX_UPLOAD_IMAGE_BYTES / (1024 * 1024):.0f} MB."
            ),
        },
    )


def _render_class_preview(
    request: HttpRequest,
    offering: ClassOffering,
    *,
    is_admin: bool = False,
    is_instructor: bool = False,
    can_edit_offering: bool = False,
    edit_url: str | None = None,
    can_share: bool = False,
    is_shared_view: bool = False,
) -> HttpResponse:
    """Render the public class detail page in preview mode (drafts included).

    Shared by the login-gated owner/admin preview, the token-authorized reviewer preview and
    the unlisted share link (#1433). ``is_preview`` makes the public template show its
    "preview" banner and bypass the published-only gating. The page content itself comes
    from :func:`_class_detail_context`, the same builder the public page uses, so the preview
    never drifts from what a member will see.

    Args:
        can_share: show the banner's Access control (only the owner's own, unframed preview).
        is_shared_view: the page was opened through the share link, so it carries no controls
            at all, not even the hero Adjust a logged in category editor would otherwise get.
    """
    context = _class_detail_context(request, offering)
    is_framed = request.GET.get("framed") == "1"
    context.update(
        {
            # ``?framed=1`` drops the hub sidebar and every topbar so the review page's
            # iframe shows the class page itself, not a page nested inside another page.
            # Read here rather than in a context processor: only the preview is framed,
            # and no other surface should be strippable by a query parameter.
            "is_framed": is_framed,
            "can_edit_offering": can_edit_offering,
            "edit_url": edit_url,
            "is_admin": is_admin,
            "is_instructor": is_instructor,
            "is_preview": True,
            # The framed preview sits inside the review page, which has its own controls.
            "can_share": can_share and not is_framed,
            "is_shared_view": is_shared_view,
        }
    )
    if is_shared_view:
        context["can_edit_category"] = False
    return render(request, "classes/public/detail.html", context)


class _PreviewAccess(NamedTuple):
    """What a signed in visitor may do on a class's preview (see :func:`_preview_access`)."""

    is_admin: bool
    is_instructor: bool
    can_edit: bool


def _preview_access(request: HttpRequest, offering: ClassOffering) -> _PreviewAccess | None:
    """Who may preview a class, and so share it (#1433): ``None`` for anyone else.

    The owning instructor, the lead of the category's guild, any actual admin, or a CMS
    Administrator (CLASS_APPROVER holder, whose review page embeds the preview). The preview
    and the share link's Access and Reset posts all ask here, so the three cannot drift.
    """
    from membership.models import AdminCapability, Member as MemberModel

    from hub.view_as import ROLE_ADMIN

    view_as = getattr(request, "view_as", None)
    is_admin = view_as is not None and view_as.has_actual(ROLE_ADMIN)
    assert request.user.is_authenticated  # every caller is @login_required
    user_member = MemberModel.objects.filter(user=request.user).first()
    can_edit = is_admin or (user_member is not None and user_member.can_edit_class(offering))
    is_class_approver = user_member is not None and user_member.has_admin_capability(
        AdminCapability.Capability.CLASS_APPROVER
    )
    if not (can_edit or is_class_approver):
        return None
    return _PreviewAccess(
        is_admin=is_admin,
        is_instructor=user_member is not None and offering.teaches(user_member),
        can_edit=can_edit,
    )


@login_required
@xframe_options_sameorigin
def class_preview(request: HttpRequest, pk: int) -> HttpResponse:
    """Preview the public detail page for any class — including drafts.

    Access: see :func:`_preview_access`. The view renders ``classes/public/detail.html`` but
    skips the ``status=published`` filter so drafts/pending can be reviewed before going
    live. A banner is rendered at the top so it's clear this is a preview, and it carries the
    Access control for the share link (#1433).
    """
    offering = get_object_or_404(
        ClassOffering.objects.select_related("category").prefetch_related("sessions", "gallery_images"),
        pk=pk,
    )
    access = _preview_access(request, offering)
    if access is None:
        return HttpResponseForbidden("You can only preview your own classes.")
    # Instructors and guild leads manage the class from the teaching portal.
    # A CMS Administrator gets no edit link — they review, they don't edit.
    edit_url = _class_page_edit_url(request, offering) if access.can_edit else None
    return _render_class_preview(
        request,
        offering,
        is_admin=access.is_admin,
        is_instructor=access.is_instructor,
        can_edit_offering=True,
        edit_url=edit_url,
        can_share=True,
    )


@login_required
@require_POST
def class_share_access(request: HttpRequest, pk: int) -> HttpResponse:
    """Set a class preview's Access (#1433): ``access=private`` or ``access=link``."""
    offering = get_object_or_404(ClassOffering, pk=pk)
    if _preview_access(request, offering) is None:
        return HttpResponseForbidden("You can only share your own classes.")
    form = ClassShareAccessForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Choose Private or Anyone with the link.")
    offering.set_link_sharing(anyone_with_link=form.anyone_with_link())
    if offering.is_shared_by_link:
        messages.success(request, "Anyone with the link can see this preview now.")
    else:
        messages.success(request, "This preview is private again. The old link no longer works.")
    return redirect("classes:class_preview", pk=offering.pk)


@login_required
@require_POST
def class_share_reset(request: HttpRequest, pk: int) -> HttpResponse:
    """Swap a class preview's share link for a new one (#1433); the old link returns 404."""
    offering = get_object_or_404(ClassOffering, pk=pk)
    if _preview_access(request, offering) is None:
        return HttpResponseForbidden("You can only share your own classes.")
    try:
        offering.reset_share_link()
    except ValueError:
        return HttpResponseBadRequest("This preview is private, so it has no link to reset.")
    messages.success(request, "Link reset. The old link no longer works.")
    return redirect("classes:class_preview", pk=offering.pk)


def class_shared_preview(request: HttpRequest, token: str) -> HttpResponse:
    """The class preview through its unlisted share link (#1433): no login, no controls.

    Drafts included, read only, ``noindex`` like every preview. A made up, reset or
    switched-off token is a 404, and the class number never appears in the link.
    """
    offering = get_object_or_404(
        ClassOffering.objects.select_related("category").prefetch_related("sessions", "gallery_images"),
        share_token=token,
    )
    return _render_class_preview(request, offering, is_shared_view=True)


@xframe_options_sameorigin
def class_review_preview(request: HttpRequest, token: str) -> HttpResponse:
    """Token-authorized student-eye preview of a class under review (no login).

    Lets a guild lead or admin who opened the emailed review link see exactly
    how the public class page will look once published. Read-only — the token
    already proves the visitor is a designated reviewer, so no edit affordances
    are shown. Framed same-origin inside the review page.
    """
    approval = get_object_or_404(ClassApproval, token=token)
    offering = get_object_or_404(
        ClassOffering.objects.select_related("category").prefetch_related("sessions", "gallery_images"),
        pk=approval.class_offering_id,
    )
    return _render_class_preview(request, offering)


class OverviewRange(TypedDict):
    """One selectable lookback window for the overview metrics."""

    key: str
    label: str
    days: int | None


# Lookback windows for the overview's registration-driven metrics. Each key maps
# to a span of days; "all" drops the lower bound so every registration counts.
OVERVIEW_RANGES: list[OverviewRange] = [
    {"key": "3", "label": "Last 3 days", "days": 3},
    {"key": "7", "label": "Last 7 days", "days": 7},
    {"key": "30", "label": "Last 30 days", "days": 30},
    {"key": "90", "label": "Last 90 days", "days": 90},
    {"key": "all", "label": "All time", "days": None},
]
OVERVIEW_DEFAULT_RANGE = "7"


@classes_admin_access_required
def admin_overview(request: HttpRequest) -> HttpResponse:
    """Admin dashboard: the approvals queue, at-a-glance stats with recent registrations,
    classes happening this week, and waitlist pressure.

    The two review queues (waiting on you, with guild leads) render
    as one "Needs Attention" card; the full activity feed is its own Catalog Activity tab.

    The metric panels (stat tiles, recent sign-ups, trend chart) honor a
    ``?range=`` lookback window so the numbers can be scoped; the approvals,
    upcoming-classes, and waitlist panels always reflect current state."""
    now = timezone.now()

    ranges_by_key = {r["key"]: r for r in OVERVIEW_RANGES}
    requested_range = request.GET.get("range", OVERVIEW_DEFAULT_RANGE)
    if requested_range not in ranges_by_key:
        requested_range = OVERVIEW_DEFAULT_RANGE
    selected_range = ranges_by_key[requested_range]
    range_days = selected_range["days"]
    range_start = now - timedelta(days=range_days) if range_days is not None else None

    registrations = Registration.objects.all()
    if range_start is not None:
        registrations = registrations.filter(registered_at__gte=range_start)

    # The admin's queue: what waits on an admin (PENDING with no open guild-lead gate,
    # including a PENDING class with zero rows) and what is still with a guild lead.
    waiting_on_you = list(
        ClassOffering.objects.awaiting_admin()
        .select_related("category")
        # The Instructor line names every listed instructor (#686); prefetched, so no query per class.
        .prefetch_related("instructor_rows")
        .order_by("created_at")
    )
    with_guild_leads = _with_guild_leads_queue(now)
    _mark_overdue(waiting_on_you, with_guild_leads, now)

    week_end = now + timedelta(days=7)
    upcoming_classes = (
        ClassOffering.objects.filter(  # type: ignore[misc]  # django-stubs can't see annotate() aliases
            status=ClassOffering.Status.PUBLISHED,
            sessions__starts_at__gte=now,
            sessions__starts_at__lt=week_end,
        )
        .annotate(
            next_session_at=Min(
                "sessions__starts_at",
                filter=Q(sessions__starts_at__gte=now, sessions__starts_at__lt=week_end),
            )
        )
        .distinct()
        .order_by("next_session_at")
    )

    waitlist_classes = (
        ClassOffering.objects.annotate(  # type: ignore[misc]  # django-stubs can't see annotate() aliases
            waiting=Count(
                "registrations",
                filter=Q(registrations__status=Registration.Status.WAITLISTED),
            )
        )
        .filter(waiting__gt=0)
        .order_by("-waiting")
    )

    recent_registrations = (
        registrations.select_related("class_offering").prefetch_related("refunds").order_by("-registered_at")[:8]
    )

    # Daily registration series across the window, bounded so long ranges stay legible.
    chart_days = min(range_days or 30, 90)
    chart_start = (now - timedelta(days=chart_days - 1)).date()
    counts = {
        row["day"]: row["c"]
        for row in Registration.objects.filter(registered_at__date__gte=chart_start)
        .annotate(day=TruncDate("registered_at"))
        .values("day")
        .annotate(c=Count("pk"))
    }
    reg_by_day = [
        {"date": chart_start + timedelta(days=i), "count": counts.get(chart_start + timedelta(days=i), 0)}
        for i in range(chart_days)
    ]

    confirmed = registrations.filter(status=Registration.Status.CONFIRMED)
    stats = {
        "awaiting_you": len(waiting_on_you),
        "with_leads": len(with_guild_leads),
        "pending": len(waiting_on_you) + len(with_guild_leads),
        # The merged "Needs Attention" card's own count: both of its queues together.
        "needs_attention": len(waiting_on_you) + len(with_guild_leads),
        "new_regs": registrations.count(),
        "active_registrations": confirmed.count(),
        # Net of refunds (#1450): a refunded signup restored with no charge is confirmed again.
        "collected": confirmed.net_paid_cents_total(),
    }

    return render(
        request,
        "classes/admin/overview.html",
        {
            "active_tab": "overview",
            "waiting_on_you": waiting_on_you,
            "with_guild_leads": with_guild_leads,
            "upcoming_classes": upcoming_classes,
            "waitlist_classes": waitlist_classes,
            "recent_registrations": recent_registrations,
            "reg_by_day": reg_by_day,
            "reg_by_day_max": max((d["count"] for d in reg_by_day), default=0),
            "stats": stats,
            "range_options": OVERVIEW_RANGES,
            "selected_range": selected_range,
        },
    )


def _mark_overdue(waiting_on_you: list[ClassOffering], with_guild_leads: list[Any], now: Any) -> None:
    """Stamp the overdue marker on both admin queue groups and sort overdue rows first (#817).

    Each row gets ``overdue`` (a :class:`classes.overdue.OverdueReview` or ``None``) from the one
    list the Discord alert and Home read, so the three never disagree. "Waiting on You" also
    gets ``waiting_since``: its open admin gate's age, not the class's, falling back to the
    class's creation for a pending class with no row yet.
    """
    from classes.overdue import overdue_reviews, waiting_since

    overdue = {row.offering.pk: row for row in overdue_reviews(now)}
    open_admin = {
        gate.class_offering_id: waiting_since(gate)
        for gate in ClassApproval.objects.filter(
            class_offering__in=waiting_on_you, role=ClassApproval.Role.ADMIN, decision=""
        ).prefetch_related("class_offering__approvals")
    }
    for offering in waiting_on_you:
        offering.overdue = overdue.get(offering.pk)  # type: ignore[attr-defined]
        offering.waiting_since = open_admin.get(offering.pk, offering.created_at)  # type: ignore[attr-defined]
    waiting_on_you.sort(key=lambda offering: offering.overdue is None)  # type: ignore[attr-defined]
    for item in with_guild_leads:
        item["overdue"] = overdue.get(item["offering"].pk)
    with_guild_leads.sort(key=lambda item: item["overdue"] is None)


class _GuildLeadQueueRow(TypedDict):
    """One "With Guild Leads" row on the admin overview."""

    offering: ClassOffering
    row: ClassApproval
    lead: Any
    days_waiting: int
    leadless: bool
    overdue: NotRequired[Any]


def _with_guild_leads_queue(now: Any) -> list[_GuildLeadQueueRow]:
    """Every PENDING class whose guild-lead gate is open, with who holds it and for how long.

    ``leadless`` marks a class whose guild lead and Class Reviewers have all gone, cannot be reached, or
    only teach it (nobody to remind), so the row offers "Review it yourself" instead of Remind lead. It
    asks the same question Remind lead does (:func:`classes.emails.class_has_reachable_reviewer`).
    """
    from classes.emails import class_has_reachable_reviewer

    offerings = (
        ClassOffering.objects.awaiting_guild_lead_any()
        .select_related("category__guild__guild_lead")
        .prefetch_related("approvals")
        .order_by("created_at")
    )
    queue: list[_GuildLeadQueueRow] = []
    for offering in offerings:
        gate = next(
            (a for a in offering.approvals.all() if a.role == ClassApproval.Role.GUILD_LEAD and not a.decision),
            None,
        )
        if gate is None:
            continue
        guild = offering.category.guild
        queue.append(
            {
                "offering": offering,
                "row": gate,
                "lead": guild.guild_lead if guild is not None else None,
                "days_waiting": max(0, (now - gate.created_at).days),
                "leadless": not class_has_reachable_reviewer(offering),
            }
        )
    return queue


# The Manage Classes headers (templates/classes/admin/classes_list.html); any other ``sort``
# falls back to newest created first.
ADMIN_CLASSES_SORTABLE = frozenset(
    {
        "title",
        "instructor_name",
        "category__name",
        "first_session",
        "lifecycle_order",
        "registration_count",
    }
)


def _admin_class_rows(qs: Any, group_filter: str, q: str, search_fields: list[str]) -> tuple[Any, dict[str, int]]:
    """Manage Classes' rows and each listed group's run count.

    One row per class, chosen by :func:`classes.grouping.admin_group_rows` among the runs
    that pass the filters and the search; or, when ``group_filter`` names a grouping key,
    every run of that one class and no counts.
    """
    if group_filter:
        return qs.filter(grouping_key=group_filter), {}
    # The search joins the instructors rows, so a two instructor class would otherwise come back
    # once per instructor and be counted twice in its group (#686).
    shown_pks, group_sizes = admin_group_rows(table_search(qs, q, search_fields).distinct(), timezone.now())
    return qs.filter(pk__in=shown_pks), group_sizes


def _admin_class_count(offerings: Any, now: datetime) -> int:
    """How many Manage Classes rows ``offerings`` makes: one per class, as the list shows them."""
    return len(admin_group_rows(offerings, now)[0])


@classes_review_access_required
def admin_classes(request: HttpRequest) -> HttpResponse:
    facet = resolve_facet(ADMIN_FACETS, request.GET.get("status", "").strip())
    status_filter = facet.key
    instructor_filter = request.GET.get("instructor", "").strip()
    # ``group`` lists every run of one class (the row's "N dates" link) instead of one row per class.
    group_filter = request.GET.get("group", "").strip()

    base = (
        ClassOffering.objects.select_related("category__guild")
        .with_lifecycle_inputs()
        # The badge note reads the latest bouncing row, and the Instructor cell every listed name
        # (#686); prefetching keeps both off the per-row path.
        .prefetch_related("approvals", "instructor_rows")
        .annotate(
            # Seat-holders only, matching the capacity this renders against (see teach_dashboard).
            # A subquery, so the sessions join below doesn't inflate the registration tally.
            registration_count=_seats_taken_per_class(),
            first_session=Min("sessions__starts_at"),
            # The bookable() contract's name for the same fact, so minimum_signups_at_stake costs no query per row.
            first_session_at=Min("sessions__starts_at"),
            last_session=Max("sessions__starts_at"),
            # The name the Instructor cell starts with: the first listed instructor's (#780), as
            # Member.staff_label leads with the preferred name, else the legal name, so sorting that
            # column matches what the reader sees. NULL for instructorless classes.
            instructor_name=Subquery(
                ClassInstructor.objects.filter(class_offering=OuterRef("pk"))
                .order_by("added_at", "pk")
                .annotate(name=Coalesce(NullIf("member__preferred_name", Value("")), "member__full_legal_name"))
                .values("name")[:1]
            ),
        )
    )
    qs = facet.apply(base)  # type: ignore[arg-type]  # annotated queryset keeps its aliases
    if instructor_filter:
        # Every class this member is listed on (#686), not only the ones they are paid for.
        qs = qs.filter(instructors=instructor_filter)  # type: ignore[misc]  # Django coerces the str PK at query time

    # "My Classes": classes I teach or authored. Always available; "me" is the real
    # logged-in user's member even under a view-as preview. A bogus mine value is
    # off (matching how the sibling filters ignore junk). The memberless guard is
    # load-bearing: hosted_by(None) would match every NULL-instructor/NULL-author class.
    mine_active = request.GET.get("mine", "") == "1"
    own_member = getattr(request.user, "member", None)
    if mine_active:
        # hosted_by / none() return the base queryset type; qs carries annotate() aliases.
        qs = qs.hosted_by(own_member) if own_member is not None else qs.none()  # type: ignore[assignment]

    # mine_count is global — all statuses, ignoring q and the Instructor dropdown —
    # to match how the facet-chip counts ignore the search box and each other. Both count
    # classes, as the list shows them, not each run of a class.
    now = timezone.now()
    mine_count = _admin_class_count(base.hosted_by(own_member), now) if own_member is not None else 0

    # Every view-computed URL starts from a normalized copy of the GET params: a
    # bogus mine value (anything but "1") is stripped, not echoed, so cruft never
    # rides along on subsequent links.
    normalized = request.GET.copy()
    if normalized.get("mine", "") != "1":
        normalized.pop("mine", None)

    def _url_without(*drop: str, **add: str) -> str:
        params = normalized.copy()
        for key in ("page", *drop):
            params.pop(key, None)
        for key, value in add.items():
            params[key] = value
        return params.urlencode()

    mine_toggle_url = _url_without("mine") if mine_active else _url_without(mine="1")
    # Lifecycle facet chips (All, Needs review, With guild lead, ...), each counted
    # against the unsearched base so the numbers ignore the search box and each other.
    status_filters = [
        (row.url, row.label, row.count, row.is_selected)
        for row in facet_rows(
            ADMIN_FACETS,
            base,  # type: ignore[arg-type]  # annotated queryset keeps its aliases
            facet,
            lambda key: "?" + _url_without("status", **({"status": key} if key else {})),
            count=lambda offerings: _admin_class_count(offerings, now),
        )
    ]
    search_clear_url = _url_without("q")
    _search_preserved = normalized.copy()
    for key in ("q", "page"):
        _search_preserved.pop(key, None)
    search_preserved_fields = list(_search_preserved.items())
    mine_clear_url = _url_without("mine")
    instructor_clear_url = _url_without("instructor")

    # Runs of one class (same title and category) share a row, picked only after every filter
    # and the search have applied, so no run is ever hidden behind one the filters exclude.
    # Any listed instructor's name matches (#686); _admin_class_rows makes the joined rows distinct.
    search_fields = ["title", "instructors__full_legal_name", "instructors__preferred_name", "category__name"]
    qs, group_sizes = _admin_class_rows(qs, group_filter, request.GET.get("q", "").strip(), search_fields)

    from membership.models import Member as MemberModel

    instructors = MemberModel.objects.filter(instructor_slug__gt="").order_by("full_legal_name")
    table = prepare_table(
        request,
        qs,
        search_fields=search_fields,
        default_sort="created_at",
        default_dir="desc",
        sortable=ADMIN_CLASSES_SORTABLE,
    )
    for row in table["page"]:
        if row.grouping_key in group_sizes:
            row.group_size = group_sizes[row.grouping_key]
            row.group_url = "?" + _url_without(group=row.grouping_key)
    from membership.models import AdminCapability

    return render(
        request,
        "classes/admin/classes_list.html",
        {
            "active_tab": "classes",
            "status_filters": status_filters,
            "selected_status": status_filter,
            "instructors": instructors,
            "selected_instructor": instructor_filter,
            "mine_active": mine_active,
            "mine_count": mine_count,
            "mine_toggle_url": mine_toggle_url,
            "mine_clear_url": mine_clear_url,
            "instructor_clear_url": instructor_clear_url,
            "search_preserved_fields": search_preserved_fields,
            "search_clear_url": search_clear_url,
            "selected_group": group_filter,
            "group_clear_url": _url_without("group"),
            **table,
            **page_setups(request, AdminCapability.Capability.CLASS_APPROVER),
        },
    )


def _create_form_readiness(form: ClassOfferingForm, session_formset: Any, gallery_files: list[Any]) -> list[Any]:
    """The readiness checklist for a not-yet-saved admin create, read from the validated forms."""
    data = form.cleaned_data
    now = timezone.now()
    has_future_session = any(
        session.cleaned_data.get("starts_at") is not None
        and session.cleaned_data["starts_at"] >= now
        and not session.cleaned_data.get("DELETE")
        for session in session_formset.forms
        if getattr(session, "cleaned_data", None)
    )
    return readiness_items(
        has_hero=bool(data.get("image")),
        has_gallery=bool(gallery_files),
        description=data.get("description") or "",
        scheduling_model=data["scheduling_model"],
        # Cleared by the form on a Fixed class, so the rule reads only what a flexible class keeps.
        flexible_window_ended=flexible_window_has_ended(data["flexible_ends_on"]),
        has_future_session=has_future_session,
        capacity=data.get("capacity") or 0,
    )


def _discard_half_created_offering(offering: ClassOffering) -> None:
    """Roll back a create whose gallery was refused or that could not publish: files, activity rows, then the row.

    ``ClassOffering.delete`` alone would leave the hero and gallery objects in storage and
    the ``class_created`` activity rows dangling (their FK is SET_NULL). Files are removed
    only when no other row shares the same storage key (images are content-addressed).
    """
    from core.files import delete_if_unreferenced
    from core.models import SiteActivity

    for gallery_image in list(offering.gallery_images.all()):
        name = gallery_image.image.name
        gallery_image.delete()
        delete_if_unreferenced(ClassImage, "image", name)
    hero_name = offering.image.name if offering.image else ""
    # A create that arrived with a crop box already cut its copy (ClassOffering.save).
    copy_name = offering.hero_cropped.name or ""
    SiteActivity.objects.filter(
        target_ct=ContentType.objects.get_for_model(ClassOffering), target_id=offering.pk
    ).delete()
    CmsActivity.objects.filter(class_offering=offering).delete()
    offering.delete()
    delete_if_unreferenced(ClassOffering, "image", hero_name)
    delete_if_unreferenced(ClassOffering, "hero_cropped", copy_name)


@classes_admin_access_required
def admin_class_create(request: HttpRequest) -> HttpResponse:
    """The admin composer, create mode.

    ``action=publish`` is the direct publish path: readiness is checked from the validated
    form BEFORE anything is written, so an unready class is refused without a hero file,
    gallery files, or activity rows ever landing. Every other POST keeps the class as a
    draft (the composer's Save Draft). A readiness gap is not a form error: the form
    validated, so the composer re-renders on the first step owing an item with the Still
    Missing checklist, never a non field error on step 1. Only the gallery (its cap, or a
    file that is not an image, both checked inside ``add_gallery_images``) can still refuse
    after the save; that path rolls everything back.
    """
    form = ClassOfferingForm(request.POST or None, request.FILES or None)
    session_formset = ClassSessionFormSet(request.POST or None, prefix="sessions")
    preflight: list[ReadinessItem] = []
    if request.method == "POST" and accepts_new_class(form, session_formset, cast("User", request.user)):
        gallery_files = request.FILES.getlist("gallery_images")
        publish_now = request.POST.get("action") == "publish"
        preflight = _create_form_readiness(form, session_formset, gallery_files) if publish_now else []
        if all(item.ok for item in preflight) and (
            not publish_now or form.accepts_room(session_formset, going_live=True)
        ):
            offering = save_new_class(form, session_formset)
            try:
                offering.add_gallery_images(gallery_files)
                if publish_now:
                    offering.publish(cast("User", request.user))  # the admin decorator guarantees a logged-in user
            except ValidationError as exc:
                _discard_half_created_offering(offering)
                form.add_error(None, exc.messages[0])
            else:
                _mark_composer_saved(request, offering)
                messages.success(request, f"{offering.title} is published." if publish_now else "Draft saved.")
                return _composer_redirect("classes:teach_class_edit", offering.pk, request)

    context: dict[str, Any] = {
        "active_tab": "classes",
        "form": form,
        "sessions_json": _sessions_json(request, session_formset, None),
        "initial_forms": session_formset.initial_form_count(),
        "mode": "create",
        **_composer_context(
            request, form=form, formsets={"sessions": session_formset, "faq": None}, offering=None, is_admin=True
        ),
    }
    if not all(item.ok for item in preflight):
        context.update(_missing_context(preflight, "publish"), initial_phase=first_unready_step(preflight))
    return render(request, "classes/admin/class_form.html", context)


def class_permalink(request: HttpRequest, pk: int) -> HttpResponse:
    """Stable, slug-independent permalink → the class's current public page.

    Class QR codes encode this (not the slug URL directly), so a printed QR keeps working. Since
    #1260 the target is the class's permanent address, or its Class Type's once Retired, so the
    redirect is permanent (301).
    """
    offering = get_object_or_404(ClassOffering.objects.select_related("category", "class_record"), pk=pk)
    # A Discount QR's ?discount_code= rides through to the class page, which hands it to Register (#1452).
    query = request.META.get("QUERY_STRING", "")
    return _state_redirect(offering.public_path + (f"?{query}" if query else ""))


#: What a code-carrying download, the flyer or the Discount QR answers for a code that is not this class's (#1452).
DISCOUNT_QR_REFUSED = "That code does not work on this class."


def _marketing_gate(
    request: HttpRequest, offering: ClassOffering
) -> tuple[DiscountCode | None, HttpResponseForbidden | None]:
    """The marketing downloads' gates, in order, and the Discount QR code they carry (#1452).

    ``can_edit_class``, then the publish lock (``can_print_class_marketing``), then ``?code=``:
    a blank one is the plain version, and one that is not on
    :meth:`ClassOffering.share_discount_codes` is refused. Returns ``(code, refusal)``, and a
    caller answers the refusal when there is one.
    """
    from membership.permissions import can_edit_class, can_print_class_marketing

    if not can_edit_class(request, offering):
        return None, HttpResponseForbidden("You don't have access to this class.")
    if not can_print_class_marketing(request, offering):
        return None, HttpResponseForbidden(offering.marketing_locked_reason)
    raw = request.GET["code"].strip() if "code" in request.GET else ""
    if not raw:
        return None, None
    code = offering.share_discount_codes().filter(code=raw.upper()).first()
    if code is None:
        return None, HttpResponseForbidden(DISCOUNT_QR_REFUSED)
    return code, None


def class_qr_download(request: HttpRequest, pk: int, fmt: str) -> HttpResponse:
    """Download a class's public-page QR as SVG (default) or PNG.

    Editor-gated via the shared ``can_edit_class`` check, so it works from either
    portal — an admin, the category guild's lead/staff, or the class's own instructor.
    Locked until the class is published (``can_print_class_marketing``): the QR is a
    marketing artifact, and it locks and unlocks together with the flyer. ``?code=`` makes
    it the Discount QR (#1452), named for the code; see :func:`_marketing_gate`.
    """
    from membership.qr import qr_png_bytes, qr_svg

    offering = get_object_or_404(ClassOffering, pk=pk)
    code, refusal = _marketing_gate(request, offering)
    if refusal is not None:
        return refusal
    if fmt not in ("svg", "png"):
        raise Http404
    url = offering.share_link(code)
    stem = offering.slug if code is None else f"{offering.slug}-{code.code}"
    if fmt == "svg":
        resp = HttpResponse(qr_svg(url), content_type="image/svg+xml")
    else:
        resp = HttpResponse(qr_png_bytes(url), content_type="image/png")
    resp["Content-Disposition"] = f'attachment; filename="{stem}-qr.{fmt}"'
    return resp


def class_qr_discount(request: HttpRequest, pk: int) -> HttpResponse:
    """The Share & Print card again, switched to the picked ``?code=`` (#1452), for the picker's swap.

    No code is the plain card ("No discount"). The same gates as the downloads; see
    :func:`_marketing_gate`.
    """
    offering = get_object_or_404(ClassOffering, pk=pk)
    code, refusal = _marketing_gate(request, offering)
    if refusal is not None:
        return refusal
    return render(
        request,
        "classes/_components/class_qr_share.html",
        {"offering": offering, "can_print_marketing": True, "qr_code": code},
    )


def class_instagram_download(request: HttpRequest, pk: int, fmt: str) -> HttpResponse:
    """Download a class as an Instagram story (1080x1920) or post (1080x1350) PNG (#1254).

    The same gates as the flyer and the QR (:func:`_marketing_gate`); ``?code=`` draws the
    Discount QR version (#1452). Drawn on request from the class as it is now; nothing stored.
    """
    from classes.instagram import InstagramFormat, filename, render_png

    if fmt not in InstagramFormat.values:
        raise Http404
    offering = get_object_or_404(ClassOffering.objects.select_related("category"), pk=pk)
    code, refusal = _marketing_gate(request, offering)
    if refusal is not None:
        return refusal
    frame = InstagramFormat(fmt)
    resp = HttpResponse(render_png(offering, frame, code=code), content_type="image/png")
    resp["Content-Disposition"] = f'attachment; filename="{filename(offering, frame, code=code)}"'
    return resp


def class_flyer(request: HttpRequest, pk: int) -> HttpResponse:
    """Print-optimized one-page flyer for a class (instructor/admin → Print → Save as PDF).

    Editor-gated via the shared ``can_edit_class`` check, so it works from either
    portal — an admin, the category guild's lead/staff, or the class's own instructor.
    Locked until the class is published (``can_print_class_marketing``), because the URL
    is guessable and a printed flyer for a class still in review would advertise
    something that can still change or be refused. The refusal says so. ``?code=`` prints
    the Discount QR version (#1452): the code, what it takes off, and a QR that applies it.
    """
    from membership.qr import qr_svg

    offering = get_object_or_404(ClassOffering, pk=pk)
    code, refusal = _marketing_gate(request, offering)
    if refusal is not None:
        return refusal
    qr_url = offering.share_link(code)
    return render(
        request,
        "classes/class_flyer.html",
        {"offering": offering, "qr_svg": qr_svg(qr_url), "qr_url": qr_url, "code": code},
    )


def _split_save_message(run_count: int) -> str:
    """The admin composer's saved message, naming the runs a split just made (#823)."""
    if run_count == 0:
        return "Class updated."
    if run_count == 1:
        return "Class updated. Its later date is now its own run of this class, listed under other dates."
    return f"Class updated. Its {run_count} later dates are now their own runs of this class, listed under other dates."


def _admin_composer(request: HttpRequest, pk: int) -> HttpResponse:
    """The composer as an admin sees it: every fact editable, and Publish on the last step.

    ``action=publish`` saves and then publishes a draft straight from the composer (the
    admin's Review step action); an unready class stays a draft and lands on the first step
    still owing an item, with the reason shown. Every other POST saves and returns to the
    composer when it said which step it was on, else to the class page, which is where the
    old single page form always landed.
    """
    offering = get_object_or_404(ClassOffering.objects.prefetch_related("gallery_images", "sessions"), pk=pk)
    form = ClassOfferingForm(request.POST or None, request.FILES or None, instance=offering)
    session_formset = ClassSessionFormSet(request.POST or None, instance=offering, prefix="sessions")
    faq_formset = build_class_faq_formset(request.POST or None, offering)
    # A live class's dates as its registrants read them before this save (#1740), so an admin's
    # date change is announced and opens the refund exactly like an instructor's.
    dates_before = offering.date_lines if request.method == "POST" else []
    user = cast("User", request.user)
    if request.method == "POST" and accepts_class_edit(form, session_formset, faq_formset, user):
        try:
            runs = save_class_edit(form, session_formset, faq_formset, actor=user, dates_before=dates_before)
        except RoomTakenError as exc:
            form.refuse_taken_room(exc.check)
            return _render_admin_composer(request, offering, form, session_formset, faq_formset)
        _mark_composer_saved(request, offering)
        _warn_shared_room(request, form)
        if request.POST.get("action") == "publish":
            try:
                lifecycle_actions.publish_draft(offering, user)
            except ClassNotReadyError as exc:
                messages.error(request, exc.messages[0])
                return _unready_redirect("classes:teach_class_edit", offering, exc.items)
            except RoomTakenError as exc:
                return _taken_redirect(request, offering, exc)
            except LifecycleRefused as exc:
                messages.error(request, str(exc))
                return _composer_redirect("classes:teach_class_edit", offering.pk, request)
            messages.success(request, f"{offering.title} is published.")
            return redirect("classes:teach_class_detail", pk=offering.pk)
        messages.success(request, _split_save_message(len(runs)))
        if request.POST.get("step"):
            return _composer_redirect("classes:teach_class_edit", offering.pk, request)
        return redirect("classes:teach_class_detail", pk=offering.pk)
    return _render_admin_composer(request, offering, form, session_formset, faq_formset)


def _render_admin_composer(
    request: HttpRequest, offering: ClassOffering, form: ClassOfferingForm, session_formset: Any, faq_formset: Any
) -> HttpResponse:
    """The admin composer's page on a saved class, unbound or after a refused save."""
    shown = _saved_row(form, offering)
    return render(
        request,
        "classes/class_form.html",
        {
            "active_tab": "classes",
            "screen_shell": ADMIN_SHELL,
            "form": form,
            "sessions_json": _sessions_json(request, session_formset, shown),
            "initial_forms": session_formset.initial_form_count(),
            "mode": "edit",
            "faq_formset": faq_formset,
            **_composer_context(
                request,
                form=form,
                formsets={"sessions": session_formset, "faq": faq_formset},
                offering=shown,
                is_admin=True,
            ),
            # The hero and gallery components read their post targets from context with no
            # fallback, so the admin path has to supply them too now that both composers post
            # to the one merged set of image routes.
            **_teach_gallery_context(offering),
        },
    )


def _class_workspace_counts(offering: ClassOffering) -> dict[str, int]:
    """Sub-tab badge counts shared by every per-class Workspace tab.

    ``seat_taken_count`` is the people holding a seat: confirmed, plus the ones part-way
    through paying. It used to be called ``confirmed_registration_count``, which named
    only half of what it counted, off a fourth hand-written copy of the status list. It
    reads the one constant now, so the badge, the ``N/capacity`` header, the class lists
    and ``spots_remaining`` all count the same people.
    """
    taken = offering.seats_taken
    return {
        "seat_taken_count": taken,
        # The Registrations tab counts its rows; with price options one row can take several spots (#1842).
        "seat_holder_count": offering.seat_holder_count if offering.has_price_options else taken,
        "waitlist_count": offering.waitlisted_count,
    }


def _class_screen_offering(pk: int) -> ClassOffering:
    """The Overview's own queryset: the joins and the count that page reads, in one query.

    Without it the sessions table is a query per row and the instructor, guild and capacity
    lines are three more. The screen's other tabs fetch what they need for themselves.
    """
    return get_object_or_404(
        # Seat-holders only, like the two class lists.
        ClassOffering.objects.select_related("category__guild")
        .prefetch_related("sessions", "price_options")
        .annotate(
            registration_count=_seats_taken_per_class(),
            # Answers minimum_signups_at_stake for the header and the Capacity row with no query of its own.
            first_session_at=Subquery(
                ClassSession.objects.filter(class_offering=OuterRef("pk")).order_by("starts_at").values("starts_at")[:1]
            ),
        ),
        pk=pk,
    )


@class_screen_required
@require_POST
def admin_class_restore(request: HttpRequest, pk: int) -> HttpResponse:
    """Restore an archived class to a draft. It needs review again before it goes live."""
    offering = _administered_class(request)
    try:
        offering.restore()
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("classes:teach_class_detail", pk=offering.pk)
    messages.success(request, f"{offering.title} restored to draft. It needs review again before it goes live.")
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
@require_POST
def admin_class_unpublish(request: HttpRequest, pk: int) -> HttpResponse:
    """Take a live class back to draft. Quiet: registrations stand and nobody is emailed."""
    offering = _administered_class(request)
    try:
        offering.unpublish(actor=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("classes:teach_class_detail", pk=offering.pk)
    messages.success(
        request,
        f"{offering.title} is back to draft and out of the catalog. "
        "Nobody was emailed. It needs review again before it goes live.",
    )
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
@require_POST
def admin_class_remind_lead(request: HttpRequest, pk: int) -> HttpResponse:
    """Remind lead (HTMX): queue the open guild-lead gate for the reviewers' 8 AM email, once per day.

    An admin or the class's own instructor (#816, :func:`_may_remind_or_duplicate`); the
    reminder reaches the same people and dedupes the same way whoever clicks.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not _may_remind_or_duplicate(access):
        raise Http404("This class action is not this viewer's to take.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    response = HttpResponse(status=204)
    gate = offering.approvals.filter(role=ClassApproval.Role.GUILD_LEAD, decision="").order_by("-created_at").first()
    if gate is None or offering.status != ClassOffering.Status.PENDING:
        trigger_toast(response, "This class is not waiting on a guild lead.", "error")
        return response
    from membership.models import join_names

    result = send_guild_lead_review_reminder(gate, reminded_by=request.user)  # type: ignore[arg-type]
    if result is None and access.can_administer:
        trigger_toast(response, "This guild has no lead. Review it yourself.", "error")
    elif result is None:
        # The guild has nobody reachable to remind; an admin takes it from here.
        trigger_toast(response, "This guild has nobody to remind. An admin will review your class.", "error")
    elif result.delivered:
        trigger_toast(
            response,
            f"Reminder sent to {join_names(reminded_names(result))}. They will see it in their 8 AM email.",
        )
    else:
        trigger_toast(response, "Already reminded today.", "info")
    return response


@class_screen_required
def admin_class_approve(request: HttpRequest, pk: int) -> HttpResponse:
    """Quick-approve from the class screen.

    Records an admin-role decision via ClassApproval. Admin approval is final:
    the offering publishes immediately, closing any still-open guild-lead gate.
    For request-changes / decline with notes, use the dedicated review page
    at /classes/admin/<pk>/review/.

    ``can_approve`` is the gate, so it admits a ``CLASS_APPROVER`` reviewer as well as an
    admin — approving is the reviewer's whole contract — and refuses a guild lead who does
    not hold that grant. A lead or an instructor who *does* hold it keeps it here (ruling
    25): the grant is the publish-level approval, and holding it does not stop being true
    on a class of their own.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_approve:
        raise Http404("This class is not this viewer's to approve.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    if request.method == "POST":
        try:
            lifecycle_actions.approve(offering, cast("User", request.user))
        except LifecycleRefused as exc:
            messages.error(request, str(exc))
            return redirect("classes:teach_class_detail", pk=offering.pk)
        except ValidationError as exc:
            # An unready class (no dates, no photos, ...) never publishes; say why.
            messages.error(request, exc.messages[0])
            return redirect("classes:teach_class_detail", pk=offering.pk)
        messages.success(request, f"{offering.title} is published.")
    return redirect("classes:teach_class_detail", pk=offering.pk)


_ACTIVITY_GROUPS = {
    "classes": [
        CmsActivity.Kind.CLASS_CREATED,
        CmsActivity.Kind.CLASS_SUBMITTED,
        CmsActivity.Kind.CLASS_APPROVED,
        CmsActivity.Kind.CLASS_CHANGES_REQUESTED,
        CmsActivity.Kind.CLASS_DENIED,
        CmsActivity.Kind.CLASS_PUBLISHED,
        CmsActivity.Kind.CLASS_ARCHIVED,
    ],
    "registrations": [
        CmsActivity.Kind.REGISTRATION_CREATED,
        CmsActivity.Kind.REGISTRATION_CONFIRMED,
        CmsActivity.Kind.REGISTRATION_MARKED_PAID,
        CmsActivity.Kind.PAYMENT_LINK_SENT,
        CmsActivity.Kind.DUPLICATE_PAYMENT,
        CmsActivity.Kind.REGISTRATION_CANCELLED,
        CmsActivity.Kind.REGISTRATION_REFUNDED,
        CmsActivity.Kind.REGISTRATION_RESTORED,
        CmsActivity.Kind.REGISTRATION_COMPLETED,
        CmsActivity.Kind.REGISTRATION_COMPLETION_UNDONE,
    ],
    "waitlist": [
        CmsActivity.Kind.WAITLIST_JOINED,
        CmsActivity.Kind.WAITLIST_NOTIFIED,
        CmsActivity.Kind.WAITLIST_LEFT,
        CmsActivity.Kind.WAITLIST_PROMOTED,
    ],
    "discount_codes": [
        CmsActivity.Kind.DISCOUNT_CODE_CREATED,
        CmsActivity.Kind.DISCOUNT_CODE_REDEEMED,
    ],
}


@classes_admin_access_required
def admin_activity(request: HttpRequest) -> HttpResponse:
    """Chronological feed of every CMS event for admins.

    Filters: group (classes/registrations/waitlist/discount_codes/all) and
    a free-text search across class title, actor name, and registration
    email. Pagination is 50 rows; older rows fall off the bottom.
    """
    from django.core.paginator import Paginator
    from django.http import QueryDict

    qs = CmsActivity.objects.select_related(
        "class_offering",
        "registration",
        "actor",
    )

    selected_group = request.GET.get("group", "all").strip() or "all"
    if selected_group in _ACTIVITY_GROUPS:
        qs = qs.filter(kind__in=_ACTIVITY_GROUPS[selected_group])

    search = (request.GET.get("q") or "").strip()
    if search:
        qs = qs.filter(
            Q(class_offering__title__icontains=search)
            | Q(actor__email__icontains=search)
            | Q(actor__first_name__icontains=search)
            | Q(actor__last_name__icontains=search)
            | Q(registration__email__icontains=search)
            | Q(registration__first_name__icontains=search)
            | Q(registration__last_name__icontains=search)
        )

    # "When" is the only sortable column; default to Most Recent (newest-first).
    sort_dir = "asc" if request.GET.get("dir") == "asc" else "desc"
    order_prefix = "" if sort_dir == "asc" else "-"
    qs = qs.order_by(f"{order_prefix}created_at")

    base_params = QueryDict(mutable=True)
    if selected_group != "all":
        base_params["group"] = selected_group
    if search:
        base_params["q"] = search

    paginator = Paginator(qs, 50)
    page = paginator.get_page(request.GET.get("page") or 1)

    return render(
        request,
        "classes/admin/activity.html",
        {
            "active_tab": "activity",
            "events": page.object_list,
            "page_obj": page,
            "paginator": paginator,
            "selected_group": selected_group,
            "search": search,
            "current_sort": "created_at",
            "current_dir": sort_dir,
            "base_params": base_params.urlencode(),
            "groups": [
                ("all", "All"),
                ("classes", "Classes"),
                ("registrations", "Registrations"),
                ("waitlist", "Waitlist"),
                ("discount_codes", "Discount codes"),
            ],
        },
    )


@class_screen_required
def admin_class_review(request: HttpRequest, pk: int) -> HttpResponse:
    """Full reviewer page for admins and CMS Administrators. Mirrors the tokenized public review page."""
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not access.can_approve:
        raise Http404("This class is not this viewer's to review.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    return _class_review_view(
        request,
        offering=offering,
        role=ClassApproval.Role.ADMIN,
        token=None,
    )


def class_review(request: HttpRequest, token: str) -> HttpResponse:
    """Tokenized reviewer page — no hub login required.

    Token is single-use per decision; reopening after a decision shows the
    current state. The token identifies the ClassApproval row and therefore
    which role's gate the visitor satisfies.
    """
    approval = ClassApproval.objects.filter(token=token).select_related("class_offering").first()
    if approval is None:
        # A withdraw or resubmit deletes the cycle's rows, so an emailed link can outlive
        # its token. Render the same "not awaiting review" state, naming nothing about
        # the class (the token is the only credential and it no longer resolves).
        return render(request, "classes/admin/class_review_unknown.html", {"active_tab": "classes"})
    return _class_review_view(
        request,
        offering=approval.class_offering,
        role=approval.role,
        token=token,
        approval=approval,
    )


def _record_review_decision(
    request: HttpRequest,
    offering: ClassOffering,
    *,
    role: str,
    approval: ClassApproval | None,
    form: ClassReviewDecisionForm,
) -> tuple[int, str] | None:
    """Record the review form's decision; the message to redirect with, or None to show the form's error.

    A decision that lost the race to another reviewer records nothing and sends no email
    (:meth:`ClassOffering.record_review_decision`).
    """
    try:
        decided = offering.record_review_decision(
            form.cleaned_data["decision"],
            role=role,
            approval=approval,
            user=request.user if request.user.is_authenticated else None,
            notes=form.cleaned_data["notes"],
        )
    except ValidationError as exc:
        # An unready class, or a lead gate that no longer speaks for this class: a form error.
        form.add_error(None, exc.messages[0])
        return None
    if decided is None:
        return messages.INFO, "Another reviewer already decided this class."
    decided.refresh_from_db()
    offering.refresh_from_db()
    send_class_review_decision(offering, decided)
    return messages.SUCCESS, "Your decision has been recorded. Thanks for reviewing."


@login_required
@require_POST
def class_review_move(request: HttpRequest, pk: int) -> HttpResponse:
    """Move a pending class to another guild from its review page (#1804).

    Who may move it where is :meth:`ClassOffering.guild_move_options`, checked again here and
    in :meth:`ClassOffering.move_to_guild`; anyone else gets a 404. An admin lands back on the
    page they moved it from (the admin review page once that link's gate is gone); a guild
    reviewer lands on the review page of the gate the move opened for their guild.
    """
    offering = get_object_or_404(ClassOffering.objects.select_related("category__guild"), pk=pk)
    options = offering.guild_move_options(request.user)
    if options is None:
        raise Http404("This class is not this viewer's to move.")
    form = ClassGuildMoveForm(request.POST, offering=offering, options=options)
    token = request.POST.get("token", "")
    back = (
        reverse("classes:class_review", kwargs={"token": token})
        if token and ClassApproval.objects.filter(token=token, class_offering=offering).exists()
        else reverse("classes:admin_class_review", kwargs={"pk": offering.pk})
    )
    if not form.is_valid():
        messages.error(request, "Pick a guild from the list.")
        return redirect(back)
    guild = form.chosen_guild()
    try:
        gate = offering.move_to_guild(guild, user=cast("User", request.user))
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
        return redirect(back)
    messages.success(request, f"Moved to {guild.name if guild is not None else 'No guild'}.")
    if not options.allows_no_guild:
        return redirect(gate.review_path)
    if token and not ClassApproval.objects.filter(token=token).exists():
        return redirect("classes:admin_class_review", pk=offering.pk)
    return redirect(back)


def _class_review_view(
    request: HttpRequest,
    *,
    offering: ClassOffering,
    role: str,
    token: str | None,
    approval: ClassApproval | None = None,
) -> HttpResponse:
    """Shared logic for /classes/admin/<pk>/review/ and /classes/review/<token>/.

    Only a PENDING offering is reviewable: for any other status the page never
    accepts a decision POST — it renders a plain "not awaiting review" state instead
    of the form. This keeps a stale review link (or a direct URL hit) from publishing
    a DRAFT, re-publishing an ARCHIVED class, or bouncing a live class back to DRAFT.

    Opening the admin page mints nothing (#1183). An admin deciding a guilded class is an
    early override of the guild lead's gate, not a second stage, so the ``ADMIN`` row is
    created with the decision, in its transaction, and an admin who only looks leaves the
    class reading as with the guild lead everywhere.
    """
    is_reviewable = offering.status == ClassOffering.Status.PENDING
    if approval is None:
        approval = offering.approvals.filter(role=role, decision="").order_by("-created_at").first()
    settings_obj = ClassSettings.load()
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))

    # A guildless class's Admin gate reaches every guild's reviewers (#1804): each sees only
    # the decisions they may record. A guild reviewer moves the class into their guild instead.
    decisions = approval.guildless_decisions_for(request.user) if approval is not None and is_reviewable else None
    form = ClassReviewDecisionForm(request.POST or None, decisions=decisions)
    move_options = offering.guild_move_options(request.user)
    move_form = ClassGuildMoveForm(offering=offering, options=move_options) if move_options is not None else None
    # A signed-in person who is not this guild's lead or a Class Reviewer cannot decide a
    # guild-lead gate (#816); the page shows them why instead of the form.
    may_decide = (approval is None or approval.may_be_decided_by(request.user)) and (
        decisions is None or bool(decisions)
    )
    if (
        request.method == "POST"
        and is_reviewable
        and (approval is None or not approval.decision)
        and may_decide
        and form.is_valid()
    ):
        outcome = _record_review_decision(request, offering, role=role, approval=approval, form=form)
        if outcome is not None:
            message_level, message = outcome
            messages.add_message(request, message_level, message)
            if token:
                return redirect("classes:class_review", token=token)
            return redirect("classes:admin_class_review", pk=offering.pk)

    readiness = offering.readiness()
    return render(
        request,
        "classes/admin/class_review.html",
        {
            "offering": offering,
            "settings_obj": settings_obj,
            "approval": approval,
            "form": form,
            "role": role,
            "is_reviewable": is_reviewable,
            "may_decide": may_decide,
            "guildless": offering.is_guildless,
            "move_form": move_form,
            "upcoming_sessions": upcoming_sessions,
            "is_tokenized": token is not None,
            "active_tab": "classes",
            "pipeline": offering.review_pipeline(),
            "readiness": readiness,
            "readiness_ready_count": sum(1 for item in readiness if item.ok),
            "is_ready": all(item.ok for item in readiness),
            # The class's messages (#975), in place of the old list of past decisions' notes:
            # every note is in the thread, and the thread outlives the rows a resubmit deletes.
            **_review_thread_context(request, offering, token=token, approval=approval),
        },
    )


def _review_thread_context(
    request: HttpRequest, offering: ClassOffering, *, token: str | None, approval: ClassApproval | None
) -> dict[str, Any]:
    """The review page's Messages card: shown to whoever may write on the class's thread.

    On the admin page that is anyone :meth:`ClassOffering.message_side` places. On a review
    link it is the same people signed in, and signed out the link itself while its review round
    is live (:func:`_review_link_takes_messages`), through the link's own post address.
    """
    side = offering.message_side(request.user)
    if token is not None and approval is not None and _review_link_takes_messages(request, approval, side):
        post_url = reverse("classes:class_review_message", kwargs={"token": token})
        return _class_thread_context(
            request, offering, side=side or ClassOffering.MESSAGE_SIDE_REVIEWER, post_url=post_url
        )
    if token is None and side is not None:
        return _class_thread_context(request, offering, side=side)
    return {"class_thread": None}


def _review_link_takes_messages(request: HttpRequest, approval: ClassApproval, side: str | None) -> bool:
    """Whether a review link shows its class's messages and takes a post from this request.

    Signed in, the person needs a side on the thread (:meth:`ClassOffering.message_side`).
    Signed out, the token is the credential, as for the decision, but only while that gate's
    round is live (:attr:`ClassApproval.review_cycle_is_live`): an old or forwarded link reads
    nothing and writes nothing once the class moved on.
    """
    if request.user.is_authenticated:
        return side is not None
    return approval.review_cycle_is_live


def _class_thread_context(
    request: HttpRequest, offering: ClassOffering, *, side: str, post_url: str = "", next_url: str = ""
) -> dict[str, Any]:
    """What ``classes/_components/class_messages.html`` reads: the thread, the composer and its words.

    ``side`` is the viewer's (:meth:`ClassOffering.message_side`); ``post_url`` defaults to the
    class's own messages address; ``next_url`` is where a send lands back (the page it came from).
    """
    from hub.forms import ThreadMessageForm

    is_instructor = side == ClassOffering.MESSAGE_SIDE_INSTRUCTOR
    if is_instructor:
        body_label = "Write to the reviewers"
        note = f"Goes to {offering.reviewers_label}. You do not need to resubmit."
        empty = "No messages yet. Ask the reviewers anything about this class, any time."
    else:
        several = len(offering.instructor_list) > 1
        body_label = "Write to the instructors" if several else "Write to the instructor"
        note = f"{offering.staff_instructor_names} {'get' if several else 'gets'} it in the app and by email, per their settings."
        empty = "No messages yet."
    return {
        "class_thread": {
            "messages": offering.thread(),
            "viewer_is_staff": not is_instructor,
            "key": offering.message_thread_key,
            "empty": empty,
            "form": ThreadMessageForm(auto_id="id_class_message_%s"),
            "action": post_url or reverse("classes:class_messages", kwargs={"pk": offering.pk}),
            "next": next_url,
            "body_label": body_label,
            "note": note,
        }
    }


def _with_open_thread(url: str, key: str) -> str:
    """``url`` with ``messages=<key>`` in its query, so the page it lands on opens and scrolls to that thread.

    A boosted redirect drops a ``#fragment``, so the query carries it
    (``components/thread_script.html``).
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    query = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True) if name != "messages"]
    query.append(("messages", key))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _send_class_message(request: HttpRequest, offering: ClassOffering, *, default: str) -> HttpResponse:
    """Post the submitted message on ``offering``'s thread and land on ``next`` (or ``default``) with it open.

    A refused message (a photo over the caps) sends nothing and lands on the same page with
    the reason. The toast names who was told.
    """
    from django.utils.http import url_has_allowed_host_and_scheme

    from hub.forms import ThreadMessageForm

    next_url = request.POST.get("next", "")
    if not (next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()})):
        next_url = default
    form = ThreadMessageForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, f"Not sent. {form.error_summary()}")
    else:
        author = cast("User", request.user) if request.user.is_authenticated else None
        message = offering.post_message(
            author=author, body=form.cleaned_data["body"], photos=form.cleaned_data["photos"]
        )
        messages.success(request, "Sent." + message.told_sentence())
    return redirect(_with_open_thread(next_url, offering.message_thread_key))


@login_required
def class_messages(request: HttpRequest, pk: int) -> HttpResponse:
    """A class's messages (#975): GET lands each reader on the page that shows them; POST posts one.

    The stable link every message notice carries. An instructor of the class lands on its
    Overview; a reviewer who can open the Overview (an admin, a CMS Administrator) lands
    there too; a guild reviewer who cannot lands on the newest guild lead gate they may decide,
    never on an admin gate (whose link decides for anyone holding it), and gets a 404 when there
    is none. A POST writes as the poster's side and tells the other side. Anyone with no side
    on the thread (:meth:`ClassOffering.message_side`) gets a 404, as if it did not exist.
    """
    offering = get_object_or_404(ClassOffering.objects.select_related("category__guild"), pk=pk)
    side = offering.message_side(request.user)
    if side is None:
        raise Http404("This class's messages are not this viewer's.")
    overview = reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
    access = class_access(request, offering)
    if side == ClassOffering.MESSAGE_SIDE_INSTRUCTOR or (access is not None and access.can_view_overview):
        landing = overview
    else:
        gates = offering.approvals.filter(role=ClassApproval.Role.GUILD_LEAD).order_by("-created_at")
        row = next((gate for gate in gates if gate.may_be_decided_by(request.user)), None)
        if row is None:
            raise Http404("This class has no review page for this viewer.")
        landing = row.review_path
    if request.method == "POST":
        return _send_class_message(request, offering, default=landing)
    return redirect(_with_open_thread(landing, offering.message_thread_key))


@require_POST
def class_review_message(request: HttpRequest, token: str) -> HttpResponse:
    """Post a message from a review link (#975), for whoever :func:`_review_link_takes_messages` admits.

    Signed in, the person writes as their side; signed out, while the link's round is live, the
    message has no author and signs as the reviewer. Anyone else gets a 404. Lands back on the
    review link.
    """
    approval = get_object_or_404(ClassApproval.objects.select_related("class_offering__category__guild"), token=token)
    offering = approval.class_offering
    if not _review_link_takes_messages(request, approval, offering.message_side(request.user)):
        raise Http404("This class's messages are not this viewer's.")
    return _send_class_message(request, offering, default=approval.review_path)


@class_screen_required
def admin_class_archive(request: HttpRequest, pk: int) -> HttpResponse:
    """Take a class out of every list and the catalog. Nobody is notified; registrations stay."""
    offering = _administered_class(request)
    if request.method == "POST":
        try:
            offering.archive()
        except ValueError as exc:
            # An upcoming class with active registrations must be cancelled, not hidden.
            messages.error(request, str(exc))
            return redirect("classes:teach_class_detail", pk=offering.pk)
        messages.success(request, f"{offering.title} archived. Nobody was notified.")
        return redirect("classes:admin_classes")
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
def admin_class_duplicate(request: HttpRequest, pk: int) -> HttpResponse:
    """Copy a class into a fresh draft and open the copy in the composer.

    An admin or the class's own instructor, at every status (#816,
    :func:`_may_remind_or_duplicate`). The copy keeps every instructor of the class
    (:meth:`ClassOffering.duplicate`), so it is a draft the instructor who clicked owns.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    if not _may_remind_or_duplicate(access):
        raise Http404("This class action is not this viewer's to take.")
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    if request.method == "POST":
        copy = offering.duplicate()
        messages.success(request, "Class duplicated.")
        return redirect("classes:teach_class_edit", pk=copy.pk)
    return redirect("classes:teach_class_detail", pk=offering.pk)


@class_screen_required
def admin_class_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """Hard-delete a class — only when it has no registrations.

    Classes with any registration history (even cancelled) are refused to
    preserve the audit record; use Archive instead in that case.

    There is no soft-delete column behind this and no undo: too loose a gate here is strictly
    worse than too tight, which is why the capability is asserted on the endpoint and not only
    drawn on the screen. Since #526 the instructor holds it too, on a draft of their own
    (:func:`_may_delete`); the URL name keeps its ``admin_`` prefix because
    ``legacy_class_routes_spec`` pins every name that an old bookmark may still reverse.
    Each population lands back on its own list.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    if not _may_delete(access, offering):
        raise Http404("This class is not this viewer's to delete.")
    if request.method == "POST":
        title = offering.title
        try:
            lifecycle_actions.delete(
                offering, remedy="Archive it instead." if access.can_administer else "Ask an admin to archive it."
            )
        except LifecycleRefused as exc:
            messages.error(request, str(exc))
            return redirect("classes:teach_class_detail", pk=offering.pk)
        messages.success(request, f"Deleted ‘{title}’.")
        return redirect("classes:admin_classes" if access.can_administer else "classes:teach_dashboard")
    return redirect("classes:teach_class_detail", pk=offering.pk)


# --- Per-class image endpoints -------------------------------------------------
#
# The hero and gallery components post instantly (drag, drop, reorder, alt text), and the
# composer points them here whoever is editing. Three take a class pk and go through
# ``class_screen_required``; the last two take an IMAGE pk, so they scope themselves through
# the image's own class and then ask the same question of it.


def _editable_class_or_404(request: HttpRequest) -> ClassOffering:
    """The class, once this request is confirmed to hold Edit on it and the class is still open.

    ``teach_class_edit`` bounces cancelled and archived classes to an admin, so the image
    routes behind that page exclude them for everyone but an admin. A page gate and a
    mutation gate that disagree are how someone ends up curling a surface the UI never offers.
    """
    access: ClassAccess = request.class_access  # type: ignore[attr-defined]
    offering: ClassOffering = request.class_offering  # type: ignore[attr-defined]
    return _edit_photos_or_404(access, offering)


def _edit_photos_or_404(access: ClassAccess, offering: ClassOffering) -> ClassOffering:
    """The shared answer for both shapes of image route: may this viewer change this class's photos?"""
    closed = offering.status in {ClassOffering.Status.CANCELLED, ClassOffering.Status.ARCHIVED}
    if not access.can_edit or (closed and not access.can_administer):
        raise Http404("This class's photos are not this viewer's to change.")
    return offering


def _class_image_or_404(request: HttpRequest, pk: int) -> ClassImage:
    """One gallery image, scoped through the class it belongs to.

    ``class_screen_required`` resolves a CLASS pk and these two routes carry an IMAGE pk, so
    they cannot wear it. The image names its class, the class answers ``class_access``, and
    the answer is held to the same capability the class-pk routes assert — one rule, reached
    two ways, rather than a second rule that can drift.
    """
    img = get_object_or_404(ClassImage.objects.select_related("class_offering__category__guild"), pk=pk)
    access = class_access(request, img.class_offering)
    if access is None:
        raise Http404("This class's photos are not this viewer's to change.")
    _edit_photos_or_404(access, img.class_offering)
    return img


def _teach_gallery_context(offering: ClassOffering, *, with_hero: bool = True) -> dict[str, str]:
    """The URLs the hero + gallery components post to, on every page that renders them.

    The components read these from context with no fallback, so a composer path that omits
    them posts nowhere at all. ``with_hero=False`` for a composer render that withholds the hero
    field: shipping a hero URL a page never posts to only invites drift.
    """
    hero = (
        {"hero_upload_url": reverse("classes:teach_class_hero_upload", kwargs={"pk": offering.pk})} if with_hero else {}
    )
    return {
        **hero,
        "gallery_upload_url": reverse("classes:teach_class_image_upload", kwargs={"pk": offering.pk}),
        "gallery_reorder_url": reverse("classes:teach_class_image_reorder", kwargs={"pk": offering.pk}),
        "gallery_image_url_base": teach_image_url_base(),
    }


def teach_image_url_base() -> str:
    """The prefix the per-image delete / alt / focus routes hang off (``<base><id>/delete/``).

    Derived from the route rather than typed out, so re-prefixing the URL include can never
    leave the JS posting to a path that 404s. ``reverse`` is resolver-cached, so calling this
    per render is free.
    """
    return reverse("classes:teach_class_image_delete", kwargs={"pk": 0}).removesuffix("0/delete/")


@class_screen_required
@require_POST
def teach_class_hero_upload(request: HttpRequest, pk: int) -> HttpResponse:
    return _hero_upload(request, _editable_class_or_404(request))


@class_screen_required
@require_POST
def teach_class_image_upload(request: HttpRequest, pk: int) -> HttpResponse:
    return _gallery_upload(request, _editable_class_or_404(request))


@class_screen_required
@require_POST
def teach_class_image_reorder(request: HttpRequest, pk: int) -> HttpResponse:
    return _gallery_reorder(request, _editable_class_or_404(request))


@login_required
@require_POST
def teach_class_image_delete(request: HttpRequest, pk: int) -> HttpResponse:
    return _gallery_delete(_class_image_or_404(request, pk))


@login_required
@require_POST
def teach_class_image_alt(request: HttpRequest, pk: int) -> HttpResponse:
    return _gallery_alt(request, _class_image_or_404(request, pk))


@login_required
@require_POST
def teach_class_image_focus(request: HttpRequest, pk: int) -> HttpResponse:
    return _gallery_focus(request, _class_image_or_404(request, pk))


def _hero_upload(request: HttpRequest, offering: ClassOffering) -> HttpResponse:
    try:
        class_images.replace_hero(offering, request.FILES.get("image"))
    except class_images.PhotoRefused as exc:
        return JsonResponse({"error": exc.message}, status=400)
    return JsonResponse({"url": offering.image.url})


def _gallery_upload(request: HttpRequest, offering: ClassOffering) -> HttpResponse:
    try:
        img = class_images.add_gallery_image(offering, request.FILES.get("image"))
    except class_images.PhotoRefused as exc:
        return JsonResponse({"error": exc.message}, status=400)
    return JsonResponse({"id": img.pk, "url": img.image.url, "alt_text": "", "sort_order": img.sort_order})


def _gallery_reorder(request: HttpRequest, offering: ClassOffering) -> HttpResponse:
    """Rewrite ``sort_order`` from ``{"order": [image ids]}``; the first id becomes the cover.

    A body that is not an object, or an ``order`` that is not a list, is a 400 rather than the
    TypeError it used to raise. Ids that are not whole numbers, or are not this class's, are skipped.
    """
    try:
        order = json.loads(request.body)["order"]
    except (json.JSONDecodeError, KeyError, TypeError):
        return JsonResponse({"error": "Invalid payload."}, status=400)
    if not isinstance(order, list):
        return JsonResponse({"error": "Invalid payload."}, status=400)
    class_images.reorder_gallery(offering, order)
    return JsonResponse({"ok": True})


def _gallery_delete(img: ClassImage) -> HttpResponse:
    class_images.delete_gallery_image(img)
    return JsonResponse({"ok": True})


def _gallery_alt(request: HttpRequest, img: ClassImage) -> HttpResponse:
    try:
        alt_text = json.loads(request.body)["alt_text"]
    except (json.JSONDecodeError, KeyError):
        return JsonResponse({"error": "Invalid payload."}, status=400)
    if not isinstance(alt_text, str):
        return JsonResponse({"error": "Invalid payload."}, status=400)
    class_images.set_alt_text(img, alt_text)
    return JsonResponse({"ok": True})


def _gallery_focus(request: HttpRequest, img: ClassImage) -> HttpResponse:
    """Store where the gallery frame crops this photo, or reset it to the centre on nulls."""
    try:
        point = parse_gallery_focus(request.body)
    except ValidationError as exc:
        return JsonResponse({"error": exc.messages[0]}, status=400)
    img.set_focus(point)
    return JsonResponse({"ok": True, "position": img.object_position})


@classes_admin_access_required
def admin_categories(request: HttpRequest) -> HttpResponse:
    table = prepare_table(
        request,
        Category.objects.all(),
        search_fields=["name"],
        default_sort="sort_order",
    )
    return render(
        request,
        "classes/admin/categories.html",
        {"active_tab": "categories", **table},
    )


@classes_admin_access_required
def admin_category_create(request: HttpRequest) -> HttpResponse:
    form = CategoryForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Category created.")
        return redirect("classes:admin_categories")
    return render(
        request,
        "classes/admin/category_form.html",
        {"active_tab": "categories", "form": form, "mode": "create"},
    )


@classes_admin_access_required
def admin_category_edit(request: HttpRequest, pk: int) -> HttpResponse:
    category = get_object_or_404(Category, pk=pk)
    form = CategoryForm(request.POST or None, request.FILES or None, instance=category)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Category updated.")
        return redirect("classes:admin_categories")
    return render(
        request,
        "classes/admin/category_form.html",
        {"active_tab": "categories", "form": form, "category": category, "mode": "edit"},
    )


@classes_admin_access_required
def admin_category_delete(request: HttpRequest, pk: int) -> HttpResponse:
    category = get_object_or_404(Category, pk=pk)
    if request.method == "POST":
        try:
            category.delete_unused()
        except CategoryInUse as exc:
            messages.error(request, exc.message)
        else:
            messages.success(request, "Category deleted.")
    return redirect("classes:admin_categories")


@classes_admin_access_required
def admin_guild_tagging(request: HttpRequest) -> HttpResponse:
    """Bulk re-file legacy offerings from guildless categories into guild-linked ones.

    Every offering imported from the old CMS sits in a generic category
    (``category.guild`` is NULL). This one-time cleanup surface suggests a
    guild-linked category from keywords in each offering's title + description
    and lets staff review and apply them in one pass. POST re-files the chosen
    offerings; anything already moved by someone else is skipped silently.
    """
    guild_categories = list(Category.objects.filter(guild__isnull=False).order_by("name"))

    if request.method == "POST":
        assignments: dict[int, int] = {}
        for key in request.POST:
            if not key.startswith("category_"):
                continue
            value = request.POST[key]
            if not value:
                continue
            try:
                assignments[int(key.removeprefix("category_"))] = int(value)
            except ValueError:
                continue
        applied, skipped = ClassOffering.objects.refile_into_guild_categories(assignments)
        noun = "class" if applied == 1 else "classes"
        messages.success(request, f"Re-filed {applied} {noun} into guild categories.")
        for line in skipped:
            messages.warning(request, f"Skipped {line}.")
        return redirect("classes:admin_guild_tagging")

    categories_by_name = {c.name: c for c in guild_categories}
    offerings = (
        ClassOffering.objects.filter(category__guild__isnull=True)
        .select_related("category")
        .order_by("-status", "title")
    )
    rows = [(offering, offering.suggest_guild_category(categories_by_name)) for offering in offerings]
    suggestion_count = sum(1 for _, suggestion in rows if suggestion is not None)
    return render(
        request,
        "classes/admin/guild_tagging.html",
        {
            "active_tab": "categories",
            "rows": rows,
            "guild_categories": guild_categories,
            "total_count": len(rows),
            "suggestion_count": suggestion_count,
        },
    )


def _granted_instructor_class_pks(request: HttpRequest) -> set[int]:
    """The pks of the classes this viewer may open as their instructor; empty when none.

    Mirrors the instructor leg of :func:`classes.access.class_access`: a member listed on a
    class (#686) opens its screen only with the teaching grant (``Member.can_create_classes``).
    Memberless users and ungranted members get an empty set.
    """
    member = getattr(request.user, "member", None)
    if member is None or not member.can_create_classes:
        return set()
    return set(ClassOffering.objects.for_instructor(member).values_list("pk", flat=True))


@classes_registrations_access_required
def admin_registrations(request: HttpRequest) -> HttpResponse:
    scoped = _scoped_registrations(request)
    filtered = _filter_registrations(request, scoped)
    # The Class Date column and its sort: the class's sessions, the same span the admin
    # Classes list shows as Date(s). Annotated here rather than in _filter_registrations so
    # the CSV export keeps its own columns.
    rows = filtered.prefetch_related("refunds").annotate(
        class_first_session=Min("class_offering__sessions__starts_at"),
        class_last_session=Max("class_offering__sessions__starts_at"),
    )
    table = prepare_table(
        request,
        rows,
        search_fields=REGISTRATION_SEARCH_FIELDS,
        default_sort="registered_at",
        default_dir="desc",
    )
    # The totals line (#911): every filtered row, not just this page, in one query.
    totals = table_search(filtered, table["q"], REGISTRATION_SEARCH_FIELDS).aggregate(
        count=Count("pk"), paid_cents=Coalesce(Sum("amount_paid_cents"), 0)
    )
    date_form = RegistrationDateRangeForm(request.GET)
    report_start, report_end = date_form.payment_report_window(timezone.localdate())
    payment_report_query = QueryDict(mutable=True)
    payment_report_query.update(
        {"tab": "reconciliation", "start": report_start.isoformat(), "end": report_end.isoformat()}
    )
    class_options = ClassOffering.objects.filter(registrations__in=scoped).distinct().order_by("title")

    # The instructor filter UI is for actual admins only — non-admin visitors are
    # already scoped to their own classes, so a filter that can't widen anything
    # would just confuse.
    view_as = getattr(request, "view_as", None)
    is_actual_admin = view_as is not None and view_as.has_actual("admin")
    instructors = None
    if is_actual_admin:
        from membership.models import Member as MemberModel

        instructors = MemberModel.objects.filter(instructor_slug__gt="").order_by("full_legal_name")

    # "My Classes": registrations for classes the real logged-in user teaches or
    # authored. Always rendered — no instructor_slug gate (that gate was the bug that
    # hid the old toggle) — and "me" is the real user even under a view-as preview.
    # A bogus mine value is off and stripped from the computed URLs so cruft never
    # rides along. The actual filtering (and its memberless guard) lives in
    # _filter_registrations so the CSV export inherits it.
    mine_active = request.GET.get("mine", "") == "1"
    normalized = request.GET.copy()
    if normalized.get("mine", "") != "1":
        normalized.pop("mine", None)
    toggle = normalized.copy()
    toggle.pop("page", None)
    if mine_active:
        toggle.pop("mine", None)
    else:
        toggle["mine"] = "1"
    mine_toggle_url = toggle.urlencode()
    mine_clear = normalized.copy()
    mine_clear.pop("mine", None)
    mine_clear.pop("page", None)
    mine_clear_url = mine_clear.urlencode()
    return render(
        request,
        "classes/admin/registrations.html",
        {
            "active_tab": "registrations",
            "status_choices": Registration.Status.choices,
            "status_filter": request.GET.get("status", ""),
            "class_options": class_options,
            "class_filter": request.GET.get("class", ""),
            "show_instructor_filter": is_actual_admin,
            # The Class link opens the class screen, which opens for the actual admin and for
            # every instructor of the class once they hold the teaching grant (classes/access.py);
            # the template links only what will open, so a guild lead and a listed but
            # ungranted instructor get the title alone.
            "own_class_pks": _granted_instructor_class_pks(request),
            "instructors": instructors,
            "instructor_filter": request.GET.get("instructor", ""),
            "mine_active": mine_active,
            "mine_toggle_url": mine_toggle_url,
            "mine_clear_url": mine_clear_url,
            "date_form": date_form,
            "totals": totals,
            "payment_report_url": f"{reverse('billing_admin_dashboard')}?{payment_report_query.urlencode()}",
            **table,
        },
    )


@classes_registrations_access_required
def admin_registrations_export(request: HttpRequest) -> StreamingHttpResponse | HttpResponse:
    """Download the filtered registrations list as a CSV. Admins only (ruling 7).

    The check is here rather than on ``classes_registrations_access_required``, which this
    shares with ``admin_registrations``: the PAGE stays open to instructors, guild leads and
    CLASS_APPROVER holders, who need their own classes' sign-ups on screen. Carrying a roster
    of names and email addresses out of the building as a file is a different act, and it is
    an admin's. The button is hidden on the same test, so nothing dead-ends.
    """
    from classes.exports import stream_registrations_query_csv

    view_as = getattr(request, "view_as", None)
    if view_as is None or not view_as.is_admin:
        return HttpResponseForbidden("Exporting registrations requires admin access.")
    registrations = _filter_registrations(request, _scoped_registrations(request))
    # The search box narrows the file exactly as it narrows the list (prepare_table strips it too).
    registrations = table_search(registrations, request.GET.get("q", "").strip(), REGISTRATION_SEARCH_FIELDS)
    return stream_registrations_query_csv(registrations, filename_stem="registrations")


@classes_registrations_access_required
def admin_registration_detail(request: HttpRequest, pk: int) -> HttpResponse:
    from classes.forms import RegistrationMoveForm
    from classes.marketing import came_from, they_said

    from hub.view_as import has_class_refund_authority

    registration = get_object_or_404(
        _scoped_registrations(request)
        .select_related("discount_code")
        .prefetch_related("waivers", "custom_answers__question", _refunds_prefetch()),
        pk=pk,
    )
    duplicate_payment = (
        registration.activity.filter(kind=CmsActivity.Kind.DUPLICATE_PAYMENT).order_by("-created_at").first()
    )
    return render(
        request,
        "classes/admin/registration_detail.html",
        {
            "active_tab": "registrations",
            "registration": registration,
            "came_from": came_from(registration),
            "they_said": they_said(registration),
            "move_form": RegistrationMoveForm(current=registration.class_offering),
            "viewer_has_refund_authority": has_class_refund_authority(request, registration.class_offering),
            "duplicate_payment": duplicate_payment,
        },
    )


@classes_admin_access_required
def admin_registration_cancel(request: HttpRequest, pk: int) -> HttpResponse:
    from classes.exceptions import RegistrationStateError

    registration = get_object_or_404(Registration, pk=pk)
    if request.method == "POST":
        actor = request.user if request.user.is_authenticated else None
        try:
            registration.cancel(reason=request.POST.get("reason", ""), actor=actor)
        except RegistrationStateError as exc:
            messages.error(request, str(exc))
        else:
            messages.success(request, "Registration cancelled.")
    return redirect("classes:admin_registration_detail", pk=pk)


@classes_admin_access_required
@require_POST
def admin_registration_move(request: HttpRequest, pk: int) -> HttpResponse:
    from classes.forms import RegistrationMoveForm

    registration = get_object_or_404(Registration, pk=pk)
    form = RegistrationMoveForm(request.POST, current=registration.class_offering, moving=registration)
    if form.is_valid():
        actor = request.user if request.user.is_authenticated else None
        try:
            registration.move_to(form.cleaned_data["target"], actor=actor)
        except ValueError as exc:
            # One signup per person per class: the destination already holds one.
            messages.error(request, str(exc))
        else:
            messages.success(request, "Registration moved.")
    else:
        messages.error(request, "Could not move registration — pick a valid class.")
    return redirect("classes:admin_registration_detail", pk=pk)


def _render_refund_form(
    request: HttpRequest, registration: Registration, form: "PaymentRefundForm", refused: str = ""
) -> HttpResponse:
    """Render the shared refund modal body — the retry confirm when the latest attempt failed.

    One partial serves every host (dashboard, CMS detail, teach portal): the
    ``failed`` refund state's only action is Retry (§5.3), so the partial picks
    the variant from the registration's state, not from a host parameter. An
    Eventbrite ticket gets its own variant; ``refused`` is why Eventbrite said no.
    """
    from classes.forms import REFUND_SEND_BACK_HINTS

    failed_refund = None
    if registration.refund_state == "failed":
        from billing.models import PaymentRefund

        failed_refund = registration.refunds.filter(status=PaymentRefund.Status.FAILED).first()
    return render(
        request,
        "classes/partials/refund_form.html",
        {
            "registration": registration,
            "form": form,
            "failed_refund": failed_refund,
            "first_session_at": registration.class_offering.earliest_session_at,
            "refused": refused,
            "send_back_hints": REFUND_SEND_BACK_HINTS,
        },
    )


@registration_refund_authority_required
def admin_registration_refund_form(request: HttpRequest, pk: int) -> HttpResponse:
    """GET partial — the refund modal body, loaded via HTMX by every host page."""
    from classes.forms import PaymentRefundForm

    from hub.view_as import has_refund_authority

    registration = get_object_or_404(Registration, pk=pk)
    form = PaymentRefundForm(registration=registration, may_choose_share=has_refund_authority(request))
    return _render_refund_form(request, registration, form)


@registration_refund_authority_required
@require_POST
def admin_registration_refund(request: HttpRequest, pk: int) -> HttpResponse:
    """Issue a real Stripe refund — 204 + toast + ``refund-done`` on success.

    Validation errors re-render the form partial in place. A Stripe rejection is
    loud: an error toast carries Stripe's message and the modal stays open —
    re-rendered in the failed state, whose action is Retry (the FAILED audit row
    is the anchor). A ``REFUNDS`` holder may refund any registration — that is
    what the grant means (§5.6); the class's instructor refunds their own class's,
    and a share already sent is always taken back from them (#1613).
    """
    from billing.exceptions import RefundError
    from classes.forms import PaymentRefundForm
    from hub.toast import trigger_client_event, trigger_toast
    from hub.view_as import has_refund_authority

    registration = get_object_or_404(Registration, pk=pk)
    may_choose_share = has_refund_authority(request)
    form = PaymentRefundForm(request.POST, registration=registration, may_choose_share=may_choose_share)
    if not form.is_valid():
        return _render_refund_form(request, registration, form)
    if registration.is_eventbrite:
        return _refund_through_eventbrite(request, registration, form)
    from billing.refunds import issue_refund

    try:
        # The service directly, to carry the required share choice (#662) the delegate does not take.
        refund = issue_refund(
            registration,
            amount_cents=form.amount_cents,
            reason=form.cleaned_data["reason"],
            actor=request.user,  # type: ignore[arg-type]
            share_decision=form.chosen_share_decision,
            all_as_credit=form.all_as_credit,
        )
    except RefundError as exc:
        registration.refresh_from_db()
        fresh = PaymentRefundForm(registration=registration, may_choose_share=may_choose_share)
        response = _render_refund_form(request, registration, fresh)
        trigger_toast(response, f"Refund failed: {exc}", "error")
        return response
    from billing.models import PaymentRefund

    response = HttpResponse(status=204)
    if refund.status == PaymentRefund.Status.SUCCEEDED:
        trigger_toast(response, f"Refunded ${form.cleaned_data['amount']:.2f}.", "success")
    else:
        # Stripe accepted the refund but hasn't settled it; refund.updated will.
        trigger_toast(response, "Refund sent. Stripe is processing it.", "success")
    trigger_client_event(response, "refund-done")
    return response


def _refund_through_eventbrite(
    request: HttpRequest, registration: Registration, form: "PaymentRefundForm"
) -> HttpResponse:
    """Refund an Eventbrite ticket through Eventbrite, never Stripe; a refusal stays in the modal."""
    from classes.eventbrite_orders import EventbriteRefundRefusedError, refund_registration
    from hub.toast import trigger_client_event, trigger_toast

    try:
        refund_registration(registration, reason=form.cleaned_data["reason"], actor=request.user)
    except EventbriteRefundRefusedError as exc:
        return _render_refund_form(request, registration, form, refused=str(exc))
    response = HttpResponse(status=204)
    trigger_toast(response, "Refunded through Eventbrite.", "success")
    trigger_client_event(response, "refund-done")
    return response


@classes_registrations_access_required
def admin_registration_refunds_card(request: HttpRequest, pk: int) -> HttpResponse:
    """The detail page's Refunds card — also the ``refund-done`` refresh target."""
    from hub.view_as import has_class_refund_authority

    registration = get_object_or_404(_scoped_registrations(request).prefetch_related(_refunds_prefetch()), pk=pk)
    return render(
        request,
        "classes/admin/partials/registration_refunds_card.html",
        {
            "registration": registration,
            "viewer_has_refund_authority": has_class_refund_authority(request, registration.class_offering),
        },
    )


# --- Roster & waitlist management actions (shared teach + admin surface) -----


def _registration_manageable_or_403(request: HttpRequest, pk: int) -> Registration:
    """Fetch a registration the request may manage, or raise ``PermissionDenied``.

    Actual admins (preview-independent) manage any registration; everyone else
    must have the class in ``ClassOffering.objects.editable_by`` — the same
    population as the read gate: instructors for their own classes, guild
    leads/staff for their guild's classes.
    """
    from django.core.exceptions import PermissionDenied

    registration = get_object_or_404(
        Registration.objects.select_related("class_offering", "member", "discount_code"), pk=pk
    )
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.has_actual("admin"):
        return registration
    member = getattr(request.user, "member", None)
    if (
        member is not None
        and ClassOffering.objects.editable_by(member).filter(pk=registration.class_offering_id).exists()
    ):
        return registration
    raise PermissionDenied("You don't have access to manage this registration.")


def _registration_row_response(request: HttpRequest, registration: Registration) -> HttpResponse:
    """Render the shared roster row partial for one registration (fresh, annotated)."""
    from hub.view_as import has_class_refund_authority

    offering = registration.class_offering
    # The unfiltered base on purpose: the action that got here has usually just moved this
    # row out of the roster's own filter (a cancel, a refund), and this response is what
    # redraws it in place.
    reg = _annotated_registrations(offering).get(pk=registration.pk)
    return render(
        request,
        "classes/partials/registration_row.html",
        {
            "reg": reg,
            "offering": offering,
            "can_manage": True,
            "can_move": _registration_move_form(request, offering) is not None,
            "viewer_has_refund_authority": has_class_refund_authority(request, offering),
        },
    )


def _waitlist_row_response(request: HttpRequest, registration: Registration) -> HttpResponse:
    """Render the shared waitlist row partial for one registration (fresh)."""
    return render(
        request,
        "classes/partials/waitlist_row.html",
        {
            "reg": registration,
            "offering": registration.class_offering,
            "can_manage": True,
        },
    )


def _row_response(request: HttpRequest, registration: Registration) -> HttpResponse:
    """The right row partial for the surface that posted — ``row=wl`` targets a waitlist row."""
    if request.POST.get("row") == "wl":
        return _waitlist_row_response(request, registration)
    return _registration_row_response(request, registration)


@login_required
@require_POST
def registration_promote(request: HttpRequest, pk: int) -> HttpResponse:
    """Staff-pick a waitlisted person into the class — CONFIRMED immediately.

    Branches on the COMPUTED ``payment_due_cents`` (not the class's sticker
    price): due 0 → the plain promoted email goes out now; due > 0 → no email
    yet, the response opens the pay-link follow-up modal via ``HX-Trigger``.
    """
    from classes.exceptions import RegistrationStateError
    from hub.toast import trigger_client_event, trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    try:
        registration.promote_from_waitlist(actor=request.user)
    except RegistrationStateError as exc:
        response = _waitlist_row_response(request, registration)
        trigger_toast(response, str(exc), "error")
        return response
    response = _waitlist_row_response(request, registration)
    if registration.payment_due_cents == 0:
        from classes.emails import send_waitlist_promoted

        send_waitlist_promoted(registration)
        trigger_toast(response, f"{registration.first_name} added to the class. Confirmation sent.", "success")
    else:
        trigger_toast(response, f"{registration.first_name} added to the class.", "success")
        trigger_client_event(response, "promote-followup", {"pk": registration.pk})
    return response


@login_required
def registration_promote_followup(request: HttpRequest, pk: int) -> HttpResponse:
    """GET partial — the pay-link follow-up modal body for one just-promoted row."""
    registration = _registration_manageable_or_403(request, pk)
    return render(
        request,
        "classes/partials/promote_followup_body.html",
        {
            "registration": registration,
            "amount_due_dollars": f"{registration.balance_due_cents / 100:.2f}",
        },
    )


@login_required
@require_POST
def registration_promote_notify(request: HttpRequest, pk: int) -> HttpResponse:
    """The follow-up modal's choice endpoint: ``send`` the pay link or ``skip`` to the plain email.

    ``skip`` is a 204 no-op when either promoted email already went out
    (``payment_link_sent_at`` set OR the ``reg:{pk}:promoted`` delivery exists) —
    the modal-close fallback can never stack a second email onto an explicit Send.
    """
    from classes.exceptions import RegistrationStateError
    from core.models import EventDelivery
    from hub.toast import trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    choice = request.POST.get("choice", "")
    if choice == "send":
        from classes.emails import send_payment_link_email

        response = HttpResponse(status=204)
        try:
            send_payment_link_email(registration, actor=request.user)
        except RegistrationStateError as exc:
            trigger_toast(response, str(exc), "error")
            return response
        trigger_toast(response, f"Payment link sent to {registration.email}.", "success")
        return response
    if choice == "skip":
        already_notified = (
            registration.payment_link_sent_at is not None
            or EventDelivery.objects.filter(
                event_key="waitlist_promoted", period=f"reg:{registration.pk}:promoted"
            ).exists()
        )
        if already_notified:
            return HttpResponse(status=204)
        from classes.emails import send_waitlist_promoted

        send_waitlist_promoted(registration)
        response = HttpResponse(status=204)
        trigger_toast(response, "Confirmation sent, no payment link.", "success")
        return response
    return HttpResponse("Unknown choice.", status=400)


@login_required
@require_POST
def registration_send_payment_link(request: HttpRequest, pk: int) -> HttpResponse:
    """Send (or re-send) the payment-link email from a roster row or the detail page."""
    from classes.exceptions import RegistrationStateError
    from classes.emails import send_payment_link_email
    from hub.toast import trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    is_htmx = request.headers.get("HX-Request") == "true"
    try:
        send_payment_link_email(registration, actor=request.user)
    except RegistrationStateError as exc:
        if not is_htmx:
            messages.error(request, str(exc))
            return redirect("classes:admin_registration_detail", pk=pk)
        response = _row_response(request, registration)
        trigger_toast(response, str(exc), "error")
        return response
    if not is_htmx:
        messages.success(request, f"Payment link sent to {registration.email}.")
        return redirect("classes:admin_registration_detail", pk=pk)
    response = _row_response(request, registration)
    trigger_toast(response, f"Payment link sent to {registration.email}.", "success")
    return response


def _set_registration_complete(request: HttpRequest, pk: int, *, done: bool) -> HttpResponse:
    """Mark a flexible-class student finished, or undo it, from their roster row."""
    from classes.exceptions import RegistrationStateError
    from hub.toast import trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    try:
        if done:
            registration.mark_complete(actor=request.user)
        else:
            registration.undo_complete(actor=request.user)
    except RegistrationStateError as exc:
        response = _registration_row_response(request, registration)
        trigger_toast(response, str(exc), "error")
        return response
    response = _registration_row_response(request, registration)
    name = registration.first_name or registration.email
    trigger_toast(response, f"{name} marked complete." if done else f"{name} is no longer marked complete.", "success")
    return response


@login_required
@require_POST
def registration_mark_complete(request: HttpRequest, pk: int) -> HttpResponse:
    """Mark one student finished with a flexible class: no email, no refund, the seat stays Confirmed."""
    return _set_registration_complete(request, pk, done=True)


@login_required
@require_POST
def registration_undo_complete(request: HttpRequest, pk: int) -> HttpResponse:
    """Clear a Mark complete made by mistake."""
    return _set_registration_complete(request, pk, done=False)


@login_required
@require_POST
def registration_mark_paid(request: HttpRequest, pk: int) -> HttpResponse:
    """Record a by-hand payment (cash, comped) for an unpaid promoted registration."""
    from classes.exceptions import RegistrationStateError
    from hub.toast import trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    is_htmx = request.headers.get("HX-Request") == "true"
    try:
        registration.mark_paid(actor=request.user, note=request.POST.get("note", ""))
    except RegistrationStateError as exc:
        if not is_htmx:
            messages.error(request, str(exc))
            return redirect("classes:admin_registration_detail", pk=pk)
        response = _row_response(request, registration)
        trigger_toast(response, str(exc), "error")
        return response
    if not is_htmx:
        messages.success(request, "Marked paid.")
        return redirect("classes:admin_registration_detail", pk=pk)
    response = _row_response(request, registration)
    trigger_toast(response, "Marked paid.", "success")
    return response


@login_required
@require_POST
def registration_confirm_pending(request: HttpRequest, pk: int) -> HttpResponse:
    """Confirm a signup that stalled at PENDING, with what it owes still owed.

    The way out of the dead end: a signup whose checkout never completed cannot be marked
    paid, sent a payment link or promoted, because all three need a CONFIRMED row. This
    makes the seat real and the balance visible, and every one of those tools then applies.

    The confirmation email goes out here rather than from the model, matching the promote
    flow. Its ``reg:{pk}:confirmation`` emit period is shared with the payment webhook, so
    a payment that lands afterwards cannot send the registrant a second one.
    """
    from classes.exceptions import RegistrationStateError
    from hub.toast import trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    is_htmx = request.headers.get("HX-Request") == "true"
    try:
        registration.confirm_pending_payment(actor=request.user)
    except RegistrationStateError as exc:
        if not is_htmx:
            messages.error(request, str(exc))
            return redirect("classes:admin_registration_detail", pk=pk)
        response = _row_response(request, registration)
        trigger_toast(response, str(exc), "error")
        return response
    send_registration_confirmation(registration)
    note = f"{registration.first_name} is confirmed."
    if registration.balance_due_cents:
        note = f"{note} They still owe ${registration.balance_due_cents / 100:.2f}."
    if not is_htmx:
        messages.success(request, note)
        return redirect("classes:admin_registration_detail", pk=pk)
    response = _row_response(request, registration)
    trigger_toast(response, note, "success")
    return response


@login_required
@require_POST
def registration_restore(request: HttpRequest, pk: int) -> HttpResponse:
    """Put a cancelled or refunded registration back in its class from a roster row (#1450).

    Move's gate: actual admins, or the class's own instructor. Plain POST and redirect, like
    Move: a refunded signup restored with a payment link comes back as a new row, so an
    in-place row swap would draw a stale table.
    """
    from django.core.exceptions import PermissionDenied

    from classes.exceptions import RegistrationStateError
    from classes.forms import RegistrationRestoreForm

    registration = get_object_or_404(Registration.objects.select_related("class_offering"), pk=pk)
    offering = registration.class_offering
    if _registration_move_form(request, offering) is None:
        raise PermissionDenied("You don't have access to restore this registration.")
    form = RegistrationRestoreForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Choose Send payment link or Confirm with no charge.")
        return redirect("classes:teach_class_registrations", pk=offering.pk)
    try:
        seat = registration.restore(
            actor=request.user if request.user.is_authenticated else None,
            charge=form.cleaned_data["charge"],
        )
    except RegistrationStateError as exc:
        messages.error(request, str(exc))
        return redirect("classes:teach_class_registrations", pk=offering.pk)
    if seat.is_unpaid:
        note = f"A payment link for ${seat.balance_due_cents / 100:,.2f} is on its way."
    else:
        note = "Their confirmation email is on its way."
    messages.success(request, f"{seat.first_name} is back in the class. {note}")
    return redirect("classes:teach_class_registrations", pk=offering.pk)


def _remove_refund_form(request: HttpRequest, registration: Registration) -> "PaymentRefundForm | None":
    """The refund the Remove confirm asked for (``refund=yes``, #1613), bound, or ``None`` for none.

    Raises:
        PermissionDenied: If the viewer may not refund this class's registrations.
    """
    from django.core.exceptions import PermissionDenied

    from classes.forms import PaymentRefundForm
    from hub.view_as import has_class_refund_authority, has_refund_authority

    if request.POST.get("refund") != "yes":
        return None
    if not has_class_refund_authority(request, registration.class_offering):
        raise PermissionDenied("You don't have access to refund this registration.")
    return PaymentRefundForm(
        request.POST, prefix="refund", registration=registration, may_choose_share=has_refund_authority(request)
    )


@login_required
@require_POST
def registration_remove(request: HttpRequest, pk: int) -> HttpResponse:
    """Staff-remove a registrant (seat-holder or waitlister) behind the confirm modal.

    A refund asked for in the confirm (#1613) is validated before anything changes, then
    issued after the removal: a refund that fails leaves the registrant removed, says so
    loudly, and the row's Retry Refund picks it up.
    """
    from billing.exceptions import RefundError
    from billing.models import PaymentRefund
    from classes.exceptions import RegistrationStateError
    from hub.toast import trigger_toast

    registration = _registration_manageable_or_403(request, pk)
    was_waitlisted = registration.status == Registration.Status.WAITLISTED
    refund_form = _remove_refund_form(request, registration)
    if refund_form is not None and not (registration.refunds_on_remove and refund_form.is_valid()):
        response = _row_response(request, registration)
        problem = next(iter(refund_form.errors.values()), ["This payment can't be refunded here. Use Refund instead."])
        trigger_toast(response, f"Not removed: {problem[0]}", "error")
        return response
    try:
        refund = registration.remove_by_staff(
            actor=request.user,
            reason=request.POST.get("reason", ""),
            refund_cents=refund_form.amount_cents if refund_form else 0,
            share_decision=refund_form.chosen_share_decision if refund_form else "",
        )
    except RegistrationStateError as exc:
        registration.refresh_from_db()
        response = _row_response(request, registration)
        trigger_toast(response, str(exc), "error")
        return response
    except RefundError as exc:
        registration.refresh_from_db()
        response = _row_response(request, registration)
        trigger_toast(response, f"{registration.first_name} was removed, but the refund failed: {exc}", "error")
        return response
    response = _row_response(request, registration)
    where = "waitlist" if was_waitlisted else "class"
    message = f"{registration.first_name} removed from the {where}."
    if refund is not None:
        if refund.status == PaymentRefund.Status.SUCCEEDED:
            message = f"{registration.first_name} removed from the class and refunded ${refund.amount_cents / 100:.2f}."
        else:
            message = f"{registration.first_name} removed from the class. Refund sent; Stripe is processing it."
    trigger_toast(response, message, "success")
    return response


@login_required
@require_POST
def registration_move(request: HttpRequest, pk: int) -> HttpResponse:
    """Move a student to another class from a roster row (teach + admin Registrations tabs).

    Gating is stricter than the other roster actions: actual admins may move
    anyone anywhere upcoming, but a non-admin must be the source class's own
    instructor (guild leads and staff who can otherwise manage the roster get a
    403), and their form only offers other
    upcoming classes they instruct, so a crafted POST at someone else's class
    fails validation. Plain POST + redirect: after a move the row belongs to a
    different roster, so an in-place row swap would render a stale table.
    """
    from django.core.exceptions import PermissionDenied

    from classes.forms import RegistrationMoveForm

    registration = get_object_or_404(Registration.objects.select_related("class_offering"), pk=pk)
    source = registration.class_offering
    view_as = getattr(request, "view_as", None)
    is_admin = view_as is not None and view_as.has_actual("admin")
    if is_admin:
        form = RegistrationMoveForm(request.POST, current=source, moving=registration)
    else:
        member = getattr(request.user, "member", None)
        if member is None or not source.teaches(member):
            raise PermissionDenied("You don't have access to move this registration.")
        form = RegistrationMoveForm(request.POST, current=source, instructor=member, moving=registration)
    if form.is_valid():
        actor = request.user if request.user.is_authenticated else None
        try:
            registration.move_to(form.cleaned_data["target"], actor=actor)
        except ValueError as exc:
            # One signup per person per class: the destination already holds one.
            messages.error(request, str(exc))
        else:
            messages.success(request, f"{registration.first_name} moved to {form.cleaned_data['target'].title}.")
    else:
        # Surface the form's own message ("That class is full.", invalid choice) — a
        # generic line would hide why the move bounced.
        first_error = next(iter(form.errors.values()))[0] if form.errors else "Could not move the student."
        messages.error(request, str(first_error))
    if is_admin:
        return redirect("classes:teach_class_registrations", pk=source.pk)
    return redirect("classes:teach_class_registrations", pk=source.pk)


@classes_admin_access_required
def admin_discount_codes(request: HttpRequest) -> HttpResponse:
    """Every discount code, searchable, with a Made by filter (#1184) on ``?made_by=<user pk>``.

    A ``made_by`` that is not a number lists every code, as an empty one does.
    """
    from membership.names import user_name_or_email

    # The Scope column reads the class title or the instructor's name per row (#764).
    codes = DiscountCode.objects.select_related("class_offering", "instructor")
    raw_made_by = request.GET.get("made_by", "")
    # isdecimal, not isdigit: "²" is a digit that int() refuses.
    made_by = int(raw_made_by) if raw_made_by.isdecimal() else None
    if made_by is not None:
        codes = codes.made_by(made_by)
    table = prepare_table(request, codes, search_fields=["code", "description"], default_sort="code")
    return render(
        request,
        "classes/admin/discount_codes.html",
        {
            "active_tab": "discount_codes",
            "makers": [(user.pk, user_name_or_email(user)) for user in DiscountCode.objects.makers()],
            "made_by": made_by,
            # The search box keeps the Made by choice, and clearing the search keeps it too.
            "search_preserved_fields": [("made_by", made_by)] if made_by is not None else [],
            "search_clear_url": f"made_by={made_by}" if made_by is not None else "",
            **table,
        },
    )


@classes_admin_access_required
def admin_discount_code_create(request: HttpRequest) -> HttpResponse:
    scoped_to: ClassOffering | None = None
    raw_class = request.GET.get("class") or request.POST.get("class")
    if raw_class:
        try:
            scoped_to = ClassOffering.objects.get(pk=int(raw_class))
        except (ClassOffering.DoesNotExist, ValueError, TypeError):
            scoped_to = None
    form = DiscountCodeForm(
        request.POST or None, scoped_to=scoped_to, created_by=request.user, offers_members_only=True
    )
    if request.method == "POST" and form.is_valid():
        code = form.save()
        messages.success(request, "Discount code created.")
        if scoped_to is not None:
            # ?made= puts "Make a QR or flyer with it" over the class's codes (#1452).
            return redirect(f"{reverse('classes:teach_class_discount_codes', args=[scoped_to.pk])}?made={code.pk}")
        return redirect("classes:admin_discount_codes")
    return render(
        request,
        "classes/admin/discount_code_form.html",
        {
            "active_tab": "discount_codes",
            "form": form,
            "mode": "create",
            "scoped_to": scoped_to,
        },
    )


@classes_admin_access_required
def admin_discount_code_edit(request: HttpRequest, pk: int) -> HttpResponse:
    code = get_object_or_404(DiscountCode, pk=pk)
    form = DiscountCodeForm(request.POST or None, instance=code, offers_members_only=True)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Discount code updated.")
        return redirect("classes:admin_discount_codes")
    return render(
        request,
        "classes/admin/discount_code_form.html",
        {"active_tab": "discount_codes", "form": form, "code": code, "mode": "edit"},
    )


@classes_admin_access_required
def admin_discount_code_delete(request: HttpRequest, pk: int) -> HttpResponse:
    code = get_object_or_404(DiscountCode, pk=pk)
    if request.method == "POST":
        code.delete()
        messages.success(request, "Discount code deleted.")
    return redirect("classes:admin_discount_codes")


@classes_admin_access_required
def admin_discount_code_reassign(request: HttpRequest, pk: int) -> HttpResponse:
    """The Re-assign modal's body (#764): where an existing code works.

    GET renders the form partial for the shared ``reassign-code`` modal to load over htmx; a
    plain GET (a history restore, a pasted URL) has no modal to land in and goes back to the
    list. A valid POST moves the code through :meth:`DiscountCode.reassign` and answers 204 +
    ``HX-Redirect`` to the list carrying the sentence as a success message (a non htmx POST
    gets that redirect outright); an invalid POST re-renders the partial into the modal body,
    so the error shows where the admin is looking.
    """
    code = get_object_or_404(DiscountCode.objects.select_related("class_offering", "instructor"), pk=pk)
    if request.method == "POST":
        form = DiscountCodeReassignForm(request.POST, code=code)
        if form.is_valid():
            form.save()
            messages.success(request, code.scope_sentence())
            if not wants_fragment(request):
                return redirect("classes:admin_discount_codes")
            response = HttpResponse(status=204)
            response["HX-Redirect"] = reverse("classes:admin_discount_codes")
            return response
    else:
        if not wants_fragment(request):
            return redirect("classes:admin_discount_codes")
        form = DiscountCodeReassignForm(code=code)
    return render(
        request,
        "classes/partials/discount_code_reassign_form.html",
        {"form": form, "code": code, "sentence": code.scope_sentence(future=True)},
    )


@login_required
@require_POST
def admin_discount_code_approve(request: HttpRequest, pk: int) -> HttpResponse:
    """Toggle a code's approval: admins and Discount Code Administrators only, enforced by
    ``DiscountCode.can_be_approved_by``."""
    code = get_object_or_404(DiscountCode, pk=pk)
    if not code.can_be_approved_by(request.user):
        return HttpResponseForbidden("You don't have permission to approve this discount code.")
    if code.is_approved:
        code.unapprove()
        messages.success(request, f"Discount code {code.code} unapproved.")
    else:
        code.approve(request.user)
        messages.success(request, f"Discount code {code.code} approved.")
    return redirect("classes:admin_discount_codes")


@classes_admin_access_required
def admin_registration_questions(request: HttpRequest) -> HttpResponse:
    table = prepare_table(
        request,
        # Delete's confirm says up front when answers keep a question in place (#1808).
        RegistrationQuestion.objects.annotate(
            has_answers=Exists(RegistrationAnswer.objects.filter(question=OuterRef("pk")))
        ),
        search_fields=["prompt"],
        default_sort="sort_order",
    )
    return render(
        request,
        "classes/admin/registration_questions.html",
        {"active_tab": "questions", **table},
    )


@classes_admin_access_required
def admin_registration_question_create(request: HttpRequest) -> HttpResponse:
    form = RegistrationQuestionForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Registration question created.")
        return redirect("classes:admin_registration_questions")
    return render(
        request,
        "classes/admin/registration_question_form.html",
        {"active_tab": "questions", "form": form, "mode": "create"},
    )


@classes_admin_access_required
def admin_registration_question_edit(request: HttpRequest, pk: int) -> HttpResponse:
    question = get_object_or_404(RegistrationQuestion, pk=pk)
    form = RegistrationQuestionForm(request.POST or None, instance=question)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Registration question updated.")
        return redirect("classes:admin_registration_questions")
    return render(
        request,
        "classes/admin/registration_question_form.html",
        {"active_tab": "questions", "form": form, "question": question, "mode": "edit"},
    )


@classes_admin_access_required
def admin_registration_question_delete(request: HttpRequest, pk: int) -> HttpResponse:
    question = get_object_or_404(RegistrationQuestion, pk=pk)
    if request.method == "POST":
        try:
            question.delete()
        except ProtectedError:
            # Its answers are kept (RegistrationAnswer.question is PROTECT), so only an unanswered one goes.
            messages.error(request, QUESTION_HAS_ANSWERS_ON_PAGE)
        else:
            messages.success(request, "Registration question deleted.")
    return redirect("classes:admin_registration_questions")


@classes_admin_access_required
def admin_settings_hub(request: HttpRequest) -> HttpResponse:
    """Landing page that groups the rarely-touched config areas."""
    return render(request, "classes/admin/settings_hub.html", {"active_tab": "settings"})


@admin_required
def admin_settings(request: HttpRequest) -> HttpResponse:
    settings_obj = ClassSettings.load()
    form = ClassSettingsForm(request.POST or None, instance=settings_obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Settings saved.")
        return redirect("classes:admin_settings")
    return render(
        request,
        "classes/admin/settings.html",
        {"active_tab": "settings", "form": form},
    )


@admin_required
def admin_teaching_page_settings(request: HttpRequest) -> HttpResponse:
    """The Teaching Marketing Page: every word of the Host a Class page, plus the money split."""
    settings_obj = ClassSettings.load()
    form = TeachingPageSettingsForm(request.POST or None, instance=settings_obj)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Teaching Marketing Page saved.")
        return redirect("classes:admin_teaching_page_settings")
    return render(
        request,
        "classes/admin/teaching_page_settings.html",
        {"active_tab": "teaching_page", "form": form},
    )


@admin_required
def admin_instructor_resources(request: HttpRequest) -> HttpResponse:
    """Instructor Resources: the links every instructor sees in a card on their Teaching page."""
    formset = InstructorResourceFormSet(request.POST or None, queryset=InstructorResource.objects.all(), prefix="links")
    if request.method == "POST" and formset.is_valid():
        cast(BaseInstructorResourceFormSet, formset).save_in_page_order()
        messages.success(request, "Instructor Resources saved.")
        return redirect("classes:admin_instructor_resources")
    return render(
        request,
        "classes/admin/instructor_resources.html",
        {"active_tab": "instructor_resources", "formset": formset},
    )
