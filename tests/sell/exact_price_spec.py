"""#1586: the artist sets their price before the card fee, and the shelf price covers 2.9% plus 30 cents.

The shelf price is the lowest price that leaves exactly the artist's price once the card fee is
taken, so a sale's split at the fixed fee starts from the artist's price to the cent. A piece listed
before #1586 keeps the price on its printed label until an artist changes the amount.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.urls import reverse

from sell import sales
from sell.models import Piece, Sale
from tests.sell.conftest import photo, signed_in
from tests.sell.factories import PieceFactory, SellerFactory

pytestmark = pytest.mark.django_db

NEW = reverse("sell:new")


def _fields(price: str) -> dict[str, object]:
    return {"title": "Lichen Bowl", "description": "Pit fired.", "price": price, "quantity": "1", "thank_you_line": ""}


def _edit(piece: Piece) -> str:
    return reverse("sell:edit", kwargs={"pk": piece.pk})


def describe_the_card_fee():
    def it_takes_2_9_percent_rounded_half_up_plus_30_cents():
        assert sales.card_fee_cents(2800) == 111  # 81.2 cents rounds to 81
        assert sales.card_fee_cents(1500) == 74  # 43.5 cents rounds up to 44


def describe_the_shelf_price():
    @pytest.mark.parametrize(
        ("artist_cents", "shelf_cents"), [(100, 134), (72, 105), (2000, 2091), (5000, 5180), (2689, 2800)]
    )
    def it_raises_the_artist_s_price_just_enough_to_cover_the_card_fee(artist_cents: int, shelf_cents: int):
        assert sales.shelf_price_cents(artist_cents) == shelf_cents

    def it_leaves_exactly_the_artist_s_price_from_the_lowest_shelf_price_for_every_amount_to_500_dollars():
        for artist_cents in range(1, 50_001):
            shelf = sales.shelf_price_cents(artist_cents)
            assert sales.artist_price_cents(shelf) == artist_cents
            assert sales.artist_price_cents(shelf - 1) < artist_cents


def describe_new_piece():
    def it_saves_the_shelf_price_from_the_artist_s_price(piece_sales_on):
        data = _fields("20.00")
        data["gallery_images"] = [photo()]
        assert signed_in(SellerFactory()).post(NEW, data).status_code == 302
        piece = Piece.objects.get()
        assert (piece.price, piece.artist_price_cents) == (Decimal("20.91"), 2000)

    def it_names_the_price_before_card_fees_and_the_lowest_price(piece_sales_on):
        html = signed_in(SellerFactory()).get(NEW).content.decode()
        assert "Your price ($)" in html
        assert "What it sells for before card fees. The lowest price is $1." in html

    def it_splits_a_sale_at_the_shelf_price_from_exactly_the_artist_s_price(piece_sales_on):
        piece = PieceFactory(created_by=SellerFactory(), price=Decimal("20.91"))
        sale = Sale.record(piece, payment_intent="pi_exact", session_id="cs_exact", amount_cents=piece.price_cents)
        split = sale.split()
        assert (split.net_cents, split.past_lives_cents, sum(cents for _, cents in split.artists)) == (2000, 400, 1600)


def describe_edit():
    def it_shows_the_artist_s_price_not_the_shelf_price(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member, price=Decimal("20.91"))
        html = signed_in(member).get(_edit(piece)).content.decode()
        assert 'name="price" value="20.00"' in html

    def it_keeps_an_older_label_price_when_the_amount_is_unchanged_even_under_one_dollar(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member, price=Decimal("1.05"))  # Moss Wall's price before #1586
        client = signed_in(member)
        html = client.get(_edit(piece)).content.decode()
        assert 'name="price" value="0.72"' in html and 'min="1.00"' not in html
        assert client.post(_edit(piece), {**_fields("0.72"), "quantity": "2"}).status_code == 302
        piece.refresh_from_db()
        assert (piece.price, piece.quantity) == (Decimal("1.05"), 2)

    def it_keeps_a_price_that_is_not_the_lowest_for_its_amount(piece_sales_on):
        member = SellerFactory()
        # $1.20 and $1.21 both leave 87 cents; only an artist changing the amount moves the label.
        piece = PieceFactory(created_by=member, price=Decimal("1.21"))
        signed_in(member).post(_edit(piece), _fields("0.87"))
        piece.refresh_from_db()
        assert piece.price == Decimal("1.21")

    def it_sets_a_new_shelf_price_when_the_amount_changes(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member, price=Decimal("1.05"))
        signed_in(member).post(_edit(piece), _fields("50.00"))
        piece.refresh_from_db()
        assert piece.price == Decimal("51.80")

    def it_refuses_a_changed_amount_under_one_dollar(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member, price=Decimal("1.05"))
        response = signed_in(member).post(_edit(piece), _fields("0.50"))
        assert response.status_code == 200
        assert "The lowest price is $1." in response.content.decode()
        piece.refresh_from_db()
        assert piece.price == Decimal("1.05")
