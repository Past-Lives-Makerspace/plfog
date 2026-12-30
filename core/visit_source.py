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

pastlives.space tags its own links (``utm_source=website&utm_medium=homepage``), and that tag would
replace where the person really was before the website (#665 said "pastlives.space" when they had
searched Google). So the website keeps each visitor's FIRST landing on it and adds it to every link
into the portal (classes.pastlives.space, tours.pastlives.space) as four extra query parameters:

- ``pl_site``: the host of the page that sent them to pastlives.space (``document.referrer``), when
  it was another website. A host or a full address; only the host is kept.
- ``pl_source`` / ``pl_medium`` / ``pl_campaign``: the ``utm_*`` labels on the link they first
  landed on pastlives.space by.

When those arrive, they are the source, and the link's own ``utm_*`` tags become ``via``, the
way in ("website · homepage"; plain "website" for an untagged link). A ``pl_site`` that is
pastlives.space itself, or blank with no ``pl_source``, carries nothing, and the link is read as usual.
The script that adds them belongs to the website (WEBSITE tab); until it is live, nothing here changes.

A visit with neither, whose first page is someone's own booking page, is a shared link
(``booking-link`` / ``shared``): a Block Printing buyer texted theirs to a friend, who booked too.

Ad click IDs. Meta adds ``fbclid`` to the links in its ads and posts, Google Ads adds ``gclid``. Only
which kind arrived is kept (``click``: ``meta`` or ``google``), never the ID itself. A click ID on a
link with no ``utm_source`` is read as:

- ``fbclid``: source ``facebook`` (``instagram`` when Instagram sent them), medium ``paid_or_social``,
  because Meta adds it to an ordinary post's link too and the click does not say which it was.
- ``gclid``: source ``google``, medium ``cpc``; Google adds it only to ad clicks.

The session is not enough on its own (2026-12-29): it lasts two weeks, belongs to one host, and is gone
when the visitor clears it, so those sign-ups recorded no source at all. Beside it the portal keeps
a signed first-party cookie, ``pl_src``, for 90 days: the visitor's first touch (written once) and
their latest one, each in the shape the session holds. A sign-up whose session remembers nothing takes
the cookie's latest touch, and every sign-up takes the cookie's first touch. The cookie's domain is
``ATTRIBUTION_COOKIE_DOMAIN`` (``.pastlives.space`` in production, so every portal host shares it;
host-only elsewhere). A cookie that fails its signature or is not the expected shape is ignored.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.http import HttpRequest, HttpResponse

SESSION_KEY = "visit_source"
COOKIE_NAME = "pl_src"
COOKIE_SALT = "core.visit_source.pl_src"
COOKIE_MAX_AGE = 60 * 60 * 24 * 90
_TAGS = ("source", "medium", "campaign")
#: Hosts that are part of a sign-up rather than where someone came from (subdomains included).
NOT_A_SOURCE = ("stripe.com",)
#: The portal runs on subdomains of this; the bare domain (and www, which ``_site`` strips) is the public website.
PORTAL_PARENT = "pastlives.space"
#: Paths whose page load is a way in to the class pages. The classes host's front door 302s to
#: ``/classes/`` and the redirect drops the query, so its tags are read before it.
WAYS_IN = ("/classes/",)
FRONT_DOOR = "/"
#: A booker's own page (``/classes/my/<token>/``). Landing here first means the link was passed on.
SHARED_BOOKING = re.compile(r"^/classes/my/[^/]+/$")
_TAG_LIMIT, _SITE_LIMIT = 100, 253
#: The query parameters pastlives.space adds to links into the portal, by the tag each carries.
CARRIED_TAGS = {"source": "pl_source", "medium": "pl_medium", "campaign": "pl_campaign"}
CARRIED_SITE = "pl_site"
#: The ad click IDs read, by the kind kept. The ID itself is never stored.
CLICK_IDS = {"fbclid": "meta", "gclid": "google"}
#: What an untagged Meta click is recorded as: it may be an ad or an ordinary post, and Meta does not say.
META_CLICK_MEDIUM = "paid_or_social"
#: The registration fields :func:`stamp_visit_source` writes.
STAMPED_FIELDS = (
    "came_from_source",
    "came_from_medium",
    "came_from_campaign",
    "came_from_site",
    "came_via",
    "first_source",
    "first_medium",
    "first_campaign",
    "first_site",
    "click_id_kind",
)
_TOUCH_KEYS = ("source", "medium", "campaign", "site", "via", "click")


def _site(referrer: str) -> str:
    host = (urlsplit(referrer).hostname or "").lower().removeprefix("www.")
    return host[:_SITE_LIMIT]


def _carried(request: HttpRequest) -> dict[str, str] | None:
    """The first landing pastlives.space carried over, with the website's own link as ``via``, or None."""
    tags = {name: request.GET.get(param, "").strip()[:_TAG_LIMIT] for name, param in CARRIED_TAGS.items()}
    raw = request.GET.get(CARRIED_SITE, "").strip()
    # A bare host ("google.com") has no hostname to urlsplit until it is given the "//" of an address.
    site = _site(raw if "//" in raw else f"//{raw}") if raw else ""
    if site == PORTAL_PARENT or site.endswith(f".{PORTAL_PARENT}"):
        site = ""
    if tags["source"]:
        site = ""
    if not tags["source"] and not site:
        return None
    link = [request.GET.get(f"utm_{name}", "").strip() for name in _TAGS]
    via = " · ".join(part for part in link if part)[:_TAG_LIMIT] or "website"
    return {**tags, "site": site, "via": via, **_click(request)}


def _click(request: HttpRequest) -> dict[str, str]:
    """``{"click": kind}`` when the link carries an ad click ID, else nothing."""
    kind = next((kind for param, kind in CLICK_IDS.items() if request.GET.get(param, "").strip()), "")
    return {"click": kind} if kind else {}


def _from_click(kind: str, request: HttpRequest) -> dict[str, str]:
    """What an untagged ad click is recorded as (see the module docstring)."""
    if kind == "google":
        return {"source": "google", "medium": "cpc", "campaign": "", "site": "", "click": kind}
    referrer = _site(request.META.get("HTTP_REFERER", ""))
    platform = "instagram" if referrer == "instagram.com" or referrer.endswith(".instagram.com") else "facebook"
    return {"source": platform, "medium": META_CLICK_MEDIUM, "campaign": "", "site": "", "click": kind}


def _ours(host: str, request: HttpRequest) -> bool:
    here = request.get_host().split(":")[0].lower()
    portal = host.endswith(f".{PORTAL_PARENT}")
    return host == here or portal or any(host == d or host.endswith(f".{d}") for d in NOT_A_SOURCE)


def remember(request: HttpRequest) -> None:
    """Note on the session where this request came from, if it says."""
    carried = _carried(request)
    if carried is not None:
        request.session[SESSION_KEY] = carried
        return
    tags = {name: request.GET.get(f"utm_{name}", "").strip()[:_TAG_LIMIT] for name in _TAGS}
    click = _click(request)
    if tags["source"]:
        request.session[SESSION_KEY] = {**tags, "site": "", **click}
        return
    if click:
        request.session[SESSION_KEY] = _from_click(click["click"], request)
        return
    # A source this browser already has, in the session or the 90-day cookie, outranks an untagged guess.
    if SESSION_KEY in request.session or read_cookie(request).get("last"):
        return
    site = _site(request.META.get("HTTP_REFERER", ""))
    if site and not _ours(site, request):
        request.session[SESSION_KEY] = {"source": "", "medium": "", "campaign": "", "site": site}
    elif SHARED_BOOKING.match(request.path):
        # Someone's own booking page, opened with no tag and no sender, by a browser that has
        # no source yet: the booker sent the link to a friend (texts carry no referrer).
        request.session[SESSION_KEY] = {"source": "booking-link", "medium": "shared", "campaign": "", "site": ""}


def _touch(value: object) -> dict[str, str] | None:
    """A touch read back from the cookie, or None when it is not the shape this module writes."""
    if not isinstance(value, dict) or not value:
        return None
    if any(key not in _TOUCH_KEYS or not isinstance(item, str) for key, item in value.items()):
        return None
    return value


def read_cookie(request: HttpRequest) -> dict[str, dict[str, str]]:
    """The ``pl_src`` cookie's ``first`` and ``last`` touches, each present only when sound.

    Returns:
        ``{}`` for no cookie, a bad signature, an expired one, or a value of the wrong shape.
    """
    raw = request.COOKIES.get(COOKIE_NAME)
    if not raw:
        return {}
    try:
        value = signing.loads(raw, salt=COOKIE_SALT, max_age=COOKIE_MAX_AGE)
    except signing.BadSignature:
        # Tampered with, garbled or past 90 days: the visitor simply has no remembered source.
        return {}
    if not isinstance(value, dict):
        return {}
    touches = {name: _touch(value.get(name)) for name in ("first", "last")}
    return {name: touch for name, touch in touches.items() if touch is not None}


def _cookie_domain(request: HttpRequest) -> str | None:
    """``ATTRIBUTION_COOKIE_DOMAIN`` when it covers this host; a browser would drop the cookie otherwise."""
    domain = settings.ATTRIBUTION_COOKIE_DOMAIN
    if not domain:
        return None
    host = request.get_host().split(":")[0].lower()
    bare = domain.lstrip(".").lower()
    return domain if host == bare or host.endswith(f".{bare}") else None


def keep_in_cookie(request: HttpRequest, response: HttpResponse) -> None:
    """Write what the session now remembers to the 90-day cookie: the latest touch, and the first if it has none."""
    seen = request.session.get(SESSION_KEY)
    if not seen:
        return
    stored = read_cookie(request)
    kept = {"first": stored.get("first") or seen, "last": seen}
    if kept == stored:
        return
    response.set_cookie(
        COOKIE_NAME,
        signing.dumps(kept, salt=COOKIE_SALT, compress=True),
        max_age=COOKIE_MAX_AGE,
        domain=_cookie_domain(request),
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )


def stamp_visit_source(request: HttpRequest, registration: Any) -> None:
    """Copy what the session remembered, else the cookie's latest touch, onto an unsaved registration.

    The first touch comes from the cookie, or is the same as the latest when the cookie has none.
    """
    stored = read_cookie(request)
    seen = request.session.get(SESSION_KEY) or stored.get("last") or {}
    first = stored.get("first") or seen
    registration.came_from_source = seen.get("source", "")
    registration.came_from_medium = seen.get("medium", "")
    registration.came_from_campaign = seen.get("campaign", "")
    registration.came_from_site = seen.get("site", "")
    registration.came_via = seen.get("via", "")
    registration.first_source = first.get("source", "")
    registration.first_medium = first.get("medium", "")
    registration.first_campaign = first.get("campaign", "")
    registration.first_site = first.get("site", "")
    registration.click_id_kind = seen.get("click", "")


def stamp_if_blank(request: HttpRequest, registration: Any) -> None:
    """Stamp and save a saved registration that recorded no source when it was made.

    A resumed unfinished signup and a claimed waitlist place go on with the row made earlier,
    which may have been made before this browser had a source (2026-12-29). A source the row
    already has is never replaced.
    """
    if any(getattr(registration, name) for name in STAMPED_FIELDS):
        return
    stamp_visit_source(request, registration)
    if any(getattr(registration, name) for name in STAMPED_FIELDS):
        registration.save(update_fields=list(STAMPED_FIELDS))


class VisitSourceMiddleware:
    """Runs :func:`remember` on page loads under ``/classes/``, where every class link points, and on ``/``,
    and keeps the result in the 90-day cookie."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method != "GET" or not (request.path == FRONT_DOOR or request.path.startswith(WAYS_IN)):
            return self.get_response(request)
        remember(request)
        response = self.get_response(request)
        keep_in_cookie(request, response)
        return response
