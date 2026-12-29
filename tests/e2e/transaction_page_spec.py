"""End-to-end: a holder of Financials opens a transaction from its name, marks a share paid from the page's own Actions,
prints it and goes back to the rows they came from (#1897, part 2).

What a Django client cannot prove: the heading, the payout and What Happened change in place after the confirm, the menu
fetched with them still works, the print sheet opens in its own tab, and Back lands on the search it left.

Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import re

from django.urls import reverse
from playwright.sync_api import Page, expect

from billing.models import Payout, TransactionAdjustment
from tests.billing.ledger_world import add_settled_states, build_world
from tests.e2e.payments_tabs_spec import _TOO_WIDE, _holder


def describe_a_transaction_s_page():
    def it_opens_from_its_name_pays_a_share_prints_and_goes_back(live_server, page: Page, login_via_code):
        _holder(login_via_code, "detail-holder@example.com")
        world = build_world()
        dashboard = f"{live_server.url}{reverse('billing_admin_dashboard')}"
        dates = f"start={world.params['start']}&end={world.params['end']}"
        came_from = f"{dashboard}?tab=transactions&{dates}&search=blacksmithing"
        page.goto(came_from)
        page.get_by_role("link", name="Intro to Blacksmithing").click()

        detail = page.locator("[data-transaction-page]")
        expect(detail.get_by_role("heading", level=1)).to_have_text("Intro to Blacksmithing")
        expect(page).to_have_url(re.compile(rf"/transactions/class/{world.rows['owed'].pk}/$"))
        log, badges = detail.locator("[data-transaction-log]"), detail.locator("[data-transaction-badges]")
        expect(badges).to_contain_text("Owed now")
        expect(log).to_contain_text("Pay it by hand, then mark it here")

        actions = page.get_by_role("button", name="Actions for Class")
        actions.click()
        page.get_by_role("menuitem", name="Paid by Hand", exact=True).click()
        page.get_by_role("dialog").get_by_role("button", name="Paid by Hand").click()
        expect(badges).to_contain_text("Paid by hand")
        expect(log).to_contain_text("$70.00 to Casey Montgomery-Lundqvist was marked paid by hand by")
        expect(log).not_to_contain_text("Pay it by hand, then mark it here")
        assert Payout.objects.get(registration=world.rows["owed"]).is_paid_by_hand
        # The button that had focus was swapped out with the pane; the keyboard lands on the one that replaced it.
        expect(page.get_by_role("button", name="Actions for Class")).to_be_focused()

        # The menu that came back with the pane works: Adjust Split opens, saves, closes and redraws the shares.
        actions.click()
        page.get_by_role("menuitem", name="Adjust Split").click()
        form = page.locator("#txn-adjust-body")
        form.get_by_label("Instructor %").fill("60")
        form.get_by_label("Guild %").fill("20")
        form.get_by_role("button", name="Save adjustment").click()
        expect(form).to_be_hidden()
        expect(detail.locator("[data-transaction-money]")).to_contain_text("60% of $100.00")
        expect(log).to_contain_text("The split was changed by")
        assert TransactionAdjustment.objects.filter(source_kind="class", source_pk=world.rows["owed"].pk).exists()

        actions.click()
        page.get_by_role("menuitem", name="Refund").click()
        expect(page.locator("#refund-modal-body form")).to_be_visible()
        page.keyboard.press("Escape")

        with page.context.expect_page() as opened:
            page.get_by_role("link", name="Print / Save as PDF").click()
        sheet = opened.value
        expect(sheet.locator("[data-transaction-print-page]")).to_contain_text(
            "$70.00 to Casey Montgomery-Lundqvist was marked paid by hand by"
        )
        expect(sheet.get_by_role("button")).to_have_count(0)
        sheet.close()

        page.locator("[data-pl-back]").click()
        expect(page).to_have_url(came_from)
        expect(page.get_by_role("searchbox", name="Search")).to_have_value("blacksmithing")

    def it_opens_the_tab_window_from_a_tab_charge(live_server, page: Page, login_via_code):
        _holder(login_via_code, "tab-window@example.com")
        world = build_world()
        page.goto(f"{live_server.url}{reverse('billing_transaction', args=['tab', world.rows['tab'].pk])}")
        page.get_by_role("button", name="Actions for Tab").click()
        page.get_by_role("menuitem", name="Open Tab").click()
        expect(page.locator("#tab-detail-modal")).to_be_visible()
        expect(page.locator("#tdm-name")).to_contain_text("Priya Raman")
        page.locator("#tab-detail-modal").get_by_role("button", name="Close").click()
        expect(page.locator("#tab-detail-modal")).to_be_hidden()

    def it_fits_a_phone_for_every_kind(live_server, page: Page, login_via_code):
        member = _holder(login_via_code, "detail-phone@example.com")
        world = build_world()
        rows = {**world.rows, **add_settled_states(world, member.user)}
        page.set_viewport_size({"width": 390, "height": 844})
        for kind, key in (
            ("class", "taken_back"),
            ("orientation", "orientation"),
            ("reservation", "reservation"),
            ("tab", "tab"),
            ("cubby", "cubby"),
            ("piece", "piece"),
            ("tour_credit", "own_credit"),
            ("late_fee", "late_fee"),
            ("certificate", "certificate"),
        ):
            page.goto(f"{live_server.url}{reverse('billing_transaction', args=[kind, rows[key].pk])}")
            expect(page.locator("[data-transaction-log]")).to_be_visible()
            assert page.evaluate(_TOO_WIDE) == [], key
            assert page.evaluate("document.documentElement.scrollWidth") <= 390, key
