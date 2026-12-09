"""Where a visitor to the class pages came from, kept for their registration (Morlock, 2026-12-08).

Google Analytics loses most of this: a visitor who leaves for Stripe to pay comes back as a new visit,
and ad blockers hide others entirely. So the portal keeps it itself, on the visitor's own session.

What is kept, in order of preference:

- the ``utm_source`` / ``utm_medium`` / ``utm_campaign`` labels on a tagged link (every link PLM hands
  out carries them, e.g. ``?utm_source=craigslist``). The latest tagged link wins.
- otherwise the website that sent them, by host name only (``google.com``), never the full address,
  which can carry personal data. Only the first outside site of a visit is kept.

Our own hosts and Stripe's checkout are never a source: both are steps inside one sign-up.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from django.http import HttpRequest, HttpResponse

SESSION_KEY = "visit_source"
_TAGS = ("source", "medium", "campaign")
#: Hosts that are part of a sign-up rather than where someone came from (subdomains included).
NOT_A_SOURCE = ("pastlives.space", "stripe.com")
_TAG_LIMIT, _SITE_LIMIT = 100, 253


def _site(referrer: str) -> str:
    host = (urlsplit(referrer).hostname or "").lower().removeprefix("www.")
    return host[:_SITE_LIMIT]


def _ours(host: str, request: HttpRequest) -> bool:
    here = request.get_host().split(":")[0].lower()
    return host == here or any(host == d or host.endswith(f".{d}") for d in NOT_A_SOURCE)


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


def stamp_visit_source(request: HttpRequest, registration: Any) -> None:
    """Copy what the session remembered onto an unsaved registration."""
    seen = request.session.get(SESSION_KEY) or {}
    registration.came_from_source = seen.get("source", "")
    registration.came_from_medium = seen.get("medium", "")
    registration.came_from_campaign = seen.get("campaign", "")
    registration.came_from_site = seen.get("site", "")


class VisitSourceMiddleware:
    """Runs :func:`remember` on page loads under ``/classes/``, where every class link points."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method == "GET" and request.path.startswith("/classes/"):
            remember(request)
        return self.get_response(request)
