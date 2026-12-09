"""End-to-end: the wiki home as a collection of guild wikis (#1531 part 2).

A member of the Ceramics Guild (seven pages, two of them files) and the Tech Guild (nothing written)
opens ``/wiki/`` and sees the Guild Wikis grid: Past Lives Makerspace first, then their two guilds,
then the Woodworking Guild, which has pages; the five guilds with nothing written sit in the quiet
chip row under it. Pressing the Ceramics card opens that guild's landing. Every name here is invented.

``CAPTURE_1531_DIR=<dir>`` also saves the fragment's two guidance shots to the standard frame
(``tests/e2e/guidance.py``): ``step-1.png``, the home with the Guild Wikis card ringed, and
``step-2.png``, the Ceramics landing opened from its card; then full page pictures of the home at
desktop (1280) dark and light and at phone (390) dark. Run with ``pytest -m e2e``; the pages are
read only, so it runs on SQLite as well as PostgreSQL.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone

from membership.models import Guild, Member, SetupPermission, WikiPage
from tests.e2e.guidance import shoot
from tests.features import turn_on
from tests.membership.factories import (
    GuildFactory,
    GuildMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    WikiAttachmentFactory,
    WikiPageFactory,
)

MEMBER_EMAIL = "wiki-home-juniper@example.com"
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


def _page(guild: Guild | None, title: str, kind: str, author: Member, *, days_ago: int, **extra) -> WikiPage:
    """A written page dated ``days_ago`` days back, past the auto_now save."""
    page = WikiPageFactory(guild=guild, title=title, kind=kind, created_by=author, updated_by=author, **extra)
    WikiPage.objects.filter(pk=page.pk).update(updated_at=timezone.now() - timedelta(days=days_ago))
    return page


def _file(guild: Guild, title: str, author: Member, *, days_ago: int) -> None:
    document = _page(guild, title, WikiPage.Kind.DOCUMENT, author, days_ago=days_ago)
    WikiAttachmentFactory(page=document, as_file=True, uploaded_by=author)


def _seed(member: Member) -> Guild:
    """Space wide pages and role guides, Ceramics (7, two files), Woodworking (3), Tech and five empty guilds."""
    staff = MemberFactory(full_legal_name="Marisol Quade", preferred_name="")
    for title, kind, days in (
        ("Hours, Guests and Getting In", WikiPage.Kind.HOWTO, 3),
        ("Where Things Are", WikiPage.Kind.REFERENCE, 6),
        ("Who To Ask For What", WikiPage.Kind.GUILD_INFO, 9),
        ("Where To Buy Materials In Portland", WikiPage.Kind.MATERIAL, 14),
    ):
        _page(None, title, kind, staff, days_ago=days)
    WikiPageFactory(title="Dust Collection", kind=WikiPage.Kind.HOWTO, seeded=True)
    for permission in (SetupPermission.INSTRUCTOR, SetupPermission.TOUR_GUIDE):
        WikiPageFactory(title=f"{permission.label} Guide", guide_for=permission, official=True)

    ceramics = GuildFactory(name="Ceramics Guild", guild_lead=staff)
    tech = GuildFactory(name="Tech Guild")
    GuildMembershipFactory(guild=ceramics, member=member)
    GuildMembershipFactory(guild=tech, member=member)
    _file(ceramics, "Cone Temperature Chart", staff, days_ago=0)
    for title, kind, days in (
        ("Loading and Firing the Kiln", WikiPage.Kind.HOWTO, 1),
        ("What The Heck Are Cones?", WikiPage.Kind.REFERENCE, 2),
        ("Skutt KM-1027 Kiln", WikiPage.Kind.MACHINE, 5),
        ("Slab Roller", WikiPage.Kind.MACHINE, 8),
        ("Reclaiming Clay", WikiPage.Kind.HOWTO, 12),
    ):
        _page(ceramics, title, kind, staff, days_ago=days)
    _file(ceramics, "Glaze Recipes", staff, days_ago=20)

    wood = GuildFactory(name="Woodworking Guild")
    _page(wood, "SawStop Table Saw", WikiPage.Kind.MACHINE, staff, days_ago=4)
    _page(wood, "Dust Collection At The Bench", WikiPage.Kind.HOWTO, staff, days_ago=7)
    _file(wood, "Blade Change Steps", staff, days_ago=10)

    for name in ("Glass Guild", "Jewelry Guild", "Music Guild", "Printmaking Guild", "Textiles Guild"):
        GuildFactory(name=name)
    return ceramics


def describe_the_wiki_home():
    def it_lays_out_the_guild_wikis_and_opens_a_landing_from_a_card(live_server, page, login_via_code):
        turn_on("wiki")
        member = _make_member()
        ceramics = _seed(member)
        login_via_code(MEMBER_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_wiki_home')}")

        grid = page.locator('[data-guidance-target="wiki.guilds"]')
        grid.wait_for()
        names = page.locator(".pl-wp-guildgrid .pl-wp-guildcard__name").all_text_contents()
        assert names == ["Past Lives Makerspace", "Ceramics Guild", "Tech Guild", "Woodworking Guild"]
        ceramics_card = page.locator(".pl-wp-guildcard", has_text="Ceramics Guild")
        assert "5 pages, 2 files · updated today" in ceramics_card.inner_text()
        assert (
            page.locator(
                ".pl-wp-guildcard--empty", has_text="Nobody has written anything for the Tech Guild yet."
            ).count()
            == 1
        )
        chips = page.locator(".pl-wp-quietguilds .pl-wp-chip").all_text_contents()
        assert [chip.strip() for chip in chips] == ["Glass", "Jewelry", "Music", "Printmaking", "Textiles"]
        # Nothing scrolls sideways on a phone.
        page.set_viewport_size(PHONE)
        _set_drawer(page, is_open=False)
        # Waits out the main column's slide as the drawer closes, then holds: a real overflow
        # never settles and times out here.
        page.wait_for_function(
            """() => document.documentElement.scrollWidth <= window.innerWidth
                && ![...document.querySelectorAll('main *')]
                    .some((el) => el.getBoundingClientRect().right > window.innerWidth + 1)""",
            timeout=5000,
        )
        _reset(page)
        if CAPTURE_DIR:
            # The full page pictures first: the guidance ring stays on until another shot replaces it.
            _save(page, "home-desktop-dark", DESKTOP, "dark")
            _save(page, "home-desktop-light", DESKTOP, "light")
            _save(page, "home-phone-dark", PHONE, "dark")
            _reset(page)
            shoot(page, Path(CAPTURE_DIR) / "step-1.png", target="wiki.guilds")

        with page.expect_navigation():
            ceramics_card.click()
        page.wait_for_url(f"**{reverse('hub_wiki_guild', args=[ceramics.slug])}")
        page.get_by_role("heading", name="Ceramics Guild Wiki", level=1).wait_for()
        if CAPTURE_DIR:
            shoot(page, Path(CAPTURE_DIR) / "step-2.png")
