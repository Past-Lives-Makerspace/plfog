"""End-to-end: Manage Memberships (#1894), driven the way an admin does.

The Python suite proves what each post saves; only a browser proves the windows load into the shared modal from the
"..." menu, the price box hides for a comped member, the list refreshes behind a save with its filter kept, and a
plan's Save asks first. Every step waits on what the page shows. Run with ``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Locator, Page, expect

from membership.models import Member, MembershipPlan
from tests.membership.factories import MemberFactory, MembershipPlanFactory

ADMIN_EMAIL = "memberships-admin@example.com"


def _sign_in_as_admin(login_via_code) -> None:
    MembershipPlan.objects.no_plan()  # A plan must exist so the login signal makes the admin's member.
    login_via_code(ADMIN_EMAIL)
    user = get_user_model().objects.get(username=ADMIN_EMAIL)
    user.is_staff = True
    user.is_superuser = True
    user.save()
    Member.objects.filter(user=user).update(
        status=Member.Status.ACTIVE, fog_role=Member.FogRole.ADMIN, full_legal_name="Ada Admin"
    )


def _open_window(page: Page, row: Locator, item: str) -> Locator:
    row.get_by_role("button", name="Actions for").click()
    page.get_by_role("menuitem", name=item).click()
    window = page.get_by_role("dialog", name=item)
    expect(window.locator("form")).to_be_visible()
    return window


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "size", [{"width": 1280, "height": 900}, {"width": 390, "height": 844}], ids=["desktop", "phone"]
)
def it_adds_prices_cancels_and_undoes_a_membership_then_reprices_its_plan(live_server, page, login_via_code, size):
    page.set_viewport_size(size)
    plan = MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))
    MemberFactory(full_legal_name="Alex Demo", membership_plan=plan)
    _sign_in_as_admin(login_via_code)
    page.goto(f"{live_server.url}{reverse('hub_admin_memberships')}")

    page.get_by_role("link", name="+ Add New Member").click()
    page.get_by_label("Full Legal Name").fill("Robin Example")
    page.get_by_label("Email", exact=True).fill("robin@example.com")
    page.get_by_label("Plan", exact=True).select_option(label="Standard, $130 a month")
    own_price = page.get_by_label("Their Own Price ($)")
    page.get_by_label("Paid", exact=True).select_option("comped")
    expect(own_price).to_be_hidden()
    page.get_by_label("Paid", exact=True).select_option("outside")
    expect(own_price).to_be_visible()
    page.get_by_role("button", name="Add New Member").click()

    page.get_by_placeholder("Name or email").fill("robin")
    page.get_by_placeholder("Name or email").press("Enter")
    row = page.locator("[data-membership]")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("Robin Example")
    expect(row).to_contain_text("$130")

    window = _open_window(page, row, "Edit Membership")
    window.get_by_label("Their Own Price ($)").fill("95")
    window.get_by_role("button", name="Save").click()
    expect(row).to_contain_text("$95")
    expect(row).to_have_count(1)  # The search is still in force.

    window = _open_window(page, row, "Cancel Membership")
    last_day = timezone.localdate() + timedelta(days=20)
    window.get_by_label("Last Day").fill(last_day.isoformat())
    window.get_by_role("button", name="Cancel Membership").click()
    expect(row).to_contain_text("Ending")
    expect(row).to_contain_text(f"{last_day:%b} {last_day.day}, {last_day.year}")

    row.get_by_role("button", name="Actions for").click()
    page.get_by_role("menuitem", name="Undo Cancellation").click()
    page.get_by_role("button", name="Undo Cancellation").click()
    expect(page.locator(".plt-toast").filter(has_text="stays a member")).to_be_visible()
    page.goto(f"{live_server.url}{reverse('hub_admin_memberships')}?q=robin")
    expect(row).to_contain_text("Active")
    expect(row).not_to_contain_text("Ending")

    page.goto(f"{live_server.url}{reverse('hub_admin_membership_plans')}")
    plan_row = page.locator("[data-plan]")
    window = _open_window(page, plan_row, "Edit Plan")
    window.get_by_label("Price a Month ($)").fill("140")
    window.get_by_role("button", name="Save").click()
    confirm = page.get_by_role("dialog").filter(has_text="Save This Plan?")
    expect(confirm).to_contain_text("1 active member without their own price will show the new one.")
    expect(confirm).to_contain_text("The price is not changed in Stripe.")
    confirm.get_by_role("button", name="Save Plan").click()
    expect(plan_row).to_contain_text("$140")

    assert Member.objects.get(full_legal_name="Alex Demo").price_label == "$140"
    robin = Member.objects.get(full_legal_name="Robin Example")
    assert (robin.price_label, robin.membership_ends_on, robin.status) == ("$95", None, Member.Status.ACTIVE)
