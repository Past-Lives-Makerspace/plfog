"""Template context processors for core app."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest


def registration_mode(request: HttpRequest) -> dict[str, bool]:
    """Add registration_is_open flag to template context."""
    from core.models import SiteConfiguration

    config = SiteConfiguration.load()
    return {"registration_is_open": config.registration_mode == SiteConfiguration.RegistrationMode.OPEN}


def app_version(request: HttpRequest) -> dict[str, Any]:
    """Add the app version to template context.

    Not the changelog itself: since #1436 a page carries an empty changelog container and the entries load from
    ``changelog_pages`` on first open.
    """
    from plfog.version import VERSION

    # The Spotlight's footer names the release as major.minor (#709): "Version 2.63".
    return {"app_version": VERSION, "app_version_short": ".".join(VERSION.split(".")[:2])}


def makerspace_wiki(request: HttpRequest) -> dict[str, str]:
    """Expose the external MediaWiki knowledge-base URL site-wide.

    The base template's "Wiki" sidebar link opens ``makerspace_wiki_url`` in a new tab.
    A blank setting hides the link (the template gates it on the truthy value).
    """
    return {"makerspace_wiki_url": settings.MAKERSPACE_WIKI_URL}


def knowledge_base(request: HttpRequest) -> dict[str, str]:
    """Expose the Knowledge Base URL to the sidebar.

    The KB is a separate application on a separate host, so there is no ``{% url %}`` for it and
    the sidebar needs the absolute address. A blank setting leaves the entry pointing nowhere,
    which is why the ``knowledge_base`` feature switch is what decides whether it is shown.
    """
    return {"knowledge_base_url": settings.KNOWLEDGE_BASE_URL}


def theme(request: HttpRequest) -> dict[str, str]:
    """Expose the theme cookie's domain scope to base.html's early inline script.

    The script writes the light/dark choice to the ``pl_theme`` cookie so an
    explicit choice survives navigation across subdomains of the registrable
    domain. Empty string → a host-only cookie (correct for local dev like
    ``pastlives.test``); ``THEME_COOKIE_DOMAIN=.pastlives.space`` lets the
    member hub and the class site share the choice.
    """
    return {"theme_cookie_domain": settings.THEME_COOKIE_DOMAIN}


def feature_flags(request: HttpRequest) -> dict[str, Any]:
    """Expose the Manage Features toggles site-wide (members + public).

    ``features`` is every member feature (``core.features``) as this visitor sees it, keyed by
    feature key: templates read ``features.voting.is_on`` / ``.is_soon`` / ``.is_hidden`` /
    ``.message``. It costs ONE query for the whole registry, which is why ``as_context`` exists
    rather than a lookup per key — a sidebar renders every key on every page in the app.

    On, Coming soon and Hidden apply to everyone, with no viewer-role branch: hiding a feature
    hides it from the sidebar for whoever is looking, and (for every feature but My Tab, which is
    functional) its pages stay reachable by URL. The one per visitor state is Admins and chosen
    people (#1815): ``core.features.features_for`` turns it into On or Hidden for this visitor,
    reading their chosen features in at most one more query.

    The flat booleans below are the switches that stay flat by design (class registration, Help,
    the demo toggles). ``wiki_enabled``, ``equipment_page_enabled``, ``host_a_workshop_enabled``
    and the My Tab boolean used to be among them and are now ``features.wiki``,
    ``features.equipment``, ``features.teach`` and ``features.my_tab``.

    ``spotlight_crawl_speed`` (#942) rides here because this processor already loads the row:
    Home's ticker and the Spotlight admin page's preview read it with no query of their own.
    """
    from core.features import features_for
    from core.models import SiteConfiguration

    config = SiteConfiguration.load()
    return {
        "features": features_for(request),
        "class_registration_enabled": config.class_registration_enabled,
        "class_registration_disabled_note": config.class_registration_disabled_note,
        "help_page_enabled": config.help_page_enabled,
        "instructor_discount_codes_enabled": config.instructor_discount_codes_enabled,
        "guild_welcome_email_enabled": config.guild_welcome_email_enabled,
        "late_cancel_fees_enabled": config.late_cancel_fees_enabled,
        "spotlight_crawl_speed": config.spotlight_crawl_speed,
    }


def brand(request: HttpRequest) -> dict[str, str]:
    """Expose the Site Settings -> Brand block site-wide (member hub, public, guest surfaces).

    Shaped like ``feature_flags``: one ``SiteConfiguration.load()`` per request, no caching,
    because that is what every config-backed processor in this module already does.
    ``brand_short_name`` / ``brand_legal_name`` fall back to the full name so a template never
    has to write the fallback, and ``brand_logo_url`` is empty when nothing is uploaded so the
    templates can pick the static mark with ``{% firstof %}``. ``brand_google_play_url`` /
    ``brand_app_store_url`` (#467) feed the "Get the app" badges on every page; a blank one
    means that store is not launched yet. Emails read the same two fields through the
    ``site_urls`` tags, because they render without a request.
    """
    from core.models import SiteConfiguration

    config = SiteConfiguration.load()
    website = config.org_website_url.rstrip("/")
    return {
        "brand_name": config.org_name,
        "brand_short_name": config.org_short_name or config.org_name,
        "brand_legal_name": config.org_legal_name or config.org_name,
        "brand_logo_url": config.org_logo.url if config.org_logo else "",
        "brand_primary_color": config.org_primary_color,
        "brand_support_email": config.org_support_email,
        "brand_website_url": website,
        "brand_website_display": urlsplit(website).netloc or website,
        "brand_google_play_url": config.google_play_url,
        "brand_app_store_url": config.app_store_url,
    }


def surface(request: HttpRequest) -> dict[str, str | bool]:
    """Expose which surface the request arrived on so templates can branch chrome.

    ``surface`` is ``"public"`` on classes.pastlives.space, ``"signage"`` on
    slideshow.pastlives.space, ``"tours"`` on tours.pastlives.space, and ``"members"``
    everywhere else (members host, local dev, Render preview); the retired guilds host
    never reaches a view (#1616). ``is_public_surface`` / ``is_signage_surface`` /
    ``is_tours_surface`` are the convenience booleans templates branch on;
    ``is_guest_surface`` is the unified "no member chrome" flag (true on classes and
    tours). ``signage_page_base`` / ``parent_template`` let shared and allauth templates
    pick their base via ``{% extends ... %}`` without forking the files.
    """
    value = getattr(request, "surface", "members")
    is_public = value == "public"
    is_signage = value == "signage"
    is_tours = value == "tours"
    return {
        "surface": value,
        "is_public_surface": is_public,
        "is_signage_surface": is_signage,
        "is_tours_surface": is_tours,
        "is_guest_surface": is_public or is_tours,
        "MEMBER_HOST": settings.MEMBER_HOST,
        "MEMBER_BASE_URL": getattr(settings, "MEMBER_BASE_URL", f"https://{settings.MEMBER_HOST}"),
        "BOOK_BASE_URL": getattr(settings, "BOOK_BASE_URL", "https://classes.pastlives.space"),
        "SIGNAGE_BASE_URL": getattr(settings, "SIGNAGE_BASE_URL", "https://slideshow.pastlives.space"),
        "TOURS_BASE_URL": getattr(settings, "TOURS_BASE_URL", "https://tours.pastlives.space"),
        "signage_page_base": "signage/base.html" if is_signage else "hub/base.html",
        "parent_template": (
            "tours/public/base.html" if is_tours else "classes/base_public.html" if is_public else "base.html"
        ),
    }


def environment(request: HttpRequest) -> dict[str, str]:
    """Expose which deployment is rendering (``ENVIRONMENT``) for anything that wants to print it.

    It comes straight from settings, so there is nothing to cache.
    """
    return {"ENVIRONMENT": settings.ENVIRONMENT}


def google_analytics(request: HttpRequest) -> dict[str, str]:
    """Expose the GA4 measurement ID on every page, the Django admin included.

    There is deliberately no path exclusion: FOG is measured end to end, so staff
    back-office activity is part of the picture. Templates gate the gtag block on the
    truthy value, so a blank measurement ID acts as "disabled" everywhere at once.
    """
    from core.models import SiteConfiguration

    return {"google_analytics_measurement_id": SiteConfiguration.load().google_analytics_measurement_id}


def meta_pixel(request: HttpRequest) -> dict[str, str]:
    """Expose ``META_PIXEL_ID`` on the public class and tour sites' own pages, and nowhere else.

    Unlike GA, which measures every surface, the pixel is for ads: it is blank on the members host,
    the Django admin, the class admin and teaching screens, a booked tour's pages, the tour kiosk,
    and a page whose address carries a token (``core.analytics.meta_pixel_serves``). A blank
    setting turns it off everywhere.
    """
    from core.analytics import meta_pixel_serves

    pixel_id = settings.META_PIXEL_ID
    if not pixel_id or not meta_pixel_serves(request.path, getattr(request, "surface", "members")):
        return {"meta_pixel_id": ""}
    return {"meta_pixel_id": pixel_id}


def notification_badge(request: HttpRequest) -> dict[str, int]:
    """Unread notification count for the topbar bell. 0 for anonymous users.

    ``request.user`` is read defensively. ``SurfaceMiddleware`` short-circuits member-only
    paths on the guest surfaces with an ``Http404`` *before* ``AuthenticationMiddleware``
    has run, and the themed ``templates/404.html`` renders every context processor — so on
    those responses the attribute does not exist yet. Same guard as ``persona`` below.
    """
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return {"unread_notification_count": 0}
    from core.models import Notification

    count = Notification.objects.filter(user=user, read_at__isnull=True).count()
    return {"unread_notification_count": count}


def persona(request: HttpRequest) -> dict[str, str | bool]:
    """Derive the active persona for the current request.

    Returns a single string in {"anon", "nonmember", "member", "instructor"} plus
    convenience booleans so templates can render banners and topbar variants
    without re-deriving. Cached on the request so it's safe to call from both
    the context processor and view code.

    The "member" persona is reserved for users whose Member record was imported
    from Airtable (``airtable_record_id`` set). Auto-created shell Members from
    the ``ensure_user_has_member`` signal — created for everyone who signs up
    on book.pastlives.space without paying dues — read as "nonmember" here.
    Airtable is the authoritative roster for real dues-paying members.
    """
    cached = getattr(request, "_persona", None)
    if cached is not None:
        return cached

    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        result: dict[str, str | bool] = {"persona": "anon", "is_member_persona": False, "is_instructor_persona": False}
        request._persona = result  # type: ignore[attr-defined]
        return result

    from membership.models import Member

    member = getattr(user, "member", None)
    is_active_member = bool(member and member.status == Member.Status.ACTIVE and member.airtable_record_id)
    is_instructor = bool(member and member.instructor_slug)

    if is_active_member:
        slug = "member"
    elif is_instructor:
        slug = "instructor"
    else:
        slug = "nonmember"

    result = {
        "persona": slug,
        "is_member_persona": is_active_member,
        "is_instructor_persona": is_instructor,
    }
    request._persona = result  # type: ignore[attr-defined]
    return result


def _apply_resume_step(request: HttpRequest, ctx: dict[str, Any]) -> None:
    """Fold a clamped ``?step=`` into the payload so a driven hop resumes mid-tour."""
    payload = ctx.get("tour_json")
    if not payload:
        return
    try:
        step = int(request.GET.get("step", "0"))
    except ValueError:
        step = 0
    last = len(payload["steps"]) - 1
    payload["resume_step"] = max(0, min(step, last)) if last >= 0 else 0


def tour_runtime(request: HttpRequest) -> dict[str, Any]:
    """Make a guided-tour payload available on every page a tour can land on.

    The single choke-point that decides, per request, whether the page emits a
    tour payload (so ``static/js/pl_tour.js`` can start, resume, or offer a tour):

    1. A ``?tour=<key>`` for an *eligible* member -> autostart/resume payload with
       a clamped ``resume_step`` (works on any page, which is what lets a driven
       multi-page hop re-hydrate). No ``TourState`` write.
    2. Otherwise, on a tour's entry page -> the usual offer/auto-offer guards
       (first eligible GET writes the ``offered`` row).
    3. Else nothing.

    ``request.user`` / ``request.resolver_match`` are read defensively: themed
    404s render every context processor before auth and URL resolution have run.
    """
    from core.tours import TOURS, tour_offer_context

    empty: dict[str, Any] = {
        "tour": None,
        "tour_json": None,
        "show_tour_offer": False,
        "tour_autostart": False,
    }
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return empty
    if getattr(request, "method", "GET") != "GET":
        # Tours only ride GET renders — a POST re-render (e.g. a form error) must
        # not write an ``offered`` row or emit a payload.
        return empty

    requested = request.GET.get("tour")
    if requested in TOURS:
        ctx = tour_offer_context(request, requested)
        if ctx["tour_autostart"]:
            _apply_resume_step(request, ctx)
            return ctx
        # Ineligible or foreign ?tour= — the param is ignored; fall through so an
        # entry page still shows its own offer.

    match = getattr(request, "resolver_match", None)
    if match is not None:
        for tour in TOURS.values():
            if tour.auto_offer and match.view_name == tour.entry_url_name:
                return tour_offer_context(request, tour.key)
    return empty


def guidance_show(request: HttpRequest) -> dict[str, Any]:
    """The control a ``?show=<key>`` arrival rings (#1051), for ``hub/base.html`` and ``guidance.js``.

    Open <feature> on a What's New entry lands on the feature's page with ``?show=<target>``; the
    page carries the entry's title and first bullet as ``#pl-guidance-show`` and the script rings
    the element marked ``data-guidance-target="<key>"``. Search (#1477) opens results the same way,
    so a key no entry names but a registered feature does rings too, under the feature's title and
    one line. Only on a signed in GET, only for a key in the help key grammar, and only for an entry
    or a feature this viewer may see (:func:`core.search.ring_payload`): anything else is ``None``,
    never an error, as a stale link should be.
    ``request.user`` is read defensively, as :func:`tour_runtime` does.
    """
    from core.help_registry import KEY_PATTERN
    from core.search import ring_payload

    user = getattr(request, "user", None)
    key = request.GET.get("show", "") if getattr(request, "method", "GET") == "GET" else ""
    if not key or user is None or not user.is_authenticated or not KEY_PATTERN.match(key):
        return {"guidance_show": None}
    return {"guidance_show": ring_payload(request, key)}
