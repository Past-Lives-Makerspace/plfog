"""BDD specs for drafts on Sell Your Work (#1679): Save Draft beside Post, a draft hidden until it is posted."""

from __future__ import annotations

import pytest
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from sell.models import Piece
from sell.views import DRAFT_SAVED, POSTED
from tests.sell.conftest import photo, signed_in
from tests.sell.factories import PieceFactory, PiecePhotoFactory, SellerFactory

pytestmark = pytest.mark.django_db

LIST = reverse("sell:pieces")
NEW = reverse("sell:new")
CLASSES = "classes.pastlives.space"


def _fields(**overrides: object) -> dict[str, object]:
    """A complete New Piece or Edit post, with ``overrides`` on top."""
    data: dict[str, object] = {
        "title": "Ash Glaze Vase",
        "description": "Wheel thrown, ash glazed.",
        "price": "45.00",
        "quantity": "1",
        "thank_you_line": "",
    }
    data.update(overrides)
    return data


def _url(name: str, piece: Piece) -> str:
    return reverse(f"sell:{name}", kwargs={"pk": piece.pk})


def _draft(**kwargs: object) -> Piece:
    return PieceFactory(is_draft=True, is_hidden=True, **kwargs)


def describe_new_piece():
    def it_offers_save_draft_beside_post(piece_sales_on):
        html = signed_in(SellerFactory()).get(NEW).content.decode()
        assert "data-sell-save-draft>Save Draft</button>" in html
        assert "data-sell-post>Post</button>" in html
        assert 'name="intent" value="draft"' in html

    def it_saves_a_hidden_draft_with_save_draft(piece_sales_on):
        data = _fields(intent="draft")
        data["gallery_images"] = [photo()]
        response = signed_in(SellerFactory()).post(NEW, data, follow=True)
        piece = Piece.objects.get()
        assert piece.status == Piece.Status.DRAFT
        assert piece.is_hidden and piece.is_draft
        assert DRAFT_SAVED in response.content.decode()

    def it_posts_the_piece_on_sale_with_post(piece_sales_on):
        data = _fields(intent="post")
        data["gallery_images"] = [photo()]
        response = signed_in(SellerFactory()).post(NEW, data, follow=True)
        piece = Piece.objects.get()
        assert piece.status == Piece.Status.LISTED
        assert POSTED in response.content.decode()

    def it_posts_when_no_intent_arrives(piece_sales_on):
        data = _fields()
        data["gallery_images"] = [photo()]
        signed_in(SellerFactory()).post(NEW, data)
        assert Piece.objects.get().status == Piece.Status.LISTED

    def it_needs_a_photo_for_a_draft_too(piece_sales_on):
        response = signed_in(SellerFactory()).post(NEW, _fields(intent="draft"))
        assert response.status_code == 200
        assert "Add one or more photos." in response.content.decode()
        assert not Piece.objects.exists()


def describe_the_list():
    def it_shows_a_draft_badge_and_offers_post_in_its_menu(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        html = signed_in(member).get(LIST).content.decode()
        assert 'data-sell-status="draft">Draft</span>' in html
        assert f'data-sell-post="{draft.pk}">Post</button>' in html
        assert f'data-sell-relist="{draft.pk}"' not in html
        assert f'data-sell-hide="{draft.pk}"' not in html
        assert f"sell-hide-{draft.pk}" not in html

    def it_posts_a_draft_from_the_menu(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        response = signed_in(member).post(_url("post", draft), follow=True)
        draft.refresh_from_db()
        assert draft.status == Piece.Status.LISTED
        assert POSTED in response.content.decode()

    def it_refuses_another_member_posting(piece_sales_on):
        draft = _draft()
        assert signed_in(SellerFactory()).post(_url("post", draft)).status_code == 404
        draft.refresh_from_db()
        assert draft.status == Piece.Status.DRAFT

    def it_takes_a_post_only(piece_sales_on):
        member = SellerFactory()
        assert signed_in(member).get(_url("post", _draft(created_by=member))).status_code == 405


def describe_edit_a_draft():
    def it_offers_save_draft_post_and_a_photo_picker(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        shown = PiecePhotoFactory(piece=draft, sort_order=0)
        html = signed_in(member).get(_url("edit", draft)).content.decode()
        assert shown.image.url in html
        assert "data-sell-photos-replace" in html
        assert 'name="gallery_images"' in html
        assert 'enctype="multipart/form-data"' in html
        assert "data-sell-photos-locked" not in html
        assert "Save Draft</button>" in html
        assert "data-sell-post>Post</button>" in html

    def it_keeps_it_a_draft_and_its_photos_with_save_draft(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        kept = PiecePhotoFactory(piece=draft, sort_order=0)
        response = signed_in(member).post(_url("edit", draft), _fields(title="Renamed", intent="draft"), follow=True)
        draft.refresh_from_db()
        assert draft.title == "Renamed"
        assert draft.status == Piece.Status.DRAFT
        assert list(draft.photos.all()) == [kept]
        assert DRAFT_SAVED in response.content.decode()

    def it_replaces_every_photo_with_the_new_set(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        PiecePhotoFactory(piece=draft, sort_order=0)
        PiecePhotoFactory(piece=draft, sort_order=1)
        data = _fields(intent="draft")
        data["gallery_images"] = [photo("new-cover.jpg"), photo("new-back.jpg"), photo("new-side.jpg")]
        signed_in(member).post(_url("edit", draft), data)
        names = [p.image.name for p in draft.photos.all()]
        assert len(names) == 3
        assert "new-cover" in names[0] and "new-side" in names[2]

    def it_refuses_a_bad_photo_and_keeps_the_old_ones(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        kept = PiecePhotoFactory(piece=draft, sort_order=0)
        data = _fields(intent="draft")
        data["gallery_images"] = [photo(f"p{i}.jpg") for i in range(11)]
        response = signed_in(member).post(_url("edit", draft), data)
        assert response.status_code == 200
        assert "at most 10 photos" in response.content.decode()
        assert list(draft.photos.all()) == [kept]

    def it_posts_the_draft_with_post(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        PiecePhotoFactory(piece=draft, sort_order=0)
        response = signed_in(member).post(_url("edit", draft), _fields(intent="post"), follow=True)
        draft.refresh_from_db()
        assert draft.status == Piece.Status.LISTED
        assert not draft.is_hidden
        assert POSTED in response.content.decode()


def describe_edit_a_posted_piece():
    def it_keeps_one_save_button_and_fixed_photos(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        html = signed_in(member).get(_url("edit", piece)).content.decode()
        assert "data-sell-photos-locked" in html
        assert "data-sell-save-draft" not in html
        assert 'name="intent"' not in html

    def it_never_turns_a_hidden_piece_into_a_draft_or_posts_it(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member, is_hidden=True)
        signed_in(member).post(_url("edit", piece), _fields(intent="post"))
        piece.refresh_from_db()
        assert piece.status == Piece.Status.HIDDEN


def describe_the_model():
    def it_reads_draft_before_hidden_and_sold():
        assert _draft(quantity=0).status == Piece.Status.DRAFT

    def it_clears_the_draft_on_relist():
        draft = _draft()
        draft.relist()
        draft.refresh_from_db()
        assert not draft.is_draft and not draft.is_hidden

    def it_refuses_to_replace_a_posted_pieces_photos():
        piece = PieceFactory()
        kept = PiecePhotoFactory(piece=piece, sort_order=0)
        with pytest.raises(ValidationError):
            piece.replace_photos([photo()])
        assert list(piece.photos.all()) == [kept]


def describe_shoppers():
    @pytest.fixture(autouse=True)
    def _hosts(settings) -> None:
        settings.ALLOWED_HOSTS = [CLASSES, "testserver"]
        settings.PUBLIC_HOSTS = [CLASSES]

    def it_keeps_a_draft_an_admin_unhid_out_of_both_shops(piece_sales_on):
        member = SellerFactory()
        draft = PieceFactory(created_by=member, is_draft=True, is_hidden=False)
        assert draft not in Piece.objects.for_sale()
        assert draft not in Piece.objects.in_shop_of(member)

    def it_keeps_a_draft_out_of_both_shops(piece_sales_on):
        member = SellerFactory()
        draft = _draft(created_by=member)
        assert draft not in Piece.objects.for_sale()
        assert draft not in Piece.objects.in_shop_of(member)
        assert draft not in Piece.objects.in_past_lives_shop()

    def it_shows_the_wrong_piece_help_at_a_drafts_address(piece_sales_on):
        draft = _draft()
        response = Client().get(f"/p/{draft.uuid}/", HTTP_HOST=CLASSES, secure=True)
        assert response.status_code == 404
        assert not response.context["no_longer_for_sale"]
        assert Piece.objects.on_public_page(str(draft.uuid)) is None

    def it_never_opens_checkout_for_a_draft(piece_sales_on):
        draft = _draft()
        response = Client().post(f"/p/{draft.uuid}/buy/", HTTP_HOST=CLASSES, secure=True)
        assert response.status_code == 404
        assert not draft.open_for_checkout()
