"""Top bar search (#1477): the viewer's index as JSON, which ``static/js/search.js`` matches in the browser.

``GET /search/index/`` serves :func:`core.search.index_for` for the signed in viewer, already
filtered to what they may reach (by the effective role, so a View As preview gets its own index).
It is never cached: the list changes with the viewer and their preview.
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.search import index_for


@login_required
@require_GET
@never_cache
def hub_search_index(request: HttpRequest) -> JsonResponse:
    """The entries search may offer this viewer."""
    return JsonResponse({"entries": [entry.as_json() for entry in index_for(request)]})
