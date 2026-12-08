"""End-to-end: a guild's wiki landing inside the wiki (#1531 part 1).

A member of one guild with a few pages opens ``/wiki/g/<slug>/`` and sees "<Guild> Wiki" over the
grouped list the guild page's Wiki tab shows; ``/wiki/g/space-wide/`` shows the pages with no guild
with the Role Guides group last. Every name here is invented.

``CAPTURE_1531_DIR=<dir>`` also saves the fragment's two guidance shots to the standard frame
(``tests/e2e/guidance.py``): ``step-1.png``, the guild page's Wiki tab with Browse the Guild Wiki
ringed, and ``step-2.png``, the landing; then full page pictures: the landing at desktop (1280)
dark and light and at phone (390) dark, and the space wide landing at desktop dark with two role
guide pages seeded so the Role Guides group shows. Run with ``pytest -m e2e``; the pages are read
only, so it runs on SQLite as well as PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse

from membership.models import Member, SetupPermission, WikiPage
from tests.e2e.guidance import shoot
from tests.features import turn_on
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    WikiPageFactory,
)

MEMBER_EMAIL = "wiki-landing-juniper@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1531_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}


def _theme(page, theme: str) -> None:
    page.evaluate(
        "(t) => t === 'light' ? document.documentElement.setAttribute('data-theme', 'light') : document.documentElement.removeAttribute('data-theme')",
        theme,
    )


def _set_drawer(page, *, is_open: bool) -> None:
    """Open or close the hub sidebar (the body's Alpine ``sidebarOpen``) and let it settle."""
    page.evaluate("(v) => { Alpine.$data(document.body).sidebarOpen = v; }", is_open)
    page.wait_for_timeout(300)


def _save(page, name: str, size: dict[str, int], theme: str) -> None:
    """One full page picture at ``size`` in ``theme``, the sidebar open on the desktop only."""
    page.set_viewport_size(size)
    _set_drawer(page, is_open=size is DESKTOP)
    _theme(page, theme)
    page.wait_for_timeout(500)
    page.mouse.move(0, 0)
    page.screenshot(path=str(Path(CAPTURE_DIR or ".") / f"{name}.png"), full_page=True)


def _reset(page) -> None:
    _theme(page, "dark")
    page.set_viewport_size(DESKTOP)
    _set_drawer(page, is_open=True)


def _make_member() -> Member:
    MembershipPlanFactory()  # so the user signal provisions the member
    user = User.objects.create_user(username=MEMBER_EMAIL, email=MEMBER_EMAIL)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Juniper Vale"
    member.save(update_fields=["status", "full_legal_name"])
    return member


def _seed_guild(member: Member):
    """A ceramics guild the member belongs to, with a lead and seven pages across five kinds."""
    lead = MemberFactory(full_legal_name="Marisol Quade", preferred_name="")
    guild = GuildFactory(name="Ceramics Guild", guild_lead=lead)
    GuildMembershipFactory(guild=guild, member=member)
    pages = (
        (
            "Skutt KM-1027 Kiln",
            WikiPage.Kind.MACHINE,
            "The big electric kiln by the back wall. Cone 6 max for glaze firings.",
        ),
        ("Slab Roller", WikiPage.Kind.MACHINE, "Canvas goes on both sides. Never roll bare clay on the steel."),
        (
            "Loading and Firing the Kiln",
            WikiPage.Kind.HOWTO,
            "Shelves, posts, the half inch rule, and who to text when it is done.",
        ),
        ("Reclaiming Clay", WikiPage.Kind.HOWTO, "Dry it, slake it, wedge it."),
        ("Glaze Mixing Basics", WikiPage.Kind.MATERIAL, "Dry materials, water, a sieve and patience."),
        ("How the Ceramics Guild Works", WikiPage.Kind.GUILD_INFO, "Meetings, firing fees and the shelf rules."),
    )
    for title, kind, body in pages:
        WikiPageFactory(guild=guild, title=title, kind=kind, body=body, created_by=lead)
    WikiPageFactory(
        guild=guild,
        title="What The Heck Are Cones?",
        kind=WikiPage.Kind.REFERENCE,
        body="Cones measure heat work, not temperature.",
        created_by=lead,
        verified=True,
    )
    return guild


def _seed_space_wide() -> None:
    """Two plain space wide pages and two role guides, so the Role Guides group renders last."""
    WikiPageFactory(
        title="Door Codes and the Alarm", body="How to get in after hours and arm the alarm on the way out."
    )
    WikiPageFactory(title="Parking at the Space", kind=WikiPage.Kind.REFERENCE, body="Where to park and where not to.")
    WikiPageFactory(title="Instructor Guide", guide_for=SetupPermission.INSTRUCTOR, official=True)
    WikiPageFactory(title="Tour Guide Guide", guide_for=SetupPermission.TOUR_GUIDE, official=True)


def describe_a_guild_wiki_landing():
    def it_opens_from_the_guild_tab_and_shows_the_guilds_wiki_under_its_name(live_server, page, login_via_code):
        turn_on("wiki")  # cosmetic for the landing (#405), but it owns the guild page's Wiki tab
        member = _make_member()
        guild = _seed_guild(member)
        _seed_space_wide()
        login_via_code(MEMBER_EMAIL)
        page.set_viewport_size(DESKTOP)

        # Step 1: the guild page's Wiki tab, whose Browse the Ceramics Guild Wiki opens the landing.
        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}?tab=wiki")
        browse = page.locator('[data-guidance-target="guild.wiki-browse"]')
        browse.wait_for()
        assert browse.inner_text().startswith("Browse the Ceramics Guild Wiki")
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-1.png", target="guild.wiki-browse")
        with page.expect_navigation():
            browse.click()
        page.wait_for_url(f"**{reverse('hub_wiki_guild', args=[guild.slug])}")

        page.get_by_role("heading", name="Ceramics Guild Wiki", level=1).wait_for()
        # Not on the landing itself, where the link would point at the page it is on.
        assert page.locator('[data-guidance-target="guild.wiki-browse"]').count() == 0
        assert page.locator(".pl-wp-breadcrumbs").inner_text().split() == ["Wiki", "/", "Ceramics", "Guild"]
        assert page.locator(".pl-wp-tab__group-title", has_text="Machines").count() == 1
        assert (
            page.locator(".pl-wp-guildhead__sub")
            .inner_text()
            .startswith("7 pages from the Ceramics Guild. Marisol Q. is the guild lead.")
        )
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-2.png")
            _save(page, "landing-desktop-dark", DESKTOP, "dark")
            _save(page, "landing-desktop-light", DESKTOP, "light")
            _save(page, "landing-phone-dark", PHONE, "dark")
            _reset(page)

        page.goto(f"{live_server.url}{reverse('hub_wiki_guild', args=['space-wide'])}")
        page.get_by_role("heading", name="Past Lives Makerspace Wiki", level=1).wait_for()
        group_titles = [text.split()[0:2] for text in page.locator(".pl-wp-tab__group-title").all_text_contents()]
        assert group_titles[-1] == ["Role", "Guides"]
        assert ["How-To", "1"] in group_titles  # the two guides left How-To; only Door Codes stays
        if CAPTURE_DIR:
            _save(page, "space-wide-desktop-dark", DESKTOP, "dark")
            _reset(page)
