"""Declared registry of every member feature an admin can switch off — one source of truth.

**The switch owns the sidebar and nothing else, with ONE exception: My Tab.** For every other
feature it is purely cosmetic.

Four states. ``ON`` is today's entry, byte for byte. ``SOON`` still renders the entry,
inert, revealing the admin's own message on hover and on keyboard focus. ``HIDDEN`` removes it.
``CHOSEN`` ("Admins and chosen people", #1815) is ON for admins and the members an admin added
(:class:`core.models.FeatureAccess`) and HIDDEN for everyone else, and it is the one state that
closes pages: see "The chosen people state" below.

For the cosmetic features no route is gated, for anyone. A saved URL keeps working in every
state — that is intended, not a gap. Jo: *"They can still use the tools if they have the URLs
saved but this is purely cosmetic."* So **Hidden is not a security boundary and must never be
used as one**: nothing here withholds a feature that must not be reached. This replaced an
earlier design in which both off states 404'd every route in the family;
``wiki_feature_required`` and ``equipment_feature_required`` were that behaviour for two
features and are gone with it.

**My Tab is the one functional switch** (#416). It absorbed the old ``SiteConfiguration`` My Tab boolean,
which was always the kill switch for tab billing, not a sidebar toggle. ON is that boolean's
True; SOON and HIDDEN are both its False, everywhere: ``bill_tabs`` exits, admin charges and
charge notifications stop, Tab History redirects home, My Tab shows only the member's credit (#1490
part 3: the page and its sidebar entry stay for everyone, so a gift code always has somewhere to go),
and the balance pill, guild Buyables, the Discord tab command and the Payments Overview and Open Tabs
tabs all go. Since #1490 the two off states do the same thing. Every such gate reads :func:`is_on`
with ``"my_tab"``.

Beyond the sidebar, two surfaces follow the switch for cosmetic consistency rather than access:
the lobby kiosk deck and the release-email screenshot registry. A wall screen must not advertise
a feature the sidebar has just hidden.

Features are declared **here**; the database holds one :class:`core.models.FeatureSwitch` row
per key carrying its state and message. That is exactly the shape ``core/scheduled_jobs.py``
and ``ScheduledJobState`` already use for Automations, and it is why adding a feature is one
entry in :data:`FEATURES` and no migration at all. Deliberately no count is written down
anywhere: the registry is the census, and a docstring that names a number goes stale the
first time the list grows.

**The chosen people state (#1815)** is a real boundary, unlike Hidden. :func:`visitor_has` is the
one answer to "does this visitor have this feature"; :func:`features_for` applies it to the
request's ``features`` context, so the sidebar, the Help page card and every ``features.<key>``
read agree, and ``hub.feature_gate.FeatureGateMiddleware`` refuses the feature's own pages
(:attr:`Feature.pages`) to whoever it says no to. The gate never acts in the other three states, so
what is written above about Hidden stays true. :func:`is_on` keeps the site wide answer, so My
Tab's billing and the lobby kiosk read CHOSEN as not On.

This module deliberately imports ``core.models`` only inside functions. The model reads
:class:`FeatureState` and :data:`FEATURES` at class-definition time, so a module-level import
the other way would be a cycle.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from functools import lru_cache
from typing import TYPE_CHECKING

from django.db import models

if TYPE_CHECKING:
    from django.http import HttpRequest

# What the bubble says when an admin flips a feature to Coming soon and writes nothing.
# Applied once, in FeatureView, so no template and no caller has to know the fallback.
DEFAULT_SOON_MESSAGE = "Coming soon!"


class FeatureState(models.TextChoices):
    ON = "on", "On"
    SOON = "soon", "Coming soon"
    HIDDEN = "hidden", "Hidden"
    CHOSEN = "chosen", "Admins and chosen people"


@dataclass(frozen=True)
class Feature:
    """One row of the registry.

    ``key`` is the ``FeatureSwitch.feature_key`` the state is stored under and the name every
    template and spec refers to. ``off_description`` is the "what turning this off does" line the
    admin card shows, kept next to the key instead of scattered across ``help_text`` — and it
    describes the SIDEBAR, because the sidebar is all this switch touches (My Tab excepted,
    whose line says so).

    ``pages`` are the URL names (``fnmatch`` patterns, namespaced as ``resolver_match.view_name``
    gives them) of the pages the feature owns. Only the Admins and chosen people state reads them:
    in it, ``hub.feature_gate.FeatureGateMiddleware`` refuses these pages on every surface to
    anyone :func:`visitor_has` says no to. A feature that lives elsewhere (the Knowledge Base) owns
    none, since the portal's way in is only its sidebar entry.
    """

    key: str
    name: str
    off_description: str
    pages: tuple[str, ...] = ()


FEATURES: list[Feature] = [
    Feature(
        key="catalog",
        name="Classes",
        off_description=(
            "Takes Classes out of the sidebar, and stops the lobby kiosk advertising classes. "
            "Every class page stays reachable by its own link, and the public booking site is untouched."
        ),
        pages=("classes:public_list",),
    ),
    Feature(
        key="teach",
        name="Host a Class",
        off_description=(
            "Takes the Host a Class invitation out of the sidebar for members who cannot teach "
            "yet. Instructors keep their Teaching entry either way."
        ),
        pages=("classes:teach_why", "classes:teach_become_instructor"),
    ),
    Feature(
        key="directory",
        name="Member Directory",
        off_description=(
            "Takes Member Directory out of the sidebar and off the home page. Whether signed-out "
            "visitors can see it while it IS on is the separate Public member directory switch below."
        ),
        pages=("hub_member_directory", "hub_member_action*"),
    ),
    Feature(
        key="leadership",
        name="Leadership Directory",
        off_description="Takes Leadership Directory out of the sidebar.",
        pages=("hub_leadership_directory",),
    ),
    Feature(
        key="my_tab",
        name="My Tab",
        off_description=(
            "The one switch here that does more than the sidebar. Both off states turn tab billing "
            "off: no monthly tab charges, no new admin charges or charge notices, the My Tab pages "
            "send members home, and the balance pill, guild Buyables, the Discord tab command and "
            "the Payments Overview and Open Tabs tabs all go. Coming soon keeps an inert My Tab "
            "entry in the sidebar; Hidden removes it."
        ),
        pages=("hub_tab_*", "hub_gift_certificate", "hub_void_tab_entry"),
    ),
    Feature(
        key="spaces",
        name="Spaces",
        off_description="Takes Spaces out of the sidebar, and the Spaces card off the Help page.",
        pages=("hub_spaces", "hub_org_map_*", "hub_map_hotspot*", "hub_space_request_*"),
    ),
    Feature(
        key="orientations",
        name="Orientations",
        off_description="Takes Orientations out of the sidebar.",
        pages=("hub_orientations*", "hub_orientation_*"),
    ),
    Feature(
        key="equipment",
        name="Reservations",
        off_description="Takes Reservations out of the sidebar.",
        pages=("hub_equipment_*",),
    ),
    Feature(
        key="voting",
        name="Guild Voting",
        off_description="Takes Guild Voting out of the sidebar and off the home page.",
        pages=("hub_guild_voting", "hub_snapshot_history", "hub_snapshot_detail"),
    ),
    Feature(
        key="wiki",
        name="Member Wiki",
        off_description="Takes Member Wiki out of the sidebar, and the Wiki tab off guild pages.",
        pages=("hub_wiki_*",),
    ),
    Feature(
        key="knowledge_base",
        name="Knowledge Base",
        off_description=(
            "Takes the Knowledge Base out of the sidebar. It does not close the Knowledge Base "
            "itself, which lives on its own server and has its own access tiers — this switch "
            "only decides whether the portal shows the way in."
        ),
    ),
    Feature(
        key="guilds",
        name="Guild Pages",
        off_description=(
            "Takes the whole Guilds section out of the sidebar — the heading and every guild listed under it."
        ),
        pages=("hub_guild_directory", "hub_guild_detail", "hub_guild_detail_by_id"),
    ),
]

FEATURES_BY_KEY: dict[str, Feature] = {feature.key: feature for feature in FEATURES}


@dataclass(frozen=True)
class FeatureView:
    """One feature's live state, in the shape templates and the kiosk read it.

    ``message`` already carries the :data:`DEFAULT_SOON_MESSAGE` fallback, so a blank admin
    message is indistinguishable from a written one by the time anything renders it.

    ``state`` is what this viewer gets: :func:`features_for` turns an Admins and chosen people
    feature into ON or HIDDEN per visitor, so templates only ever meet the three states they
    always knew. ``site_state`` is the stored, site wide state (the same as ``state`` unless
    :meth:`for_visitor` made the view); the My Tab billing surfaces read it through
    :attr:`site_is_on`, as :func:`is_on` does.
    """

    key: str
    name: str
    state: str
    message: str
    site_state: str = ""

    def __post_init__(self) -> None:
        if not self.site_state:
            object.__setattr__(self, "site_state", self.state)

    def for_visitor(self, has: bool) -> FeatureView:
        """This feature as one visitor sees it: ON when :func:`visitor_has` said yes, else HIDDEN."""
        return replace(self, state=FeatureState.ON if has else FeatureState.HIDDEN, site_state=self.state)

    @property
    def site_is_on(self) -> bool:
        """The site wide answer :func:`is_on` gives, whoever is looking."""
        return self.site_state == FeatureState.ON

    @property
    def is_on(self) -> bool:
        return self.state == FeatureState.ON

    @property
    def is_soon(self) -> bool:
        return self.state == FeatureState.SOON

    @property
    def is_hidden(self) -> bool:
        return self.state == FeatureState.HIDDEN

    @property
    def is_refused(self) -> bool:
        """Whether the feature's own pages refuse this visitor: only Admins and chosen people closes pages."""
        return self.site_state == FeatureState.CHOSEN and not self.is_on


def is_on(key: str) -> bool:
    """Whether ``key``'s feature is fully on, site wide.

    Admins and chosen people is not On here (#1815): this is the answer for feature wide logic
    (My Tab's billing, the lobby kiosk, the release email), never for what one person sees, which
    is :func:`features_for`.

    With no state row the answer is ON, which is what makes the deploy a no-op and what makes a
    new feature need no migration: a database that has never seen the key behaves exactly as it
    did before the key existed.
    """
    from core.models import FeatureSwitch

    return FeatureSwitch.objects.state_of(key) == FeatureState.ON


def visitor_has(state: str, *, is_admin: bool, is_chosen: bool) -> bool:
    """The one answer to "does this visitor have this feature" (#1815).

    The sidebar context, the Help page card and the page gate all read it through
    :func:`features_for`, so they can never disagree.

    Args:
        state: the feature's stored state.
        is_admin: whether the visitor's actual role is admin, as ``fog_admin_required`` decides it.
        is_chosen: whether an admin added the visitor to this feature's chosen people.

    Returns:
        True when the feature is On, or when it is Admins and chosen people and the visitor is
        an admin or chosen. Coming soon and Hidden answer False, as they always did.
    """
    if state == FeatureState.CHOSEN:
        return is_admin or is_chosen
    return state == FeatureState.ON


def features_for(request: HttpRequest) -> dict[str, FeatureView]:
    """Every feature as this request's visitor sees it, once per request.

    One query reads the states (``FeatureSwitch.objects.as_context``). Only when some feature is
    in the Admins and chosen people state, and the visitor is signed in and not an admin, does a
    second read the visitor's chosen features; every other request costs exactly what it did
    before #1815. The answer is kept on the request, so the context processor and the page gate
    share it.
    """
    cached: dict[str, FeatureView] | None = getattr(request, "_pl_features", None)
    if cached is not None:
        return cached
    from core.models import FeatureAccess, FeatureSwitch
    from hub.view_as import ROLE_ADMIN

    views = FeatureSwitch.objects.as_context()
    chosen_state = [key for key, view in views.items() if view.state == FeatureState.CHOSEN]
    if chosen_state:
        view_as = getattr(request, "view_as", None)
        is_admin = view_as is not None and view_as.has_actual(ROLE_ADMIN)
        user = getattr(request, "user", None)
        chosen: set[str] = set()
        if not is_admin and user is not None and user.is_authenticated:
            chosen = FeatureAccess.objects.keys_for_user(user)
        for key in chosen_state:
            views[key] = views[key].for_visitor(
                visitor_has(views[key].state, is_admin=is_admin, is_chosen=key in chosen)
            )
    request._pl_features = views  # type: ignore[attr-defined]
    return views


@lru_cache(maxsize=None)
def feature_owning(view_name: str) -> Feature | None:
    """The feature whose :attr:`Feature.pages` names ``view_name``, or None.

    ``tests/core/feature_access_spec.py`` holds every pattern to a real URL name and no URL name
    to two features, so the first match is the only one.
    """
    for feature in FEATURES:
        if any(fnmatchcase(view_name, pattern) for pattern in feature.pages):
            return feature
    return None


def user_may_use(user: object, key: str) -> bool:
    """Whether ``user`` may use ``key``'s feature where the request has no ``view_as``: the API (#1815).

    Only the Admins and chosen people state refuses anyone, as on the page gate. Admin is the
    actual role (``hub.view_as.compute_actual_roles``), and the answer is :func:`visitor_has`'s.
    """
    from core.models import FeatureAccess, FeatureSwitch
    from hub.view_as import ROLE_ADMIN, compute_actual_roles

    state = FeatureSwitch.objects.state_of(key)
    if state != FeatureState.CHOSEN:
        return True
    is_admin = ROLE_ADMIN in compute_actual_roles(user)  # type: ignore[arg-type]
    is_chosen = (
        not is_admin and getattr(user, "is_authenticated", False) and key in FeatureAccess.objects.keys_for_user(user)
    )
    return visitor_has(state, is_admin=is_admin, is_chosen=bool(is_chosen))
