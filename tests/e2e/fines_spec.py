"""End-to-end: an officer fines a member from their Actions menu; it is contested, reduced, invoiced and paid (#1676).

The form's inputs follow the tier and its amount comes back from the server, so only a real browser shows
that each tier adds up as the officer picks it. Waits are on what the page shows, never a fixed sleep.
Set ``FINES_SHOTS=<folder>`` to also save each screen in both themes, on a desktop and at 390px.
"""

from __future__ import annotations

import os
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from billing import fines
from billing.models import BillingSettings, Fine, Payout, PayoutAccount
from billing.payouts import run_payouts
from billing.spec.financials import give_financials
from billing.webhook_handlers import handle_fine_checkout_completed
from membership.models import GuildStaffMembership, Member
from tests.billing.fine_payments_spec import FakeStripe
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildOrientationSettingsFactory,
    GuildStaffMembershipFactory,
    LeadershipListingFactory,
    LeadershipRoleFactory,
    MembershipPlanFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}
NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"


@pytest.fixture
def browser_context_args(browser_context_args):
    """No service worker: with one, a second person signing in through the same browser sometimes loses the login."""
    return {**browser_context_args, "service_workers": "block"}


def _person(name: str) -> Member:
    MembershipPlanFactory()
    email = f"{name.lower().replace(' ', '-')}@example.com"
    member = User.objects.create_user(username=email, email=email).member
    member.full_legal_name = name
    member.status = Member.Status.ACTIVE
    member.show_in_directory = True
    member.save()
    return member


def _shoot(page, name: str) -> None:
    """With ``FINES_SHOTS`` set, keep a picture of the page as it stands, in each theme."""
    folder = os.environ.get("FINES_SHOTS")
    if not folder:
        return
    before = page.evaluate("document.documentElement.getAttribute('data-theme')")
    for theme in ("light", "dark"):
        page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(600)  # only when taking pictures: the sidebar and the theme's colors settle
        page.screenshot(path=str(Path(folder) / f"{name}-{theme}.png"), full_page=True)
    page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", before or "dark")


def _look(page, name: str) -> None:
    """Nothing scrolls sideways at 390px; with ``FINES_SHOTS`` set, a picture at each width."""
    for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
        page.set_viewport_size(size)
        page.wait_for_function(NO_SIDEWAYS_SCROLL)  # the sidebar slides away first
        _shoot(page, f"{name}-{width}")


def _wait_total(page, amount: str) -> None:
    page.locator("[data-fine-total]", has_text=amount).wait_for()
    assert page.locator("[data-fine-total]").inner_text() == amount


def describe_a_fine():
    def it_is_written_contested_and_reduced(live_server, page, login_via_code):
        guild = GuildFactory(name="Wood Shop")
        officer, fined, worker, executor = (
            _person(name) for name in ("Olive Officer", "Finn Fined", "Wendy Worker", "Casey Decider")
        )
        GuildStaffMembershipFactory(guild=guild, member=officer, role=GuildStaffMembership.Role.TREASURER)
        LeadershipRoleFactory(listing=LeadershipListingFactory(member=executor), title="Guild Executor")
        page.set_viewport_size(DESKTOP)

        login_via_code(officer.user.email)
        page.goto(f"{live_server.url}{reverse('hub_fine_new')}?member={fined.pk}&guild={guild.pk}")
        assert page.get_by_label("Member", exact=True).input_value() == str(fined.pk)
        page.get_by_text("None for Finn Fined.").wait_for()

        # Each tier shows its own inputs, and the server adds it up as they change.
        page.get_by_label("Tier 1: Nuisance").check()
        page.get_by_label("Amount", exact=True).select_option("35")
        _wait_total(page, "$35.00")
        assert not page.get_by_label("Hours of labor").is_visible()

        page.get_by_label("Tier 4: Named fine").check()
        page.get_by_label("Which fine").select_option("dumpster")
        _wait_total(page, "$100.00")
        page.get_by_label("Which fine").select_option("sawstop")
        _wait_total(page, "$200.00")
        assert page.get_by_label("Who paid for the parts").is_visible()

        page.get_by_label("Tier 3: Negligent damage").check()
        page.get_by_label("What the parts cost ($)").fill("100")
        page.get_by_label("Hours of labor").fill("2")
        _wait_total(page, "$220.00")
        page.locator("[data-fine-approval]").wait_for()

        page.get_by_label("Tier 2: Labor").check()
        _wait_total(page, "$100.00")
        assert page.locator("[data-fine-approval]").count() == 0
        page.get_by_label("Who did the work").select_option(str(worker.pk))
        page.locator("[data-fine-preview]", has_text="Wendy Worker").wait_for()
        page.get_by_label("What happened").fill("Ran the planer on a board full of nails.")
        page.get_by_label("Hours of labor").press("Enter")  # never sends
        assert not Fine.objects.exists()
        _look(page, "form")

        mail.outbox.clear()
        page.get_by_role("button", name="Send the Notice").click()
        page.locator("[data-fine-status='sent']").wait_for()
        fine = Fine.objects.get()
        assert [(message.to, message.subject) for message in mail.outbox] == [
            ([fined.user.email], "You've been fined $100.00")
        ]
        if os.environ.get("FINES_SHOTS"):
            Path(os.environ["FINES_SHOTS"], "notice.html").write_text(mail.outbox[0].alternatives[0][0])
        _look(page, "officer")

        page.context.clear_cookies()
        login_via_code(fined.user.email)
        page.goto(f"{live_server.url}{reverse('hub_fine', args=[fine.pk])}")
        _look(page, "member")
        page.get_by_role("button", name="Contest This Fine").click()
        box = page.get_by_label("Why are you contesting it?")
        # Refused: the window comes back open with the words still in it, on the fine's own address.
        Fine.objects.update(contest_deadline=fine.sent_at)
        box.fill("Line one.\nLine two.")
        page.get_by_role("button", name="Contest", exact=True).click()
        page.get_by_text("The 48 hours to contest this fine are over.").wait_for()
        assert box.is_visible() and box.input_value() == "Line one.\nLine two."
        page.wait_for_url(f"**{reverse('hub_fine', args=[fine.pk])}")
        Fine.objects.update(contest_deadline=fine.contest_deadline)
        box.fill("I checked it with the metal detector first.")
        _look(page, "contest")
        page.get_by_role("button", name="Contest", exact=True).click()
        page.locator("[data-fine-status='contested']").wait_for()
        assert page.get_by_role("button", name="Contest This Fine").count() == 0

        page.context.clear_cookies()
        login_via_code(executor.user.email)
        page.goto(f"{live_server.url}{reverse('hub_fine', args=[fine.pk])}")
        page.get_by_text("I checked it with the metal detector first.").wait_for()
        assert not page.get_by_label("New amount ($)").is_visible()
        page.get_by_label("Reduce").check()
        page.get_by_label("New amount ($)").fill("50")
        page.get_by_label("Why").fill("The detector is known to miss some.")
        _look(page, "decide")
        page.get_by_role("button", name="Save Decision").click()
        page.locator("[data-fine-decision='reduce']").wait_for()
        assert page.locator("[data-fine-amount]").inner_text().split() == ["$50.00", "$100.00"]
        _look(page, "decided")

        fine.refresh_from_db()
        assert (fine.decision, fine.amount, fine.decided_by) == ("reduce", 50, executor)
        assert [str(split.amount) for split in fine.splits.all()] == ["35.00", "7.50", "7.50"]

    def it_is_cancelled_by_its_writer_before_it_is_contested(live_server, page, login_via_code):
        guild = GuildFactory(name="Wood Shop")
        officer, fined = _person("Olive Officer"), _person("Finn Fined")
        GuildStaffMembershipFactory(guild=guild, member=officer, role=GuildStaffMembership.Role.SECRETARY)
        fine = fines.submit(
            fines.save_draft(
                Fine(
                    member=fined,
                    guild=guild,
                    issued_by=officer,
                    source_of_authority=officer,
                    incident_date=timezone.localdate(),
                    description="Left the dust collector off.",
                    tier=Fine.Tier.NUISANCE,
                ),
                nuisance_amount=Decimal(20),
            )
        )
        url = f"{live_server.url}{reverse('hub_fine', args=[fine.pk])}"
        page.set_viewport_size(DESKTOP)
        login_via_code(officer.user.email)

        def _open(size: dict[str, int]) -> None:
            page.set_viewport_size(size)
            page.goto(url)  # a fresh load, so a phone starts with its sidebar closed
            page.wait_for_function(NO_SIDEWAYS_SCROLL)

        for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
            _open(size)
            page.get_by_role("button", name="Cancel This Fine").click()
            page.get_by_role("button", name="Keep It").wait_for()
            _shoot(page, f"cancel-confirm-{width}")
        page.get_by_role("button", name="Keep It").click()
        page.get_by_role("button", name="Keep It").wait_for(state="hidden")
        fine.refresh_from_db()
        assert fine.status == "sent"

        page.get_by_role("button", name="Cancel This Fine").click()
        page.get_by_role("dialog").get_by_role("button", name="Cancel This Fine").click()
        page.get_by_text("We emailed Finn Fined that they owe nothing.").wait_for()
        assert page.locator("[data-fine-status='cancelled']").count() == 1
        assert mail.outbox[-1].subject == "Your fine was cancelled"
        for who in (officer, fined):
            if who is fined:
                page.context.clear_cookies()
                login_via_code(fined.user.email)
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                _open(size)
                page.locator("[data-fine-cancelled]").wait_for()
                _shoot(page, f"cancelled-{'member' if who is fined else 'officer'}-{width}")
        page.get_by_text("This fine was cancelled. You owe nothing.").wait_for()
        assert page.get_by_role("button", name="Contest This Fine").count() == 0


def _small_fine(guild, officer: Member, fined: Member) -> Fine:
    """A sent $20 fine whose 48 hours are over."""
    fine = fines.submit(
        fines.save_draft(
            Fine(
                member=fined,
                guild=guild,
                issued_by=officer,
                source_of_authority=officer,
                incident_date=timezone.localdate(),
                description="Left the dust collector off.",
                tier=Fine.Tier.NUISANCE,
            ),
            nuisance_amount=Decimal(20),
        )
    )
    Fine.objects.update(contest_deadline=fine.sent_at)
    return Fine.objects.get(pk=fine.pk)


def _open_menu(page, trigger, item):
    """The row's Actions menu, opened unless it already is: its option ``item``.

    Any scroll closes an open menu and these pages scroll smoothly, so one that closed is opened again.
    """
    trigger.scroll_into_view_if_needed()
    for _ in range(4):
        page.wait_for_timeout(400)  # a scroll still under way closes the menu now, not after the check
        if item.is_visible():
            return item
        if trigger.get_attribute("aria-expanded") != "true":
            trigger.click()
        try:
            item.wait_for(timeout=5000)
        except PlaywrightTimeoutError:
            continue
    item.wait_for(timeout=5000)
    return item


def _open_fine_member(page):
    """Finn's Actions menu, opened unless it already is: its Fine Member option."""
    trigger = page.get_by_role("button", name="Actions for Finn Fined")
    return _open_menu(page, trigger, page.get_by_role("menuitem", name="Fine Member"))


def _shoot_menu(page, trigger, name: str) -> None:
    """With ``FINES_SHOTS`` set, a picture of the open Retry Refund menu in each theme."""
    folder = os.environ.get("FINES_SHOTS")
    for theme in ("light", "dark") if folder else ():
        page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
        page.wait_for_timeout(400)
        _open_menu(page, trigger, page.get_by_role("menuitem", name="Retry Refund"))
        page.screenshot(path=str(Path(folder or "", f"{name}-{theme}.png")))


def describe_fine_member_in_the_menus():
    def it_opens_the_form_with_the_member_picked_from_all_three_pages(live_server, page, login_via_code):
        guild = GuildFactory(name="Wood Shop")
        admin, fined = _person("Ada Admin"), _person("Finn Fined")
        Member.objects.filter(pk=admin.pk).update(fog_role=Member.FogRole.ADMIN)
        GuildMembershipFactory(guild=guild, member=fined)
        page.set_viewport_size(DESKTOP)
        login_via_code(admin.user.email)
        form = f"{reverse('hub_fine_new')}?member={fined.pk}"
        places = {
            "directory": (reverse("hub_member_directory"), form),
            "manage-members": (reverse("hub_admin_members"), form),
            "guild": (
                f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=members",
                f"{form}&guild={guild.pk}",
            ),
        }
        for name, (path, opens) in places.items():
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                page.set_viewport_size(size)
                page.goto(f"{live_server.url}{path}")
                page.wait_for_function(NO_SIDEWAYS_SCROLL)
                item = _open_fine_member(page)
                for theme in ("light", "dark") if os.environ.get("FINES_SHOTS") else ():
                    page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
                    page.wait_for_timeout(400)
                    item = _open_fine_member(page)
                    page.screenshot(path=str(Path(os.environ["FINES_SHOTS"], f"menu-{name}-{width}-{theme}.png")))
            item.click()
            page.wait_for_url(f"**{opens}")
            assert page.get_by_label("Member", exact=True).input_value() == str(fined.pk)
            assert page.get_by_label("Guild", exact=True).input_value() == (str(guild.pk) if name == "guild" else "")


def describe_an_invoiced_fine():
    def it_is_paid_through_checkout_then_reduced_and_refunded(live_server, page, login_via_code, settings):
        settings.MEMBER_BASE_URL = live_server.url
        guild = GuildFactory(name="Wood Shop")
        officer, fined, executor = (_person(name) for name in ("Olive Officer", "Finn Fined", "Casey Decider"))
        GuildStaffMembershipFactory(guild=guild, member=officer, role=GuildStaffMembership.Role.TREASURER)
        LeadershipRoleFactory(listing=LeadershipListingFactory(member=executor), title="Guild Executor")
        fine = _small_fine(guild, officer, fined)
        mail.outbox.clear()
        assert fines.send_due_invoices().sent == 1
        [invoice] = mail.outbox
        url = f"{live_server.url}{reverse('hub_fine', args=[fine.pk])}"
        assert url in invoice.body
        if os.environ.get("FINES_SHOTS"):
            page.set_content(invoice.alternatives[0][0])
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                page.set_viewport_size(size)
                _shoot(page, f"invoice-email-{width}")

        def _each_width(name: str) -> None:
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                page.set_viewport_size(size)
                page.goto(url)  # a fresh load, so a phone starts with its sidebar closed
                page.wait_for_function(NO_SIDEWAYS_SCROLL)
                _shoot(page, f"{name}-{width}")

        stripe = FakeStripe()
        page.route("https://checkout.stripe.com/**", lambda route: route.fulfill(body="<h1>Stripe Checkout</h1>"))
        with stripe.patched():
            page.set_viewport_size(DESKTOP)
            login_via_code(fined.user.email)
            _each_width("unpaid-member")
            assert not stripe.opened  # looking at the invoice charges nothing
            page.get_by_role("button", name="Pay $20.00").click()
            page.wait_for_url("https://checkout.stripe.com/cs_1")
            assert stripe.opened[0]["amount_cents"] == 2000

            page.goto(stripe.opened[0]["success_url"])
            page.locator("[data-fine-pending]").wait_for()
            handle_fine_checkout_completed(stripe.pay("cs_1"))
            page.reload(wait_until="commit")  # the message goes away by itself, so wait for it from the start
            page.locator(".plt-msg", has_text="Paid. Thank you. Your receipt is on its way.").wait_for()
            assert page.locator("[data-fine-outcome]").inner_text() == "Paid"
            assert page.get_by_role("button", name="Pay $20.00").count() == 0
            assert mail.outbox[-1].subject == "Receipt for your fine"
            _each_width("paid-member")

            page.context.clear_cookies()
            login_via_code(executor.user.email)
            _each_width("paid-decider")
            page.get_by_label("Reduce").check()
            page.get_by_label("New amount ($)").fill("5")
            page.get_by_label("Why").fill("The collector was already broken.")
            page.get_by_role("button", name="Save Decision").click()
            page.locator("[data-fine-refunded]", has_text="$15.00").wait_for()
            assert stripe.refunds == [("pi_cs_1", 1500)]
            _each_width("refunded-officer")

            page.context.clear_cookies()
            login_via_code(fined.user.email)
            _each_width("refunded-member")
            page.locator("[data-fine-refunded]", has_text="$15.00").wait_for()


def describe_fines_on_the_books():
    def it_shows_on_payments_and_reconciliation_and_retries_a_refund_from_the_row(live_server, page, login_via_code):
        guild = GuildFactory(name="Wood Shop")
        officer, fined, worker, buyer, holder = (
            _person(name) for name in ("Olive Officer", "Finn Fined", "Wendy Worker", "Pip Parts", "Hollis Holder")
        )
        GuildStaffMembershipFactory(guild=guild, member=officer, role=GuildStaffMembership.Role.TREASURER)
        Member.objects.filter(pk=holder.pk).update(fog_role=Member.FogRole.ADMIN)
        give_financials(holder.user)
        fine = fines.submit(
            fines.save_draft(
                Fine(
                    member=fined,
                    guild=guild,
                    issued_by=officer,
                    source_of_authority=officer,
                    incident_date=timezone.localdate(),
                    description="Broke the band saw blade.",
                    tier=Fine.Tier.DAMAGE,
                    parts_cost=Decimal(40),
                    parts_payee=buyer,
                    labor_hours=Decimal(2),
                    labor_payee=worker,
                )
            )
        )
        Fine.objects.update(contest_deadline=fine.sent_at)
        fines.send_due_invoices()
        stripe = FakeStripe()
        with stripe.patched():
            fines.mark_paid(fine, payment_intent="pi_books", session_id="cs_books", amount_total=14800)
            stripe.refusing = True
            fines.decide(fine, by=holder, decision="reduce", note="Shared blame.", amount=Decimal(74))
            stripe.refusing = False

            page.set_viewport_size(DESKTOP)
            login_via_code(holder.user.email)
            dashboard = f"{live_server.url}{reverse('billing_admin_dashboard')}"

            def _each_width(name: str, query: str) -> None:
                for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                    page.set_viewport_size(size)
                    page.goto(f"{dashboard}?{query}")  # a fresh load, so a phone starts with its sidebar closed
                    page.wait_for_function(NO_SIDEWAYS_SCROLL)
                    _shoot(page, f"{name}-{width}")

            _each_width("payments-refund-failed", "tab=payments")
            row = page.locator(f'[data-payment="fine:{fine.pk}"]')
            trigger = row.get_by_role("button", name="Actions for Fine, Tier 3: Negligent damage, Wood Shop")
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                page.set_viewport_size(size)
                page.goto(f"{dashboard}?tab=payments")
                page.wait_for_function(NO_SIDEWAYS_SCROLL)
                _open_menu(page, trigger, page.get_by_role("menuitem", name="Retry Refund"))
                # Its page (#1897), and no Refund: only the refused one again.
                assert page.get_by_role("menuitem").all_inner_texts() == ["View Details", "Retry Refund"]
                _shoot_menu(page, trigger, f"payments-refund-failed-menu-{width}")

            page.get_by_label("Source", exact=True).select_option("fine")
            page.wait_for_url("**source=fine**")
            retry = page.get_by_role("menuitem", name="Retry Refund")
            _open_menu(page, trigger, retry)
            retry.click()
            page.get_by_text("$74.00 refunded").wait_for()
            assert page.locator("[data-payments-fine-retry]").count() == 0
            assert stripe.refunds == [("pi_books", 7400)]
            _each_width("payments", "tab=payments")

            _each_width("reconciliation", "tab=reconciliation")
            assert page.locator("[data-recon-mark-all]").count() == 0
            for payee, amount in ((worker, "$35.00"), (buyer, "$20.00")):
                owed = page.locator(f'[data-recon-row="fine_payee:{payee.pk}"]')
                assert owed.locator("[data-recon-not-due]").inner_text().startswith(amount)  # then the day it is due
                assert owed.locator("[data-recon-owed-now]").inner_text() == "$0.00"
            _each_width("transactions", "tab=transactions")
            page.goto(f"{dashboard}?tab=reconciliation")
            page.locator(f'[data-recon-row="fine_payee:{worker.pk}"] [data-recon-count]').click()
            line = page.locator(f'[data-transaction="fine:{fine.pk}"]')
            line.get_by_text("Not yet due, falls due").wait_for()
            assert line.locator("[data-recon-viewer-share]").inner_text() == "$35.00"
            _open_menu(page, line.get_by_role("button"), page.get_by_role("menuitem", name="View Details"))
            assert page.get_by_role("menuitem").count() == 1  # nothing to pay yet, and never adjusted


def describe_a_fine_paid_out_and_on_the_register():
    def it_pays_the_labor_and_the_parts_and_is_on_the_violation_register(live_server, page, login_via_code):
        guild = GuildFactory(name="Wood Shop")
        officer, fined, worker, buyer, executor, holder = (
            _person(name)
            for name in (
                "Olive Officer",
                "Finn Fined",
                "Wendy Worker",
                "Pip Parts",
                "Casey Decider",
                "Hollis Holder",
            )
        )
        GuildStaffMembershipFactory(guild=guild, member=officer, role=GuildStaffMembership.Role.TREASURER)
        LeadershipRoleFactory(listing=LeadershipListingFactory(member=executor), title="Guild Executor")
        Member.objects.filter(pk=holder.pk).update(fog_role=Member.FogRole.ADMIN)
        give_financials(holder.user)
        now = timezone.now()
        settings_obj = BillingSettings.load()
        settings_obj.connect_enabled = True
        settings_obj.save()
        BillingSettings.objects.update(payouts_on_since=now - timedelta(days=60))
        PayoutAccount.objects.create(
            member=worker,
            stripe_account_id="acct_worker",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=now - timedelta(days=50),
        )
        # An older $20 fine, past the 6 months, and one paid three days ago for labor and parts.
        old = _small_fine(guild, officer, fined)
        Fine.objects.filter(pk=old.pk).update(sent_at=now - timedelta(days=200))
        fine = fines.submit(
            fines.save_draft(
                Fine(
                    member=fined,
                    guild=guild,
                    issued_by=officer,
                    source_of_authority=officer,
                    incident_date=timezone.localdate(),
                    description="Broke the band saw blade.",
                    tier=Fine.Tier.DAMAGE,
                    parts_cost=Decimal(40),
                    parts_payee=buyer,
                    labor_hours=Decimal(2),
                    labor_payee=worker,
                )
            )
        )
        Fine.objects.filter(pk=fine.pk).update(contest_deadline=fine.sent_at)
        fines.send_due_invoices()
        fines.mark_paid(fine, payment_intent="pi_out", session_id="cs_out", amount_total=14800)
        Fine.objects.filter(pk=fine.pk).update(paid_at=now - timedelta(days=3))
        with (
            patch("billing.stripe_utils.charge_for_payment_intent", return_value="ch_out"),
            patch("billing.stripe_utils.find_payout_transfers", return_value=[]),
            patch("billing.stripe_utils.create_transfer", return_value="tr_out") as transfer,
        ):
            assert run_payouts().sent == 1
        assert transfer.call_args.kwargs["amount_cents"] == 7000
        assert Payout.objects.get(payee=buyer).status == Payout.Status.OWED_MANUALLY

        def _open(path: str) -> None:
            """The page with no offer of a tour over it, which every new person gets."""
            page.goto(f"{live_server.url}{path}")
            page.evaluate("() => document.querySelectorAll('[data-pl-tour-offer]').forEach((el) => el.remove())")

        def _each_width(name: str, path: str) -> None:
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                page.set_viewport_size(size)
                _open(path)  # a fresh load, so a phone starts with its sidebar closed
                page.wait_for_function(NO_SIDEWAYS_SCROLL)
                _shoot(page, f"{name}-{width}")

        # The treasurer: Stripe sent the labor, and the parts wait to be paid by hand.
        login_via_code(holder.user.email)
        start = (timezone.localdate() - timedelta(days=20)).isoformat()
        dates = f"start={start}&end={timezone.localdate().isoformat()}"
        dashboard = reverse("billing_admin_dashboard")
        _each_width("payout-reconciliation", f"{dashboard}?tab=reconciliation&{dates}")
        owed = page.locator(f'[data-recon-row="fine_payee:{buyer.pk}"]')
        assert owed.locator("[data-recon-owed-now]").inner_text() == "$40.00"
        _each_width("payout-transactions", f"{dashboard}?tab=transactions&{dates}")
        line = page.locator(f'[data-transaction="fine:{fine.pk}"]')
        assert line.locator('[data-line-payout-state="sent"]').count() == 1
        mark = page.get_by_role("menuitem", name="Pip Parts Paid by Hand")
        _open_menu(page, line.get_by_role("button", name="Actions for Fine"), mark).click()
        page.get_by_role("dialog").get_by_role("button", name="Paid by Hand").click()
        line.locator('[data-line-payout-state="paid_by_hand"]').wait_for()
        assert Payout.objects.get(payee=buyer).is_paid_by_hand
        _each_width("payout-transactions-paid-by-hand", f"{dashboard}?tab=transactions&{dates}")

        # Admin Tools has the register for an admin.
        _each_width("register-admin-tools", reverse("hub_admin_tools"))
        page.locator("[data-tool-violations]").click()
        page.wait_for_url(f"**{reverse('hub_violation_register')}")

        # Who did the work sees their own share, and nothing of the fine.
        page.context.clear_cookies()
        login_via_code(worker.user.email)
        _each_width("payout-payee", f"{reverse('hub_user_settings')}?tab=payouts")
        card = page.locator("[data-payouts-earnings]").inner_text()
        assert "Labor" in card and "$70.00" in card and "fine" not in card.lower() and "Finn" not in card

        # The Guild Executor finds the register on Admin Tools too, narrows it, and opens the fine.
        page.context.clear_cookies()
        login_via_code(executor.user.email)
        _each_width("register", reverse("hub_violation_register"))
        assert page.locator("[data-violation]").count() == 2
        _each_width("register-6-months", f"{reverse('hub_violation_register')}?period=6-months")
        _open(reverse("hub_admin_tools"))
        page.locator("[data-tool-violations]").click()
        page.get_by_role("link", name="Last 6 Months").click()
        page.wait_for_url("**period=6-months")
        assert page.locator("[data-violation]").count() == 1
        view = page.get_by_role("menuitem", name="View Fine")
        _open_menu(page, page.get_by_role("button", name="Actions for Finn Fined's fine"), view).click()
        page.wait_for_url(f"**{reverse('hub_fine', args=[fine.pk])}")
        # Changing it now asks nothing about the share already sent: whoever got it keeps it.
        page.locator("[data-fine-decide]").wait_for()
        assert page.locator("[name=share_decision]").count() == 0
        _each_width("decide-after-payout", reverse("hub_fine", args=[fine.pk]))


def describe_a_fine_worked_off():
    def it_closes_the_guild_s_booking_until_it_is_held_and_is_owed_again_when_the_work_falls_short(
        live_server, page, login_via_code, settings
    ):
        settings.MEMBER_BASE_URL = live_server.url
        guild = GuildFactory(name="Wood Shop")
        GuildOrientationSettingsFactory(guild=guild)
        slot = OrientationSlotFactory(guild=guild, orientation_type=OrientationTypeFactory(guild=guild, name="Planer"))
        planer = EquipmentFactory(name="Planer", guild=guild)
        admin, officer, fined = (_person(name) for name in ("Ada Admin", "Olive Officer", "Finn Fined"))
        Member.objects.filter(pk=admin.pk).update(fog_role=Member.FogRole.ADMIN)
        GuildStaffMembershipFactory(guild=guild, member=officer, role=GuildStaffMembership.Role.TREASURER)
        fine = _small_fine(guild, officer, fined)
        assert fines.send_due_invoices().sent == 1
        url = f"{live_server.url}{reverse('hub_fine', args=[fine.pk])}"

        def _each_width(name: str, address: str = url) -> None:
            for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
                page.set_viewport_size(size)
                page.goto(address)  # a fresh load, so a phone starts with its sidebar closed
                page.wait_for_function(NO_SIDEWAYS_SCROLL)
                _shoot(page, f"{name}-{width}")

        def _sign_in(member: Member) -> None:
            page.context.clear_cookies()
            login_via_code(member.user.email)

        def _mark(button: str) -> None:
            page.goto(url)
            page.get_by_role("button", name=button).click()
            page.get_by_role("dialog").get_by_role("button", name=button).click()
            page.locator(".plt-msg", has_text="Marked. We emailed Finn Fined.").wait_for()

        # Unpaid: booking with the guild is closed, and each page that books says why and links the fine.
        page.set_viewport_size(DESKTOP)
        _sign_in(fined)
        for name, path in (
            ("orientations", reverse("hub_orientations")),
            ("equipment", reverse("hub_equipment_detail", args=[planer.slug])),
            ("guild", f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations"),
        ):
            _each_width(f"blocked-{name}", f"{live_server.url}{path}")
            page.locator("[data-fine-block-notice]:visible").wait_for()
        page.locator("[data-fine-block-notice]:visible").get_by_role("link", name="See the Fine").click()
        page.wait_for_url(url)
        assert not slot.bookings.exists()

        # The source of authority lets them repair it for part of the fine; a refusal keeps what was typed.
        _sign_in(officer)
        for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
            page.set_viewport_size(size)
            page.goto(url)
            page.get_by_role("button", name="Let Them Work It Off").click()
            page.get_by_label("Repair or undo the damage").check()
            assert not page.get_by_label("Amount it takes off ($)").is_visible()
            page.get_by_label("Part of the fine").check()
            page.get_by_label("Amount it takes off ($)").fill("20")
            page.get_by_label("Finish by").fill((timezone.localdate() + timedelta(days=14)).isoformat())
            page.get_by_label("What they will do").fill("Clean and oil the dust collector.")
            _shoot(page, f"approve-{width}")
        page.get_by_role("button", name="Approve", exact=True).click()
        page.get_by_text("That is all of it. Pick all of the fine").wait_for()
        assert page.get_by_label("What they will do").input_value() == "Clean and oil the dust collector."
        page.get_by_label("Amount it takes off ($)").fill("5")
        page.get_by_role("button", name="Approve", exact=True).click()
        page.locator(".plt-msg", has_text="This fine is on hold. We emailed Finn Fined.").wait_for()
        assert page.locator("[data-fine-outcome]").inner_text() == "On hold for repair"
        _shoot_email(page, "hold-email")
        _each_width("held-officer")
        for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
            page.set_viewport_size(size)
            page.goto(url)
            page.get_by_role("button", name="Work Is Done").click()
            page.get_by_role("dialog").get_by_role("button", name="Cancel").wait_for()
            _shoot(page, f"mark-{width}")

        # On hold: nothing to pay, and booking is open again.
        _sign_in(fined)
        _each_width("held-member")
        assert page.get_by_role("button", name="Pay").count() == 0
        page.goto(f"{live_server.url}{reverse('hub_equipment_detail', args=[planer.slug])}")
        page.get_by_text("You're all set.").wait_for()

        # Not good enough: owed in full again, with a new invoice. Then a second try settles all of it.
        _sign_in(officer)
        _mark("Not Good Enough")
        assert mail.outbox[-1].subject == "Invoice for your $20.00 fine"
        _shoot_email(page, "again-invoice-email")
        _sign_in(fined)
        _each_width("owed-again-member")
        page.get_by_role("button", name="Pay $20.00").wait_for()

        Fine.objects.update(invoiced_at=timezone.now() - timedelta(days=30))
        assert fines.flag_unpaid_fines().sent == 1
        _shoot_email(page, "unpaid-30-days-email")
        fines.hold(
            _small_fine(guild, officer, _person("Hana Held")),
            by=officer,
            kind="repair",
            covers=None,
            due_on=timezone.localdate(),
            note="Sand the bench.",
        )
        settled = _small_fine(guild, officer, _person("Sol Settled"))
        fines.hold(settled, by=officer, kind="other", covers=None, due_on=timezone.localdate(), note="Sweep.")
        fines.mark_work(settled, by=officer, work_pk=Fine.objects.get(pk=settled.pk).recompense.pk, done=True)
        _shoot_email(page, "marked-email")
        _sign_in(admin)
        register = f"{live_server.url}{reverse('hub_violation_register')}"
        _each_width("register", register)
        labels = page.locator("[data-violations] [data-fine-outcome]").all_inner_texts()
        assert sorted(labels) == ["On hold for repair", "Settled by other work", "Unpaid over 30 days"]


def _shoot_email(page, name: str) -> None:
    """With ``FINES_SHOTS`` set, a picture of the newest email at each width; the page is left on the email."""
    if not os.environ.get("FINES_SHOTS"):
        return
    before = page.url
    page.goto("about:blank")
    page.set_content(mail.outbox[-1].alternatives[0][0])
    for width, size in (("phone", PHONE), ("desktop", DESKTOP)):
        page.set_viewport_size(size)
        page.screenshot(path=str(Path(os.environ["FINES_SHOTS"], f"{name}-{width}.png")), full_page=True)
    page.goto(before)
