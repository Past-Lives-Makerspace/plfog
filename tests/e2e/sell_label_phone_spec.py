"""End-to-end: Print Label's Print on a phone opens the label's print sheet, which opens the print dialog (#1585).

Max tapped Print in the app and nothing happened. A phone's browser runs ``window.print()``; the app shells'
WebViews ignore it, so Print is a new-window link to ``/p/<uuid>/label/`` on the public host, which the shells
hand to the phone's own browser. Here, at a phone's size with touch, the member arrives from Sell Your Work's
"..." menu as they would, taps Print, and the sheet opens in a new page with the tag and calls the print
dialog on load; its own button calls it again. ``window.print`` is counted, not run.
``CAPTURE_1585_DIR=<dir>`` saves the PR pictures. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import AdminCapability
from tests.e2e.sell_your_work_spec import ARTIST_EMAIL, _piece, _sign_in

PHONE = {"width": 390, "height": 844}
CAPTURE_DIR = os.environ.get("CAPTURE_1585_DIR")
COUNT_PRINTS = "window.__prints = 0; window.print = () => { window.__prints += 1; };"


@pytest.fixture
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": PHONE, "is_mobile": True, "has_touch": True, "color_scheme": "dark"}


def describe_print_label_on_a_phone():
    def it_opens_the_print_sheet_and_its_print_dialog(live_server, page, login_via_code, serve_media, settings):
        # The sheet lives on the public host; here that is the live server itself, with no host bounce.
        settings.BOOK_BASE_URL = live_server.url
        settings.PUBLIC_HOSTS = []
        from billing.models import BillingSettings

        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
        artist = _sign_in(login_via_code, ARTIST_EMAIL, "Marisol Quintrell")
        artist.admin_capabilities.create(capability=AdminCapability.Capability.SELL_YOUR_WORK)
        piece = _piece(artist, "Ember Glaze Teapot", "28.00", ((150, 82, 48), (60, 30, 22)))
        page.context.add_init_script(COUNT_PRINTS)

        page.goto(f"{live_server.url}{reverse('sell:pieces')}")
        page.locator(f'[data-sell-piece="{piece.pk}"] .pl-row-menu__trigger').tap()
        page.locator(f'[data-sell-label="{piece.pk}"]').tap()
        print_link = page.locator("[data-sell-label-print]")
        expect(print_link).to_be_visible()
        expect(print_link).to_have_attribute("href", f"{live_server.url}/p/{piece.uuid}/label/")
        expect(print_link).to_have_attribute("target", "_blank")
        if CAPTURE_DIR:
            Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
            page.evaluate("() => { Alpine.$data(document.body).sidebarOpen = false; }")
            page.wait_for_timeout(400)
            page.screenshot(path=str(Path(CAPTURE_DIR) / "1585-ac4-label-phone-dark.png"), full_page=True)

        with page.context.expect_page() as opened:
            print_link.tap()
        sheet = opened.value
        sheet.wait_for_load_state("load")
        expect(sheet.locator("[data-sell-label-tag]")).to_contain_text("Ember Glaze Teapot")
        sheet.wait_for_function("() => window.__prints === 1")
        assert sheet.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
        if CAPTURE_DIR:
            sheet.screenshot(path=str(Path(CAPTURE_DIR) / "1585-ac4-sheet-phone.png"))
        sheet.locator("[data-sell-sheet-print]").tap()
        sheet.wait_for_function("() => window.__prints === 2")
