"""Search every page, tab and setting from the top bar (#1477): the index one viewer may see.

The index is built from :data:`core.guidance.GUIDANCE`, not kept as a second list: each feature
is one entry with its title, where it lives, one line of what it does, the extra words someone
might type for it, the text of its steps and the URL to open, with ``?show=<target>`` when the
feature names a control, so the arrival rings it (:func:`ring_payload`).

Who sees an entry follows What's New: the viewer's audience keys come from
:attr:`core.whats_new.WhatsNew.audiences`, which reads ``request.view_as``, so a View As
preview gets the previewed role's index. A feature lists when it shares an audience with the
viewer; an admin (by the effective role) is offered every feature. A feature that names a gate
in ``requires`` lists only for a viewer that gate admits (:data:`GATES`, the page's own predicate,
imported rather than restated). A feature whose page has
nothing to open for this viewer (a guild tab for a member in no guild) is left out, as What's New
hides its Open button. The index only hides entries: every page keeps its own gate.

Matching runs in the browser on this list (``static/js/search.js``), so it is served whole.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.guidance import GUIDANCE, Guidance
from core.whats_new import can_open, show_url, whats_new_for

if TYPE_CHECKING:
    from django.http import HttpRequest


def _tour_guide(request: HttpRequest) -> bool:
    """The Tours pages' own test (``tour_guide_access_required``), imported here so hub loads only when asked."""
    from hub.view_as import has_tour_guide_access

    return has_tour_guide_access(request)


#: The gates a feature's ``requires`` may name, each the predicate its pages' decorator applies.
GATES: dict[str, Callable[[HttpRequest], bool]] = {"tour-guide": _tour_guide}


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
    admitted: dict[str, bool] = {}
    entries = []
    for guidance in GUIDANCE.values():
        if not sees_all and held.isdisjoint(guidance.audiences):
            continue
        if guidance.requires:
            if guidance.requires not in admitted:
                admitted[guidance.requires] = GATES[guidance.requires](request)
            if not admitted[guidance.requires]:
                continue
        url = news.feature_url(guidance.key)
        if url:
            entries.append(SearchEntry.from_guidance(guidance, url))
    return entries


def ring_payload(request: HttpRequest, key: str) -> dict[str, str] | None:
    """What a page rings for ``?show=<key>``, for this viewer only, or ``None``.

    The newest What's New entry naming ``key`` as its target, when the viewer may open it (an admin
    may open every entry), carries its title and first bullet; else a feature in the viewer's own
    index (:func:`index_for`) naming ``key`` carries its title and one line. A key for a feature or
    entry the viewer may not see rings nothing, so ``#pl-guidance-show`` never names it.
    """
    news = whats_new_for(request)
    sees_all = bool(getattr(getattr(request, "view_as", None), "is_admin", False))
    for entry in news.entries:
        if entry.target == key and (sees_all or can_open(entry, news.audiences)):
            return {"target": key, "title": entry.title, "body": entry.changes[0]}
    reachable = {entry.key for entry in index_for(request)}
    for guidance in GUIDANCE.values():
        if guidance.target == key and guidance.key in reachable:
            return {"target": key, "title": guidance.title, "body": guidance.what}
    return None
