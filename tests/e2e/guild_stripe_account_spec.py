"""Browser flow for a guild's own Stripe account on the cubby Pricing tab (#1533 part 2).

An admin opens Pricing, links the guild's account from the Link Stripe Account modal (Stripe's two
answers are patched), then picks This guild's account under New Rentals Charge On: Who Gets Paid
hides at once, and the save keeps the choice.

With ``CAPTURE_1533_DIR`` set, the linked card is pictured desktop and phone, light and dark, for the
PR; ``GUIDANCE_1533_DIR`` takes the What's New shots at the standard frame.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from membership.models import Guild, Member
from tests.e2e.guidance import shoot
from tests.membership.factories import GuildFactory, MembershipPlanFactory

CAPTURE_DIR = os.environ.get("CAPTURE_1533_DIR")
GUIDANCE_DIR = os.environ.get("GUIDANCE_1533_DIR")
FRAMES = {"desktop": {"width": 1280, "height": 800}, "phone": {"width": 390, "height": 844}}
_VERIFIED = {
    "stripe_account_id": "acct_wheelhouse",
    "display_name": "Wheelhouse Studio",
    "charges_enabled": True,
    "country": "US",
}


def _admin(email: str) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=email, email=email)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Orrin Velloway"
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["status", "full_legal_name", "fog_role"])
    member.sync_user_permissions()
    return member


def _capture(page, name: str) -> None:
    """The card in every frame the PR shows: desktop and phone, light and dark."""
    if not CAPTURE_DIR:
        return
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    for frame, size in FRAMES.items():
        for theme in ("light", "dark"):
            page.set_viewport_size(size)
            page.evaluate(
                "(v) => { if (window.Alpine) Alpine.$data(document.body).sidebarOpen = v; }", frame == "desktop"
            )
            page.evaluate(
                "() => document.querySelectorAll('.plt-close').forEach((el) => el.closest('[x-data], div').remove())"
            )
            page.evaluate(
                "(light) => light ? document.documentElement.setAttribute('data-theme', 'light')"
                " : document.documentElement.removeAttribute('data-theme')",
                theme == "light",
            )
            page.locator("[data-cubby-stripe-account]").scroll_into_view_if_needed()
            page.wait_for_timeout(400)
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"1533-{name}-{frame}-{theme}.png"))
    page.set_viewport_size(FRAMES["desktop"])
    page.evaluate("() => { if (window.Alpine) Alpine.$data(document.body).sidebarOpen = true; }")
    page.evaluate("() => document.documentElement.removeAttribute('data-theme')")


def describe_a_guilds_own_stripe_account():
    def it_links_the_account_and_points_new_rentals_at_it(live_server, page, login_via_code):
        _admin("stripe-admin-1533@example.com")
        guild = GuildFactory(name="Wheelhouse Pottery Guild", show_cubbies_tab=True)
        login_via_code("stripe-admin-1533@example.com")
        page.set_viewport_size(FRAMES["desktop"])
        page.goto(f"{live_server.url}{reverse('hub_guild_cubbies_pricing', args=[guild.pk])}")

        page.locator("[data-cubby-stripe-link]").click()
        modal = page.locator("[data-cubby-stripe-link-form]")
        expect(modal).to_be_visible()
        page.get_by_label("Secret Key").fill("sk_live_wheelhouse")
        page.get_by_label("Webhook Signing Secret").fill("whsec_wheelhouse")
        if GUIDANCE_DIR:
            shoot(page, Path(GUIDANCE_DIR) / "step-1.png")
        with (
            patch("billing.stripe_utils.verify_platform_credentials", return_value=_VERIFIED),
            patch("billing.stripe_utils.create_portal_configuration", return_value="bpc_wheelhouse"),
        ):
            page.locator("[data-cubby-stripe-link-submit]").click()
            expect(page.locator("[data-cubby-stripe-remove]")).to_be_visible()

        section = page.locator("[data-cubby-stripe-account]")
        expect(section).to_contain_text("Wheelhouse Studio")
        expect(page.locator("[data-copy-link-url]")).to_have_value(re.compile(r"/billing/webhooks/stripe/$"))
        payee = page.locator("[data-cubby-payee-section]")
        expect(payee).to_be_visible()

        page.locator("input[name='cubby_charge_account'][value='guild']").check()
        expect(payee).to_be_hidden()
        expect(page.locator("[data-cubby-payee-hidden]")).to_be_visible()
        _capture(page, "linked")
        if GUIDANCE_DIR:
            section.evaluate("(el) => window.scrollTo(0, el.getBoundingClientRect().top + window.scrollY - 80)")
            shoot(page, Path(GUIDANCE_DIR) / "step-2.png")

        page.get_by_role("button", name="Save").click()
        expect(page.get_by_text("Pricing saved.")).to_be_visible()
        guild.refresh_from_db()
        assert guild.cubby_charge_account == Guild.CubbyChargeAccount.GUILD
        expect(page.locator("[data-cubby-payee-section]")).to_be_hidden()
