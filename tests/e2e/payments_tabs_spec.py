"""End-to-end: a holder of Financials clicks a count on Reconciliation, searches the rows it opens and marks one paid
from its "..." menu; then a phone, where nothing may run off the side (#1897).

What a Django client cannot prove: the count is a link that lands on its rows, the menu and its confirm work inside a
card htmx has re-fetched, and the card comes back with the dates, recipient and search it had.

Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from playwright.sync_api import Page, expect

from billing.models import Payout, ReconciliationSnapshot, TransactionAdjustment
from billing.spec.financials import give_financials
from membership.models import Member
from tests.billing.ledger_world import build_world
from tests.e2e.scoped_payments_spec import _sign_in

_TOO_WIDE = """() => [...document.querySelectorAll('.pl-dashboard *')]
    .filter((el) => { const box = el.getBoundingClientRect(); return box.width && box.height && box.right > innerWidth + 1; })
    .filter((el) => !el.closest('svg, .pl-help__bubble')).map((el) => el.className)"""


def _holder(login_via_code, email: str) -> Member:
    member = _sign_in(login_via_code, email)
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    give_financials(member.user)
    return member


def describe_the_payments_dashboard_tabs():
    def it_opens_a_count_searches_it_and_pays_a_share_from_the_menu(live_server, page: Page, login_via_code):
        _holder(login_via_code, "count-holder@example.com")
        world = build_world()
        dashboard = f"{live_server.url}{reverse('billing_admin_dashboard')}"
        dates = f"start={world.params['start']}&end={world.params['end']}"

        page.goto(f"{dashboard}?tab=reconciliation&{dates}")
        row = page.locator(f'[data-recon-row="instructor:{world.by_hand.pk}"]')
        count = int(row.locator("[data-recon-count]").inner_text())
        assert count > 3
        row.locator("[data-recon-count]").click()

        rows = page.locator("[data-transaction]")
        expect(page.locator('[data-dashboard-tab="transactions"]')).to_have_attribute("aria-current", "page")
        expect(page.locator("[data-transactions-summary]")).to_contain_text(
            f"{count} transactions for {world.by_hand.finance_name}"
        )
        expect(rows).to_have_count(count)

        page.get_by_role("searchbox", name="Search").fill("intro to")
        page.locator("[data-transactions-filters]").get_by_role("button", name="Search").click()
        expect(rows).to_have_count(1)
        query = parse_qs(urlsplit(page.url).query)
        assert query["recipient"] == [f"instructor:{world.by_hand.pk}"]
        assert query["start"] == [world.params["start"]]

        expect(rows.locator("[data-line-payout-state]")).to_have_attribute("data-line-payout-state", "by_hand")
        rows.get_by_role("button", name="Actions for Intro to Blacksmithing").click()
        page.get_by_role("menuitem", name="Paid by Hand").click()
        page.get_by_role("dialog").get_by_role("button", name="Paid by Hand").click()
        # The card is fetched again where it stands, search and recipient kept.
        expect(rows.locator("[data-line-payout-state]")).to_have_attribute("data-line-payout-state", "paid_by_hand")
        expect(rows).to_have_count(1)
        expect(page.get_by_role("searchbox", name="Search")).to_have_value("intro to")
        assert Payout.objects.get(registration=world.rows["owed"]).is_paid_by_hand

        rows.get_by_role("button", name="Actions for Intro to Blacksmithing").click()
        page.get_by_role("menuitem", name="Undo Paid by Hand").click()
        expect(rows.locator("[data-line-payout-state]")).to_have_attribute("data-line-payout-state", "by_hand")

        # The form opened from a re-fetched menu, saved, closes and refreshes the card behind it.
        rows.get_by_role("button", name="Actions for Intro to Blacksmithing").click()
        page.get_by_role("menuitem", name="Adjust Split").click()
        form = page.locator("#txn-adjust-body")
        form.get_by_label("Instructor %").fill("60")
        form.get_by_label("Guild %").fill("20")
        form.get_by_role("button", name="Save adjustment").click()
        expect(rows.locator("[data-recon-adjusted]")).to_be_visible()
        expect(form).to_be_hidden()
        assert TransactionAdjustment.objects.filter(source_kind="class", source_pk=world.rows["owed"].pk).exists()

    def it_opens_a_refund_and_takes_and_deletes_a_snapshot_from_the_menus(live_server, page: Page, login_via_code):
        _holder(login_via_code, "menu-holder@example.com")
        world = build_world()
        dashboard = f"{live_server.url}{reverse('billing_admin_dashboard')}"

        page.goto(f"{dashboard}?tab=payments&start={world.params['start']}&end={world.params['end']}")
        page.get_by_label("Source", exact=True).select_option("reservation")
        payment = page.locator("[data-payment]")
        expect(payment).to_have_count(1)
        payment.get_by_role("button", name=re.compile("^Actions for")).click()
        page.get_by_role("menuitem", name="Refund").click()
        expect(page.locator("#refund-modal-body form")).to_be_visible()

        page.goto(f"{dashboard}?tab=snapshots")
        page.get_by_role("button", name="Take Snapshot").click()
        month = page.get_by_label("Month", exact=True)
        label = month.locator("option:checked").inner_text()
        page.locator("[data-snapshot-form]").get_by_role("button", name="Take Snapshot").click()
        snapshot = page.locator("[data-snapshot-row]")
        expect(snapshot).to_have_count(1)
        snapshot.get_by_role("button", name=f"Actions for {label}").click()
        page.get_by_role("menuitem", name="Delete").click()
        page.get_by_role("dialog").get_by_role("button", name="Delete").click()
        expect(snapshot).to_have_count(0)
        assert not ReconciliationSnapshot.objects.exists()

    def it_fits_a_phone_on_every_money_tab(live_server, page: Page, login_via_code):
        _holder(login_via_code, "phone-holder@example.com")
        world = build_world()
        page.set_viewport_size({"width": 390, "height": 844})
        dashboard = f"{live_server.url}{reverse('billing_admin_dashboard')}"
        for tab in ("payments", "transactions", "reconciliation", "credits", "snapshots"):
            page.goto(f"{dashboard}?tab={tab}&start={world.params['start']}&end={world.params['end']}")
            expect(page.locator(".pl-tx-card").first).to_be_visible()
            assert page.evaluate(_TOO_WIDE) == [], tab
            assert page.evaluate("document.documentElement.scrollWidth") <= 390, tab
