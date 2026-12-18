"""End-to-end: an artist's shop page, the Past Lives shop, the shop setting, the directory's Shop link (#1609) and the top menu's Shop link (#1752).

A signed out visitor opens ``/shop/<artist>/`` and ``/shop/``, and a card opens the piece's own page. The
artist picks Unlisted on Sell Your Work: their page still opens and their pieces leave ``/shop/``. Off makes
their page a 404 and hides Share My Shop. Every Save is a full page post, so each step waits for the page it
lands on before going on. ``CAPTURE_1609_DIR=<dir>`` saves the PR pictures, dark. Run with ``pytest -m e2e``
on PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.urls import reverse
from playwright.sync_api import Page, expect

from billing.models import BillingSettings
from membership.models import Member
from tests.e2e.sell_your_work_spec import _piece, _sign_in
from tests.membership.factories import MemberFactory

ARTIST_EMAIL = "shop-artist-oriel@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1609_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}
DARK = "localStorage.setItem('theme', 'dark');"


def _shot(page: Page, name: str, **kwargs: object) -> None:
    if CAPTURE_DIR:
        Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(CAPTURE_DIR) / f"1609-{name}.png"), **kwargs)


def _signed_out(page: Page, viewport: dict[str, int]) -> Page:
    assert page.context.browser is not None
    context = page.context.browser.new_context(viewport=viewport, color_scheme="dark")
    context.add_init_script(DARK)
    return context.new_page()


def _save_shop(page: Page, live_server, choice: str) -> None:
    page.goto(f"{live_server.url}{reverse('sell:pieces')}")
    page.locator(f'input[name="shop_visibility"][value="{choice}"]').check()
    with page.expect_navigation(url=f"{live_server.url}{reverse('sell:pieces')}"):
        page.locator("[data-sell-shop-save]").click()
    expect(page.locator(f'input[name="shop_visibility"][value="{choice}"]')).to_be_checked()


def describe_the_shop_pages():
    def it_opens_both_shops_signed_out_and_follows_unlisted_and_off(
        live_server, page, login_via_code, serve_media, settings
    ):
        # The shops live on the public host; here that is the live server itself, with no host bounce.
        settings.BOOK_BASE_URL = live_server.url
        settings.PUBLIC_HOSTS = []
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
        page.set_viewport_size(DESKTOP)
        page.context.add_init_script(DARK)
        artist = _sign_in(login_via_code, ARTIST_EMAIL, "Oriel Vantmoor")
        Member.objects.filter(pk=artist.pk).update(show_in_directory=True)
        teapot = _piece(artist, "Ember Glaze Teapot", "29.15", ((150, 82, 48), (60, 30, 22)))
        _piece(artist, "Tidepool Bowl", "41.50", ((40, 110, 130), (18, 44, 60)))
        _piece(artist, "Ash Fired Cup", "18.40", ((180, 170, 150), (90, 80, 70)))
        other = MemberFactory(full_legal_name="Bram Holloway", preferred_name="")
        _piece(other, "Copper Leaf Pendant", "62.00", ((190, 120, 60), (80, 50, 20)))
        artist.refresh_from_db()
        shop_path = f"/shop/{artist.artist_slug}/"

        # Sell Your Work: Listed by default, with Share My Shop.
        page.goto(f"{live_server.url}{reverse('sell:pieces')}")
        expect(page.locator('input[name="shop_visibility"][value="listed"]')).to_be_checked()
        expect(page.locator("[data-sell-shop-share] .pl-share__btn")).to_contain_text("Share My Shop")
        expect(page.locator("[data-sell-shop-share] [data-share-copy]")).to_have_attribute(
            "data-share-copy", f"{live_server.url}{shop_path}"
        )
        _shot(page, "sell-your-work-desktop-dark", full_page=True)

        # The directory card links the shop.
        page.goto(f"{live_server.url}{reverse('hub_member_directory')}")
        card = page.locator(".directory-card", has_text="Oriel Vantmoor")
        expect(card.locator("[data-directory-shop] a")).to_have_attribute("href", f"{live_server.url}{shop_path}")
        if CAPTURE_DIR:
            card.scroll_into_view_if_needed()
            card.screenshot(path=str(Path(CAPTURE_DIR) / "1609-directory-card-dark.png"))

        # Signed out: the artist's shop and the Past Lives shop, desktop and phone.
        visitor = _signed_out(page, DESKTOP)
        visitor.goto(f"{live_server.url}{shop_path}")
        expect(visitor.locator("h1")).to_have_text("Oriel Vantmoor")
        expect(visitor.locator("[data-shop-piece]")).to_have_count(3)
        _shot(visitor, "artist-shop-desktop-dark")
        visitor.goto(f"{live_server.url}/shop/")
        expect(visitor.locator("[data-shop-piece]")).to_have_count(4)
        expect(visitor.locator(f'[data-shop-piece="{teapot.uuid}"] [data-shop-artists]')).to_have_text("Oriel Vantmoor")
        _shot(visitor, "past-lives-shop-desktop-dark")
        visitor.locator(f'[data-shop-piece="{teapot.uuid}"]').click()
        expect(visitor).to_have_url(f"{live_server.url}/p/{teapot.uuid}/")
        expect(visitor.locator("h1")).to_have_text("Ember Glaze Teapot")

        phone = _signed_out(page, PHONE)
        phone.goto(f"{live_server.url}{shop_path}")
        expect(phone.locator("[data-shop-piece]")).to_have_count(3)
        assert phone.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
        _shot(phone, "artist-shop-phone-dark", full_page=True)

        # Unlisted: the page still opens; the pieces leave the Past Lives shop.
        _save_shop(page, live_server, "unlisted")
        assert visitor.goto(f"{live_server.url}{shop_path}").status == 200
        visitor.goto(f"{live_server.url}/shop/")
        expect(visitor.locator("[data-shop-piece]")).to_have_count(1)
        expect(visitor.locator("[data-shop-piece]")).to_contain_text("Copper Leaf Pendant")

        # Off: no shop page, and no Share My Shop.
        _save_shop(page, live_server, "off")
        expect(page.locator("[data-sell-shop-share]")).to_have_count(0)
        assert visitor.goto(f"{live_server.url}{shop_path}").status == 404


def describe_the_top_menu():
    # #1752: Shop joins the classes site's top menu. With Gift Certificates on too, the full menu needs
    # about 1250px, so below that the burger opens a drawer with Shop in it and nothing scrolls sideways.
    def it_shows_shop_in_the_menu_or_the_drawer_and_never_scrolls_sideways(live_server, page, settings):
        settings.BOOK_BASE_URL = live_server.url
        settings.PUBLIC_HOSTS = []
        BillingSettings.objects.update_or_create(
            pk=1, defaults={"piece_sales_enabled": True, "gift_certificates_enabled": True}
        )
        for width, in_menu in ((1280, True), (1024, False), (390, False)):
            visitor = _signed_out(page, {"width": width, "height": 800})
            visitor.goto(f"{live_server.url}{reverse('classes:public_list')}")
            if in_menu:
                expect(visitor.locator("[data-topbar-shop]")).to_be_visible()
            else:
                expect(visitor.locator("[data-topbar-shop]")).to_be_hidden()
                visitor.get_by_role("button", name="Toggle menu").click()
                expect(visitor.locator("[data-drawer-shop]")).to_be_visible()
            assert visitor.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth"), width
            visitor.context.close()
