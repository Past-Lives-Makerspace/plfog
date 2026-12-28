"""Search every page, tab and setting from the top bar (#1477): the index one viewer may see.

The index is built from the registries, not kept as a second list: each feature in
:data:`core.guidance.GUIDANCE` is one entry with its title, where it lives, one line of what it
does, the extra words someone might type for it, the text of its steps and the URL to open, with
``?show=<target>`` when the feature names a control, so the arrival rings it (:func:`ring_payload`).
Part 2 adds each help key with a ``page`` (:class:`core.help_registry.HelpPage`), under its own
title and short text and ringing its ``data-help-key`` control, and each Admin Tools card the
viewer's tools page shows (:func:`hub.views.tools_page`), ringing the card. Part 3 adds each setting an admin
changes (:mod:`core.settings_search`), for admins alone: it opens the portal page and tab that edits it, or its
Django admin change page, and the arrival rings the row around its field (:func:`settings_entries`).

Who sees an entry mirrors each page's own gate. The viewer's audience keys come from
:attr:`core.whats_new.WhatsNew.audiences`, which reads ``request.view_as``, so a View As preview
gets the previewed role's index; but search reads ``admins`` only for the admin role (the
effective one), never for a member holding some capability, which What's New counts and the admin
pages do not. An admin is offered every feature. A feature whose page a permission opens names that
page's gate in ``requires`` (:data:`GATES`, the predicate the page's decorator uses, imported rather
than restated), and the gate alone decides; it lists nothing during a preview, since the gates
read the actual role. A feature whose page has nothing to open for this viewer (a guild tab for a
member in no guild) is left out, as What's New hides its Open button. The index only hides
entries: every page keeps its own gate.

Matching runs in the browser on this list (``static/js/search.js``), so it is served whole.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.apps import apps

from core.guidance import GUIDANCE, Guidance
from core.help_registry import HELP_KEYS
from core.whats_new import can_open, show_url, whats_new_for

if TYPE_CHECKING:
    from django.http import HttpRequest


def _tour_guide(request: HttpRequest) -> bool:
    """The Tours pages' test (``tour_guide_access_required``)."""
    from hub.view_as import has_tour_guide_access

    return has_tour_guide_access(request)


def _class_approver(request: HttpRequest) -> bool:
    """All Classes' test (``classes_review_access_required``): an admin or a Class Approver."""
    from hub.view_as import has_classes_review_access

    return has_classes_review_access(request)


def _events_approver(request: HttpRequest) -> bool:
    """Manage Events' test (``events_admin_access_required``): an admin or a Calendar Administrator."""
    from hub.view_as import has_events_admin_access

    return has_events_admin_access(request)


def _payments(request: HttpRequest) -> bool:
    """Payments and Reports' test (``payments_access_required``): a viewer whose payments scope is not empty."""
    from billing.scope import PaymentsScope

    return not PaymentsScope.for_request(request).is_empty


def _social_manager(request: HttpRequest) -> bool:
    """The Social Media team tabs' test (``social_manager_required``): an admin or a Social Media Manager."""
    from hub.view_as import has_social_manager_access

    return has_social_manager_access(request)


def _piece_sales(request: HttpRequest) -> bool:
    """Sell Your Work's test (``piece_sales_access_required``): an admin or an active member, while Piece sales is on."""
    from hub.view_as import has_piece_sales_access

    return has_piece_sales_access(request)


def _council_secretary(request: HttpRequest) -> bool:
    """Council Reminders' test (``council_secretary_required``): an admin or a Council Secretary."""
    from hub.view_as import has_council_secretary_access

    return has_council_secretary_access(request)


def _payee(request: HttpRequest) -> bool:
    """Settings' Payouts tab's test (``billing.payouts.settings_tab``): a payee while payouts are on."""
    from billing.payouts import is_payee, payouts_on

    member = whats_new_for(request).member
    return member is not None and payouts_on() and is_payee(request, member)


def _refund_authority(request: HttpRequest) -> bool:
    """The Refund button's test on Payments (``viewer_has_refund_authority``): refund authority over every payment."""
    from billing.scope import PaymentsScope
    from hub.view_as import has_refund_authority

    return has_refund_authority(request) and PaymentsScope.for_request(request).everything


def _reconciliation(request: HttpRequest) -> bool:
    """Reconciliation's own table (``not reconciliation_scoped``): the unscoped Reports, a Financials holder's (#1892)."""
    from billing.scope import PaymentsScope

    return PaymentsScope.for_request(request, reports=True).everything


def _event_reviewer(request: HttpRequest) -> bool:
    """Events Awaiting Review's test: guild leadership reviewing its own proposals; site wide reviewers go to Manage Events."""
    from hub.views import _reviewer_guild_scope

    scope = _reviewer_guild_scope(request)
    return scope.can_review and not scope.is_admin


def _composer(request: HttpRequest) -> bool:
    """Email Members' test (``_can_compose``): an admin, active guild staff, an instructor or anyone teaching a class."""
    from hub.views import _can_compose, _get_member

    return _can_compose(request, _get_member(request))


#: The gates a feature's ``requires`` may name, each the predicate its pages' decorator applies;
#: imported inside each, so hub and billing load only when a viewer's index is built.
GATES: dict[str, Callable[[HttpRequest], bool]] = {
    "tour-guide": _tour_guide,
    "class-approver": _class_approver,
    "events-approver": _events_approver,
    "payments": _payments,
    "social-manager": _social_manager,
    "piece-sales": _piece_sales,
    "council-secretary": _council_secretary,
    "payee": _payee,
    "refund-authority": _refund_authority,
    "reconciliation": _reconciliation,
    "event-reviewer": _event_reviewer,
    "composer": _composer,
}

#: Gates the admin role does not pass by itself: Payouts follows the viewer's own earnings (an admin who earns
#: nothing has no Payouts tab), an admin opening Events Awaiting Review is sent to Manage Events instead, and
#: Reconciliation needs Financials (#1892).
OWN_GATES = frozenset({"payee", "event-reviewer", "reconciliation"})


def _held(request: HttpRequest) -> frozenset[str]:
    """The viewer's audience keys as search reads them: What's New's, with ``admins`` for the admin role alone."""
    held = whats_new_for(request).audiences
    return held if request.view_as.is_admin else held - {"admins"}  # type: ignore[attr-defined]


@dataclass(frozen=True)
class SearchEntry:
    """One result search can offer: what it is called, where it lives, what it does and where it opens.

    ``target`` is the control the arrival rings, ``""`` for none; the URL already carries it. ``field`` is a
    setting's widget id (#1477 part 3): ``guidance.js`` puts ``target`` on the row around it before ringing.
    """

    key: str
    title: str
    where: str
    what: str
    keywords: tuple[str, ...]
    text: str
    url: str
    target: str = ""
    field: str = ""

    @classmethod
    def from_guidance(cls, guidance: Guidance, url: str) -> SearchEntry:
        """The entry for one feature or help key page, opening ``url`` (already resolved for the viewer).

        A feature whose key is also a help key (Discount Codes) rings that key's control when it names none.
        """
        target = guidance.target or (guidance.key if guidance.key in HELP_KEYS else "")
        return cls(
            key=guidance.key,
            title=guidance.title,
            where=guidance.where,
            what=guidance.what,
            keywords=guidance.keywords,
            text=" ".join(guidance.steps),
            url=show_url(url, target),
            target=target,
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


def help_pages() -> list[Guidance]:
    """Each help key with a page, shaped as a feature so one rule lists both; its own control is its target.

    A key that is also a feature's key is that feature's entry already, so it is not listed twice.
    """
    pages = []
    for key, help_entry in HELP_KEYS.items():
        if "page" not in help_entry or key in GUIDANCE:
            continue
        page = help_entry["page"]
        pages.append(
            Guidance(
                key=key,
                title=help_entry["title"],
                url_name=page.url_name,
                steps=(),
                audiences=page.audiences,
                url_kwargs=page.url_kwargs,
                query=page.query,
                target=key,
                keywords=page.keywords,
                summary=help_entry["short_text"],
                requires=page.requires,
            )
        )
    return pages


def tool_entries(request: HttpRequest) -> list[SearchEntry]:
    """Every Admin Tools card the viewer's tools page shows, opening that page with the card ringed."""
    from django.urls import reverse

    from hub.views import tools_page

    page = tools_page(request)
    if page is None:
        return []
    url = reverse("hub_admin_tools")
    return [
        SearchEntry(
            key=card.search_key,
            title=card.title,
            where=f"{page.title} › {page.section_name(section)}",
            what=card.summary,
            keywords=card.keywords,
            text="",
            url=show_url(url, card.target),
            target=card.target,
        )
        for section, cards in page.sections.items()
        for card in cards
    ]


def settings_entries(request: HttpRequest) -> list[SearchEntry]:
    """Every setting an admin may change, for the admin role alone (a View As preview gets none).

    A portal setting opens its page and tab, which every admin reaches, while that page draws its form; one only the
    Django admin edits needs the admin site and the model admin's change permission, as its change page does.
    """
    from django.contrib import admin

    from core.settings_search import indexed_settings

    if not request.view_as.is_admin:  # type: ignore[attr-defined]
        return []
    news = whats_new_for(request)
    drawn: dict[Callable[[], bool], bool] = {}
    changes: dict[str, bool] = {}
    entries = []
    for setting in indexed_settings():
        editor = setting.editor
        if editor is None:
            label = setting.label.rsplit(".", 1)[0]
            if label not in changes:
                model_admin = admin.site._registry[apps.get_model(label)]
                changes[label] = admin.site.has_permission(request) and model_admin.has_change_permission(request)
            if not changes[label]:
                continue
        elif editor.when is not None:
            if editor.when not in drawn:
                drawn[editor.when] = editor.when()
            if not drawn[editor.when]:
                continue
        url = news.guidance_url(setting.guidance)
        if url:
            entries.append(
                SearchEntry(
                    key=setting.key,
                    title=setting.title,
                    where=setting.where,
                    what=setting.what,
                    keywords=setting.keywords,
                    text="",
                    url=show_url(url, setting.key),
                    target=setting.key,
                    field=setting.widget,
                )
            )
    return entries


def index_for(request: HttpRequest) -> list[SearchEntry]:
    """Every entry the request's viewer may reach, in registry order; empty for anyone What's New is not for."""
    news = whats_new_for(request)
    if not news.audiences:
        return []
    view_as = request.view_as  # type: ignore[attr-defined]
    held = _held(request)
    admitted: dict[str, bool] = {}

    def offered(guidance: Guidance) -> bool:
        if view_as.is_admin and guidance.requires not in OWN_GATES:
            return True
        if guidance.requires:
            if view_as.is_previewing:
                return False
            if guidance.requires not in admitted:
                admitted[guidance.requires] = GATES[guidance.requires](request)
            return admitted[guidance.requires]
        return not held.isdisjoint(guidance.audiences)

    entries = []
    for guidance in [*GUIDANCE.values(), *help_pages()]:
        url = news.guidance_url(guidance) if offered(guidance) else ""
        if url:
            entries.append(SearchEntry.from_guidance(guidance, url))
    return entries + tool_entries(request) + settings_entries(request)


def ring_payload(request: HttpRequest, key: str) -> dict[str, str] | None:
    """What a page rings for ``?show=<key>``, for this viewer only, or ``None``.

    The newest What's New entry naming ``key`` as its target, when the viewer may open it by
    search's reading of their audiences (an admin may open every entry; a capability holder is not
    an admin), carries its title and first bullet; else an entry in the viewer's own index
    (:func:`index_for`) ringing ``key`` carries its title and one line. A key for anything the
    viewer may not see rings nothing, so ``#pl-guidance-show`` never names it.
    """
    news = whats_new_for(request)
    if not news.audiences:
        return None
    sees_all = request.view_as.is_admin  # type: ignore[attr-defined]
    held = _held(request)
    for entry in news.entries:
        if entry.target == key and (sees_all or can_open(entry, held)):
            return {"target": key, "title": entry.title, "body": entry.changes[0]}
    for found in index_for(request):
        if found.target == key:
            payload = {"target": key, "title": found.title, "body": found.what}
            return {**payload, "field": found.field} if found.field else payload
    return None
