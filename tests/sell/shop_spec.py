"""BDD specs for the shop pages (#1609): ``/shop/<artist>/`` and ``/shop/`` on the public host, no login."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from billing.models import BillingSettings
from membership.models import Member
from sell.models import Piece, PieceArtist
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in
from tests.sell.factories import PieceFactory, PiecePhotoFactory, SellerFactory

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("piece_sales_on")]

CLASSES = "classes.pastlives.space"
MEMBERS = "members.pastlives.space"
EMPTY = "No pieces for sale right now."


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, MEMBERS, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.MEMBER_HOST = MEMBERS


def _get(path: str, client: Client | None = None):
    return (client or Client()).get(path, HTTP_HOST=CLASSES, secure=True)


def _artist(name: str, **fields: object) -> Member:
    return SellerFactory(preferred_name=name, **fields)


def _piece(artist: Member, title: str, **fields: object) -> Piece:
    piece = PieceFactory(created_by=artist, title=title, **fields)
    PiecePhotoFactory(piece=piece, sort_order=0)
    return piece


def _shop(artist: Member) -> str:
    artist.refresh_from_db()
    return f"/shop/{artist.artist_slug}/"


def _co_artist_piece(first: Member, second: Member, title: str) -> Piece:
    piece = _piece(first, title)
    PieceArtist.objects.filter(piece=piece).update(share_percent=50)
    PieceArtist.objects.create(piece=piece, member=second, share_percent=50)
    return piece


def describe_an_artist_shop():
    def it_lists_the_artists_pieces_for_sale_to_a_signed_out_visitor():
        wren = _artist("Wren Pellam")
        mug = _piece(wren, "Speckled Moon Mug", price=Decimal("29.15"))
        response = _get(_shop(wren))
        html = response.content.decode()
        assert response.status_code == 200
        assert "Wren Pellam</h1>" in html
        assert "Speckled Moon Mug" in html
        assert "$29.15" in html
        assert f'href="/p/{mug.uuid}/"' in html
        assert mug.photos.get().image.url in html

    def it_is_noindex():
        wren = _artist("Wren Pellam")
        _piece(wren, "Mug")
        assert '<meta name="robots" content="noindex">' in _get(_shop(wren)).content.decode()

    def it_leaves_out_hidden_and_sold_out_pieces():
        wren = _artist("Wren Pellam")
        _piece(wren, "Shown Bowl")
        _piece(wren, "Hidden Vase", is_hidden=True)
        _piece(wren, "Sold Plate", quantity=0)
        html = _get(_shop(wren)).content.decode()
        assert html.count("data-shop-piece=") == 1
        assert "Shown Bowl" in html
        assert "Hidden Vase" not in html and "Sold Plate" not in html

    def it_leaves_out_another_artists_pieces():
        wren = _artist("Wren Pellam")
        _piece(wren, "Wren Bowl")
        _piece(_artist("Ada Corran"), "Ada Bowl")
        html = _get(_shop(wren)).content.decode()
        assert "Wren Bowl" in html and "Ada Bowl" not in html

    def it_shows_a_co_artist_piece_on_each_artists_shop():
        wren, ada = _artist("Wren Pellam"), _artist("Ada Corran")
        _co_artist_piece(wren, ada, "Shared Pitcher")
        assert "Shared Pitcher" in _get(_shop(wren)).content.decode()
        assert "Shared Pitcher" in _get(_shop(ada)).content.decode()

    def it_says_so_when_nothing_is_for_sale():
        wren = _artist("Wren Pellam")
        _piece(wren, "Sold Plate", quantity=0)
        response = _get(_shop(wren))
        assert response.status_code == 200
        assert EMPTY in response.content.decode()

    def it_opens_while_unlisted():
        wren = _artist("Wren Pellam", shop_visibility=Member.ShopVisibility.UNLISTED)
        _piece(wren, "Mug")
        assert _get(_shop(wren)).status_code == 200

    def it_is_a_404_while_off():
        wren = _artist("Wren Pellam", shop_visibility=Member.ShopVisibility.OFF)
        _piece(wren, "Mug")
        assert _get(_shop(wren)).status_code == 404

    def it_is_a_404_for_an_address_no_artist_has():
        assert _get("/shop/nobody-here/").status_code == 404

    def it_is_a_404_while_the_piece_sales_switch_is_off():
        wren = _artist("Wren Pellam")
        _piece(wren, "Mug")
        BillingSettings.objects.filter(pk=1).update(piece_sales_enabled=False)
        assert _get(_shop(wren)).status_code == 404

    def it_answers_a_guest_account_signed_in_on_the_classes_host():
        wren = _artist("Wren Pellam")
        _piece(wren, "Mug")
        assert _get(_shop(wren), signed_in(MemberFactory(status=Member.Status.GUEST))).status_code == 200

    def it_refuses_a_post():
        wren = _artist("Wren Pellam")
        _piece(wren, "Mug")
        assert Client().post(_shop(wren), HTTP_HOST=CLASSES, secure=True).status_code == 405

    def it_costs_the_same_queries_for_one_piece_or_five():
        wren = _artist("Wren Pellam")
        _piece(wren, "Mug 1")
        path = _shop(wren)
        with CaptureQueriesContext(connection) as one:
            _get(path)
        for n in range(2, 6):
            _piece(wren, f"Mug {n}")
        with CaptureQueriesContext(connection) as five:
            _get(path)
        assert len(five) == len(one)


def describe_the_past_lives_shop():
    def it_lists_every_listed_artists_pieces_with_their_artists():
        wren, ada = _artist("Wren Pellam"), _artist("Ada Corran")
        mug = _piece(wren, "Speckled Moon Mug", price=Decimal("29.15"))
        _piece(ada, "Ash Glaze Bowl")
        response = _get("/shop/")
        html = response.content.decode()
        assert response.status_code == 200
        assert html.count("data-shop-piece=") == 2
        assert f'href="/p/{mug.uuid}/"' in html
        assert "$29.15" in html
        assert "data-shop-artists>Wren Pellam<" in html
        assert "data-shop-artists>Ada Corran<" in html

    def it_names_every_artist_on_a_co_artist_piece():
        _co_artist_piece(_artist("Wren Pellam"), _artist("Ada Corran"), "Shared Pitcher")
        html = _get("/shop/").content.decode()
        assert html.count("data-shop-piece=") == 1
        assert "Wren Pellam and Ada Corran" in html

    def it_leaves_out_unlisted_and_off_artists():
        _piece(_artist("Wren Pellam"), "Listed Mug")
        _piece(_artist("Ada Corran", shop_visibility=Member.ShopVisibility.UNLISTED), "Unlisted Bowl")
        _piece(_artist("Ivo Marsh", shop_visibility=Member.ShopVisibility.OFF), "Off Plate")
        html = _get("/shop/").content.decode()
        assert "Listed Mug" in html
        assert "Unlisted Bowl" not in html and "Off Plate" not in html

    def it_shows_a_co_artist_piece_while_one_of_its_artists_is_listed():
        ada = _artist("Ada Corran", shop_visibility=Member.ShopVisibility.UNLISTED)
        _co_artist_piece(_artist("Wren Pellam"), ada, "Shared Pitcher")
        assert "Shared Pitcher" in _get("/shop/").content.decode()

    def it_leaves_out_hidden_and_sold_out_pieces():
        wren = _artist("Wren Pellam")
        _piece(wren, "Hidden Vase", is_hidden=True)
        _piece(wren, "Sold Plate", quantity=0)
        html = _get("/shop/").content.decode()
        assert "Hidden Vase" not in html and "Sold Plate" not in html
        assert EMPTY in html

    def it_is_noindex():
        assert '<meta name="robots" content="noindex">' in _get("/shop/").content.decode()

    def it_is_a_404_while_the_piece_sales_switch_is_off():
        BillingSettings.objects.filter(pk=1).update(piece_sales_enabled=False)
        assert _get("/shop/").status_code == 404

    def it_costs_the_same_queries_for_one_piece_or_five():
        _piece(_artist("Wren Pellam"), "Mug 1")
        with CaptureQueriesContext(connection) as one:
            _get("/shop/")
        for n in range(2, 6):
            _piece(_artist(f"Artist {n}"), f"Mug {n}")
        with CaptureQueriesContext(connection) as five:
            _get("/shop/")
        assert len(five) == len(one)


def describe_the_hosts():
    def it_sends_the_members_host_to_the_classes_host_with_the_same_path():
        wren = _artist("Wren Pellam")
        path = _shop(wren)
        for shop in ("/shop/", path):
            response = Client().get(shop, HTTP_HOST=MEMBERS, secure=True)
            assert response.status_code == 302
            assert response["Location"] == f"https://{CLASSES}{shop}"

    def it_lists_no_shop_in_any_sitemap():
        _piece(_artist("Wren Pellam"), "Mug")
        for host in (CLASSES, MEMBERS):
            response = Client().get("/sitemap.xml", HTTP_HOST=host, secure=True)
            assert response.status_code == 200
            assert "/shop/" not in response.content.decode()


def describe_the_top_menu():
    # #1752: Sell Your Work is open to every member, so the shop is in the classes site's top menu.
    def it_links_the_shop_in_the_top_menu_and_the_phone_drawer():
        html = _get("/classes/").content.decode()
        assert '<a href="/shop/" class="cp-topbar__link" data-topbar-shop>Shop</a>' in html
        assert '<a href="/shop/" class="cp-topbar__drawer-link" data-drawer-shop>Shop</a>' in html

    def it_marks_shop_current_on_both_shop_pages():
        wren = _artist("Wren Pellam")
        _piece(wren, "Current Mug")
        for path in ("/shop/", _shop(wren)):
            html = _get(path).content.decode()
            assert 'cp-topbar__link cp-topbar__link--current" aria-current="page" data-topbar-shop>Shop' in html
            assert 'cp-topbar__drawer-link cp-topbar__drawer-link--current" data-drawer-shop>Shop' in html
            assert 'aria-current="page">Classes' not in html

    def it_leaves_shop_unmarked_on_a_piece_page():
        piece = _piece(_artist("Wren Pellam"), "Plain Mug")
        html = _get(f"/p/{piece.uuid}/").content.decode()
        assert '<a href="/shop/" class="cp-topbar__link" data-topbar-shop>Shop</a>' in html
        assert "cp-topbar__link--current" not in html

    def it_hides_the_link_while_piece_sales_is_off():
        BillingSettings.objects.filter(pk=1).update(piece_sales_enabled=False)
        html = _get("/classes/").content.decode()
        assert "data-topbar-shop" not in html
        assert "data-drawer-shop" not in html


def describe_the_artist_address():
    def it_is_made_from_the_name_other_people_see_when_they_become_an_artist():
        wren = SellerFactory(preferred_name="Wren", full_legal_name="Quinn Ashdown")
        assert wren.artist_slug == ""
        PieceFactory(created_by=wren)
        wren.refresh_from_db()
        assert wren.artist_slug == "wren"
        assert wren.shop_url == f"https://{CLASSES}/shop/wren/"

    def it_is_given_to_a_co_artist_too():
        ada = _artist("Ada Corran")
        _co_artist_piece(_artist("Wren Pellam"), ada, "Shared Pitcher")
        ada.refresh_from_db()
        assert ada.artist_slug == "ada-corran"

    def it_is_suffixed_until_it_is_unique():
        first, second = _artist("Wren"), _artist("Wren")
        PieceFactory(created_by=first)
        PieceFactory(created_by=second)
        second.refresh_from_db()
        assert second.artist_slug == "wren-2"

    def it_falls_back_to_the_member_id_for_a_name_with_no_letters():
        artist = SellerFactory(preferred_name="???", full_legal_name="???")
        assert artist.ensure_artist_slug() is True
        assert artist.artist_slug == f"artist-{artist.pk}"

    def it_keeps_an_address_once_made():
        wren = _artist("Wren")
        PieceFactory(created_by=wren)
        wren.preferred_name = "Wrenna"
        wren.save()
        assert wren.ensure_artist_slug() is False
        PieceFactory(created_by=wren)
        wren.refresh_from_db()
        assert wren.artist_slug == "wren"

    def it_defaults_the_shop_to_listed():
        assert MemberFactory().shop_visibility == Member.ShopVisibility.LISTED


def describe_a_deleted_artist():
    def _deleted(artist: Member) -> None:
        from membership.services.account_deletion import delete_own_account
        from tests.sell.conftest import user_of

        user_of(artist)
        artist.refresh_from_db()
        delete_own_account(artist)
        artist.refresh_from_db()

    def it_makes_their_shop_page_a_404_and_clears_its_address():
        wren = _artist("Wren Pellam")
        _piece(wren, "Mug")
        path = _shop(wren)
        _deleted(wren)
        assert wren.artist_slug == ""
        assert _get(path).status_code == 404

    def it_keeps_their_pieces_off_the_past_lives_shop():
        wren = _artist("Wren Pellam")
        _piece(wren, "Deleted Artist Mug")
        _piece(_artist("Ada Corran"), "Ada Bowl")
        _deleted(wren)
        html = _get("/shop/").content.decode()
        assert "Deleted Artist Mug" not in html
        assert "Ada Bowl" in html

    def it_gives_them_no_new_address_when_a_co_artist_saves_the_piece():
        wren, ada = _artist("Wren Pellam"), _artist("Ada Corran")
        piece = _co_artist_piece(ada, wren, "Shared Pitcher")
        _deleted(wren)
        PieceArtist.objects.get(piece=piece, member=wren).save()
        wren.refresh_from_db()
        assert wren.artist_slug == ""

    def it_hides_a_deleted_account_that_still_holds_an_address():
        wren = _artist("Wren Pellam")
        _piece(wren, "Old Mug")
        path = _shop(wren)
        Member.objects.filter(pk=wren.pk).update(deleted_at=timezone.now())
        assert _get(path).status_code == 404
        assert "Old Mug" not in _get("/shop/").content.decode()
        assert Member.objects.with_open_shop().get(pk=wren.pk).has_open_shop is False

    def it_leaves_a_shop_alone_when_the_artist_stops_being_active():
        wren = _artist("Wren Pellam")
        _piece(wren, "Still Shelved Mug")
        Member.objects.filter(pk=wren.pk).update(status=Member.Status.FORMER)
        assert _get(_shop(wren)).status_code == 200
        assert "Still Shelved Mug" in _get("/shop/").content.decode()
        assert Member.objects.with_open_shop().get(pk=wren.pk).has_open_shop is True
