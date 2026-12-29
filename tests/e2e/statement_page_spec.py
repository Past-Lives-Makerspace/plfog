"""End-to-end: a holder of Financials opens a person's statement from their name on Reconciliation, pays one share from its
row, sees the figures move, prints it and goes back (#1897, part 3).

What a Django client cannot prove: the cards, the rows and both menus change in place after a confirm, the ones fetched
with them still work, the print sheet opens in its own tab, and Back lands on the search it left.

Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import re

import pytest
from django.urls import reverse
from playwright.sync_api import Page, expect

from billing.models import Payout
from tests.billing.ledger_world import add_settled_states, build_world
from tests.e2e.payments_tabs_spec import _TOO_WIDE, _holder


def describe_a_statement():
    def it_opens_from_a_name_pays_a_share_prints_and_goes_back(live_server, page: Page, login_via_code):
        _holder(login_via_code, "statement-holder@example.com")
        world = build_world()
        dashboard = f"{live_server.url}{reverse('billing_admin_dashboard')}"
        came_from = (
            f"{dashboard}?tab=reconciliation&start={world.params['start']}&end={world.params['end']}&search=samuel"
        )
        page.goto(came_from)
        page.get_by_role("link", name="Samuel Ortiz-Vandermeer", exact=True).click()

        statement = page.locator("[data-statement]")
        where = statement.locator("[data-statement-where]")
        expect(statement.get_by_role("heading", level=1)).to_have_text("Samuel Ortiz-Vandermeer")
        expect(statement.locator("[data-statement-adds-up]")).to_contain_text("How $102.50 Adds Up")
        expect(where.locator('[data-amount="owed"]')).to_contain_text("$102.50")

        statement.get_by_role("button", name=re.compile("^Actions for Orientation")).click()
        page.get_by_role("menuitem", name="Paid by Hand", exact=True).click()
        confirm = page.get_by_role("dialog")
        expect(confirm).to_contain_text("Mark Samuel Ortiz-Vandermeer's $52.50 paid by hand?")
        confirm.get_by_role("button", name="Paid by Hand").click()
        expect(where.locator('[data-amount="owed"]')).to_contain_text("$50.00")
        expect(where.locator('[data-amount="hand"]')).to_contain_text("$52.50")
        assert Payout.objects.get(orientation_booking=world.rows["orientation"]).amount_cents == 5250

        # The Actions that came back with the pane settles the credit left.
        page.get_by_role("button", name="Actions for Samuel Ortiz-Vandermeer").click()
        page.get_by_role("menuitem", name="Credits: Paid by Credit").click()
        page.get_by_role("dialog").get_by_role("button", name="Paid by Credit").click()
        expect(where.locator('[data-amount="credit"]')).to_contain_text("$50.00")
        expect(where.locator('[data-amount="owed"]')).to_have_count(0)
        expect(page.get_by_role("button", name="Actions for Samuel Ortiz-Vandermeer")).to_be_focused()

        with page.context.expect_page() as opened:
            page.get_by_role("link", name="Print / Save as PDF").click()
        sheet = opened.value
        expect(sheet.locator("[data-statement-print-page]")).to_contain_text("Statement: Samuel Ortiz-Vandermeer")
        expect(sheet.locator('[data-amount="hand"]')).to_contain_text("$52.50")
        expect(sheet.get_by_role("button")).to_have_count(0)
        sheet.close()

        page.locator("[data-pl-back]").click()
        expect(page).to_have_url(came_from)
        expect(page.get_by_role("searchbox", name="Search")).to_have_value("samuel")

    @pytest.mark.parametrize("width", [390, 1280])
    def it_fits_the_screen_for_every_kind(live_server, page: Page, login_via_code, width: int):
        member = _holder(login_via_code, "statement-wide@example.com")
        world = build_world()
        add_settled_states(world, member.user)
        page.set_viewport_size({"width": width, "height": 844})
        for recipient in (
            "pl",
            f"guild:{world.metal.pk}",
            f"guild:{world.wood.pk}",
            f"fine_payee:{world.worker.pk}",
            f"instructor:{world.automatic.pk}",
            f"instructor:{world.by_hand.pk}",
            f"orientator:{world.orientor.pk}",
            f"artist:{world.artist.pk}",
            f"tour_credit:{world.guide.pk}",
        ):
            dates = f"start={world.params['start']}&end={world.params['end']}"
            page.goto(f"{live_server.url}{reverse('billing_statement', args=[recipient])}?{dates}")
            expect(page.locator("[data-statement-transactions]")).to_be_visible()
            assert page.evaluate(_TOO_WIDE) == [], recipient
            assert page.evaluate("document.documentElement.scrollWidth") <= width, recipient
