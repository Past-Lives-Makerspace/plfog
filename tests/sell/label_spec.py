"""BDD specs for Print Label and its QR downloads (#1484, part 2)."""

from __future__ import annotations

import pytest
from django.test import Client, override_settings
from django.urls import reverse

from core.models import SiteConfiguration
from membership.models import Member
from sell.models import Piece
from tests.sell.conftest import no_member_client, signed_in
from tests.sell.factories import PieceFactory, SellerFactory

pytestmark = pytest.mark.django_db


def _label(piece: Piece) -> str:
    return reverse("sell:label", kwargs={"pk": piece.pk})


def _qr(piece: Piece, fmt: str) -> str:
    return reverse("sell:qr", kwargs={"pk": piece.pk, "fmt": fmt})


def _with_co_artist(piece: Piece, name: str = "Marisol Quintero") -> Member:
    """Add a co-artist at an even split, as the creator does on Edit."""
    co_artist: Member = SellerFactory(preferred_name=name)
    piece.set_artists([co_artist])
    return co_artist


def describe_the_piece():
    @override_settings(BOOK_BASE_URL="https://classes.example.test/")
    def it_carries_its_permanent_address_on_the_public_host():
        piece = PieceFactory()
        assert piece.public_url == f"https://classes.example.test/p/{piece.uuid}/"

    def it_draws_a_scalable_svg_and_a_png_of_that_address():
        piece = PieceFactory()
        assert "viewBox" in piece.qr_svg()
        assert piece.qr_png_bytes().startswith(b"\x89PNG")

    def it_names_every_artist_by_their_public_name_never_the_legal_one():
        piece = PieceFactory(created_by=SellerFactory(preferred_name="Wren", full_legal_name="Quinn Ashdown"))
        assert piece.artist_names == ["Wren"]

    def it_names_the_creator_first_among_equal_shares():
        piece = PieceFactory(created_by=SellerFactory(preferred_name="Odile Vance"))
        _with_co_artist(piece)
        assert piece.artist_names == ["Odile Vance", "Marisol Quintero"]

    def it_names_the_largest_share_first_whoever_listed_it():
        """#1585: the primary artist leads, on the label and everywhere a piece lists its artists."""
        piece = PieceFactory(created_by=SellerFactory(preferred_name="Odile Vance"))
        third, second = SellerFactory(preferred_name="Ines Park"), SellerFactory(preferred_name="Marisol Quintero")
        piece.set_artists([third, second], [20, 25, 55])
        assert piece.artist_names == ["Marisol Quintero", "Ines Park", "Odile Vance"]
        assert piece.public_artist_names == "Marisol Quintero, Ines Park and Odile Vance"

    @override_settings(BOOK_BASE_URL="https://classes.example.test/")
    def it_prints_from_a_sheet_on_the_public_host():
        piece = PieceFactory()
        assert piece.label_print_url == f"https://classes.example.test/p/{piece.uuid}/label/"

    def it_opens_every_label_to_an_admin_and_only_their_own_to_a_member():
        mine = PieceFactory()
        theirs = PieceFactory()
        assert list(Piece.objects.labels_for(mine.created_by, is_admin=False)) == [mine]
        assert set(Piece.objects.labels_for(mine.created_by, is_admin=True)) == {mine, theirs}


def describe_print_label():
    def it_shows_the_qr_title_price_and_every_artist(piece_sales_on):
        piece = PieceFactory(title="Speckled Moon Mug", created_by=SellerFactory(preferred_name="Odile Vance"))
        _with_co_artist(piece)
        body = signed_in(piece.created_by).get(_label(piece)).content.decode()
        assert f'data-sell-label-qr="{piece.public_url}"' in body
        assert piece.qr_svg() in body
        assert "Speckled Moon Mug" in body
        assert "data-sell-label-price>$28.00<" in body
        assert "data-sell-label-artists>by Odile Vance, Marisol Quintero<" in body

    def it_ends_with_the_wrong_piece_line_and_the_support_email(piece_sales_on):
        config = SiteConfiguration.load()
        config.org_support_email = "help@shelf.example"
        config.save()
        piece = PieceFactory()
        body = signed_in(piece.created_by).get(_label(piece)).content.decode()
        assert "Wrong piece? Look for the QR code right next to the item, or email help@shelf.example." in body

    def it_leaves_out_the_email_when_site_settings_has_none(piece_sales_on):
        config = SiteConfiguration.load()
        config.org_support_email = ""
        config.save()
        piece = PieceFactory()
        body = signed_in(piece.created_by).get(_label(piece)).content.decode()
        assert "data-sell-label-fine>Wrong piece? Look for the QR code right next to the item.</p>" in body

    def it_offers_no_print_for_a_hidden_piece_and_says_to_relist_it(piece_sales_on):
        piece = PieceFactory(is_hidden=True)
        body = signed_in(piece.created_by).get(_label(piece)).content.decode()
        assert "data-sell-label-print" not in body
        assert "This piece is hidden. Relist it to print its tag." in body

    def it_offers_print_and_both_downloads_outside_hx_boost(piece_sales_on):
        piece = PieceFactory()
        body = signed_in(piece.created_by).get(_label(piece)).content.decode()
        # #1585: Print opens the print sheet in the phone's own browser, which the app's WebView is not.
        assert (
            f'href="{piece.label_print_url}" target="_blank" rel="noopener" data-pl-new-window data-sell-label-print'
            in body
        )
        assert "window.print()" not in body
        for fmt in ("png", "svg"):
            assert f'href="{_qr(piece, fmt)}" hx-boost="false" data-pl-download' in body

    def it_opens_for_a_co_artist(piece_sales_on):
        piece = PieceFactory()
        co_artist = _with_co_artist(piece)
        assert signed_in(co_artist).get(_label(piece)).status_code == 200

    def it_opens_for_an_admin_on_any_piece(piece_sales_on):
        piece = PieceFactory()
        admin = SellerFactory(fog_role=Member.FogRole.ADMIN)
        assert signed_in(admin).get(_label(piece)).status_code == 200

    def it_is_a_404_for_another_member(piece_sales_on):
        piece = PieceFactory()
        assert signed_in(SellerFactory()).get(_label(piece)).status_code == 404

    def it_is_refused_to_an_account_with_no_member(piece_sales_on):
        piece = PieceFactory()
        assert no_member_client().get(_label(piece)).status_code == 403

    def it_is_refused_while_piece_sales_is_off():
        piece = PieceFactory()
        assert signed_in(piece.created_by).get(_label(piece)).status_code == 403

    def it_is_reached_from_the_list_menu_and_from_edit(piece_sales_on):
        piece = PieceFactory()
        client = signed_in(piece.created_by)
        listing = client.get(reverse("sell:pieces")).content.decode()
        assert f'href="{_label(piece)}" class="pl-row-menu__item" role="menuitem" data-sell-label' in listing
        edit = client.get(reverse("sell:edit", kwargs={"pk": piece.pk})).content.decode()
        assert f'href="{_label(piece)}"' in edit
        assert "Print Label" in edit


def describe_qr_downloads():
    def it_downloads_the_svg_named_for_the_piece(piece_sales_on):
        piece = PieceFactory(title="Speckled Moon Mug")
        response = signed_in(piece.created_by).get(_qr(piece, "svg"))
        assert response["Content-Type"] == "image/svg+xml"
        assert response["Content-Disposition"] == 'attachment; filename="speckled-moon-mug-qr.svg"'
        assert response.content.decode() == piece.qr_svg()

    def it_downloads_the_png(piece_sales_on):
        piece = PieceFactory(title="Speckled Moon Mug")
        response = signed_in(piece.created_by).get(_qr(piece, "png"))
        assert response["Content-Type"] == "image/png"
        assert response["Content-Disposition"] == 'attachment; filename="speckled-moon-mug-qr.png"'
        assert response.content == piece.qr_png_bytes()

    def it_falls_back_to_piece_when_the_title_makes_no_filename(piece_sales_on):
        piece = PieceFactory(title="!!!")
        response = signed_in(piece.created_by).get(_qr(piece, "svg"))
        assert response["Content-Disposition"] == 'attachment; filename="piece-qr.svg"'

    def it_is_a_404_for_any_other_format(piece_sales_on):
        piece = PieceFactory()
        assert signed_in(piece.created_by).get(_qr(piece, "gif")).status_code == 404

    def it_is_a_404_for_another_member(piece_sales_on):
        piece = PieceFactory()
        assert signed_in(SellerFactory()).get(_qr(piece, "png")).status_code == 404

    def it_opens_for_an_admin_on_any_piece(piece_sales_on):
        piece = PieceFactory()
        admin = SellerFactory(fog_role=Member.FogRole.ADMIN)
        assert signed_in(admin).get(_qr(piece, "svg")).status_code == 200


CLASSES = "classes.pastlives.space"
MEMBERS = "members.pastlives.space"


def describe_the_print_sheet():
    """#1585: ``/p/<uuid>/label/``, the tag alone on a page that opens the print dialog, on the public host."""

    @pytest.fixture(autouse=True)
    def _hosts(settings) -> None:
        settings.ALLOWED_HOSTS = [CLASSES, MEMBERS, "testserver"]
        settings.PUBLIC_HOSTS = [CLASSES]

    def _sheet(token: str, host: str = CLASSES):
        return Client().get(f"/p/{token}/label/", HTTP_HOST=host, secure=True)

    def it_shows_the_tag_and_opens_the_print_dialog_for_anyone():
        piece = PieceFactory(title="Speckled Moon Mug", created_by=SellerFactory(preferred_name="Odile Vance"))
        response = _sheet(str(piece.uuid))
        body = response.content.decode()
        assert response.status_code == 200
        assert piece.qr_svg() in body
        assert "data-sell-label-price>$28.00<" in body
        assert "data-sell-label-artists>by Odile Vance<" in body
        assert 'window.addEventListener("load", function () { window.print(); });' in body
        assert "data-sell-sheet-print" in body
        assert '<meta name="robots" content="noindex">' in body

    def it_says_a_hidden_piece_is_no_longer_for_sale_and_shows_none_of_it():
        piece = PieceFactory(title="Speckled Moon Mug", is_hidden=True)
        response = _sheet(str(piece.uuid))
        body = response.content.decode()
        assert response.status_code == 404
        assert "no longer for sale" in body
        assert "Speckled Moon Mug" not in body
        assert piece.qr_svg() not in body

    def it_shows_the_wrong_piece_help_for_an_address_no_piece_has():
        response = _sheet("not-a-uuid")
        assert response.status_code == 404
        assert "Wrong Piece?" in response.content.decode()

    def it_sends_the_members_host_to_the_public_host():
        piece = PieceFactory()
        response = _sheet(str(piece.uuid), host=MEMBERS)
        assert response.status_code == 302
        assert response["Location"] == f"https://{CLASSES}/p/{piece.uuid}/label/"

    def it_refuses_a_post():
        piece = PieceFactory()
        assert Client().post(f"/p/{piece.uuid}/label/", HTTP_HOST=CLASSES, secure=True).status_code == 405
