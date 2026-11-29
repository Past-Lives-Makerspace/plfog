"""``{% photo_viewer %}``: the attributes that make an element open the shared photo viewer (#1364).

``components/photo_viewer.html`` is included once, by ``hub/base.html``. Any element carrying these
attributes opens it on click, on the full size photos of its set in order (never a tile or a
thumbnail), starting at the one given. The click is wired with Alpine's ``$dispatch``, which reaches
the viewer's window listener from anywhere inside the hub body's Alpine scope, so a trigger needs
no component of its own.

Usage::

    {% load photo_viewer %}
    <button type="button" {% photo_viewer ticket.photos.all cover %} aria-label="...">...</button>
    <button type="button" {% photo_viewer page.floorplan_image.url %}>...</button>
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from django import template
from django.utils.html import format_html
from django.utils.safestring import SafeString

register = template.Library()


def _url(photo: Any) -> str:
    """A photo's full size URL: the string itself, or the ``image`` file's URL."""
    return photo if isinstance(photo, str) else str(photo.image.url)


@register.simple_tag
def photo_viewer(photos: str | Iterable[Any], start: Any = 0) -> SafeString:
    """Render ``data-photo-viewer``, ``data-photo-index`` and the click that opens the viewer.

    Args:
        photos: One URL, or photos carrying an ``image`` file (a kiln ticket's, a guild's gallery),
            in the order the viewer steps through them.
        start: Where the viewer opens: a position in ``photos``, or one of the photos themselves
            (a ticket's cover). ``None`` opens on the first.

    Raises:
        ValueError: ``start`` is a photo that is not one of ``photos``.
    """
    items = [photos] if isinstance(photos, str) else list(photos)
    if start is None:
        index = 0
    elif isinstance(start, int):
        index = start
    else:
        index = items.index(start)
    return format_html(
        'data-photo-viewer="{}" data-photo-index="{}" @click.prevent="$dispatch(\'pl-photo-viewer\')"',
        json.dumps([_url(photo) for photo in items]),
        index,
    )
