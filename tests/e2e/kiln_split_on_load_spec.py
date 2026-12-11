"""End-to-end: load part of a multi-piece kiln ticket; the rest wait in the queue (#1595).

In a real browser at desktop and phone width: a ticked tile of six pieces shows Going in 6 of 6, a
one-piece tile shows none, and an unticked tile hides it. A tap on the number or its words never
unticks the tile (it is a <label>), and Enter in the number never submits the load. Confirm loaded
with 4 splits the ticket: the toast names the split and the rest wait on the page as a new ticket of
2 pieces. Set ``CAPTURE_1595_SCREENSHOTS=1`` to write the PR screenshots to ``mockups/screenshots/``,
and ``CAPTURE_1595_GUIDANCE=1`` for the What's New shots (docs/GUIDANCE.md). Run with
``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import expect

from kiln.models import KilnFiring, KilnTicket
from tests.e2e.guidance import shoot
from tests.e2e.kiln_tickets_spec import NO_SIDEWAYS_SCROLL, _open_the_kiln, _queued_ticket
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, MembershipPlanFactory

CREW_EMAIL = "kiln-split-crew@example.com"
SHOTS = Path(__file__).resolve().parents[2] / "mockups" / "screenshots"


def _capture(page, name: str) -> None:
    if os.environ.get("CAPTURE_1595_SCREENSHOTS"):
        SHOTS.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(SHOTS / name))


def _guidance(page, step: int, target: str | None = None) -> None:
    if os.environ.get("CAPTURE_1595_GUIDANCE"):
        shoot(page, SHOTS / "1595" / f"step-{step}.png", target=target)


def describe_loading_part_of_a_ticket():
    def it_loads_the_number_going_in_and_the_rest_wait_in_the_queue(live_server, page, login_via_code, serve_media):
        MembershipPlanFactory()
        _open_the_kiln()
        guild = GuildFactory(name="Ceramics Guild", slug="ceramics-guild")
        maker = MemberFactory(preferred_name="Maya Okafor")
        cups = _queued_ticket(maker, "glaze", (110, 45, 77), quantity=6, bottom_free_of_glaze=True, glaze_cone6=True)
        mug = _queued_ticket(maker, "glaze", (163, 93, 44), bottom_free_of_glaze=True, glaze_cone6=True)

        login_via_code(CREW_EMAIL)
        crew = get_user_model().objects.get(username=CREW_EMAIL).member
        GuildStaffMembershipFactory(guild=guild, member=crew)

        for width, height, shot in ((1280, 800, "desktop"), (390, 844, "phone")):
            page.set_viewport_size({"width": width, "height": height})
            page.goto(f"{live_server.url}{reverse('kiln:load')}?type=glaze")
            tile = page.locator(f'[data-ticket="{cups.pk}"]')
            box = tile.locator('input[name="tickets"]')
            going = tile.locator("[data-kiln-going]")
            count = going.get_by_role("spinbutton")
            expect(going).to_be_hidden()  # only while ticked
            expect(page.locator(f'[data-ticket="{mug.pk}"] [data-kiln-going]')).to_have_count(0)  # one piece: none

            tile.locator(".pl-kiln-tile__photo").click()
            expect(box).to_be_checked()
            expect(going).to_be_visible()
            expect(going).to_contain_text("Going in:")
            expect(going).to_contain_text("of 6")
            expect(count).to_have_value("6")

            # A tap on the number or its words never unticks the tile, and Enter never submits the load.
            count.click()
            expect(box).to_be_checked()
            going.get_by_text("Going in:").click()
            expect(box).to_be_checked()
            going.get_by_text("of 6").click()
            expect(box).to_be_checked()
            count.fill("4")
            count.press("Enter")
            expect(box).to_be_checked()
            expect(count).to_have_value("4")
            assert KilnFiring.objects.count() == 0
            assert page.evaluate(NO_SIDEWAYS_SCROLL)
            tile.evaluate("tile => tile.scrollIntoView({block: 'center'})")
            expect(tile.locator(".pl-kiln-tile__photo img")).to_have_js_property("complete", True)
            _capture(page, f"kiln-1595-going-in-{shot}.png")
            if shot == "desktop":
                _guidance(page, 1, target="kiln.going-in")

        # Unticking hides the number again; ticking brings it back for the load.
        tile.locator(".pl-kiln-tile__photo").click()
        expect(box).not_to_be_checked()
        expect(going).to_be_hidden()
        tile.locator(".pl-kiln-tile__photo").click()
        expect(going).to_be_visible()

        page.set_viewport_size({"width": 1280, "height": 800})
        page.get_by_role("button", name="Confirm loaded").click()
        expect(page.locator(".plt-msg")).to_contain_text(f"Ticket {cups.pk} split: 4 in the kiln, 2 back in the queue")
        rest = KilnTicket.objects.exclude(pk__in=[cups.pk, mug.pk]).get()
        expect(page.locator(".plt-msg")).to_contain_text(f"as ticket {rest.pk}.")
        expect(page.locator(f'[data-ticket="{rest.pk}"]')).to_contain_text("2 pieces")
        expect(page.locator(f'[data-ticket="{cups.pk}"]')).to_have_count(0)
        _guidance(page, 2)
        cups.refresh_from_db()
        assert (cups.status, cups.quantity) == (KilnTicket.Status.LOADED, 4)
        assert (rest.status, rest.quantity, rest.submitted_at) == (KilnTicket.Status.SUBMITTED, 2, cups.submitted_at)
