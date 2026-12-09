"""End-to-end: an artist sees their take-home and their sales; an admin sees piece sales on Payments and Reports (#1484, part 7).

An active member opens New Piece and types a price; the line under Price says about what they get from
each sale, $21.51 of $28.00 at Past Lives' 20%, and follows the price as it changes. Sell Your Work
lists a sold piece's sales with their share and payout status: Sent for one whose fee was read,
Waiting on Stripe's fee for one still pending. An admin sees the sale on Payments with no refund
action, and on Reconciliation as a Piece line under an Artists group.

``GUIDANCE_1484_DIR=<dir>`` takes the fragment's three guidance shots to the standard frame
(``tests/e2e/guidance.py``); ``CAPTURE_1484_DIR=<dir>`` saves the PR pictures, dark and light, desktop
and phone. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import io
import os
from decimal import Decimal
from datetime import timedelta
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageDraw

from billing.models import BillingSettings, Payout, StripeFeeRecord
from membership.models import AdminCapability, Member
from sell.models import Piece, PiecePhoto, Sale
from tests.e2e.guidance import shoot
from tests.membership.factories import MemberFactory, MembershipPlanFactory

ARTIST_EMAIL = "sell-artist-marisol@example.com"
ADMIN_EMAIL = "sell-admin-tobiah@example.com"
CAPTURE_DIR = os.environ.get("CAPTURE_1484_DIR")
GUIDANCE_DIR = os.environ.get("GUIDANCE_1484_DIR")
DESKTOP = {"width": 1280, "height": 800}
PHONE = {"width": 390, "height": 844}


def _photo(name: str, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> SimpleUploadedFile:
    """A soft two tone picture standing in for a photo of the piece."""
    image = Image.new("RGB", (800, 600), top)
    draw = ImageDraw.Draw(image)
    for y in range(600):
        mix = y / 599
        draw.line([(0, y), (800, y)], fill=tuple(int(a + (b - a) * mix) for a, b in zip(top, bottom, strict=True)))
    draw.ellipse([250, 170, 550, 470], fill=(min(top[0] + 40, 255), min(top[1] + 30, 255), min(top[2] + 20, 255)))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


def _sign_in(login_via_code, email: str, name: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    login_via_code(email)
    member = Member.objects.get(user=get_user_model().objects.get(username=email))
    member.fog_role = fog_role
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.preferred_name = ""
    member.welcome_dismissed_at = timezone.now()
    member.guided_tours_enabled = False
    member.save()
    member.sync_user_permissions()
    return member


def _piece(member: Member, title: str, price: str, colors: tuple[tuple[int, int, int], tuple[int, int, int]]) -> Piece:
    piece = Piece.objects.create(
        created_by=member, title=title, description="Wheel thrown stoneware.", price=Decimal(price), quantity=2
    )
    piece.set_artists([], None)
    PiecePhoto.objects.create(piece=piece, image=_photo(f"{title}.jpg", *colors), sort_order=0)
    return piece


def _sale(piece: Piece, pi: str, days_ago: int, *, fee_read: bool) -> Sale:
    sale = Sale.record(piece, payment_intent=pi, session_id=f"cs_{pi}", amount_cents=piece.price_cents)
    Sale.objects.filter(pk=sale.pk).update(sold_at=timezone.now() - timedelta(days=days_ago))
    sale.refresh_from_db()
    if fee_read:
        StripeFeeRecord.objects.create(
            stripe_payment_intent_id=pi,
            status=StripeFeeRecord.Status.RECORDED,
            amount_cents=sale.price_cents,
            fee_cents=111,
            net_cents=sale.price_cents - 111,
        )
    return sale


def _seed_sales(artist: Member) -> Piece:
    """A teapot sold twice: four days ago and paid out, and an hour ago with Stripe's fee not read yet."""
    BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
    _piece(artist, "Speckled Moon Mug", "18.00", ((52, 70, 92), (20, 28, 40)))
    teapot = _piece(artist, "Ember Glaze Teapot", "28.00", ((150, 82, 48), (60, 30, 22)))
    paid = _sale(teapot, "pi_e2e_teapot_paid", 4, fee_read=True)
    Payout.objects.create(
        sale=paid,
        payee=artist,
        amount_cents=2151,
        due_at=paid.sold_at + timedelta(hours=48),
        status=Payout.Status.SENT,
        sent_at=paid.sold_at + timedelta(hours=48),
        stripe_transfer_id="tr_e2e_teapot",
    )
    _sale(teapot, "pi_e2e_teapot_new", 0, fee_read=False)
    return teapot


def _theme(page, theme: str) -> None:
    page.evaluate(
        "(t) => t === 'light' ? document.documentElement.setAttribute('data-theme', 'light') : document.documentElement.removeAttribute('data-theme')",
        theme,
    )


def _capture(page, name: str, *, full_page: bool = False) -> None:
    """Save dark and light pictures at desktop and phone widths, when CAPTURE_1484_DIR is set."""
    if not CAPTURE_DIR:
        return
    Path(CAPTURE_DIR).mkdir(parents=True, exist_ok=True)
    for size_name, size in (("desktop", DESKTOP), ("phone", PHONE)):
        page.set_viewport_size(size)
        for theme in ("dark", "light"):
            _theme(page, theme)
            page.wait_for_timeout(400)
            page.mouse.move(0, 0)
            page.screenshot(
                path=str(Path(CAPTURE_DIR) / f"1484-p7-{name}-{size_name}-{theme}.png"), full_page=full_page
            )
    _theme(page, "dark")
    page.set_viewport_size(DESKTOP)


def _guidance_shot(page, step: int, target: str) -> None:
    """One of the fragment's guidance shots, when GUIDANCE_1484_DIR is set."""
    if not GUIDANCE_DIR:
        return
    page.locator(f'[data-guidance-target="{target}"]').first.scroll_into_view_if_needed()
    page.mouse.move(0, 0)
    shoot(page, Path(GUIDANCE_DIR) / f"step-{step}.png", target=target)
    page.evaluate("() => document.querySelectorAll('style[data-guidance-ring]').forEach((s) => s.remove())")


def _set_drawer(page, *, is_open: bool) -> None:
    """Open or close the hub sidebar (the body's Alpine ``sidebarOpen``) and let it settle."""
    page.evaluate("(v) => { Alpine.$data(document.body).sidebarOpen = v; }", is_open)
    page.wait_for_timeout(300)


def _no_sideways_scroll(page) -> None:
    """At a phone's width, with the sidebar drawer closed as a phone shows it, nothing scrolls sideways."""
    page.set_viewport_size(PHONE)
    _set_drawer(page, is_open=False)
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth")
    page.set_viewport_size(DESKTOP)
    _set_drawer(page, is_open=True)


def describe_sell_your_work():
    def it_shows_the_take_home_before_saving_and_each_sale_after(live_server, page, login_via_code, serve_media):
        artist = _sign_in(login_via_code, ARTIST_EMAIL, "Marisol Quintrell")
        artist.admin_capabilities.create(capability=AdminCapability.Capability.SELL_YOUR_WORK)  # #1557
        teapot = _seed_sales(artist)
        page.set_viewport_size(DESKTOP)

        page.goto(f"{live_server.url}{reverse('sell:new')}")
        estimate = page.locator("[data-sell-estimate]")
        estimate.get_by_text("Enter a price to see about what you'd get from each sale.").wait_for()
        page.fill("#id_title", "Ember Glaze Teapot")
        page.fill("#id_description", "Wheel thrown stoneware with an ember glaze.")
        page.fill("#id_price", "28")
        amount = page.locator("[data-sell-estimate-amount]")
        amount.wait_for()
        assert amount.inner_text() == "$21.51"
        assert "less Past Lives' 20%" in estimate.inner_text()
        page.fill("#id_price", "40")
        page.wait_for_function("() => document.querySelector('[data-sell-estimate-amount]').textContent === '$30.83'")
        page.fill("#id_price", "28")
        page.wait_for_function("() => document.querySelector('[data-sell-estimate-amount]').textContent === '$21.51'")
        _guidance_shot(page, 1, "sell.take-home")
        _capture(page, "new-piece")
        _no_sideways_scroll(page)

        page.goto(f"{live_server.url}{reverse('sell:label', kwargs={'pk': teapot.pk})}")
        page.locator("[data-sell-label-print]").wait_for()
        _guidance_shot(page, 2, "sell.print-label")

        page.goto(f"{live_server.url}{reverse('sell:pieces')}")
        sales = page.locator(f'[data-sell-sales="{teapot.pk}"]')
        sales.wait_for()
        statuses = sales.locator("[data-sell-sale-status]").all_inner_texts()
        assert statuses[0] == "Waiting on Stripe's fee"
        assert statuses[1].startswith("Sent ")
        assert "Your share about $21.51" in sales.inner_text() and "Your share $21.51" in sales.inner_text()
        _guidance_shot(page, 3, "sell.sales")
        _capture(page, "sales")
        _no_sideways_scroll(page)

    def it_shows_an_admin_each_sale_on_payments_and_reconciliation(live_server, page, login_via_code, serve_media):
        artist = MemberFactory(full_legal_name="Marisol Quintrell", preferred_name="")
        teapot = _seed_sales(artist)
        _sign_in(login_via_code, ADMIN_EMAIL, "Tobiah Fernsby", fog_role=Member.FogRole.ADMIN)
        page.set_viewport_size(DESKTOP)

        page.goto(f"{live_server.url}{reverse('billing_admin_dashboard')}?tab=payments&source=piece")
        final = page.locator("[data-payments-final]")
        final.first.wait_for()
        assert final.count() == 2
        assert page.get_by_role("button", name="Refund").count() == 0
        assert page.get_by_role("link", name="Ember Glaze Teapot").count() == 2
        _capture(page, "payments")

        page.goto(f"{live_server.url}{reverse('billing_admin_dashboard')}?tab=reconciliation")
        page.get_by_text("Artists", exact=True).first.wait_for()
        detail = page.locator(".pl-card", has=page.get_by_text("Transaction Detail", exact=True))
        detail.get_by_role("button", name="Show").click()
        lines = page.locator("tr", has_text="Ember Glaze Teapot")
        lines.first.wait_for()
        text = " ".join(lines.all_inner_texts())
        assert "Split pending until Stripe's fee is recorded" in text and "Stripe's fee $1.11 first" in text
        assert teapot.sales.count() == 2
        if CAPTURE_DIR:
            artists = page.locator(".pl-card", has=page.locator(".pl-section-label", has_text="Artists"))
            for theme in ("dark", "light"):
                _theme(page, theme)
                page.wait_for_timeout(400)
                artists.screenshot(path=str(Path(CAPTURE_DIR) / f"1484-p7-recon-artists-{theme}.png"))
                detail.screenshot(path=str(Path(CAPTURE_DIR) / f"1484-p7-recon-detail-{theme}.png"))
