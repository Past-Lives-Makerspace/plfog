"""End-to-end: on Unload, an unticked piece goes back to the queue quietly (#1369).

In a real browser: the crew untick a piece that was simply not fired and pick "It was not fired.
Put it back in the queue, no message." What happened, the note and the photo hide, the row says
nobody is told, and the action bar's summary says the same. Another unticked piece still gets its
note. After Mark fired and notify the quiet piece is back in the queue with no reply and no notice.
Set ``CAPTURE_1369_SCREENSHOTS=1`` to write the PR screenshots to ``mockups/screenshots/``, and
``CAPTURE_1369_GUIDANCE=1`` for the What's New shots (docs/GUIDANCE.md). Run with
``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import expect

from core.models import Notification
from kiln.models import KilnReply, KilnTicket
from kiln.services import load_kiln
from membership.services.provisioning import provision_user_for_member
from tests.e2e.guidance import shoot
from tests.e2e.kiln_tickets_spec import NO_SIDEWAYS_SCROLL, _open_the_kiln, _queued_ticket
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, MembershipPlanFactory

CREW_EMAIL = "kiln-quiet-crew@example.com"
SHOTS = Path(__file__).resolve().parents[2] / "mockups" / "screenshots"


def _capture_both_themes(page, name: str) -> None:
    if not os.environ.get("CAPTURE_1369_SCREENSHOTS"):
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    for theme in ("dark", "light"):
        page.evaluate(f"document.documentElement.setAttribute('data-theme', '{theme}')")
        page.screenshot(path=str(SHOTS / f"{name}-{theme}.png"))


def _shoot_the_guidance(page, base_url: str, firing_pk: int, ticket_pk: int) -> None:
    """The What's New shots at the standard frame: untick the piece, then pick the quiet choice."""
    out = SHOTS / "1369"
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{base_url}{reverse('kiln:unload', args=[firing_pk])}")
    row = page.locator(f'[data-unload-row][data-ticket="{ticket_pk}"]')
    row.locator(".pl-kiln-unload__main input[name=fired]").uncheck()
    quiet = row.locator('[data-guidance-target="kiln.quiet-requeue"]')
    expect(quiet).to_be_visible()
    quiet.evaluate("label => label.scrollIntoView({block: 'center'})")
    shoot(page, out / "step-1.png")
    quiet.click()
    expect(row.locator("[data-kiln-except-note]")).to_be_hidden()
    quiet.evaluate("label => label.scrollIntoView({block: 'center'})")
    shoot(page, out / "step-2.png", target="kiln.quiet-requeue")


def describe_a_quiet_return_on_unload():
    def it_sends_a_piece_back_with_no_note_and_tells_nobody(live_server, page, login_via_code, serve_media):
        MembershipPlanFactory()
        _open_the_kiln()
        guild = GuildFactory(name="Ceramics Guild", slug="ceramics-guild")
        login_via_code(CREW_EMAIL)
        crew = get_user_model().objects.get(username=CREW_EMAIL).member
        crew.preferred_name = "Amber Lane"
        crew.save(update_fields=["preferred_name"])
        GuildStaffMembershipFactory(guild=guild, member=crew)
        makers = []
        for name in ("Maya Okafor", "Ben Carter", "Ivy Chen"):
            maker = MemberFactory(preferred_name=name, full_legal_name=name)
            provision_user_for_member(maker)
            makers.append(maker)
        bowls = _queued_ticket(makers[0], "bisque", (110, 45, 77))
        vase = _queued_ticket(makers[1], "bisque", (70, 120, 80))
        mug = _queued_ticket(makers[2], "bisque", (60, 80, 140))
        firing = load_kiln(firing_type="bisque", ticket_pks=[bowls.pk, vase.pk, mug.pk], by=crew).firing
        assert firing is not None

        def untick_two() -> None:
            page.goto(f"{live_server.url}{reverse('kiln:unload', args=[firing.pk])}")
            expect(page.locator("[data-kiln-unload]")).to_be_visible()
            # Ivy's mug cracked: her note goes as before.
            mug_row = page.locator(f'[data-unload-row][data-ticket="{mug.pk}"]')
            mug_row.locator(".pl-kiln-unload__photo").click()
            mug_row.locator("label.pl-radio-option", has_text="send my message").first.click()
            mug_row.locator("label.pl-chip", has_text="Cracked").click()
            mug_row.get_by_label("Message to Ivy Chen").fill("Your mug cracked at the handle.")
            # Ben's vase never went in: back to the queue, no message.
            row = page.locator(f'[data-unload-row][data-ticket="{vase.pk}"]')
            row.locator(".pl-kiln-unload__photo").click()
            expect(row.locator("[data-kiln-except]")).to_be_visible()
            expect(row.locator("[data-kiln-except-note]")).to_be_visible()
            row.locator("label.pl-radio-option", has_text="Put it back in the queue, no message").click()
            expect(row.locator("[data-kiln-except-note]")).to_be_hidden()
            expect(row.get_by_text("Back in the queue, nobody is told")).to_be_visible()
            expect(row.get_by_text("Gets your message instead")).to_be_hidden()
            summary = page.locator("[data-kiln-unload-summary]")
            expect(summary).to_contain_text("1 ready, 1 note, 1 back quietly")
            expect(summary).to_contain_text(f"Ticket {vase.pk} (Ben Carter) goes back to the queue. Nobody is told.")
            expect(summary).to_contain_text(f"Ivy Chen gets your note with ticket {mug.pk} ready for pickup.")
            assert page.evaluate(NO_SIDEWAYS_SCROLL)
            row.scroll_into_view_if_needed()

        page.set_viewport_size({"width": 1280, "height": 900})
        untick_two()
        _capture_both_themes(page, "1369-quiet-requeue-desktop")
        # The message path keeps its fields, now under where the ticket goes.
        page.locator(f'[data-unload-row][data-ticket="{mug.pk}"] [data-kiln-except-note]').scroll_into_view_if_needed()
        _capture_both_themes(page, "1369-message-path-desktop")
        page.set_viewport_size({"width": 390, "height": 844})
        untick_two()
        _capture_both_themes(page, "1369-quiet-requeue-phone")

        if os.environ.get("CAPTURE_1369_GUIDANCE"):
            _shoot_the_guidance(page, live_server.url, firing.pk, vase.pk)
            untick_two()  # the shots start from a fresh page; set both rows again before confirming

        page.get_by_role("button", name="Mark fired and notify").click()
        expect(page).to_have_url(f"{live_server.url}{reverse('kiln:log')}")
        expect(page.locator(".plt-msg", has_text="1 back in the queue")).to_be_visible()
        back = KilnTicket.objects.get(pk=vase.pk)
        assert (back.status, back.firing, back.submitted_at) == (KilnTicket.Status.SUBMITTED, None, vase.submitted_at)
        assert not KilnReply.objects.filter(ticket=vase).exists()
        assert KilnReply.objects.get(ticket=mug).outcome == KilnReply.Outcome.FIRED
        assert not Notification.objects.filter(user=makers[1].user).exists()
        assert Notification.objects.filter(user=makers[0].user).count() == 1
