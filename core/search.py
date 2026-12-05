"""Search every page, tab and setting from the top bar (#1477): the index one viewer may see.

The index is built from :data:`core.guidance.GUIDANCE`, not kept as a second list: each feature
is one entry with its title, where it lives, one line of what it does, the extra words someone
might type for it, the text of its steps and the URL to open, with ``?show=<target>`` when the
feature names a control, so the arrival rings it (:func:`show_payload`).

Who sees an entry follows What's New: the viewer's audience keys come from
:attr:`core.whats_new.WhatsNew.audiences`, which reads ``request.view_as``, so a View As
preview gets the previewed role's index. A feature lists when it shares an audience with the
viewer; an admin (by the effective role) is offered every feature. A feature whose page has
nothing to open for this viewer (a guild tab for a member in no guild) is left out, as What's New
hides its Open button. The index only hides entries: every page keeps its own gate.

Matching runs in the browser on this list (``static/js/search.js``), so it is served whole.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.guidance import GUIDANCE, Guidance
from core.whats_new import show_url, whats_new_for

if TYPE_CHECKING:
    from django.http import HttpRequest


@dataclass(frozen=True)
class SearchEntry:
    """One result search can offer: what it is called, where it lives, what it does and where it opens."""

    key: str
    title: str
    where: str
    what: str
    keywords: tuple[str, ...]
    text: str
    url: str

    @classmethod
    def from_guidance(cls, guidance: Guidance, url: str) -> SearchEntry:
        """The entry for one registered feature, opening ``url`` (already resolved for the viewer)."""
        return cls(
            key=guidance.key,
            title=guidance.title,
            where=guidance.where,
            what=guidance.what,
            keywords=guidance.keywords,
            text=" ".join(guidance.steps),
            url=show_url(url, guidance.target or ""),
        )

    def as_json(self) -> dict[str, Any]:
        """The entry as ``search.js`` reads it."""
        return {
            "key": self.key,
            "title": self.title,
            "where": self.where,
            "what": self.what,
            "keywords": list(self.keywords),
            "text": self.text,
            "url": self.url,
        }


def index_for(request: HttpRequest) -> list[SearchEntry]:
    """Every entry the request's viewer may reach, in registry order; empty for anyone What's New is not for."""
    news = whats_new_for(request)
    held = news.audiences
    if not held:
        return []
    sees_all = request.view_as.is_admin  # type: ignore[attr-defined]
    entries = []
    for guidance in GUIDANCE.values():
        if not sees_all and held.isdisjoint(guidance.audiences):
            continue
        url = news.feature_url(guidance.key)
        if url:
            entries.append(SearchEntry.from_guidance(guidance, url))
    return entries


def show_payload(key: str) -> dict[str, str] | None:
    """What a page rings for a ``?show=<key>`` search opened: the feature naming ``key`` as its target, else ``None``.

    The popover carries the feature's title and its one line. What's New's own payload
    (:func:`core.whats_new.show_payload`) is asked first, so an entry's words win when both exist.
    """
    for guidance in GUIDANCE.values():
        if guidance.target == key:
            return {"target": key, "title": guidance.title, "body": guidance.what}
    return None
