"""End-to-end: a holder of Financials clicks a count on Reconciliation, searches the rows it opens and marks one paid
from its "..." menu; then a phone, where nothing may run off the side (#1897).

What a Django client cannot prove: the count is a link that lands on its rows, the menu and its confirm work inside a
card htmx has re-fetched, and the card comes back with the dates, recipient and search it had.

Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from billing.models import Payout, ReconciliationSnapshot, Tab, TransactionAdjustment
from billing.spec.financials import give_financials
from membership.models import Member
from tests.billing.factories import TabEntryFactory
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
        page.locator("[data-take-snapshot]").click()
        form = page.locator("[data-snapshot-form]")
        today = timezone.localdate()
        start, over = today - timedelta(days=9), today - timedelta(days=1)
        form.get_by_role("button", name="Dates").click()
        assert page.evaluate("""() => { const modal = document.querySelector('#recon-snapshot-modal-body');
            return modal.scrollWidth <= modal.clientWidth; }"""), "the dates run past the modal"
        form.get_by_label("From").fill(start.isoformat())
        form.get_by_label("To", exact=True).fill(today.isoformat())
        form.get_by_label("Title (optional)").fill("Mid month")
        form.get_by_role("button", name="Take Snapshot").click()
        # Today is not over: the modal stays open on the same choice, with the reason and what was typed.
        expect(form.locator("[data-snapshot-error]")).to_contain_text("so the snapshot can be taken from")
        expect(form.get_by_label("From")).to_have_value(start.isoformat())
        expect(form.get_by_label("Title (optional)")).to_have_value("Mid month")
        # Cancelled and opened again it starts over: no old refusal, and the month chosen.
        form.get_by_role("button", name="Cancel").click()
        page.locator("[data-take-snapshot]").click()
        expect(form.get_by_label("Month", exact=True)).to_be_visible()
        expect(form.locator("[data-snapshot-error]")).to_have_count(0)
        expect(form.get_by_label("Title (optional)")).to_have_value("")
        form.get_by_role("button", name="Dates").click()
        form.get_by_label("From").fill(start.isoformat())
        form.get_by_label("Title (optional)").fill("Mid month")
        form.get_by_label("To", exact=True).fill(over.isoformat())
        form.get_by_role("button", name="Take Snapshot").dblclick()  # a double click takes one
        snapshot = page.locator("[data-snapshot-row]")
        expect(snapshot).to_have_count(1)
        expect(snapshot).to_contain_text("Mid month")
        taken = ReconciliationSnapshot.objects.get()
        assert (taken.period_start, taken.period_end) == (start, over)

        # The month still chosen by default, though dates were typed first and the choice changed back.
        page.locator("[data-take-snapshot]").click()
        form.get_by_role("button", name="Dates").click()
        form.get_by_label("From").fill(start.isoformat())
        form.get_by_role("button", name="Month").click()
        form.get_by_role("button", name="Take Snapshot").click()
        expect(snapshot).to_have_count(2)
        month = ReconciliationSnapshot.objects.exclude(pk=taken.pk).get()
        assert (month.period_start.day, month.period_end) == (1, today.replace(day=1) - timedelta(days=1))
        month.delete()
        page.reload()
        snapshot.get_by_role("button", name=re.compile("^Actions for")).click()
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

    def it_runs_the_page_script_again_on_a_boosted_tab_change(live_server, page: Page, login_via_code):
        _holder(login_via_code, "boost-holder@example.com")
        errors: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(f"{live_server.url}{reverse('billing_admin_dashboard')}?tab=payments")
        for tab in ("settings", "reconciliation", "payments"):
            page.locator(f'nav [data-dashboard-tab="{tab}"]').click()
            expect(page.locator(f'nav [data-dashboard-tab="{tab}"]')).to_have_attribute("aria-current", "page")
        assert errors == []
        assert page.evaluate("typeof openTabModal") == "function"

    def it_shows_a_tab_items_description_as_text_never_as_code(live_server, page: Page, login_via_code):
        """A member types their own item's description, and the tab window is an admin's page."""
        holder = _holder(login_via_code, "tab-window@example.com")
        tab = Tab.objects.get_or_create(member=holder)[0]
        typed = """<img src="x" onerror="window.plTyped = 1">"""
        TabEntryFactory(tab=tab, description=typed)
        page.goto(f"{live_server.url}{reverse('billing_admin_dashboard')}?tab=payments")
        page.evaluate("(pk) => openTabModal(pk)", tab.pk)
        expect(page.locator("#tdm-entries")).to_contain_text(typed)
        assert page.locator("#tdm-entries img").count() == 0
        assert page.evaluate("window.plTyped") is None
