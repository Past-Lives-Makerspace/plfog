"""BDD specs for a piece's public page, ``/p/<uuid>/`` (#1484, part 3): what a Shopper sees from a QR scan."""

from __future__ import annotations

import uuid

import factory
import pytest
from django.test import Client

from core.models import SiteConfiguration
from membership.models import Member
from sell.models import Piece, PieceArtist
from tests.membership.factories import MemberFactory
from tests.sell.conftest import signed_in
from tests.sell.factories import PieceFactory, PiecePhotoFactory

pytestmark = pytest.mark.django_db

CLASSES = "classes.pastlives.space"
MEMBERS = "members.pastlives.space"
WRONG_PIECE = "Look for the QR code right next to the item, or email"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, MEMBERS, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.MEMBER_HOST = MEMBERS


def _path(piece: Piece) -> str:
    return f"/p/{piece.uuid}/"


def _get(path: str, client: Client | None = None, **query: str):
    return (client or Client()).get(path, query, HTTP_HOST=CLASSES, secure=True)


def _two_artist_piece(**fields: object) -> Piece:
    """A piece by Wren (preferred name over a legal one, with a profile photo) and Ada (no photo)."""
    wren = MemberFactory(preferred_name="Wren", full_legal_name="Quinn Ashdown", phone="503-555-0199")
    ada = MemberFactory(preferred_name="", full_legal_name="Ada Byron")
    Member.objects.filter(pk=wren.pk).update(profile_photo="profile_photos/wren.jpg")
    piece = PieceFactory(created_by=wren, thank_you_line="Thank you for taking it home!", **fields)
    PieceArtist.objects.filter(piece=piece).update(share_percent=60)
    PieceArtist.objects.create(piece=piece, member=ada, share_percent=40)
    PiecePhotoFactory(piece=piece, sort_order=0, image=factory.django.ImageField(filename="cover.jpg"))
    PiecePhotoFactory(piece=piece, sort_order=1, image=factory.django.ImageField(filename="side.jpg"))
    return piece


def describe_a_listed_piece():
    def it_shows_a_signed_out_visitor_the_photos_title_description_and_price():
        piece = _two_artist_piece()
        response = _get(_path(piece))
        html = response.content.decode()
        assert response.status_code == 200
        assert "Speckled Moon Mug</h1>" in html
        assert "A stoneware mug with a speckled white glaze." in html
        assert "$28.00" in html
        assert "cover" in html and "side" in html
        assert html.count("data-photo-viewer=") == 3  # the cover and one thumbnail per photo

    def it_asks_whether_this_is_the_piece_with_no_buy_control():
        html = _get(_path(_two_artist_piece())).content.decode()
        assert "Is this the piece in front of you?" in html
        assert 'href="?wrong=1"' in html
        assert "No, this isn't it</a>" in html
        assert "All sales are final." in html
        assert "Yes, buy it" not in html
        assert 'method="post"' not in html

    def it_names_every_artist_by_public_name_with_a_photo_when_they_have_one():
        html = _get(_path(_two_artist_piece())).content.decode()
        assert "Your purchase goes to Wren and Ada Byron" in html
        assert html.count("data-piece-artist") == 2
        assert "profile_photos/wren.jpg" in html
        assert "pl-piece__avatar--initial" in html  # Ada has no photo
        assert "Thank you for taking it home!" in html

    def it_shows_no_other_artist_details():
        piece = _two_artist_piece()
        PieceFactory(created_by=piece.created_by, title="Another Mug Entirely")
        html = _get(_path(piece)).content.decode()
        assert "Quinn Ashdown" not in html
        assert "503-555-0199" not in html
        assert piece.created_by.primary_email not in html
        assert "Another Mug Entirely" not in html

    def it_leaves_out_the_thank_you_line_when_there_is_none():
        piece = PieceFactory()
        html = _get(_path(piece)).content.decode()
        assert "data-piece-thanks" not in html
        assert "Your purchase goes to" in html

    def it_is_noindex():
        assert '<meta name="robots" content="noindex">' in _get(_path(PieceFactory())).content.decode()

    def it_does_not_mark_classes_as_the_open_tab():
        assert 'aria-current="page">Classes' not in _get(_path(PieceFactory())).content.decode()

    def it_answers_a_signed_in_member_the_same():
        piece = PieceFactory()
        response = _get(_path(piece), signed_in(MemberFactory()))
        assert response.status_code == 200
        assert "Is this the piece in front of you?" in response.content.decode()

    def it_serves_a_guest_account_signed_in_on_the_classes_host():
        response = _get(_path(PieceFactory()), signed_in(MemberFactory(status=Member.Status.GUEST)))
        assert response.status_code == 200

    def it_refuses_a_post():
        response = Client().post(_path(PieceFactory()), HTTP_HOST=CLASSES, secure=True)
        assert response.status_code == 405


def describe_a_sold_piece():
    def it_shows_sold_and_keeps_the_photos_and_artists_with_no_question():
        piece = _two_artist_piece(quantity=0)
        html = _get(_path(piece)).content.decode()
        assert "data-piece-sold>Sold</span>" in html
        assert "This piece has sold." in html
        assert "data-piece-check" not in html
        assert "Yes, buy it" not in html
        assert "cover" in html
        assert "Your purchase goes to Wren and Ada Byron" in html


def describe_the_wrong_piece_help():
    def it_answers_no_this_isnt_it():
        SiteConfiguration.load()
        SiteConfiguration.objects.update(org_support_email="shelf@pastlives.space")
        response = _get(_path(PieceFactory()), wrong="1")
        html = response.content.decode()
        assert response.status_code == 200
        assert "data-wrong-piece" in html
        assert f'{WRONG_PIECE} <a href="mailto:shelf@pastlives.space"' in html
        assert "Speckled Moon Mug" not in html

    def it_shows_the_same_help_for_an_address_no_piece_has():
        response = _get(f"/p/{uuid.uuid4()}/")
        assert response.status_code == 404
        assert WRONG_PIECE in response.content.decode()

    def it_shows_the_same_help_for_a_mistyped_address():
        response = _get("/p/not-a-real-id/")
        assert response.status_code == 404
        assert WRONG_PIECE in response.content.decode()

    def it_drops_the_email_clause_when_no_support_email_is_set():
        SiteConfiguration.load()
        SiteConfiguration.objects.update(org_support_email="")
        html = _get("/p/not-a-real-id/").content.decode()
        assert "Look for the QR code right next to the item." in html
        assert "mailto:" not in html

    def it_is_noindex():
        assert '<meta name="robots" content="noindex">' in _get("/p/not-a-real-id/").content.decode()


def describe_a_hidden_piece():
    """#1585: a hidden piece's QR says it is no longer for sale, not Wrong Piece."""

    def it_says_it_is_no_longer_for_sale_with_the_support_email():
        SiteConfiguration.load()
        SiteConfiguration.objects.update(org_support_email="shelf@pastlives.space")
        response = _get(_path(PieceFactory(is_hidden=True)))
        html = response.content.decode()
        assert response.status_code == 404
        assert "<title>No Longer for Sale" in html
        assert "This piece is no longer for sale.</h1>" in html
        assert 'If you think this is a mistake, email <a href="mailto:shelf@pastlives.space"' in html
        assert "data-piece-not-for-sale" in html

    def it_gives_away_nothing_else_of_the_piece():
        html = _get(_path(PieceFactory(is_hidden=True))).content.decode()
        assert "Speckled Moon Mug" not in html
        assert WRONG_PIECE not in html

    def it_drops_the_email_line_when_no_support_email_is_set():
        SiteConfiguration.load()
        SiteConfiguration.objects.update(org_support_email="")
        html = _get(_path(PieceFactory(is_hidden=True))).content.decode()
        assert "This piece is no longer for sale.</h1>" in html
        assert "mailto:" not in html

    def it_keeps_wrong_piece_for_no_this_isnt_it():
        html = _get(_path(PieceFactory(is_hidden=True)), wrong="1").content.decode()
        assert "Wrong Piece?</h1>" in html


def describe_the_artist_order():
    """#1585: the artist with the largest share is named first, the creator first among equal shares."""

    def it_names_a_co_artist_with_the_larger_share_first():
        piece = _two_artist_piece()
        PieceArtist.objects.filter(piece=piece, member=piece.created_by).update(share_percent=30)
        PieceArtist.objects.filter(piece=piece).exclude(member=piece.created_by).update(share_percent=70)
        html = _get(_path(piece)).content.decode()
        assert "Your purchase goes to Ada Byron and Wren" in html
        assert html.index("Ada Byron</span>") < html.index("Wren</span>")

    def it_names_the_creator_first_among_equal_shares():
        piece = _two_artist_piece()
        PieceArtist.objects.filter(piece=piece).update(share_percent=50)
        assert "Your purchase goes to Wren and Ada Byron" in _get(_path(piece)).content.decode()


def describe_the_hosts():
    def it_sends_the_members_host_to_the_classes_host_with_the_same_path():
        piece = PieceFactory()
        response = Client().get(_path(piece), {"src": "label"}, HTTP_HOST=MEMBERS, secure=True)
        assert response.status_code == 302
        assert response["Location"] == f"https://{CLASSES}{_path(piece)}?src=label"

    def it_lists_no_piece_in_any_sitemap():
        PieceFactory()
        for host in (CLASSES, MEMBERS):
            response = Client().get("/sitemap.xml", HTTP_HOST=host, secure=True)
            assert response.status_code == 200
            assert "/p/" not in response.content.decode()


def describe_on_public_page():
    def it_finds_a_listed_piece_by_its_uuid():
        piece = PieceFactory()
        assert Piece.objects.on_public_page(str(piece.uuid)) == piece

    def it_finds_a_sold_piece():
        piece = PieceFactory(quantity=0)
        assert Piece.objects.on_public_page(str(piece.uuid)) == piece

    def it_finds_a_hidden_piece_so_its_page_can_say_so():
        hidden = PieceFactory(is_hidden=True)
        assert Piece.objects.on_public_page(str(hidden.uuid)) == hidden

    def it_finds_nothing_for_an_unknown_uuid_or_a_malformed_one():
        assert Piece.objects.on_public_page(str(uuid.uuid4())) is None
        assert Piece.objects.on_public_page("nope") is None
