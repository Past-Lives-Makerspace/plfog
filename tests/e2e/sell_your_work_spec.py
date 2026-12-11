"""End-to-end: an artist sees their take-home and their sales; an admin sees piece sales on Payments and Reports (#1484, part 7).

An active member opens New Piece and types their price before card fees; the line under it shows the
shelf price and their exact share (#1586: $28.00 is $29.15 on the shelf and $22.40 to them at Past
Lives' 20%), the same numbers ``sell.sales`` and ``Sale.split`` give, and follows the price and the
shares as they change. Sell Your Work lists a sold piece's sales with the exact share and payout
status, whether or not Stripe's fee is read. An admin sees the sale on Payments with no refund action,
and on Reconciliation as a Piece line under an Artists group.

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
from sell import sales as sell_sales
from sell.models import Piece, PiecePhoto, Sale, split_net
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
        take_home = page.locator("[data-sell-take-home]")
        take_home.get_by_text("Enter your price to see the shelf price and your share.").wait_for()
        page.fill("#id_title", "Ember Glaze Teapot")
        page.fill("#id_description", "Wheel thrown stoneware with an ember glaze.")
        for price in ("40", "0.72", "123.45", "28"):
            cents = round(Decimal(price) * 100)
            shelf = f"${sell_sales.shelf_price_cents(cents) / 100:.2f}"
            share = f"${split_net(cents, 20, [100])[1][0] / 100:.2f}"
            page.fill("#id_price", price)
            page.wait_for_function(
                "([shelf, share]) => document.querySelector('[data-sell-shelf-price]').textContent === shelf"
                " && document.querySelector('[data-sell-share-amount]').textContent === share",
                arg=[shelf, share],
            )
        assert (
            page.locator("[data-sell-shelf-price]").inner_text(),
            page.locator("[data-sell-share-amount]").inner_text(),
        ) == ("$29.15", "$22.40")
        text = take_home.inner_text()
        assert "which covers the card fee" in text and "Past Lives keeps 20% of your price" in text
        assert not any(word in text.lower() for word in ("about", "estimate", "less", "at least", "~"))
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
        assert "Waiting on Stripe's fee" not in statuses
        assert statuses[1].startswith("Sent ")
        assert sales.inner_text().count("Your share: $21.51") == 2
        assert "about" not in sales.inner_text()
        _guidance_shot(page, 3, "sell.sales")
        _capture(page, "sales")
        _no_sideways_scroll(page)

    def it_shows_the_creator_the_odd_cents_with_co_artists(live_server, page, login_via_code, serve_media):
        artist = _sign_in(login_via_code, ARTIST_EMAIL, "Marisol Quintrell")
        artist.admin_capabilities.create(capability=AdminCapability.Capability.SELL_YOUR_WORK)
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
        piece = _piece(artist, "Ember Glaze Teapot", "28.00", ((150, 82, 48), (60, 30, 22)))
        partners = [MemberFactory(full_legal_name=name, preferred_name="") for name in ("Odile Varn", "Pim Rask")]
        piece.set_artists(partners, [34, 33, 33])
        page.set_viewport_size(DESKTOP)

        page.goto(f"{live_server.url}{reverse('sell:edit', kwargs={'pk': piece.pk})}")
        # The $28.00 label leaves $26.89; Past Lives keeps $5.38 and the creator takes the odd cents of $21.51.
        assert page.locator("#id_price").input_value() == "26.89"
        expected = f"${split_net(2689, 20, [34, 33, 33])[1][0] / 100:.2f}"
        page.wait_for_function(
            "(share) => document.querySelector('[data-sell-share-amount]').textContent === share", arg=expected
        )
        assert expected == "$7.33" and page.locator("[data-sell-shelf-price]").inner_text() == "$28.00"
        page.fill(f"#id_share_{artist.pk}", "50")
        page.fill(f"#id_share_{partners[0].pk}", "25")
        page.fill(f"#id_share_{partners[1].pk}", "25")
        page.wait_for_function(
            "(share) => document.querySelector('[data-sell-share-amount]').textContent === share",
            arg=f"${split_net(2689, 20, [50, 25, 25])[1][0] / 100:.2f}",
        )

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
        assert text.count("Card fee $1.11 (2.9% + 30c)") == 2
        assert teapot.sales.count() == 2
        if CAPTURE_DIR:
            artists = page.locator(".pl-card", has=page.locator(".pl-section-label", has_text="Artists"))
            for theme in ("dark", "light"):
                _theme(page, theme)
                page.wait_for_timeout(400)
                artists.screenshot(path=str(Path(CAPTURE_DIR) / f"1484-p7-recon-artists-{theme}.png"))
                detail.screenshot(path=str(Path(CAPTURE_DIR) / f"1484-p7-recon-detail-{theme}.png"))
