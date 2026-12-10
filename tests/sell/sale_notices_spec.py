"""BDD specs for a piece sale's activity log line and the Shopper's receipt (#1584).

A sale writes one ``piece_sold`` activity row, which posts "<buyer> bought <piece> from <artists>
for $X" to the activity log with a link to the sale on the admin Payments tab; the Shopper gets one
receipt at the email they gave Stripe Checkout, however often the webhook comes.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import respx
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing.views import _dispatch_checkout_completed
from core.activity_feed_filters import feed_queryset
from core.activity_log import activity_message
from core.models import SiteActivity, SiteConfiguration
from membership.models import Member
from sell import notices, sales
from sell.models import Piece, PieceArtist, Sale, SaleArtist
from tests.membership.factories import MemberFactory
from tests.sell.checkout_spec import CLASSES, STRIPE, FakeStripe
from tests.sell.conftest import user_of
from tests.sell.factories import PieceFactory, SaleFactory

pytestmark = pytest.mark.django_db

_WEBHOOK = "https://discord.com/api/webhooks/1584/activity"
SAM = {"name": "Sam Rivera", "email": "sam.shopper@example.com"}
# Noon Pacific on Tuesday, December 8.
NOON_TUESDAY = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
PAYMENTS_LINK = "/billing/admin/dashboard/?tab=payments&source=piece&start=2026-12-08&end=2026-12-08"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.BOOK_BASE_URL = f"https://{CLASSES}"


@pytest.fixture
def stripe() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with (
        patch(f"{STRIPE}.retrieve_payment_intent", side_effect=fake.retrieve_payment_intent),
        patch(f"{STRIPE}.capture_payment_intent", side_effect=fake.capture_payment_intent),
        patch(f"{STRIPE}.cancel_payment_intent", side_effect=fake.cancel_payment_intent),
        patch(f"{STRIPE}.retrieve_checkout_session", side_effect=fake.retrieve_checkout_session),
        patch("core.events.channels.PushAdapter.deliver", return_value=True),
    ):
        yield fake


def _artists() -> tuple[Member, Member]:
    wren = MemberFactory(preferred_name="Wren", _pre_signup_email="wren@example.com")
    ada = MemberFactory(preferred_name="", full_legal_name="Ada Byron", _pre_signup_email="ada@example.com")
    user_of(wren), user_of(ada)
    return wren, ada


def _piece(**fields: Any) -> Piece:
    """A $28 piece by Wren (60%) and Ada (40%)."""
    wren, ada = _artists()
    piece = PieceFactory(created_by=wren, price=Decimal("28.00"), **fields)
    PieceArtist.objects.filter(piece=piece).update(share_percent=60)
    PieceArtist.objects.create(piece=piece, member=ada, share_percent=40)
    return piece


def _webhook(stripe: FakeStripe, session_id: str, capture: Any) -> None:
    with capture(execute=True):
        _dispatch_checkout_completed(
            {"type": "checkout.session.completed", "data": {"object": stripe.sessions[session_id]}}
        )


def _sale(buyer_name: str = "", buyer_email: str = "", piece: Piece | None = None) -> Sale:
    """A recorded sale at noon Tuesday, made without the task or the row so a spec runs them by hand."""
    piece = piece or _piece()
    sale = SaleFactory(piece=piece, sold_at=NOON_TUESDAY, buyer_name=buyer_name, buyer_email=buyer_email)
    for row in piece.artist_shares.all():
        SaleArtist.objects.create(sale=sale, member=row.member, share_percent=row.share_percent)
    return sale


def _receipts(address: str = SAM["email"]) -> list[Any]:
    return [message for message in mail.outbox if message.to == [address]]


def describe_the_activity_log_line():
    @respx.mock
    def it_posts_one_line_naming_buyer_piece_artists_and_price_with_a_payments_link(
        stripe, django_capture_on_commit_callbacks
    ):
        config = SiteConfiguration.load()
        config.discord_activity_webhook_url = _WEBHOOK
        config.save()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        piece = _piece(quantity=2)
        _webhook(stripe, stripe.hold(piece, "a", buyer=SAM), django_capture_on_commit_callbacks)

        assert route.call_count == 1
        sale = Sale.objects.get()
        day = timezone.localtime(sale.sold_at).date().isoformat()
        link = f"/billing/admin/dashboard/?tab=payments&source=piece&start={day}&end={day}"
        content = json.loads(route.calls[0].request.content)["content"]
        assert content.startswith("Sam bought Speckled Moon Mug from Wren and Ada for $28.00 · [Link](<")
        assert content.endswith(f"{link}>)")

    def it_writes_one_row_per_sale_however_often_the_webhook_comes(stripe, django_capture_on_commit_callbacks):
        piece = _piece(quantity=2)
        session = stripe.hold(piece, "a", buyer=SAM)
        _webhook(stripe, session, django_capture_on_commit_callbacks)
        _webhook(stripe, session, django_capture_on_commit_callbacks)
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.PIECE_SOLD)
        assert row.target == Sale.objects.get()
        assert row.actor is None

    def it_links_to_payments_narrowed_to_piece_sales_on_the_sale_s_day():
        assert _sale().activity_url == PAYMENTS_LINK

    def it_names_the_buyer_by_first_name_only_on_discord_and_in_full_in_the_feed():
        sale = _sale(buyer_name="Sam  Rivera")
        row = SiteActivity.log(SiteActivity.Kind.PIECE_SOLD, target=sale)
        assert activity_message(row).startswith("Sam bought Speckled Moon Mug from Wren and Ada for $28.00 · ")
        assert row.line.headline == "Sam  Rivera bought Speckled Moon Mug from Wren and Ada for $28.00"
        assert row.by == ""  # the headline names the buyer; nothing beside it, never "System"


def describe_the_buyer():
    @pytest.mark.parametrize("name", ["", "   "])
    def it_reads_a_shopper_when_stripe_collected_no_name(name: str):
        row = SiteActivity.log(SiteActivity.Kind.PIECE_SOLD, target=_sale(buyer_name=name))
        assert activity_message(row).startswith("A shopper bought Speckled Moon Mug from Wren and Ada for $28.00")
        assert row.line.headline.startswith("A shopper bought")

    def it_keeps_the_name_and_email_checkout_collected_from_the_webhook(stripe, django_capture_on_commit_callbacks):
        piece = _piece()
        _webhook(stripe, stripe.hold(piece, "a", buyer=SAM), django_capture_on_commit_callbacks)
        sale = Sale.objects.get()
        assert (sale.buyer_name, sale.buyer_email) == ("Sam Rivera", "sam.shopper@example.com")

    def it_keeps_them_from_the_return_page_when_it_lands_first(stripe, piece_sales_on):
        piece = _piece()
        session = stripe.hold(piece, "a", buyer=SAM)
        Client().get(f"/p/{piece.uuid}/bought/", {"session_id": session}, HTTP_HOST=CLASSES, secure=True)
        sale = Sale.objects.get()
        assert (sale.buyer_name, sale.buyer_email) == ("Sam Rivera", "sam.shopper@example.com")

    def it_keeps_blanks_when_stripe_sent_no_customer_details(stripe, django_capture_on_commit_callbacks):
        piece = _piece()
        _webhook(stripe, stripe.hold(piece, "a"), django_capture_on_commit_callbacks)
        sale = Sale.objects.get()
        assert (sale.buyer_name, sale.buyer_email) == ("", "")

    def it_reads_blanks_from_details_stripe_left_empty():
        assert sales.buyer_of({"customer_details": {"name": None, "email": None}}) == ("", "")


def describe_the_receipt():
    def it_emails_the_shopper_once_in_the_portal_shell(stripe, django_capture_on_commit_callbacks):
        piece = _piece(quantity=2)
        session = stripe.hold(piece, "a", buyer=SAM)
        _webhook(stripe, session, django_capture_on_commit_callbacks)
        _webhook(stripe, session, django_capture_on_commit_callbacks)  # Stripe sends the event again
        notices.notify_sold.call(Sale.objects.get().pk)  # the worker runs the task again

        [receipt] = _receipts()
        assert receipt.subject == "Your receipt from Past Lives: Speckled Moon Mug"
        assert "You bought Speckled Moon Mug by Wren and Ada, made at Past Lives Makerspace." in receipt.body
        assert "Paid by card: $28.00" in receipt.body
        assert "Thank you for supporting our members' work." in receipt.body
        html = receipt.alternatives[0][0]
        assert "Thank you for your purchase</h1>" in html
        assert "Wren and Ada" in html

    def it_makes_no_account_claim_in_the_footer_a_shopper_reads():
        sale = _sale(buyer_name="Sam Rivera", buyer_email=SAM["email"])
        notices.notify_sold.call(sale.pk)
        [receipt] = _receipts()
        html = receipt.alternatives[0][0]
        for body in (receipt.body, html):
            assert "account" not in body
            assert "Manage your email preferences" not in body
            assert "You're getting this email because you bought something from Past Lives Makerspace." in body
        artist = _receipts("wren@example.com")[0]
        assert "because you have a Past Lives Makerspace account" in artist.alternatives[0][0]

    def it_dates_the_receipt_by_the_sale():
        sale = _sale(buyer_name="Sam Rivera", buyer_email=SAM["email"])
        notices.notify_sold.call(sale.pk)
        [receipt] = _receipts()
        assert "Date: December 8, 2026" in receipt.body

    def it_sends_none_when_stripe_gave_no_email():
        notices.notify_sold.call(_sale(buyer_name="Sam Rivera").pk)
        assert sorted(address for message in mail.outbox for address in message.to) == [
            "ada@example.com",
            "wren@example.com",
        ]

    def it_still_tells_every_artist(stripe, django_capture_on_commit_callbacks):
        piece = _piece()
        _webhook(stripe, stripe.hold(piece, "a", buyer=SAM), django_capture_on_commit_callbacks)
        assert sorted(address for message in mail.outbox for address in message.to) == [
            "ada@example.com",
            "sam.shopper@example.com",
            "wren@example.com",
        ]


def describe_the_activity_feed():
    def it_reads_each_sale_s_wording_without_a_query_per_row():
        piece = _piece(quantity=4)

        def read() -> tuple[list[str], int]:
            with CaptureQueriesContext(connection) as queries:
                lines = [row.line.headline for row in feed_queryset()]
            return lines, len(queries)

        SiteActivity.log(SiteActivity.Kind.PIECE_SOLD, target=_sale(buyer_name="Sam Rivera", piece=piece))
        read()  # the first read fills the content type cache
        _one, one_sale = read()
        for _ in range(3):
            SiteActivity.log(SiteActivity.Kind.PIECE_SOLD, target=_sale(buyer_name="Sam Rivera", piece=piece))
        lines, four_sales = read()
        assert lines == ["Sam Rivera bought Speckled Moon Mug from Wren and Ada for $28.00"] * 4
        assert four_sales == one_sale
