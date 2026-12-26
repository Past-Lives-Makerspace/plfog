"""Hand the Meta Pixel snippet the rules for where it may send (``core.analytics``)."""

from __future__ import annotations

from django import template
from django.utils.html import json_script
from django.utils.safestring import SafeString

from core.analytics import (
    META_PIXEL_EXCLUDED_PREFIXES,
    META_PIXEL_PATH_PREFIX,
    META_PIXEL_SECRET_PARAMS,
    ga_token_path_patterns,
)

register = template.Library()


@register.simple_tag
def meta_pixel_rules() -> SafeString:
    """The class site's prefix, the staff prefixes, the secret parameters and token paths, as JSON."""
    return json_script(
        {
            "prefix": META_PIXEL_PATH_PREFIX,
            "excluded": list(META_PIXEL_EXCLUDED_PREFIXES),
            "params": list(META_PIXEL_SECRET_PARAMS),
            "tokenPaths": ga_token_path_patterns(),
        },
        "pl-meta-pixel-rules",
    )
