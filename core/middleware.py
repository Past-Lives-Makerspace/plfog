"""Surface routing middleware for plfog.

Plfog answers to three kinds of hostname:

- ``members.pastlives.space`` (and local dev, Render preview):
  the full member application. ``request.surface == "members"``.
- ``classes.pastlives.space``: a public-only face that exposes the class catalog,
  class detail pages, registration, and self-serve registration management.
  Everything else (admin, billing, voting, settings, member directory, the
  classes admin/instructor dashboards, etc.) returns 404 from this surface.
  ``request.surface == "public"``. A retired public host (``book.pastlives.space``,
  ``PUBLIC_REDIRECT_HOSTS``) 301s every GET and HEAD to the same path on
  ``BOOK_BASE_URL`` and serves any other method as this surface.
- ``guilds.pastlives.space``: a public guild directory + guest guild pages.
  ``request.surface == "guilds"``. Only the guest-appropriate views in
  ``GUILDS_ALLOWED_VIEW_NAMES`` (plus allauth's ``account_*`` login views)
  resolve here; everything else 404s, so the guild editor / product / cart
  endpoints never leak onto the guest surface. Root redirects to ``/guilds/``.
- ``tours.pastlives.space``: facility tour booking for visitors (#948).
  ``request.surface == "tours"``. The root serves the booking page; only
  ``TOURS_ALLOWED_VIEW_NAMES`` (plus allauth's ``account_*`` sign in views) resolve,
  and the tour views themselves 404 on every other surface.

The middleware tags every request with ``request.surface`` so templates and
views can branch on the chrome they should render, and short-circuits any
request to a member-only path that arrives on the public surface.

Member auth (``/accounts/*``) is served on all surfaces. Session cookies are
host-only unless ``COOKIE_DOMAIN`` is set (production leaves it unset), so
login-in-place resolves on the guilds host with no extra plumbing. Setting
``COOKIE_DOMAIN=.pastlives.space`` would share one login across members, book
and guilds.

The root path on the public surface redirects to ``/classes/`` so the bare
domain lands on the catalog rather than the member hub home.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from urllib.parse import quote, urlsplit

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect, HttpResponseRedirect

logger = logging.getLogger(__name__)


class SiteConfigurationScopeMiddleware:
    """Read the site settings row at most once per request (#1436).

    ``SiteConfiguration.load()`` has over a hundred callers, and the context processors alone
    called it on every page; inside this scope it reads the row once, until a ``save()`` or a
    bulk ``update()`` writes it. The scope closes with the response, so nothing carries over to
    the next request, another thread or a background task. First in ``MIDDLEWARE``, so every
    other middleware is inside it.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        from core.models import site_configuration_request_scope

        with site_configuration_request_scope():
            return self.get_response(request)


class SurfaceMiddleware:
    """Route by hostname into one of five surfaces: signage, guilds, tours, public, or members."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        host = request.get_host().split(":", 1)[0].lower()
        public_hosts: set[str] = set(getattr(settings, "PUBLIC_HOSTS", []))

        host_redirect = self._host_redirect(request, host, public_hosts)
        if host_redirect is not None:
            return host_redirect

        guilds_hosts: set[str] = set(getattr(settings, "GUILDS_HOSTS", []))
        signage_hosts: set[str] = set(getattr(settings, "SIGNAGE_HOSTS", []))

        if host in signage_hosts:
            request.surface = "signage"  # type: ignore[attr-defined]
            short_circuit = self._handle_signage_surface(request)
            if short_circuit is not None:
                return short_circuit
            return self.get_response(request)

        if host in set(getattr(settings, "TOURS_HOSTS", [])):
            request.surface = "tours"  # type: ignore[attr-defined]
            self._handle_tours_surface(request)
            return self.get_response(request)

        if host in guilds_hosts:
            request.surface = "guilds"  # type: ignore[attr-defined]
            short_circuit = self._handle_guilds_surface(request)
            if short_circuit is not None:
                return short_circuit
            return self.get_response(request)

        # A retired public host's reads redirected above; its writes are served as the public site.
        public_hosts |= set(getattr(settings, "PUBLIC_REDIRECT_HOSTS", []))

        request.surface = "public" if host in public_hosts else "members"  # type: ignore[attr-defined]

        if request.surface == "public":  # type: ignore[attr-defined]
            short_circuit = self._handle_public_surface(request)
            if short_circuit is not None:
                return short_circuit
        else:
            short_circuit = self._handle_members_surface(request)
            if short_circuit is not None:
                return short_circuit

        return self.get_response(request)

    @staticmethod
    def _host_redirect(request: HttpRequest, host: str, public_hosts: set[str]) -> HttpResponse | None:
        """The redirect for a host that only forwards, or ``None`` when the request should be served."""
        # Redirect legacy pastlives.app URLs to the canonical members domain.
        if host in {"pastlives.app", "www.pastlives.app"}:
            qs = f"?{request.META['QUERY_STRING']}" if request.META.get("QUERY_STRING") else ""
            return HttpResponsePermanentRedirect(f"https://{settings.MEMBER_HOST}{request.path}{qs}")

        # calendar.pastlives.space is a pure vanity alias: every path 302s to the
        # community calendar (temporary, not 301, so the target can evolve without
        # fighting browser caches).
        if host in set(getattr(settings, "CALENDAR_REDIRECT_HOSTS", [])):
            return HttpResponseRedirect(f"https://{settings.MEMBER_HOST}/calendar/?public=1")

        # A retired public host (in PUBLIC_REDIRECT_HOSTS, not PUBLIC_HOSTS) 301s a read to the same
        # path on the class site. Only GET and HEAD: a form opened before the move must still
        # submit, and nothing that POSTs here may be lost to a redirect.
        retired_hosts = set(getattr(settings, "PUBLIC_REDIRECT_HOSTS", [])) - public_hosts
        if host in retired_hosts and request.method in ("GET", "HEAD"):
            return HttpResponsePermanentRedirect(f"{settings.BOOK_BASE_URL.rstrip('/')}{request.get_full_path()}")
        return None

    def _handle_guilds_surface(self, request: HttpRequest) -> HttpResponse | None:
        """Redirect the root to /guilds/ and gate every other path to an allowlist.

        Returns a redirect for ``/``; raises :class:`~django.http.Http404` for any
        path whose resolved view name is not guest-appropriate (so the guild editor,
        product/cart, and book-only account routes never render on ``.app``); returns
        ``None`` when the request may continue to the view.
        """
        from django.urls import Resolver404, resolve

        if request.path == "/":
            return HttpResponseRedirect("/guilds/")

        allowed: frozenset[str] = frozenset(getattr(settings, "GUILDS_ALLOWED_VIEW_NAMES", ()))
        try:
            match = resolve(request.path)
        except Resolver404:
            raise Http404("Not available on this surface.")
        # ``view_name`` carries the namespace (e.g. "account:lookup"), so allauth's
        # built-in ``account_*`` login views are allowed while the book-only
        # namespaced ``account:`` routes are not.
        if match.view_name in allowed or match.view_name.startswith("account_"):
            return None
        raise Http404("Not available on this surface.")

    @staticmethod
    def _handle_tours_surface(request: HttpRequest) -> None:
        """Serve the booking page at the root and gate every other path to an allowlist.

        The root is rewritten to the booking page's own path (``request.path`` stays ``/``, so
        the page's links and its form post back to the root). Raises
        :class:`~django.http.Http404` for any path whose view is not in
        ``TOURS_ALLOWED_VIEW_NAMES`` or allauth's ``account_*`` sign in views.
        """
        from django.urls import Resolver404, resolve, reverse

        if request.path_info == "/":
            request.path_info = reverse("tours_public:book")
        allowed: frozenset[str] = frozenset(getattr(settings, "TOURS_ALLOWED_VIEW_NAMES", ()))
        try:
            match = resolve(request.path_info)
        except Resolver404:
            raise Http404("Not available on this surface.")
        if match.view_name in allowed or match.view_name.startswith("account_"):
            return
        raise Http404("Not available on this surface.")

    def _handle_signage_surface(self, request: HttpRequest) -> HttpResponse | None:
        """Route the read-only kiosk surface: root → first zone, everything else gated.

        The root path redirects to the first enabled zone's player (by ``sort_order``);
        with zero zones it renders a friendly "no screens configured yet" holding page
        (HTTP 200, not a redirect loop). Every other path must resolve to a view name in
        ``SIGNAGE_ALLOWED_VIEW_NAMES`` (just the player + its poll target) — anything else
        raises :class:`~django.http.Http404`, so no member route ever renders on the
        signage host. Returns ``None`` when the request may continue to the view.
        """
        from django.urls import Resolver404, resolve

        if request.path == "/":
            from membership.models import SlideshowZone

            zone = SlideshowZone.objects.filter(is_enabled=True).order_by("sort_order", "name").first()
            if zone is not None:
                return HttpResponseRedirect(f"/{zone.slug}/")
            # Render WITHOUT the request-context chain: SurfaceMiddleware runs before
            # AuthenticationMiddleware, so request.user isn't set yet and the usual
            # context processors (billing tab, persona) would blow up. no_zones.html
            # needs only {% static %}, which works request-free.
            from django.template.loader import render_to_string

            return HttpResponse(render_to_string("signage/no_zones.html"))

        allowed: frozenset[str] = frozenset(getattr(settings, "SIGNAGE_ALLOWED_VIEW_NAMES", ()))
        try:
            match = resolve(request.path)
        except Resolver404:
            raise Http404("Not available on this surface.")
        if match.view_name in allowed:
            return None
        raise Http404("Not available on this surface.")

    def _handle_public_surface(self, request: HttpRequest) -> HttpResponse | None:
        """Apply the public surface's restrictions and redirects.

        Returns a response when the request should be short-circuited, or
        ``None`` to let it continue to the view.
        """
        path = request.path

        if path == "/":
            return HttpResponseRedirect("/classes/")

        # Allauth runs on both surfaces — session cookies scope to .pastlives.space
        # (see SESSION_COOKIE_DOMAIN in settings) so a login on book is recognised
        # on members. The templates branch chrome on is_public_surface.

        member_only_prefixes: tuple[str, ...] = tuple(getattr(settings, "MEMBER_ONLY_PATH_PREFIXES", ()))
        for prefix in member_only_prefixes:
            if path.startswith(prefix):
                raise Http404("Not available on this surface.")

        return None

    def _handle_members_surface(self, request: HttpRequest) -> HttpResponse | None:
        """Redirect public-only paths back to the book host.

        The members host serves the full member application. Paths like
        ``/account/`` only exist on the public surface — bouncing a member who
        typed the wrong host back to book is friendlier than a 404.
        """
        public_only_prefixes: tuple[str, ...] = tuple(getattr(settings, "PUBLIC_ONLY_PATH_PREFIXES", ()))
        if not public_only_prefixes:
            return None
        public_hosts = list(getattr(settings, "PUBLIC_HOSTS", []))
        if not public_hosts:
            return None
        book_host = public_hosts[0]
        for prefix in public_only_prefixes:
            if request.path.startswith(prefix):
                scheme = "https" if request.is_secure() else "http"
                query = f"?{request.META['QUERY_STRING']}" if request.META.get("QUERY_STRING") else ""
                return HttpResponseRedirect(f"{scheme}://{book_host}{request.path}{query}")
        return None


class ToastFlashMiddleware:
    """Carry Django messages across a redirect as a short-lived cookie.

    The member UI shows messages as toast notifications that JS drains from the
    page. That works for same-request renders and ordinary full-page redirects,
    but under htmx ``hx-boost`` a redirect's message-bearing render is not reliably
    the one swapped into the DOM, so the toast silently vanishes. A cookie survives
    every navigation kind, so for an *htmx* redirect we move pending messages into
    the ``pl_toast`` cookie for the destination page's toast script to read and
    clear.

    Scoped to htmx requests on purpose: ordinary navigations (public/login pages
    that render messages visibly, full-page member saves) keep Django's standard
    message flow untouched, and only the boosted path that would otherwise lose
    the message is rerouted through the cookie.
    """

    COOKIE = "pl_toast"

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        return self.process_response(request, self.get_response(request))

    def process_response(self, request: HttpRequest, response: HttpResponse) -> HttpResponse:
        # Only act on htmx-driven redirects: that is the path where the boosted
        # swap can drop the message. Consuming the storage here also stops it
        # rendering again on the destination, so the toast fires exactly once.
        is_htmx = request.headers.get("HX-Request") == "true"
        if is_htmx and 300 <= response.status_code < 400 and hasattr(request, "_messages"):
            from django.contrib.messages import get_messages

            pending = [{"message": str(m), "type": m.level_tag or "info"} for m in get_messages(request)]
            if pending:
                response.set_cookie(
                    self.COOKIE,
                    quote(json.dumps(pending)),
                    max_age=30,
                    samesite="Lax",
                    secure=request.is_secure(),
                    path="/",
                )
        return response


#: The public event pages a guest account is served on the members surface: one event's page,
#: its printable flyer, its Add to calendar file and the guest RSVP post, as a signed-out visitor has them (the page
#: renders for a guest as for a signed-out visitor). The members' one tap RSVP (``hub_event_rsvp``) stays members only,
#: and so does everything else under /events/ (its editor, Manage Events, the review queue, the photo endpoints).
GUEST_EVENT_URL_NAMES = frozenset({"hub_event_detail", "hub_event_flyer", "hub_event_ics", "hub_event_rsvp_guest"})


def _is_public_event_page(request: HttpRequest) -> bool:
    """Whether the request is for one of :data:`GUEST_EVENT_URL_NAMES`, by the URL it resolves to."""
    from django.urls import Resolver404, resolve

    try:
        match = resolve(request.path_info, getattr(request, "urlconf", None))
    except Resolver404:
        return False
    return match.url_name in GUEST_EVENT_URL_NAMES and not match.namespace


def _kiln_is_open() -> bool:
    """The kiln launch switch, read only for a locked-out guest (#691)."""
    from kiln.access import guest_may_use_kiln

    return guest_may_use_kiln()


class MemberLockoutMiddleware:
    """Keep a signed-in, locked-out member to the pages they may still use (#409).

    Sign-in on the members surface and the biometric unlock already refuse a former (or, by
    setting, suspended) member; this covers a session that is already open. It never logs
    anyone out: the session cookie is shared with the book site, where a former member keeps
    their class receipts.

    - Members surface: every request goes to the lockout page, except the lockout page itself,
      allauth's logout, ``/static/``, ``/health/`` and the changelog's entries (``/changelog/``).
    - Book surface: only ``settings.LOCKED_OUT_BOOK_PATH_PREFIXES`` is served, less
      ``settings.LOCKED_OUT_BOOK_BLOCKED_PREFIXES`` (registration management); anything else
      goes to the lockout page on book (``/accounts/`` is on that list, so it cannot loop).
    - Guilds and signage surfaces are guest surfaces with their own allowlists: untouched.
    - Two exceptions for a guest account on the members surface. The public event pages
      (``GUEST_EVENT_URL_NAMES``: one event's page, its flyer, its calendar file and the guest RSVP
      post) are served to a guest always, since a signed-out visitor already opens them. And (#691)
      while ``SiteConfiguration.kiln_tickets_open`` is on, a guest is served the kiln ticket pages
      (``/kiln/``), and every other gated members path sends them there instead of to the lockout
      page. While it is off, a guest is handled as above. Former and suspended members always are.
      The Holiday Bizarre HQ (``/hq/``) is for admins and guild officers only (#1307), so a guest
      is kept off it like any other members page.

    Runs after AuthenticationMiddleware and before MemberAgreementMiddleware, so a locked-out
    member is never bounced to the agreement. Cost: one Member lookup per authenticated
    request, the same cached ``request.user.member`` the agreement middleware and hub views
    read. The rule reads no SiteConfiguration; only a guest goes on to load it, for the kiln switch.
    """

    #: The changelog's entries (#1436) too: the lockout page's version badge opens it.
    MEMBERS_EXEMPT_PREFIXES = ("/static/", "/health/", "/changelog/")

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not request.user.is_authenticated or not self._is_gated(request):
            return self.get_response(request)

        from core.member_lockout import lockout_reason

        reason = lockout_reason(request.user)
        if reason is None:
            return self.get_response(request)

        from django.urls import reverse

        from core.htmx import wants_fragment
        from membership.models import Member

        locked_url = f"{reverse('account_locked')}?reason={reason}"
        if reason == Member.Status.GUEST and getattr(request, "surface", None) == "members":
            # The public event pages (one event, its flyer), which anyone signed out may open too.
            if _is_public_event_page(request):
                return self.get_response(request)
            if _kiln_is_open():
                # A guest (#691) may use the kiln pages and nothing else on the members
                # surface; any other page sends them back to their tickets.
                kiln_home = reverse("kiln:mine")
                if request.path.startswith(kiln_home):
                    return self.get_response(request)
                locked_url = kiln_home
        if wants_fragment(request):
            res = HttpResponse(status=200)
            res["HX-Redirect"] = locked_url
            return res
        return HttpResponseRedirect(locked_url)

    def _is_gated(self, request: HttpRequest) -> bool:
        """Whether this path, on this surface, is closed to a locked-out member."""
        from django.urls import reverse

        surface = getattr(request, "surface", None)
        path = request.path
        if surface == "members":
            open_paths = (reverse("account_locked"), reverse("account_logout"))
            return path not in open_paths and not path.startswith(self.MEMBERS_EXEMPT_PREFIXES)
        if surface == "public":
            if path.startswith(tuple(settings.LOCKED_OUT_BOOK_BLOCKED_PREFIXES)):
                return True
            return not path.startswith(tuple(settings.LOCKED_OUT_BOOK_PATH_PREFIXES))
        return False


#: Pages whose one public home is the members host (#1259): the event page, the calendar and Help. Read on the
#: classes host they 301 there, so a search engine knows each by one address.
MEMBERS_HOST_URL_NAMES = frozenset(
    {
        "hub_event_detail",
        "hub_community_calendar",
        "hub_help",
        "hub_help_category",
        "hub_help_article",
        "hub_help_search",
    }
)

#: The guild pages the guilds host serves to a signed out visitor (#1259). Read signed out on the members host
#: they 301 there; a signed in member keeps them on the members host, where the guild tools are.
GUILDS_HOST_URL_NAMES = frozenset(
    {"hub_guild_directory", "hub_guild_detail", "hub_guild_detail_by_id", "hub_guild_announcements"}
)


class CanonicalHostMiddleware:
    """301 a public page read on the wrong host to the host it belongs to, same path and query (#1259).

    - Classes host: :data:`MEMBERS_HOST_URL_NAMES` go to ``MEMBER_BASE_URL``, for everyone.
    - Members host (``MEMBER_HOST`` itself, so local dev and previews are untouched), signed out:
      :data:`GUILDS_HOST_URL_NAMES` go to ``GUILDS_BASE_URL``. That redirect depends on who is
      asking, so it carries ``no-store``: a browser that cached it would keep sending a member who
      once visited signed out away from their guild tools.

    Only GET and HEAD move; a form post is served where it lands. Runs after
    ``MemberLockoutMiddleware``, so a locked out member is sent to the lockout page first.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method not in ("GET", "HEAD"):
            return self.get_response(request)
        surface = getattr(request, "surface", None)
        if surface == "public":
            return self._redirect(request, MEMBERS_HOST_URL_NAMES, settings.MEMBER_BASE_URL, cacheable=True)
        host = request.get_host().split(":", 1)[0].lower()
        if surface == "members" and host == settings.MEMBER_HOST and not request.user.is_authenticated:
            return self._redirect(request, GUILDS_HOST_URL_NAMES, settings.GUILDS_BASE_URL, cacheable=False)
        return self.get_response(request)

    def _redirect(
        self, request: HttpRequest, url_names: frozenset[str], base_url: str, *, cacheable: bool
    ) -> HttpResponse:
        """The 301 to ``base_url`` when the request resolves to one of ``url_names``, else the page itself."""
        from django.urls import Resolver404, resolve
        from django.utils.cache import add_never_cache_headers

        try:
            match = resolve(request.path_info)
        except Resolver404:
            return self.get_response(request)
        if match.view_name not in url_names:
            return self.get_response(request)
        response = HttpResponsePermanentRedirect(f"{base_url}{request.get_full_path()}")
        if not cacheable:
            add_never_cache_headers(response)
        return response


class MemberAgreementMiddleware:
    """Redirects active members to the Member Agreement if required and not yet accepted."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    @staticmethod
    def _is_agreement_document(request: HttpRequest) -> bool:
        """Allow reading the configured document on this origin, without opening other routes."""
        from core.models import SiteConfiguration

        agreement = urlsplit(SiteConfiguration.load().member_agreement_url)
        current = urlsplit(request.build_absolute_uri())
        return (
            request.method in ("GET", "HEAD")
            and agreement.scheme == current.scheme
            and agreement.netloc == current.netloc
            and (agreement.path or "/") == current.path
            and agreement.query == current.query
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if not request.user.is_authenticated:
            return self.get_response(request)
        if getattr(request, "surface", None) != "members":
            return self.get_response(request)

        path = request.path
        if (
            path.startswith("/accounts/")
            or path.startswith("/admin/")
            or path.startswith("/api/")
            or path.startswith("/o/")
            or path.startswith("/health/")
            or path.startswith("/sw.js")
            or path.startswith("/manifest.json")
            or path == "/agreement/"
            or path == "/changelog/"
        ):
            return self.get_response(request)

        member = getattr(request.user, "member", None)
        if member and member.needs_member_agreement:
            if self._is_agreement_document(request):
                return self.get_response(request)

            from core.htmx import wants_fragment
            from django.urls import reverse
            from django.shortcuts import redirect
            import urllib.parse

            next_url = urllib.parse.quote(request.get_full_path())
            agreement_url = f"{reverse('hub_member_agreement')}?next={next_url}"
            if wants_fragment(request):
                from django.http import HttpResponse

                res = HttpResponse(status=200)
                res["HX-Redirect"] = agreement_url
                return res

            return redirect(agreement_url)

        return self.get_response(request)


#: ``request.surface`` to the surface a page view records (#1078). The kiosk (signage) is absent on purpose: it
#: is never a signed in member's page view.
PAGE_VIEW_SURFACES = {"members": "members", "public": "classes", "tours": "tours", "guilds": "guilds"}

#: The token the Android and iOS apps append to their user agent (``mobile/capacitor.config.ts``).
APP_USER_AGENT_TOKEN = "PastLivesApp"

#: Android WebView's own marker, the app flag's fallback until every installed app sends the token above.
#: Another app's in-app browser on Android carries it too.
ANDROID_WEBVIEW_MARKER = "; wv)"

#: View names that are never a page view: the health check Render polls.
#: The changelog's entries (#1436) are part of a page, not one.
PAGE_VIEW_SKIPPED_NAMES = frozenset({"health_check", "changelog_pages"})


def page_view_name(request: HttpRequest, response: HttpResponse) -> str:
    """The view name to log when this request was a signed in full page view, else ``""`` (#1078).

    A page view is a normal load or a boosted navigation of an HTML page that rendered (200).
    Never an htmx partial, a static or media file, the API, the health check, an anonymous
    visitor, or the kiosk. Only the view name is returned, never the path, ids or query string.
    """
    if request.method != "GET" or response.status_code != 200:
        return ""
    if not response.get("Content-Type", "").startswith("text/html"):
        return ""
    if request.headers.get("HX-Request") == "true" and request.headers.get("HX-Boosted") != "true":
        return ""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return ""
    if getattr(request, "surface", "") not in PAGE_VIEW_SURFACES:
        return ""
    static_prefixes = tuple(p for p in (settings.STATIC_URL, settings.MEDIA_URL) if p and p.startswith("/"))
    if static_prefixes and request.path.startswith(static_prefixes):
        return ""
    match = request.resolver_match
    if match is None or not match.view_name or match.view_name in PAGE_VIEW_SKIPPED_NAMES:
        return ""
    if match.route.startswith("api/"):
        return ""
    return match.view_name


def is_from_app(request: HttpRequest) -> bool:
    """Whether the request came from the Android or iOS app."""
    agent = request.headers.get("User-Agent", "")
    return APP_USER_AGENT_TOKEN in agent or ANDROID_WEBVIEW_MARKER in agent


class PageViewMiddleware:
    """Write one :class:`core.models.PageView` per signed in full page view (#1078).

    Runs after the response is built and costs one INSERT: the role comes from the
    ``request.view_as`` roles the ViewAs middleware already read (:meth:`PageView.role_value`).
    A failure to write is logged and swallowed, so the usage log can never fail or change a page.
    No savepoint is needed: requests are not atomic (``ATOMIC_REQUESTS`` is off), so a failed
    autocommit INSERT leaves nothing open behind it.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        try:
            view_name = page_view_name(request, response)
            if view_name:
                from core.models import PageView

                PageView.record(
                    user=request.user,
                    actual_roles=request.view_as.actual,  # type: ignore[attr-defined]
                    view_name=view_name,
                    surface=PAGE_VIEW_SURFACES[request.surface],  # type: ignore[attr-defined]
                    from_app=is_from_app(request),
                )
        except Exception:
            logger.exception("Could not record a page view")
        return response
