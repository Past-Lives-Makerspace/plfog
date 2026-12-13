"""Hand the Google Analytics snippet what it must strip (``core.analytics``)."""

from __future__ import annotations

import json

from django import template
from django.utils.html import json_script
from django.utils.safestring import SafeString, mark_safe

from core.analytics import GA_SECRET_QUERY_PARAMS, ga_token_path_patterns

register = template.Library()


@register.simple_tag
def ga_token_paths() -> SafeString:
    """The token path patterns as a JSON script element the snippet reads before its first send."""
    return json_script(ga_token_path_patterns(), "pl-ga-token-paths")


@register.simple_tag
def ga_secret_params() -> SafeString:
    """The query parameters to strip, as a JavaScript array literal (fixed names, never user input)."""
    return mark_safe(json.dumps(list(GA_SECRET_QUERY_PARAMS)))  # noqa: S308  # constant tuple of identifiers
