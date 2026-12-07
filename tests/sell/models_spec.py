"""BDD specs for ``sell.models`` (#1484, part 1): a piece's status, artists, photos and price floor."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError

from billing.models import BillingSettings
from sell.models import MAX_PHOTOS, Piece, PieceArtist, PiecePhoto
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
            mine.set_artists([partner])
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
        def it_saves_the_photos_in_order_and_counts_the_creator_once():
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
            assert [(row.member, row.share_percent) for row in piece.shares] == [(artist, 50), (partner, 50)]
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


def describe_artist_shares():
    def describe_even_split():
        def it_gives_one_artist_everything():
            assert Piece.even_split(1) == [100]

        def it_splits_evenly_with_the_remainder_to_the_creator():
            assert Piece.even_split(2) == [50, 50]
            assert Piece.even_split(3) == [34, 33, 33]
            assert Piece.even_split(7) == [16, 14, 14, 14, 14, 14, 14]

    def describe_check_shares():
        def it_takes_shares_that_total_100():
            Piece.check_shares([70, 30])

        def it_refuses_a_total_other_than_100():
            with pytest.raises(ValidationError, match="They add up to 90%."):
                Piece.check_shares([60, 30])

        def it_refuses_a_share_of_0():
            with pytest.raises(ValidationError, match="from 1% to 100%"):
                Piece.check_shares([100, 0])

    def describe_set_artists():
        def it_splits_evenly_when_the_artists_change_and_no_shares_are_given():
            creator, first, second = MemberFactory(), MemberFactory(), MemberFactory()
            piece = PieceFactory(created_by=creator)
            piece.set_artists([first, second, creator])
            assert [(r.member, r.share_percent) for r in piece.shares] == [(creator, 34), (first, 33), (second, 33)]

        def it_keeps_the_shares_when_the_artists_are_the_same():
            creator, partner = MemberFactory(), MemberFactory()
            piece = PieceFactory(created_by=creator)
            piece.set_artists([partner], [80, 20])
            piece.set_artists([partner])
            assert [r.share_percent for r in piece.shares] == [80, 20]

        def it_drops_an_artist_taken_off():
            creator, partner = MemberFactory(), MemberFactory()
            piece = PieceFactory(created_by=creator)
            piece.set_artists([partner])
            piece.set_artists([])
            assert [(r.member, r.share_percent) for r in piece.shares] == [(creator, 100)]

        def it_refuses_a_share_count_that_does_not_match_and_saves_nothing():
            creator, partner = MemberFactory(), MemberFactory()
            piece = PieceFactory(created_by=creator)
            with pytest.raises(ValidationError, match="Give every artist a share."):
                piece.set_artists([partner], [100])
            assert [r.member for r in piece.shares] == [creator]

        def it_refuses_shares_that_do_not_total_100():
            piece = PieceFactory()
            with pytest.raises(ValidationError):
                piece.set_artists([MemberFactory()], [50, 40])

    def describe_clean():
        def it_refuses_saved_shares_that_do_not_total_100():
            piece = PieceFactory()
            PieceArtist.objects.filter(piece=piece).update(share_percent=90)
            with pytest.raises(ValidationError, match="They add up to 90%."):
                piece.full_clean()

        def it_passes_shares_that_total_100():
            PieceFactory().full_clean()

        def it_passes_a_piece_with_no_artist_rows_yet():
            piece = PieceFactory()
            PieceArtist.objects.filter(piece=piece).delete()
            piece.full_clean()

    def describe_constraints():
        def it_refuses_a_share_over_100_in_the_database():
            piece = PieceFactory()
            with pytest.raises(IntegrityError):
                PieceArtist.objects.filter(piece=piece).update(share_percent=101)

        def it_refuses_a_share_of_0_in_the_database():
            piece = PieceFactory()
            with pytest.raises(IntegrityError):
                PieceArtist.objects.filter(piece=piece).update(share_percent=0)

        def it_keeps_one_row_per_artist_on_a_piece():
            piece = PieceFactory()
            with pytest.raises(IntegrityError):
                PieceArtist.objects.create(piece=piece, member=piece.created_by, share_percent=1)

    def it_reads_as_the_member_and_their_share():
        piece = PieceFactory(title="Moon Jar")
        assert str(piece.shares[0]) == f"{piece.created_by} 100% of Moon Jar"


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
