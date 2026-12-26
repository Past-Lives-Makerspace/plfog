"""Hand the Meta Pixel snippet the rules for where it may send (``core.analytics``)."""

from __future__ import annotations

from typing import Any

from django import template
from django.utils.html import json_script
from django.utils.safestring import SafeString

from core.analytics import META_PIXEL_PAGES, META_PIXEL_SECRET_PARAMS, ga_token_path_patterns

register = template.Library()


@register.simple_tag(takes_context=True)
def meta_pixel_rules(context: dict[str, Any]) -> SafeString:
    """This surface's pages (exact, prefixes, excluded), the secret parameters and token paths, as JSON.

    Only rendered where ``core.context_processors.meta_pixel`` set the ID, so the request's surface
    is one of ``META_PIXEL_PAGES``.
    """
    pages = META_PIXEL_PAGES[context["request"].surface]
    return json_script(
        {
            "exact": list(pages.exact),
            "prefixes": list(pages.prefixes),
            "excluded": list(pages.excluded),
            "params": list(META_PIXEL_SECRET_PARAMS),
            "tokenPaths": ga_token_path_patterns(),
        },
        "pl-meta-pixel-rules",
    )
