"""What the Google Analytics snippet must not send: secret link tokens, in a path or a query string.

A token in a URL is a key. ``/classes/my/<token>/`` cancels a seat, ``/tour/b/<token>/`` moves a
tour, ``/classes/review/<token>/`` opens a class for review. GA receives every page's address, so
``templates/includes/google_analytics.html`` replaces the token segment with ``redacted`` before a
page is sent. The routes are read from the URL configuration, not typed by hand: a hand list
missed ``/classes/my/<token>/`` for months while ``/tour/b/`` was covered
(code-testing ``bugs/2026-12-12-class-registration-tokens-reached-google-analytics.md``).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache

from django.urls import URLPattern, URLResolver, get_resolver

# A route parameter with one of these names is a secret unless GA_PUBLIC_TOKEN_ROUTES says otherwise.
SECRET_PARAM = re.compile(r"<(?:\w+:)?(?:token|code|key)>")

# Routes whose token is printed or public anyway, so per-page counts in GA are worth keeping.
GA_PUBLIC_TOKEN_ROUTES: dict[str, str] = {
    "p/<str:token>/": "A piece's public page: the token is printed on its QR label.",
    "p/<str:token>/buy/": "The same piece's buy button; the token is the label's.",
    "p/<str:token>/bought/": "The same piece's return page; Stripe's session_id is stripped as a parameter.",
    "p/<str:token>/label/": "The printable label that carries the token in plain sight.",
    "m/<str:code>/": "The wiki sticker short link: the code is printed on a machine.",
    "whats-new/seen/<str:key>/": "A changelog entry's key, the same for every member.",
    "manage/site-settings/automations/<slug:key>/": "An automation's fixed name on an admin page.",
}

# Query parameters that carry a token or a Stripe session; GA gets the URL without them.
GA_SECRET_QUERY_PARAMS: tuple[str, ...] = ("reg", "waitlist_token", "session_id")


def _routes(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[str]:
    for pattern in patterns:
        route = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _routes(pattern.url_patterns, route)
        else:
            yield route


def token_routes() -> list[str]:
    """Every route, mount prefix included and without the leading slash, with a secret parameter."""
    return sorted({route for route in _routes(get_resolver().url_patterns) if SECRET_PARAM.search(route)})


@lru_cache(maxsize=1)
def ga_token_path_patterns() -> list[str]:
    """Regex sources the snippet applies to a path: group 1 is the part kept, the next segment is the token.

    The whole path segment holding the secret goes, which also covers allauth's regex routes
    (``password/reset/key/<uidb36>-<key>/``). Written in the subset JavaScript and Python read
    alike, so the browser and the spec run the same pattern; the browser replaces a match with
    ``$1redacted``.
    """
    sources = set()
    for route in token_routes():
        if route in GA_PUBLIC_TOKEN_ROUTES:
            continue
        secret_at = SECRET_PARAM.search(route).start()  # type: ignore[union-attr]  # token_routes() matched it
        # Everything before the segment the secret sits in; "^" and "$" are the regex routes' anchors.
        kept = route[: route.rfind("/", 0, secret_at) + 1].replace("^", "").replace("$", "")
        segments = [
            "[^\\/]+" if ("<" in part or "(" in part) else re.escape(part).replace("\\-", "-")
            for part in kept.split("/")
        ]
        sources.add("^(\\/" + "\\/".join(segments) + ")[^\\/]+")
    return sorted(sources)


# The Meta Pixel measures our Meta ads on two public sites, each on its own host (``request.surface``):
# the class site (classes.pastlives.space) and the facility tour site (tours.pastlives.space). On each
# it runs on the visitor's own pages only: an exact path or a prefix, less the staff and token prefixes.
# Never the class admin or teaching screens, the staff registration actions, a booked tour's own pages
# (``/tour/b/<token>/``, which the token rules also catch), the tour kiosk, or sign in.
@dataclass(frozen=True)
class MetaPixelPages:
    """Where on one surface the pixel may run."""

    prefixes: tuple[str, ...]
    exact: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()


META_PIXEL_PAGES: dict[str, MetaPixelPages] = {
    "public": MetaPixelPages(
        prefixes=("/classes/",),
        excluded=("/classes/admin/", "/classes/teach/", "/classes/registrations/"),
    ),
    # The host's root is the booking page (day, time and form); /tour/booked/ is the confirmation.
    "tours": MetaPixelPages(prefixes=("/tour/",), exact=("/",), excluded=("/tour/b/",)),
}
# Query parameters that keep a page's address from Meta: free-text search, a prefilled email, and the
# tokens GA strips. Meta's script reads the address itself, so a page carrying one sends nothing.
META_PIXEL_SECRET_PARAMS: tuple[str, ...] = ("q", "email", *GA_SECRET_QUERY_PARAMS)


def meta_pixel_serves(path: str, surface: str = "public") -> bool:
    """Whether the Meta Pixel may run on ``path`` on ``surface``: one of its pages, carrying no token.

    Meta's script sends the page's address and cannot be handed a cleaned one, so a token in the path
    keeps the pixel off the page altogether. The browser applies the same rules on an hx-boost
    navigation (``templates/includes/meta_pixel.html``), where no request reaches this check.
    """
    pages = META_PIXEL_PAGES.get(surface)
    if pages is None or path.startswith(pages.excluded):
        return False
    if path not in pages.exact and not path.startswith(pages.prefixes):
        return False
    return not any(re.search(source, path) for source in ga_token_path_patterns())
