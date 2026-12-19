"""The hub's one Back control (#1762): which pages show it, and where it goes with no history.

Every hub page below a sidebar destination shows "‹ Back" at the top of its content. In the
browser, ``static/js/back_nav.js`` turns a click into ``history.back()`` when the entry behind
this one is a page of this site in this tab; otherwise the link follows its ``href``, which is
what this module decides: the nearest sidebar destination above the current path, or Home.

The sidebar destinations are named here rather than read off the rendered sidebar, so the
answer costs no query. ``tests/hub/back_nav_spec.py`` renders the sidebar for an admin and fails
when one of its links resolves to a name missing from :data:`TOP_LEVEL_URL_NAMES`, so the two
cannot drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.urls import Resolver404, resolve, reverse

# Every destination the sidebar (and a guest's kiln menu) links to. A page that resolves to
# one of these is where a member lands from the menu, so it shows no Back.
TOP_LEVEL_URL_NAMES: frozenset[str] = frozenset(
    {
        "hub_home",
        "hub_help",
        "hub_wiki_home",
        "hub_guild_detail",
        "hub_community_calendar",
        "hq:index",
        "sell:pieces",
        "classes:public_list",
        "hub_member_directory",
        "hub_leadership_directory",
        "hub_tab_detail",
        "hub_spaces",
        "hub_orientations",
        "hub_equipment_index",
        "hub_admin_tools",
        "classes:teach_overview",
        "tours:upcoming",
        "social:submit",
        "hub_manage_bookings",
        "hub_admin_voting_overview",
        "hub_guild_voting",
        "kiln:mine",
    }
)

# Sections whose pages sit under no sidebar destination's path but are opened from one: the
# admin pages Admin Tools lists live under /manage/, /announcements/ and the like, not /tools/.
# The nearest destination still wins, so /manage/bookings/<pk>/ falls back to Manage Bookings.
SECTION_PARENTS: tuple[tuple[str, str], ...] = (
    ("/manage/", "hub_admin_tools"),
    ("/announcements/", "hub_admin_tools"),
    ("/billing/admin/", "hub_admin_tools"),
    ("/classes/admin/", "hub_admin_tools"),
)


@dataclass(frozen=True)
class BackNav:
    """What the layout draws: ``show`` decides the control, ``url`` is where it goes with no history."""

    show: bool
    url: str


def _view_name(path: str, urlconf: str | None) -> str | None:
    """The namespaced URL name ``path`` resolves to, or ``None`` when it resolves to nothing."""
    try:
        return resolve(path, urlconf).view_name
    except Resolver404:
        return None


def _ancestors(path: str) -> list[str]:
    """Each shorter path above ``path``, nearest first: ``/a/b/c/`` gives ``/a/b/``, ``/a/``."""
    parts = [part for part in path.split("/") if part]
    return ["/" + "/".join(parts[:end]) + "/" for end in range(len(parts) - 1, 0, -1)]


def back_nav(path: str, urlconf: str | None = None) -> BackNav:
    """Whether ``path`` shows the Back control, and the parent it falls back to.

    A sidebar destination shows none. Any other page falls back to the nearest destination
    above it (a guild's settings to the guild, a piece's Edit page to Sell Your Work), then to
    its section's destination (an admin page to Admin Tools), and to Home when there is none,
    so the fallback never leaves the hub.
    """
    if _view_name(path, urlconf) in TOP_LEVEL_URL_NAMES:
        return BackNav(show=False, url="")
    for ancestor in _ancestors(path):
        if _view_name(ancestor, urlconf) in TOP_LEVEL_URL_NAMES:
            return BackNav(show=True, url=ancestor)
    for prefix, url_name in SECTION_PARENTS:
        if path.startswith(prefix):
            return BackNav(show=True, url=reverse(url_name, urlconf=urlconf))
    return BackNav(show=True, url=reverse("hub_home", urlconf=urlconf))
