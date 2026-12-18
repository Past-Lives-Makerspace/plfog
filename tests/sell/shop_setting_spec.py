"""BDD specs for the shop setting and Share My Shop on Sell Your Work (#1609), and the address backfill."""

from __future__ import annotations

import importlib

import pytest
from django.apps import apps as django_apps
from django.urls import reverse
from django.utils import timezone

from membership.models import Member
from sell.models import PieceArtist
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in
from tests.sell.factories import PieceFactory, SellerFactory

pytestmark = pytest.mark.django_db

_migration = importlib.import_module("membership.migrations.0317_member_artist_shop")


def _page(member: Member) -> str:
    return signed_in(member).get(reverse("sell:pieces")).content.decode()


@pytest.mark.usefixtures("piece_sales_on")
def describe_the_shop_setting():
    def it_offers_listed_unlisted_and_off_with_listed_picked():
        html = _page(SellerFactory())
        assert "data-sell-shop" in html
        assert 'value="listed" id="id_shop_visibility_0" required checked>' in html
        assert 'value="unlisted"' in html and 'value="off"' in html
        assert "No shop page. Your pieces sell by their QR labels only." in html

    def it_saves_the_artists_pick():
        artist = SellerFactory()
        response = signed_in(artist).post(reverse("sell:shop"), {"shop_visibility": "unlisted"})
        assert response.status_code == 302
        assert response["Location"] == reverse("sell:pieces")
        artist.refresh_from_db()
        assert artist.shop_visibility == Member.ShopVisibility.UNLISTED

    def it_refuses_a_value_that_is_no_choice():
        artist = SellerFactory()
        client = signed_in(artist)
        response = client.post(reverse("sell:shop"), {"shop_visibility": "everyone"}, follow=True)
        assert "Pick Listed, Unlisted or Off." in response.content.decode()
        artist.refresh_from_db()
        assert artist.shop_visibility == Member.ShopVisibility.LISTED

    def it_refuses_a_get():
        assert signed_in(SellerFactory()).get(reverse("sell:shop")).status_code == 405

    def it_refuses_a_member_who_is_not_active():
        member = MemberFactory(status=Member.Status.FORMER)
        response = signed_in(member).post(reverse("sell:shop"), {"shop_visibility": "off"})
        assert response.status_code == 302
        assert response.url.startswith("/accounts/locked/")
        member.refresh_from_db()
        assert member.shop_visibility == Member.ShopVisibility.LISTED


@pytest.mark.usefixtures("piece_sales_on")
def describe_share_my_shop():
    def it_shares_the_artists_shop_link():
        artist = SellerFactory(preferred_name="Wren Pellam")
        PieceFactory(created_by=artist)
        artist.refresh_from_db()
        html = _page(artist)
        assert "data-sell-shop-share" in html
        assert "<span>Share My Shop</span>" in html
        assert f'data-share-copy="{artist.shop_url}"' in html
        assert artist.shop_url.endswith("/shop/wren-pellam/")

    def it_shows_while_unlisted():
        artist = SellerFactory(shop_visibility=Member.ShopVisibility.UNLISTED)
        PieceFactory(created_by=artist)
        assert "Share My Shop" in _page(artist)

    def it_is_hidden_while_off():
        artist = SellerFactory(shop_visibility=Member.ShopVisibility.OFF)
        PieceFactory(created_by=artist)
        assert "Share My Shop" not in _page(artist)

    def it_is_hidden_before_the_artist_has_an_address():
        assert "Share My Shop" not in _page(SellerFactory())


def describe_the_address_backfill():
    def it_gives_every_current_artist_an_address():
        wren = SellerFactory(preferred_name="Wren")
        piece = PieceFactory(created_by=wren)
        ada = SellerFactory(preferred_name="Ada")
        PieceArtist.objects.bulk_create([PieceArtist(piece=piece, member=ada, share_percent=50)])
        Member.objects.filter(pk=wren.pk).update(artist_slug="")
        bystander = MemberFactory(preferred_name="Ivo")
        _migration.mint_artist_slugs(django_apps, None)
        assert Member.objects.get(pk=wren.pk).artist_slug == "wren"
        assert Member.objects.get(pk=ada.pk).artist_slug == "ada"
        assert Member.objects.get(pk=bystander.pk).artist_slug == ""

    def it_suffixes_a_taken_address_and_falls_back_to_the_id():
        taken = SellerFactory(preferred_name="Wren")
        PieceFactory(created_by=taken)
        second = SellerFactory(preferred_name="Wren")
        nameless = SellerFactory(preferred_name="", full_legal_name="???")
        piece = PieceFactory(created_by=taken)
        PieceArtist.objects.bulk_create(
            [
                PieceArtist(piece=piece, member=second, share_percent=1),
                PieceArtist(piece=piece, member=nameless, share_percent=1),
            ]
        )
        _migration.mint_artist_slugs(django_apps, None)
        assert Member.objects.get(pk=second.pk).artist_slug == "wren-2"
        assert Member.objects.get(pk=nameless.pk).artist_slug == f"artist-{nameless.pk}"

    def it_gives_a_deleted_account_no_address():
        artist = SellerFactory(preferred_name="Wren")
        PieceFactory(created_by=artist)
        Member.objects.filter(pk=artist.pk).update(artist_slug="", deleted_at=timezone.now())
        _migration.mint_artist_slugs(django_apps, None)
        assert Member.objects.get(pk=artist.pk).artist_slug == ""

    def it_clears_every_address_on_the_way_back():
        artist = SellerFactory(preferred_name="Wren")
        PieceFactory(created_by=artist)
        _migration.clear_artist_slugs(django_apps, None)
        assert not Member.objects.exclude(artist_slug="").exists()
