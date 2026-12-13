"""Where a visitor to the class pages came from, kept for their registration (Morlock, 2026-12-08).

Google Analytics loses most of this: a visitor who leaves for Stripe to pay comes back as a new visit,
and ad blockers hide others entirely. So the portal keeps it itself, on the visitor's own session.

What is kept, in order of preference:

- the ``utm_source`` / ``utm_medium`` / ``utm_campaign`` labels on a tagged link (every link PLM hands
  out carries them, e.g. ``?utm_source=craigslist``). The latest tagged link wins.
- otherwise the website that sent them, by host name only (``google.com``), never the full address,
  which can carry personal data. Only the first outside site of a visit is kept.

The portal's own hosts and Stripe's checkout are never a source: both are steps inside one sign-up.
The public website (pastlives.space, www included) IS a source: an untagged link there sends people
to the class pages, and counting it as ours left sign-ups with no source at all (2026-12-13).

A visit with neither, whose first page is someone's own booking page, is a shared link
(``booking-link`` / ``shared``): a Block Printing buyer texted theirs to a friend, who booked too.

Every page load on the class pages is also logged as a :class:`core.models.ClassVisit` (2026-12-13),
keyed by a random first-party cookie rather than the session, so a sign-up can show each page the
person opened before it, not only the latest tag. Bots, admin and teaching screens, htmx partials and
anything but a 200 or a redirect are skipped, and no IP address or user agent is kept.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from django.http import HttpRequest, HttpResponse

if TYPE_CHECKING:
    from django.urls import ResolverMatch

SESSION_KEY = "visit_source"
_TAGS = ("source", "medium", "campaign")
#: Hosts that are part of a sign-up rather than where someone came from (subdomains included).
NOT_A_SOURCE = ("stripe.com",)
#: The portal runs on subdomains of this; the bare domain (and www, which ``_site`` strips) is the public website.
PORTAL_PARENT = "pastlives.space"
#: Paths whose page load is a way in to the class pages. The classes host's front door 302s to
#: ``/classes/`` with its query kept (``SurfaceMiddleware``, which runs first), so its tags are read there.
WAYS_IN = ("/classes/",)
FRONT_DOOR = "/"
#: A booker's own page (``/classes/my/<token>/``). Landing here first means the link was passed on.
SHARED_BOOKING = re.compile(r"^/classes/my/[^/]+/$")
_TAG_LIMIT, _SITE_LIMIT = 100, 253

#: The first-party cookie naming a browser in the visit log; its value is a random id, nothing else.
VISITOR_COOKIE = "pl_visit"
VISITOR_MAX_AGE = 90 * 24 * 60 * 60
_VISITOR_ID = re.compile(r"^[A-Za-z0-9_-]{16,32}$")
#: Class screens for staff and instructors, not a visitor's way in.
NOT_A_VISIT = ("/classes/admin/", "/classes/teach/")
_BOT = re.compile(r"bot|crawler|spider|preview|plm-sublog", re.IGNORECASE)
_PATH_LIMIT = 300

logger = logging.getLogger(__name__)


def _site(referrer: str) -> str:
    host = (urlsplit(referrer).hostname or "").lower().removeprefix("www.")
    return host[:_SITE_LIMIT]


def _ours(host: str, request: HttpRequest) -> bool:
    here = request.get_host().split(":")[0].lower()
    portal = host.endswith(f".{PORTAL_PARENT}")
    return host == here or portal or any(host == d or host.endswith(f".{d}") for d in NOT_A_SOURCE)


def remember(request: HttpRequest) -> None:
    """Note on the session where this request came from, if it says."""
    tags = {name: request.GET.get(f"utm_{name}", "").strip()[:_TAG_LIMIT] for name in _TAGS}
    if tags["source"]:
        request.session[SESSION_KEY] = {**tags, "site": ""}
        return
    if SESSION_KEY in request.session:
        return
    site = _site(request.META.get("HTTP_REFERER", ""))
    if site and not _ours(site, request):
        request.session[SESSION_KEY] = {"source": "", "medium": "", "campaign": "", "site": site}
    elif SHARED_BOOKING.match(request.path):
        # Someone's own booking page, opened with no tag and no sender, by a browser that has
        # no source yet: the booker sent the link to a friend (texts carry no referrer).
        request.session[SESSION_KEY] = {"source": "booking-link", "medium": "shared", "campaign": "", "site": ""}


def stamp_visit_source(request: HttpRequest, registration: Any) -> None:
    """Copy what the session remembered onto an unsaved registration."""
    seen = request.session.get(SESSION_KEY) or {}
    registration.came_from_source = seen.get("source", "")
    registration.came_from_medium = seen.get("medium", "")
    registration.came_from_campaign = seen.get("campaign", "")
    registration.came_from_site = seen.get("site", "")


def _visitor(request: HttpRequest) -> str:
    """This browser's visitor id, or blank when it has none (or one this portal never minted)."""
    value = request.COOKIES.get(VISITOR_COOKIE, "")
    return value if _VISITOR_ID.match(value) else ""


def _journey_path(request: HttpRequest, match: ResolverMatch) -> str:
    """The page's path with any token in it hidden: a booking page's token can cancel the seat."""
    path = request.path
    for name, value in match.kwargs.items():
        if "token" in name:
            path = path.replace(str(value), "<token>")
    return path[:_PATH_LIMIT]


def _is_visit(request: HttpRequest, response: HttpResponse) -> bool:
    if request.method != "GET" or request.headers.get("HX-Request") or request.resolver_match is None:
        return False
    if not 200 <= response.status_code < 400 or _BOT.search(request.headers.get("User-Agent", "")):
        return False
    return request.path.startswith(WAYS_IN) and not request.path.startswith(NOT_A_VISIT)


def log_visit(request: HttpRequest, response: HttpResponse) -> None:
    """Write a :class:`core.models.ClassVisit` for this page load, minting the visitor cookie when absent."""
    if not _is_visit(request, response):
        return
    from core.models import ClassVisit

    visitor = _visitor(request)
    if not visitor:
        visitor = secrets.token_urlsafe(16)
        response.set_cookie(
            VISITOR_COOKIE,
            visitor,
            max_age=VISITOR_MAX_AGE,
            httponly=True,
            samesite="Lax",
            secure=request.is_secure(),
        )
    site = _site(request.META.get("HTTP_REFERER", ""))
    ClassVisit.objects.create(
        visitor=visitor,
        path=_journey_path(request, cast("ResolverMatch", request.resolver_match)),
        site="" if site and _ours(site, request) else site,
        utm_source=request.GET.get("utm_source", "").strip()[:_TAG_LIMIT],
        utm_medium=request.GET.get("utm_medium", "").strip()[:_TAG_LIMIT],
        utm_campaign=request.GET.get("utm_campaign", "").strip()[:_TAG_LIMIT],
    )


def attach_visits(request: HttpRequest, registration: Any) -> int:
    """Hand this browser's visits that no sign-up has claimed yet to ``registration``; returns how many."""
    visitor = _visitor(request)
    if not visitor:
        return 0
    from core.models import ClassVisit

    return ClassVisit.objects.filter(visitor=visitor, registration__isnull=True).update(registration=registration)


class VisitSourceMiddleware:
    """Runs :func:`remember` on page loads under ``/classes/``, where every class link points, and on ``/``.

    After the page is built it logs the load as a visit (:func:`log_visit`). A failure to write is
    logged and swallowed, so the visit log can never fail or change a page.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method == "GET" and (request.path == FRONT_DOOR or request.path.startswith(WAYS_IN)):
            remember(request)
        response = self.get_response(request)
        try:
            log_visit(request, response)
        except Exception:
            logger.exception("Could not record a class page visit")
        return response
