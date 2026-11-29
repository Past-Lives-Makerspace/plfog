"""End-to-end: a kiln ticket's photos open full screen in the shared photo viewer (#1364).

On a phone sized viewport the crew taps the magnifier on a Load the Kiln tile: the viewer opens on
the ticket's cover at full size, Next steps to the second photo, the X closes it, and the tile is
still unticked, because a button inside the tile's label never toggles its checkbox. On the
ticket's page a tap on the large photo opens the viewer, Escape closes it and hands focus back to
the photo, and a tap on the backdrop closes it too. Only a browser runs Alpine and the label's
activation, so a client spec cannot see any of this. Set ``CAPTURE_1364_SCREENSHOTS=1`` to write the
PR screenshots (phone and desktop, dark and light) to ``mockups/screenshots/`` (or
``CAPTURE_1364_DIR``), and ``CAPTURE_1364_GUIDANCE=1`` to write the What's New shots at the standard
frame to ``mockups/screenshots/1364/step-N.png``. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from PIL import Image, ImageDraw
from playwright.sync_api import Page, expect

from core.models import SiteConfiguration
from kiln.models import ClayOption, KilnTicket
from kiln.services import load_kiln
from tests.e2e.guidance import shoot
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, MembershipPlanFactory

CREW_EMAIL = "kiln-viewer-crew@example.com"
SHOTS = Path(os.environ.get("CAPTURE_1364_DIR") or Path(__file__).resolve().parents[2] / "mockups" / "screenshots")
PHONE = {"width": 390, "height": 844}
DESKTOP = {"width": 1280, "height": 860}
VIEWER = "[data-photo-viewer-box]"
COLORS = ((110, 45, 77), (163, 93, 44), (60, 110, 140))


def _jpeg(color: tuple[int, int, int], size: tuple[int, int]) -> SimpleUploadedFile:
    buffer = io.BytesIO()
    image = Image.new("RGB", size, (228, 222, 210))
    width, height = size
    ImageDraw.Draw(image).ellipse((width * 0.2, height * 0.25, width * 0.8, height * 0.85), fill=color)
    image.save(buffer, format="JPEG")
    return SimpleUploadedFile("pot.jpg", buffer.getvalue(), content_type="image/jpeg")


def _queued_ticket_with_three_photos() -> KilnTicket:
    """A glaze ticket in the queue from another maker, with three photos; the first is the cover."""
    clay, _ = ClayOption.objects.get_or_create(name="G-Mix 6", archived_at=None)
    maker = MemberFactory(preferred_name="Maya Okafor")
    ticket = KilnTicket.objects.create(
        maker=maker,
        firing_type="glaze",
        clay=clay,
        height_in=4,
        width_in=6,
        length_in=6,
        bottom_free_of_glaze=True,
        glaze_cone6=True,
        glaze_commercial=True,
        commercial_glaze_name="Amaco Celadon",
    )
    for color, size in zip(COLORS, ((900, 1200), (1200, 900), (1000, 1000)), strict=True):
        ticket.add_photo(_jpeg(color, size))
    ticket.submit()
    return ticket


def _capture(page: Page, name: str) -> None:
    """Write a viewport screenshot in the dark theme and a ``-light`` copy, when asked to."""
    if not os.environ.get("CAPTURE_1364_SCREENSHOTS"):
        return
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS / f"{name}.png"))
    page.evaluate("document.documentElement.setAttribute('data-theme', 'light')")
    page.wait_for_timeout(500)  # the theme's colour transitions settle before the shot
    page.screenshot(path=str(SHOTS / f"{name}-light.png"))
    page.evaluate("document.documentElement.setAttribute('data-theme', 'dark')")
    page.wait_for_timeout(500)


def _wait_for_photo(page: Page, selector: str) -> None:
    """Wait until the photo has pixels: a lazy tile is still blank when its page settles."""
    page.wait_for_function(f"() => (document.querySelector({selector!r}) || {{}}).naturalWidth > 0")


def _sign_in_the_crew(login_via_code) -> None:
    MembershipPlanFactory()
    config = SiteConfiguration.load()
    config.kiln_tickets_open = True
    config.save(update_fields=["kiln_tickets_open"])
    guild = GuildFactory(name="Ceramics Guild", slug="ceramics-guild")
    login_via_code(CREW_EMAIL)
    GuildStaffMembershipFactory(guild=guild, member=get_user_model().objects.get(username=CREW_EMAIL).member)


def _shoot_the_guidance(page: Page, live_server, crews_ticket: KilnTicket) -> None:
    """The What's New shots (docs/GUIDANCE.md): a cover on My Tickets, the viewer, the magnifier on Load the Kiln."""
    out = SHOTS / "1364"
    crew = get_user_model().objects.get(username=CREW_EMAIL).member
    KilnTicket.objects.filter(pk=crews_ticket.pk).update(maker=crew)  # the crew's own piece, so My Tickets lists it
    page.set_viewport_size({"width": 1280, "height": 800})  # the standard frame, before scrolling to the cover
    page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=['ceramics-guild'])}?tab=kiln")
    _wait_for_photo(page, '[data-guidance-target="kiln.photo-viewer"] img')
    page.evaluate(
        "document.querySelector('[data-guidance-target=\"kiln.photo-viewer\"]').scrollIntoView({block: 'center'})"
    )
    shoot(page, out / "step-1.png", target="kiln.photo-viewer")
    page.locator('[data-guidance-target="kiln.photo-viewer"]').click()
    expect(page.locator(VIEWER)).to_be_visible()
    page.locator("[data-photo-viewer-next]").click()
    _wait_for_photo(page, "[data-photo-viewer-img]")
    shoot(page, out / "step-2.png")
    page.keyboard.press("Escape")
    page.goto(f"{live_server.url}{reverse('kiln:load')}")
    _wait_for_photo(page, ".pl-kiln-tile__photo img")
    shoot(page, out / "step-3.png")


def describe_the_kiln_photo_viewer():
    def it_opens_steps_and_closes_on_a_phone_without_ticking_the_tile(
        live_server, page: Page, login_via_code, serve_media
    ):
        ticket = _queued_ticket_with_three_photos()
        photos = list(ticket.photos.all())
        _sign_in_the_crew(login_via_code)
        page.set_viewport_size(PHONE)
        page.goto(f"{live_server.url}{reverse('kiln:load')}")

        tile = page.locator(f'[data-tile][data-ticket="{ticket.pk}"]')
        checkbox = tile.locator("input[name=tickets]")
        expect(checkbox).not_to_be_checked()
        expect(page.locator(VIEWER)).to_be_hidden()
        _wait_for_photo(page, f'[data-ticket="{ticket.pk}"] .pl-kiln-tile__photo img')
        _capture(page, "1364-load-tile-phone")

        tile.locator("[data-photo-zoom]").click()
        viewer = page.locator(VIEWER)
        expect(viewer).to_be_visible()
        image = viewer.locator("[data-photo-viewer-img]")
        expect(image).to_have_attribute("src", photos[0].image.url)
        expect(viewer.locator("[data-photo-viewer-count]")).to_have_text("1 of 3")
        expect(viewer.locator("[data-photo-viewer-close]")).to_be_focused()
        expect(image).to_have_js_property("complete", True)
        _capture(page, "1364-viewer-phone")

        viewer.locator("[data-photo-viewer-next]").click()
        expect(image).to_have_attribute("src", photos[1].image.url)
        expect(viewer.locator("[data-photo-viewer-count]")).to_have_text("2 of 3")
        viewer.locator("[data-photo-viewer-prev]").click()
        viewer.locator("[data-photo-viewer-prev]").click()
        expect(viewer.locator("[data-photo-viewer-count]")).to_have_text("3 of 3")  # wraps at the ends

        viewer.locator("[data-photo-viewer-close]").click()
        expect(viewer).to_be_hidden()
        expect(checkbox).not_to_be_checked()  # the magnifier never ticks the tile
        tile.locator(".pl-kiln-tile__body").click()
        expect(checkbox).to_be_checked()  # and a tap anywhere else still does

        page.goto(f"{live_server.url}{reverse('kiln:detail', args=[ticket.pk])}")
        main = page.locator("[data-kiln-gallery-main]")
        expect(main).to_be_visible()
        _wait_for_photo(page, "[data-kiln-gallery-main] img")
        _capture(page, "1364-detail-phone")
        main.click()
        expect(viewer).to_be_visible()
        expect(image).to_have_attribute("src", photos[0].image.url)
        page.keyboard.press("ArrowRight")
        expect(image).to_have_attribute("src", photos[1].image.url)
        page.keyboard.press("Escape")
        expect(viewer).to_be_hidden()
        expect(main).to_be_focused()

        main.click()
        expect(viewer).to_be_visible()
        page.mouse.click(PHONE["width"] / 2, 20)  # the backdrop above the photo
        expect(viewer).to_be_hidden()
        assert not page.evaluate("document.documentElement.classList.contains('pl-photo-viewer-on')")

        if os.environ.get("CAPTURE_1364_GUIDANCE"):
            _shoot_the_guidance(page, live_server, ticket)

        if os.environ.get("CAPTURE_1364_SCREENSHOTS"):
            page.set_viewport_size(DESKTOP)
            page.goto(f"{live_server.url}{reverse('kiln:load')}")
            _wait_for_photo(page, f'[data-ticket="{ticket.pk}"] .pl-kiln-tile__photo img')
            _capture(page, "1364-load-tile-desktop")
            page.goto(f"{live_server.url}{reverse('kiln:detail', args=[ticket.pk])}")
            _wait_for_photo(page, "[data-kiln-gallery-main] img")
            _capture(page, "1364-detail-desktop")
            page.locator("[data-kiln-gallery-main]").click()
            expect(page.locator(VIEWER)).to_be_visible()
            expect(page.locator("[data-photo-viewer-img]")).to_have_js_property("complete", True)
            _capture(page, "1364-viewer-desktop")
            # Unload's smaller corner magnifier, so a tap on the middle of the photo still unticks the row.
            crew = get_user_model().objects.get(username=CREW_EMAIL).member
            firing = load_kiln(firing_type="glaze", ticket_pks=[ticket.pk], by=crew).firing
            assert firing is not None
            page.set_viewport_size(PHONE)
            page.goto(f"{live_server.url}{reverse('kiln:unload', args=[firing.pk])}")
            _wait_for_photo(page, ".pl-kiln-unload__photo img")
            expect(page.locator(".hub-sidebar")).not_to_be_in_viewport()  # the drawer has finished sliding away
            _capture(page, "1364-unload-row-phone")
