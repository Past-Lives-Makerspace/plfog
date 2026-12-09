"""Browser flow for Link Existing Subscription (#1533 part 3).

A guild lead opens an open cubby's page, follows Link Existing Subscription to its own page, sees
the guild account's live subscriptions (Stripe's list is patched: read only), opens a row's Actions
menu and picks Link to C3. The modal opens with the member matched by email already in the box;
Link Subscription lands back on C3, now Rented. At 390px the list is cards and nothing scrolls
sideways. With ``CAPTURE_1533_DIR`` set, every step is pictured desktop and phone, light and dark.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import CubbyRental, Member
from tests.billing.factories import StripeAccountFactory
from tests.e2e.guidance import shoot
from tests.membership.factories import CubbyFactory, GuildFactory, MembershipPlanFactory, ShelfUnitFactory

LEAD_EMAIL = "cubby-link-lead@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1533_DIR")
GUIDANCE_DIR = os.environ.get("GUIDANCE_1533_DIR")
FRAMES = {"desktop": {"width": 1280, "height": 800}, "phone": {"width": 390, "height": 844}}
_PERIOD_END = int(datetime(2027, 1, 3, 18, 0, tzinfo=UTC).timestamp())


def _person(email: str, name: str) -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=email, email=email).member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save(update_fields=["status", "full_legal_name"])
    return member


def _sub(sub_id: str, name: str, email: str, cents: int, **overrides: Any) -> dict[str, Any]:
    return {
        "id": sub_id,
        "status": "active",
        "customer": f"cus_{sub_id}",
        "metadata": {},
        "cancel_at_period_end": False,
        "cancel_at": None,
        "default_payment_method": "",
        "latest_invoice": f"in_{sub_id}",
        "item_id": f"si_{sub_id}",
        "product_id": f"prod_{sub_id}",
        "unit_amount": cents,
        "current_period_end": _PERIOD_END,
        "item_count": 1,
        "quantity": 1,
        "currency": "usd",
        "interval": "month",
        "interval_count": 1,
        "discounted": False,
        "collection_method": "charge_automatically",
        "customer_name": name,
        "customer_email": email,
        **overrides,
    }


_SUBSCRIPTIONS = [
    _sub("sub_lena", "Lenore Halloway", "lenore@example.com", 2200),
    _sub("sub_marc", "Marek Oyelander", "marek@example.com", 1200),
    _sub("sub_kelp", "Kelpwick Studio", "kelpwick@example.com", 2000),
    _sub("sub_dana", "Danae Reyburn", "danae@example.com", 4000, item_count=2),
]


def _capture(page, name: str, *, phone: bool = True, full_page: bool = True) -> None:
    if not CAPTURE_DIR:
        return
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    for frame, size in FRAMES.items():
        if frame == "phone" and not phone:
            continue
        for theme in ("light", "dark"):
            page.set_viewport_size(size)
            page.evaluate(
                "(v) => { if (window.Alpine) Alpine.$data(document.body).sidebarOpen = v; }", frame == "desktop"
            )
            page.evaluate(
                "(light) => light ? document.documentElement.setAttribute('data-theme', 'light')"
                " : document.documentElement.removeAttribute('data-theme')",
                theme == "light",
            )
            page.wait_for_timeout(300)
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"1533-{name}-{frame}-{theme}.png"), full_page=full_page)
    page.set_viewport_size(FRAMES["desktop"])


def describe_link_existing_subscription():
    def it_lists_the_guild_accounts_subscriptions_and_links_one_to_an_open_cubby(live_server, page, login_via_code):
        guild = GuildFactory(
            name="Thistlemoor Clay Guild",
            guild_lead=_person(LEAD_EMAIL, "Sorrel Kilnwright"),
            show_cubbies_tab=True,
            cubby_floor_cents=1500,
        )
        account_row = StripeAccountFactory(guild=guild)
        unit = ShelfUnitFactory(guild=guild, name="Glazewick Wall", rows=1, columns=3)
        cubby = CubbyFactory(unit=unit, label="C3", column=3)
        lenore = _person("lenore@example.com", "Lenore Halloway")
        _person("marek@example.com", "Marek Oyelander")
        page.set_viewport_size(FRAMES["desktop"])
        login_via_code(LEAD_EMAIL)

        with (
            patch("billing.stripe_utils.list_live_subscriptions", return_value=_SUBSCRIPTIONS),
            patch("billing.stripe_utils.retrieve_subscription", return_value=_SUBSCRIPTIONS[0]),
        ):
            page.goto(f"{live_server.url}{reverse('hub_cubby_edit', args=[cubby.pk])}")
            cta = page.locator("[data-cubby-link-cta]")
            expect(cta).to_contain_text("Already Paying on Stripe?")
            _capture(page, "panel", phone=False)
            if GUIDANCE_DIR:
                page.evaluate(
                    "() => document.querySelector('[data-cubby-link-cta]').scrollIntoView({block: 'center', behavior: 'instant'})"
                )
                shoot(page, Path(GUIDANCE_DIR) / "step-1.png", target="cubbies.link-subscription")
            cta.get_by_role("link", name="Link Existing Subscription").click()

            expect(page.get_by_role("heading", name="Link a Subscription to C3")).to_be_visible()
            listing = page.locator("[data-cubby-link-list]")
            expect(listing.locator("[data-cubby-link-count]")).to_have_text("4 live subscriptions, 4 not linked yet")
            table = listing.locator("[data-cubby-link-table]")
            expect(table.locator("tbody tr")).to_have_count(4)
            expect(table.locator('[data-cubby-link-row="sub_marc"]')).to_contain_text(
                "Under the $15 minimum, kept as is"
            )
            expect(table.locator('[data-cubby-link-row="sub_kelp"]')).to_contain_text("No member")
            expect(table.locator('[data-cubby-link-row="sub_dana"]')).to_contain_text("Can't link")
            expect(table.locator('[data-cubby-link-row="sub_dana"] .pl-row-menu')).to_have_count(0)

            _capture(page, "list")
            row = table.locator('[data-cubby-link-row="sub_lena"]')
            row.get_by_role("button", name="Actions for Lenore Halloway's subscription").click()
            if GUIDANCE_DIR:
                shoot(page, Path(GUIDANCE_DIR) / "step-2.png", target="cubbies.link-pick")
            row.get_by_role("menuitem", name="Link to C3").click()

            modal = page.get_by_role("dialog", name="Link This Subscription to C3?")
            expect(modal).to_be_visible()
            expect(modal.get_by_role("combobox", name="Member")).to_have_value("Lenore Halloway")
            expect(modal).to_contain_text("Matched by email.")
            _capture(page, "link", full_page=False)
            if GUIDANCE_DIR:
                shoot(page, Path(GUIDANCE_DIR) / "step-3.png", target="cubbies.link-submit")
            modal.get_by_role("button", name="Link Subscription").click()

            expect(page.locator(".pl-cubby-panel__head")).to_contain_text("Rented")
        rental = CubbyRental.objects.get()
        assert (
            rental.cubby,
            rental.member,
            rental.stripe_account,
            rental.stripe_subscription_id,
            rental.amount_cents,
        ) == (
            cubby,
            lenore,
            account_row,
            "sub_lena",
            2200,
        )
        expect(page.locator("[data-cubby-link-cta]")).to_have_count(0)

    def it_stacks_into_cards_on_a_phone_with_no_sideways_scroll(live_server, page, login_via_code):
        guild = GuildFactory(name="Thistlemoor Clay Guild", guild_lead=_person(LEAD_EMAIL, "Sorrel Kilnwright"))
        StripeAccountFactory(guild=guild)
        cubby = CubbyFactory(unit=ShelfUnitFactory(guild=guild, name="Glazewick Wall"), label="C3")
        page.set_viewport_size(FRAMES["phone"])
        login_via_code(LEAD_EMAIL)
        with patch("billing.stripe_utils.list_live_subscriptions", return_value=_SUBSCRIPTIONS):
            page.goto(f"{live_server.url}{reverse('hub_cubby_link', args=[cubby.pk])}")
            table = page.locator("[data-cubby-link-table]")
            expect(table.locator("thead")).to_be_hidden()
            expect(table.locator('[data-cubby-link-row="sub_lena"] td[data-label="Member"]')).to_be_visible()
            overflow = page.evaluate(
                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
            )
            assert overflow <= 0
