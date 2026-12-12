"""The open classes feed: JSON the pastlives.space homepage reads for its Classes carousel.

The homepage is a Squarespace site on another origin, so it fetches this from the browser.
It carries only what a class's public page already shows: no seat counts, no instructor
contact. Spec: plm-website ``specs/classes-feed.md``.
"""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.views.decorators.http import require_safe

from classes.grouping import catalog_key
from classes.models import ClassOffering
from classes.templatetags.classes_tags import strip_date_suffix

# A carousel, not a catalog: the homepage shows a handful and links to the rest.
FEED_LIMIT = 24

# The sites allowed to read the feed from a browser. The Squarespace editor preview
# renders the homepage on its own origin, so it needs the same answer to show the carousel.
FEED_ORIGINS = frozenset(
    {
        "https://www.pastlives.space",
        "https://pastlives.space",
        "https://pastlives-site-design-edit.squarespace.com",
    }
)

# Five minutes: a class that closes leaves the homepage within that, and a busy
# homepage costs one query per visitor's browser per five minutes at most.
FEED_MAX_AGE = 300


def _entry(run: ClassOffering, request: HttpRequest) -> dict[str, Any]:
    """One carousel card: the class as its soonest open run shows it."""
    flexible = run.is_flexible
    image = run.hero_image_url
    return {
        "title": strip_date_suffix(run.title),
        "url": run.public_url,
        "image": request.build_absolute_uri(image) if image else "",
        # No alt text is stored for a class's hero photo; the card's title says what it is.
        "image_alt": "",
        "image_position": run.hero_object_position,
        # A book-any-time class has no first date, whatever session rows it still carries.
        "starts_at": None if flexible else timezone.localtime(run.first_session_at).isoformat(),
        "sessions": 1 if flexible else len(run.sessions.all()),
        "flexible": flexible,
        "category": run.category.name,
    }


@require_safe
def open_classes_feed(request: HttpRequest) -> JsonResponse:
    """GET /classes/feed/open.json: one entry per class open for sign-up, soonest first.

    ``registration_open()`` holds every rule (published, public, no demo, first session still
    ahead and before its cutoff, a flexible window still open). A class with several open runs
    is one entry, its soonest. Book-any-time classes come after every dated one.
    """
    runs = (
        ClassOffering.objects.registration_open()
        .select_related("category", "class_record")
        .prefetch_related("sessions")
    )
    soonest: dict[str, ClassOffering] = {}
    for run in runs:
        soonest.setdefault(catalog_key(run), run)
    # sorted() is stable, so each half keeps registration_open()'s soonest-first order.
    ordered = sorted(soonest.values(), key=lambda run: run.is_flexible)[:FEED_LIMIT]

    response = JsonResponse(
        {
            "generated_at": timezone.localtime().isoformat(),
            "classes": [_entry(run, request) for run in ordered],
        }
    )
    patch_cache_control(response, public=True, max_age=FEED_MAX_AGE)
    origin = request.headers.get("Origin", "")
    if origin in FEED_ORIGINS:
        response["Access-Control-Allow-Origin"] = origin
    # The answer differs by Origin, so a shared cache must not hand one site's copy to another.
    patch_vary_headers(response, ["Origin"])
    return response
