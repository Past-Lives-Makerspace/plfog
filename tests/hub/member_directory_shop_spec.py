"""Member Directory: a Shop link on each artist with an open shop (#1609).

The link shows while the artist's shop is Listed or Unlisted and has a piece for sale, and the Piece
sales switch is on. It is worked out for every card in the directory's one query.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing.models import BillingSettings
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory
from tests.sell.factories import PieceFactory, SellerFactory

pytestmark = pytest.mark.django_db

_DIRECTORY = reverse("hub_member_directory")


@pytest.fixture
def admin_client(client: Client) -> Client:
    MembershipPlanFactory()
    user = User.objects.create_user(username="dir_admin_tamsin", password="pw")
    member = user.member
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()
    client.login(username="dir_admin_tamsin", password="pw")
    return client


@pytest.fixture(autouse=True)
def _switch_on(db: None) -> None:
    BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})


def _card(html: str, name: str) -> str:
    cards = [card for card in html.split('<div class="directory-card"')[1:] if name in card]
    assert len(cards) == 1, name
    return cards[0]


def _artist(name: str, **fields: object) -> Member:
    artist = SellerFactory(full_legal_name=name, preferred_name="", **fields)
    artist.refresh_from_db()
    return artist


def describe_the_shop_link():
    def it_links_a_listed_artist_with_a_piece_for_sale(admin_client: Client):
        artist = _artist("Wren Pellam")
        PieceFactory(created_by=artist)
        artist.refresh_from_db()
        card = _card(admin_client.get(_DIRECTORY).content.decode(), "Wren Pellam")
        assert "data-directory-shop" in card
        assert f'href="{artist.shop_url}"' in card

    def it_links_an_unlisted_artist_too(admin_client: Client):
        PieceFactory(created_by=_artist("Wren Pellam", shop_visibility=Member.ShopVisibility.UNLISTED))
        assert "data-directory-shop" in _card(admin_client.get(_DIRECTORY).content.decode(), "Wren Pellam")

    def it_leaves_out_an_artist_whose_shop_is_off(admin_client: Client):
        PieceFactory(created_by=_artist("Wren Pellam", shop_visibility=Member.ShopVisibility.OFF))
        assert "data-directory-shop" not in _card(admin_client.get(_DIRECTORY).content.decode(), "Wren Pellam")

    def it_leaves_out_an_artist_with_nothing_for_sale(admin_client: Client):
        artist = _artist("Wren Pellam")
        PieceFactory(created_by=artist, is_hidden=True)
        PieceFactory(created_by=artist, quantity=0)
        assert "data-directory-shop" not in _card(admin_client.get(_DIRECTORY).content.decode(), "Wren Pellam")

    def it_leaves_out_a_member_who_sells_nothing(admin_client: Client):
        _artist("Wren Pellam")
        assert "data-directory-shop" not in _card(admin_client.get(_DIRECTORY).content.decode(), "Wren Pellam")

    def it_is_gone_while_the_piece_sales_switch_is_off(admin_client: Client):
        PieceFactory(created_by=_artist("Wren Pellam"))
        BillingSettings.objects.filter(pk=1).update(piece_sales_enabled=False)
        assert "data-directory-shop" not in admin_client.get(_DIRECTORY).content.decode()

    def it_costs_no_query_per_artist(admin_client: Client):
        PieceFactory(created_by=_artist("Artist One"))
        admin_client.get(_DIRECTORY)
        with CaptureQueriesContext(connection) as one:
            admin_client.get(_DIRECTORY)
        for n in ("Two", "Three", "Four"):
            PieceFactory(created_by=_artist(f"Artist {n}"))
        with CaptureQueriesContext(connection) as four:
            html = admin_client.get(_DIRECTORY).content.decode()
        assert html.count("data-directory-shop") == 4
        assert len(four) == len(one)
