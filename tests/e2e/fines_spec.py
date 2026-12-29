"""End-to-end: an officer fines a member, the member contests it, and the Guild Executor reduces it (#1676).

The form's inputs follow the tier and its amount comes back from the server, so only a real browser shows
that each tier adds up as the officer picks it. Waits are on what the page shows, never a fixed sleep.
Set ``FINES_SHOTS=<folder>`` to also save each screen in both themes, on a desktop and at 390px.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

from django.contrib.auth.models import User
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from billing import fines
from billing.models import Fine
from membership.models import GuildStaffMembership, Member
from tests.membership.factories import (
    GuildFactory,
    GuildStaffMembershipFactory,
    LeadershipListingFactory,
    LeadershipRoleFactory,
    MembershipPlanFactory,
)

DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}
NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"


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
