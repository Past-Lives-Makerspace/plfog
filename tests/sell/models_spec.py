"""BDD specs for ``sell.models`` (#1484, part 1): a piece's status, artists, photos and price floor."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError

from billing.models import BillingSettings
from sell.models import MAX_PHOTOS, Piece, PiecePhoto
from tests.membership.factories import MemberFactory
from tests.sell.conftest import photo
from tests.sell.factories import PieceFactory, PiecePhotoFactory

pytestmark = pytest.mark.django_db


def describe_Piece():
    def describe_status():
        def it_is_listed_with_some_left():
            assert PieceFactory(quantity=2).status == Piece.Status.LISTED

        def it_is_sold_at_quantity_zero():
            piece = PieceFactory(quantity=0)
            assert piece.status == Piece.Status.SOLD
            assert piece.status.label == "Sold"

        def it_is_hidden_before_sold():
            assert PieceFactory(quantity=0, is_hidden=True).status == Piece.Status.HIDDEN

    def describe_hide_and_relist():
        def it_hides_then_relists():
            piece = PieceFactory()
            piece.hide()
            piece.refresh_from_db()
            assert piece.status == Piece.Status.HIDDEN
            piece.relist()
            piece.refresh_from_db()
            assert piece.status == Piece.Status.LISTED

    def describe_uuid():
        def it_gives_every_piece_its_own_random_uuid():
            first, second = PieceFactory(), PieceFactory()
            assert isinstance(first.uuid, uuid.UUID)
            assert first.uuid != second.uuid

    def describe_price():
        def it_refuses_under_one_dollar_in_the_database():
            with pytest.raises(IntegrityError):
                PieceFactory(price=Decimal("0.99"))

        def it_says_so_plainly_on_validation():
            piece = PieceFactory.build(created_by=MemberFactory(), price=Decimal("0.50"))
            with pytest.raises(ValidationError) as exc:
                piece.full_clean()
            assert exc.value.message_dict["price"] == ["The price must be at least $1."]

    def describe_for_artist():
        def it_finds_pieces_a_member_made_or_was_added_to_once_each():
            artist, partner, stranger = MemberFactory(), MemberFactory(), MemberFactory()
            mine = PieceFactory(created_by=artist)
            mine.co_artists.add(partner)
            theirs = PieceFactory(created_by=partner)
            PieceFactory(created_by=stranger)
            assert list(Piece.objects.for_artist(artist)) == [mine]
            assert set(Piece.objects.for_artist(partner)) == {mine, theirs}
            assert Piece.objects.for_artist(partner).count() == 2

    def describe_cover():
        def it_is_the_first_photo():
            piece = PieceFactory()
            PiecePhotoFactory(piece=piece, sort_order=1)
            first = PiecePhotoFactory(piece=piece, sort_order=0)
            assert piece.cover == first

        def it_is_none_without_photos():
            assert PieceFactory().cover is None

    def describe_check_photo_files():
        def it_needs_at_least_one_photo():
            with pytest.raises(ValidationError, match="Add at least one photo."):
                Piece.check_photo_files([])

        def it_caps_the_photos():
            with pytest.raises(ValidationError, match=f"at most {MAX_PHOTOS} photos"):
                Piece.check_photo_files([photo() for _ in range(MAX_PHOTOS + 1)])

        def it_refuses_a_file_that_is_not_an_image():
            with pytest.raises(ValidationError):
                Piece.check_photo_files([SimpleUploadedFile("notes.jpg", b"not a photo", content_type="image/jpeg")])

    def describe_list_new():
        def it_saves_the_photos_in_order_and_never_makes_the_creator_a_co_artist():
            artist, partner = MemberFactory(), MemberFactory()
            piece = Piece.list_new(
                created_by=artist,
                co_artists=[partner, artist],
                photos=[photo("a.jpg"), photo("b.jpg")],
                title="Blue Bowl",
                description="A bowl.",
                price=Decimal("12.00"),
                quantity=1,
            )
            assert list(piece.co_artists.all()) == [partner]
            assert [p.sort_order for p in piece.photos.all()] == [0, 1]
            assert piece.cover is not None and piece.cover.sort_order == 0

        def it_saves_nothing_when_the_photos_are_refused():
            with pytest.raises(ValidationError):
                Piece.list_new(
                    created_by=MemberFactory(), co_artists=[], photos=[], title="X", description="Y", price=Decimal(5)
                )
            assert not Piece.objects.exists()

    def it_reads_as_its_title_and_creator():
        piece = PieceFactory(title="Moon Jar")
        assert str(piece) == f"Moon Jar by {piece.created_by}"


def describe_PiecePhoto():
    def it_reads_as_its_place_on_the_piece():
        assert str(PiecePhotoFactory(piece=PieceFactory(title="Moon Jar"), sort_order=0)) == "Photo 1 of Moon Jar"

    def it_keeps_one_photo_per_place():
        first = PiecePhotoFactory(sort_order=0)
        with pytest.raises(IntegrityError):
            PiecePhoto.objects.create(piece=first.piece, image=first.image.name, sort_order=0)


def describe_BillingSettings_piece_sales_on():
    def it_is_off_by_default():
        BillingSettings.objects.all().delete()
        assert BillingSettings.piece_sales_on() is False
        assert not BillingSettings.objects.exists()

    def it_reads_the_switch():
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_sales_enabled": True})
        assert BillingSettings.piece_sales_on() is True
