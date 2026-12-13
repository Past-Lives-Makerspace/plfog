"""End-to-end: Save Draft keeps a new piece hidden until it is posted from the "..." menu (#1679).

In a real browser, because the busy submit script disables both buttons as the form submits, which
would drop a pressed button's own name: the hidden ``intent`` field the button sets is what reaches
the server. ``CAPTURE_1679_DIR=<dir>`` saves the PR pictures, dark and light, desktop and phone.
Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import io
import os
from pathlib import Path

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from billing.models import BillingSettings
from membership.models import AdminCapability, Member
from sell.models import Piece
from tests.membership.factories import MembershipPlanFactory

ARTIST_EMAIL = "sell-draft-artist@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1679_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}


def _sign_in(login_via_code) -> Member:
    MembershipPlanFactory()
    login_via_code(ARTIST_EMAIL)
    member = Member.objects.get(user=get_user_model().objects.get(username=ARTIST_EMAIL))
    member.status = Member.Status.ACTIVE
    member.full_legal_name = "Odalys Brennic"
    member.preferred_name = ""
    member.welcome_dismissed_at = timezone.now()
    member.guided_tours_enabled = False
    member.save()
    member.sync_user_permissions()
    member.admin_capabilities.create(capability=AdminCapability.Capability.SELL_YOUR_WORK)
    return member


def _jpeg(path: Path, color: tuple[int, int, int]) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (600, 450), color).save(buffer, format="JPEG")
    path.write_bytes(buffer.getvalue())
    return str(path)


def _capture(page, name: str) -> None:
    """Save dark and light pictures at desktop and phone widths, when CAPTURE_1679_DIR is set."""
    if not CAPTURE_DIR:
        return
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    for size_name, size in (("desktop", DESKTOP), ("phone", PHONE)):
        page.set_viewport_size(size)
        page.evaluate("(v) => { Alpine.$data(document.body).sidebarOpen = v; }", size_name == "desktop")
        for theme in ("dark", "light"):
            page.evaluate(
                "(t) => t === 'light' ? document.documentElement.setAttribute('data-theme', 'light')"
                " : document.documentElement.removeAttribute('data-theme')",
                theme,
            )
            page.wait_for_timeout(300)
            page.screenshot(path=str(Path(CAPTURE_DIR) / f"1679-{name}-{size_name}-{theme}.png"))
    page.evaluate("() => document.documentElement.removeAttribute('data-theme')")
    page.set_viewport_size(DESKTOP)
    page.evaluate("() => { Alpine.$data(document.body).sidebarOpen = true; }")


def describe_save_draft():
    def it_saves_a_hidden_draft_then_posts_it_from_the_menu(live_server, page, login_via_code, serve_media, tmp_path):
        _sign_in(login_via_code)
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
        page.set_viewport_size(DESKTOP)

        page.goto(f"{live_server.url}{reverse('sell:new')}")
        page.locator("#gallery-file-input").set_input_files(_jpeg(tmp_path / "vase.jpg", (120, 140, 160)))
        page.fill("#id_title", "Celadon Bud Vase")
        page.fill("#id_description", "Wheel thrown porcelain.")
        page.fill("#id_price", "32")
        actions = page.locator(".pl-sell-form-actions")
        actions.scroll_into_view_if_needed()
        if CAPTURE_DIR:
            page.evaluate("() => document.querySelector('.pl-sell-form-actions').scrollIntoView({block: 'center'})")
        _capture(page, "new-piece-buttons")
        page.locator("[data-sell-save-draft]").click()
        page.get_by_text("Draft saved. It stays hidden until you post it.").wait_for()

        piece = Piece.objects.get()
        assert piece.status == Piece.Status.DRAFT
        row = page.locator(f'[data-sell-piece="{piece.pk}"]')
        assert row.locator('[data-sell-status="draft"]').inner_text() == "Draft"
        row.locator(".pl-row-menu__trigger").click()
        page.locator(f'[data-sell-post="{piece.pk}"]').wait_for()
        _capture(page, "draft-menu")

        page.goto(f"{live_server.url}{reverse('sell:edit', kwargs={'pk': piece.pk})}")
        page.locator("[data-sell-photos-replace]").wait_for()
        _capture(page, "edit-draft")
        page.goto(f"{live_server.url}{reverse('sell:pieces')}")
        row.locator(".pl-row-menu__trigger").click()
        page.locator(f'[data-sell-post="{piece.pk}"]').click()
        page.get_by_text("Piece posted.").wait_for()
        piece.refresh_from_db()
        assert piece.status == Piece.Status.LISTED
