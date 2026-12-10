"""End-to-end: the Sell Your Work walkthrough (#1579) drives a new seller from the list to New Piece.

The grant email's Take the Walkthrough button opens ``/sell/?tour=sell-your-work``. The seller has no
pieces yet, so every stop must anchor on the empty list or on New Piece. Waits are on what the page
shows. Run with ``pytest -m e2e``, on PostgreSQL in CI.
"""

from __future__ import annotations

import re

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from billing.models import BillingSettings
from membership.models import AdminCapability, Member
from tests.membership.factories import MembershipPlanFactory

STOPS = ("Your Pieces", "Add Photos", "Title and Description", "Set Your Price", "Made It Together", "Save, Then Print")


def _seller(email: str) -> Member:
    MembershipPlanFactory()
    BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
    member = User.objects.create_user(username=email, email=email).member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Juniper Ashgrove"
    member.save()
    member.admin_capabilities.create(capability=AdminCapability.Capability.SELL_YOUR_WORK)
    return member


def describe_the_sell_your_work_walkthrough():
    def it_walks_a_seller_with_no_pieces_from_the_list_to_save(live_server, page, login_via_code):
        email = "juniper-seller@example.com"
        _seller(email)
        login_via_code(email)
        page.goto(f"{live_server.url}{reverse('sell:pieces')}?tour=sell-your-work")
        expect(page.locator("[data-sell-empty]")).to_be_visible()
        popover = page.locator(".driver-popover.pl-tour")
        for index, title in enumerate(STOPS):
            expect(popover).to_be_visible(timeout=10000)
            expect(popover.locator(".driver-popover-title")).to_have_text(title)
            if index == 1:
                expect(page).to_have_url(re.compile(re.escape(reverse("sell:new"))))
            next_btn = popover.locator(".driver-popover-next-btn")
            if index < len(STOPS) - 1:
                next_btn.click()
                continue
            expect(next_btn).to_have_text("Done")
            expect(popover).to_contain_text("label from the ... menu")
            # Done saves the finished state in the background; wait for it, or teardown's flush races that write.
            with page.expect_response(lambda r: r.request.method == "POST" and "/tours/sell-your-work/state/" in r.url):
                next_btn.click()
        expect(popover).to_be_hidden()
