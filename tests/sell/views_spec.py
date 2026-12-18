"""BDD specs for Sell Your Work's pages (#1484, part 1): who gets in, the list, New Piece, Edit, Hide and Relist."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from membership.models import Member
from sell.forms import ONLY_THE_CREATOR
from sell.models import Piece, PiecePhoto
from tests.sell.conftest import no_member_client, photo, signed_in
from tests.sell.factories import PieceFactory, PiecePhotoFactory, SaleFactory, SellerFactory

pytestmark = pytest.mark.django_db

LIST = reverse("sell:pieces")
NEW = reverse("sell:new")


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


def describe_access():
    def it_lets_an_active_sell_your_work_holder_in(piece_sales_on):
        assert signed_in(SellerFactory()).get(LIST).status_code == 200

    def it_refuses_a_member_who_is_not_active(piece_sales_on):
        client = signed_in(SellerFactory(status=Member.Status.INVITED))
        assert client.get(LIST).status_code == 403
        assert client.get(NEW).status_code == 403

    def it_refuses_an_account_with_no_member(piece_sales_on):
        assert no_member_client().get(LIST).status_code == 403

    def it_refuses_everyone_while_piece_sales_is_off():
        response = signed_in(SellerFactory()).get(LIST)
        assert response.status_code == 403
        assert b"for active members, while piece sales are on" in response.content

    def it_sends_a_signed_out_visitor_to_sign_in(piece_sales_on):
        assert Client().get(LIST).status_code == 302


def describe_the_walkthrough_button():
    def it_offers_the_sell_your_work_walkthrough_on_the_list(piece_sales_on):
        body = signed_in(SellerFactory()).get(LIST).content.decode()
        assert 'data-walkthrough="sell-your-work"' in body
        assert 'name="tour_key" value="sell-your-work"' in body


def describe_the_list():
    def it_shows_each_piece_with_its_cover_title_price_quantity_and_status(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member, title="Zorbleton Teapot", price=Decimal("64.00"), quantity=3)
        cover = PiecePhotoFactory(piece=piece, sort_order=0)
        html = signed_in(member).get(LIST).content.decode()
        assert f'data-sell-piece="{piece.pk}"' in html
        assert cover.image.url in html
        assert "Zorbleton Teapot" in html
        assert "<span data-sell-price>$64.00</span>" in html
        assert "<span data-sell-quantity>3 left</span>" in html
        assert 'data-sell-status="listed">Listed<' in html
        assert f'data-sell-edit="{piece.pk}"' in html
        assert f'data-sell-hide="{piece.pk}"' in html

    def it_shows_sold_at_quantity_zero_and_hidden_with_relist(piece_sales_on):
        member = SellerFactory()
        sold = PieceFactory(created_by=member, quantity=0)
        hidden = PieceFactory(created_by=member, is_hidden=True)
        html = signed_in(member).get(LIST).content.decode()
        assert 'data-sell-status="sold">Sold<' in html
        assert 'data-sell-status="hidden">Hidden<' in html
        assert f'data-sell-relist="{hidden.pk}"' in html
        assert f'data-sell-hide="{sold.pk}"' in html
        assert f'data-sell-hide="{hidden.pk}"' not in html

    def it_lists_pieces_the_member_co_made_but_never_another_members(piece_sales_on):
        member, partner = SellerFactory(), SellerFactory()
        shared = PieceFactory(created_by=partner, title="Quillfeather Bowl")
        shared.set_artists([member])
        PieceFactory(created_by=partner, title="Snorvent Plate")
        html = signed_in(member).get(LIST).content.decode()
        assert "Quillfeather Bowl" in html
        assert "Snorvent Plate" not in html

    def it_says_what_to_do_when_there_are_none(piece_sales_on):
        html = signed_in(SellerFactory()).get(LIST).content.decode()
        assert "You have no pieces yet. Press New Piece to list your first one." in html
        assert f'href="{NEW}"' in html

    def it_costs_the_same_queries_for_one_piece_or_many(piece_sales_on):
        member = SellerFactory()
        client = signed_in(member)
        PiecePhotoFactory(piece=PieceFactory(created_by=member))
        client.get(LIST)
        with CaptureQueriesContext(connection) as one:
            client.get(LIST)
        for _ in range(3):
            PiecePhotoFactory(piece=PieceFactory(created_by=member))
        with CaptureQueriesContext(connection) as four:
            client.get(LIST)
        assert len(four) == len(one)


def describe_new_piece():
    def it_lists_the_piece_with_its_photos_and_co_artists(piece_sales_on):
        member, partner = SellerFactory(), SellerFactory()
        data = _fields(co_artists=[partner.pk], thank_you_line="Thanks for taking it home!")
        data["gallery_images"] = [photo("front.jpg"), photo("back.jpg")]
        response = signed_in(member).post(NEW, data)
        assert response.status_code == 302
        assert response["Location"] == LIST
        piece = Piece.objects.get()
        assert piece.created_by == member
        assert [(row.member, row.share_percent) for row in piece.shares] == [(member, 50), (partner, 50)]
        assert piece.quantity == 1
        assert piece.thank_you_line == "Thanks for taking it home!"
        assert piece.photos.count() == 2
        assert piece.cover is not None and piece.cover.sort_order == 0

    def it_keeps_only_the_photos_left_after_one_was_removed_before_save(piece_sales_on):
        # gallery_manager's create mode drops a removed photo from the file input, so only the rest are posted.
        member = SellerFactory()
        data = _fields()
        data["gallery_images"] = [photo("kept-first.jpg"), photo("kept-second.jpg")]
        signed_in(member).post(NEW, data)
        piece = Piece.objects.get()
        names = [p.image.name for p in piece.photos.all()]
        assert len(names) == 2
        assert "kept-first" in names[0] and "kept-second" in names[1]

    def it_offers_the_photo_picker_and_every_field(piece_sales_on):
        html = signed_in(SellerFactory()).get(NEW).content.decode()
        assert 'name="gallery_images"' in html
        assert 'enctype="multipart/form-data"' in html
        for name in ("title", "description", "price", "quantity", "co_artists", "thank_you_line"):
            assert f'name="{name}"' in html
        assert 'name="quantity" value="1"' in html

    def it_refuses_a_price_under_one_dollar_with_a_plain_message(piece_sales_on):
        data = _fields(price="0.99")
        data["gallery_images"] = [photo()]
        response = signed_in(SellerFactory()).post(NEW, data)
        assert response.status_code == 200
        assert "The lowest price is $1." in response.content.decode()
        assert not Piece.objects.exists()

    def it_refuses_a_piece_with_no_photo(piece_sales_on):
        response = signed_in(SellerFactory()).post(NEW, _fields())
        assert response.status_code == 200
        assert "data-sell-photo-errors" in response.content.decode()
        assert "Add one or more photos." in response.content.decode()
        assert not Piece.objects.exists()

    def it_never_offers_the_member_themself_as_a_co_artist(piece_sales_on):
        member = SellerFactory(preferred_name="Glimmerwick")
        html = signed_in(member).get(NEW).content.decode()
        assert f'value="{member.pk}">Glimmerwick' not in html


def describe_edit_piece():
    def it_changes_every_field_but_the_photos(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        PiecePhotoFactory(piece=piece, sort_order=0)
        response = signed_in(member).post(_url("edit", piece), _fields(title="Renamed Vase", quantity="0"))
        assert response.status_code == 302
        piece.refresh_from_db()
        assert piece.title == "Renamed Vase"
        assert piece.status == Piece.Status.SOLD

    def it_shows_the_photos_read_only_with_no_photo_controls(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        shown = PiecePhotoFactory(piece=piece, sort_order=0)
        html = signed_in(member).get(_url("edit", piece)).content.decode()
        assert shown.image.url in html
        assert "Photos can't be changed after a piece is listed." in html
        assert 'name="gallery_images"' not in html
        assert "gallery-manager" not in html
        assert "multipart/form-data" not in html

    def it_ignores_photos_in_a_crafted_post(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        first = PiecePhotoFactory(piece=piece, sort_order=0)
        second = PiecePhotoFactory(piece=piece, sort_order=1)
        data = _fields(order=f"{second.pk},{first.pk}", remove=str(first.pk))
        data["gallery_images"] = [photo("sneaky.jpg")]
        assert signed_in(member).post(_url("edit", piece), data).status_code == 302
        assert [(p.pk, p.sort_order) for p in piece.photos.all()] == [(first.pk, 0), (second.pk, 1)]

    def it_lets_a_co_artist_edit(piece_sales_on):
        partner = SellerFactory()
        piece = PieceFactory()
        piece.set_artists([partner])
        assert signed_in(partner).post(_url("edit", piece), _fields(title="Shared")).status_code == 302
        piece.refresh_from_db()
        assert piece.title == "Shared"

    def it_cannot_remove_the_creator(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        client = signed_in(partner)
        response = client.post(_url("edit", piece), _fields(co_artists=[creator.pk]))
        assert response.status_code == 200
        assert response.context["form"].non_field_errors() == [ONLY_THE_CREATOR]
        client.post(_url("edit", piece), _fields())
        piece.refresh_from_db()
        assert piece.created_by == creator
        assert piece in Piece.objects.for_artist(creator)

    def it_keeps_a_co_artist_who_is_no_longer_active(piece_sales_on):
        creator, lapsed = SellerFactory(), SellerFactory(status=Member.Status.FORMER)
        piece = PieceFactory(created_by=creator)
        piece.set_artists([lapsed])
        assert signed_in(creator).post(_url("edit", piece), _fields(co_artists=[lapsed.pk])).status_code == 302
        assert [row.member for row in piece.shares] == [creator, lapsed]

    def it_refuses_another_member(piece_sales_on):
        piece = PieceFactory()
        client = signed_in(SellerFactory())
        assert client.get(_url("edit", piece)).status_code == 404
        assert client.post(_url("edit", piece), _fields(title="Taken")).status_code == 404
        piece.refresh_from_db()
        assert piece.title != "Taken"


def describe_hide_and_relist():
    def it_hides_and_relists_for_the_creator(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        client = signed_in(member)
        assert client.post(_url("hide", piece))["Location"] == LIST
        piece.refresh_from_db()
        assert piece.status == Piece.Status.HIDDEN
        client.post(_url("relist", piece))
        piece.refresh_from_db()
        assert piece.status == Piece.Status.LISTED

    def it_lets_a_co_artist_relist_a_piece_an_admin_hid(piece_sales_on):
        partner = SellerFactory()
        piece = PieceFactory(is_hidden=True)
        piece.set_artists([partner])
        signed_in(partner).post(_url("relist", piece))
        piece.refresh_from_db()
        assert piece.status == Piece.Status.LISTED

    def it_refuses_another_member(piece_sales_on):
        piece = PieceFactory()
        client = signed_in(SellerFactory())
        assert client.post(_url("hide", piece)).status_code == 404
        piece.refresh_from_db()
        assert piece.status == Piece.Status.LISTED

    def it_refuses_another_member_relisting(piece_sales_on):
        piece = PieceFactory(is_hidden=True)
        client = signed_in(SellerFactory())
        assert client.post(_url("relist", piece)).status_code == 404
        piece.refresh_from_db()
        assert piece.status == Piece.Status.HIDDEN

    def it_takes_a_post_only(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        assert signed_in(member).get(_url("hide", piece)).status_code == 405

    def it_confirms_before_hiding(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        html = signed_in(member).get(LIST).content.decode()
        assert "Hide this piece?" in html
        assert "It comes off sale until you relist it." in html
        assert _url("hide", piece) in html


def describe_delete():
    def it_deletes_the_piece_and_its_photos_for_the_creator(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        PiecePhotoFactory(piece=piece)
        response = signed_in(member).post(_url("delete", piece), follow=True)
        assert response.redirect_chain[-1][0] == LIST
        assert "Piece deleted." in response.content.decode()
        assert not Piece.objects.filter(pk=piece.pk).exists()
        assert not PiecePhoto.objects.filter(piece_id=piece.pk).exists()

    def it_lets_a_co_artist_delete(piece_sales_on):
        partner = SellerFactory()
        piece = PieceFactory()
        piece.set_artists([partner])
        signed_in(partner).post(_url("delete", piece))
        assert not Piece.objects.filter(pk=piece.pk).exists()

    def it_refuses_another_member(piece_sales_on):
        piece = PieceFactory()
        assert signed_in(SellerFactory()).post(_url("delete", piece)).status_code == 404
        assert Piece.objects.filter(pk=piece.pk).exists()

    def it_keeps_a_piece_that_has_sold_and_says_to_hide_it(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        SaleFactory(piece=piece)
        response = signed_in(member).post(_url("delete", piece), follow=True)
        assert response.redirect_chain[-1][0] == LIST
        assert "A piece that has sold can&#x27;t be deleted. Hide it instead." in response.content.decode()
        assert Piece.objects.filter(pk=piece.pk).exists()

    def it_takes_a_post_only(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        assert signed_in(member).get(_url("delete", piece)).status_code == 405
        assert Piece.objects.filter(pk=piece.pk).exists()

    def it_confirms_before_deleting_from_the_menu_of_every_piece(piece_sales_on):
        member = SellerFactory()
        listed = PieceFactory(created_by=member)
        hidden = PieceFactory(created_by=member, is_hidden=True)
        html = signed_in(member).get(LIST).content.decode()
        assert html.count("Delete this piece?") == 2
        assert f"open-confirm', 'sell-delete-{listed.pk}'" in html
        assert f"open-confirm', 'sell-delete-{hidden.pk}'" in html
        assert _url("delete", listed) in html
        assert _url("delete", hidden) in html


def describe_shares():
    def it_lists_a_new_piece_with_the_shares_the_creator_typed(piece_sales_on):
        member, partner = SellerFactory(), SellerFactory()
        data = _fields(co_artists=[partner.pk], **{f"share_{member.pk}": "70", f"share_{partner.pk}": "30"})
        data["gallery_images"] = [photo()]
        assert signed_in(member).post(NEW, data).status_code == 302
        piece = Piece.objects.get()
        assert [(row.member, row.share_percent) for row in piece.shares] == [(member, 70), (partner, 30)]

    def it_splits_evenly_with_the_remainder_to_the_creator_when_no_shares_are_posted(piece_sales_on):
        member, first, second = SellerFactory(), SellerFactory(), SellerFactory()
        data = _fields(co_artists=[first.pk, second.pk])
        data["gallery_images"] = [photo()]
        signed_in(member).post(NEW, data)
        piece = Piece.objects.get()
        shares = [(row.member, row.share_percent) for row in piece.shares]
        assert shares[0] == (member, 34)
        assert set(shares[1:]) == {(first, 33), (second, 33)}

    def it_refuses_a_total_other_than_100_and_shows_what_was_typed(piece_sales_on):
        member, partner = SellerFactory(), SellerFactory()
        data = _fields(co_artists=[partner.pk], **{f"share_{member.pk}": "60", f"share_{partner.pk}": "30"})
        data["gallery_images"] = [photo()]
        response = signed_in(member).post(NEW, data)
        assert response.status_code == 200
        assert response.context["form"].errors["co_artists"] == [
            "The artists' shares must add up to 100%. They add up to 90%."
        ]
        assert response.context["form"].share_rows()[0]["share"] == "60"
        assert not Piece.objects.exists()

    def it_refuses_a_crafted_edit_whose_shares_do_not_total_100(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        data = _fields(co_artists=[partner.pk], **{f"share_{creator.pk}": "100", f"share_{partner.pk}": "100"})
        response = signed_in(creator).post(_url("edit", piece), data)
        assert response.status_code == 200
        assert "They add up to 200%." in response.context["form"].errors["co_artists"][0]
        assert [row.share_percent for row in piece.shares] == [50, 50]

    def it_refuses_a_share_missing_or_not_a_whole_number(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        data = _fields(co_artists=[partner.pk], **{f"share_{creator.pk}": "50.5"})
        response = signed_in(creator).post(_url("edit", piece), data)
        assert response.context["form"].errors["co_artists"] == ["Give every artist a share in whole percent."]
        assert [row.member for row in piece.shares] == [creator]

    def it_lets_the_creator_change_the_shares(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        data = _fields(co_artists=[partner.pk], **{f"share_{creator.pk}": "25", f"share_{partner.pk}": "75"})
        assert signed_in(creator).post(_url("edit", piece), data).status_code == 302
        assert [(row.member, row.share_percent) for row in piece.shares] == [(partner, 75), (creator, 25)]

    def it_refuses_a_co_artist_raising_their_own_share(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        data = _fields(title="Taken Over", **{f"share_{creator.pk}": "10", f"share_{partner.pk}": "90"})
        response = signed_in(partner).post(_url("edit", piece), data)
        assert response.status_code == 200
        assert ONLY_THE_CREATOR in response.content.decode()
        piece.refresh_from_db()
        assert piece.title != "Taken Over"
        assert [row.share_percent for row in piece.shares] == [50, 50]

    def it_lets_a_co_artist_save_other_fields_with_the_shares_unchanged(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner])
        data = _fields(title="Glazed Again", **{f"share_{creator.pk}": "50", f"share_{partner.pk}": "50"})
        assert signed_in(partner).post(_url("edit", piece), data).status_code == 302
        piece.refresh_from_db()
        assert piece.title == "Glazed Again"

    def it_shows_a_co_artist_the_shares_read_only(piece_sales_on):
        creator = SellerFactory(preferred_name="Bramblewick")
        partner = SellerFactory(preferred_name="Corvella")
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner], [60, 40])
        html = signed_in(partner).get(_url("edit", piece)).content.decode()
        assert "data-sell-shares-readonly" in html
        assert 'Bramblewick</span><span class="pl-sell-share__value">60%' in html
        assert 'Corvella</span><span class="pl-sell-share__value">40%' in html
        assert 'name="co_artists"' not in html
        assert "data-sell-share-total" not in html

    def it_offers_the_creator_a_share_row_per_artist_and_a_live_total(piece_sales_on):
        creator = SellerFactory(preferred_name="Bramblewick")
        partner = SellerFactory(preferred_name="Corvella")
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner], [60, 40])
        response = signed_in(creator).get(_url("edit", piece))
        html = response.content.decode()
        assert "data-sell-share-total" in html
        assert 'id="sell-share-rows"' in html
        assert response.context["form"].share_rows() == [
            {"pk": creator.pk, "name": "Bramblewick", "share": 60},
            {"pk": partner.pk, "name": "Corvella", "share": 40},
        ]

    def it_starts_new_piece_with_the_creator_at_100(piece_sales_on):
        member = SellerFactory(preferred_name="Bramblewick")
        response = signed_in(member).get(NEW)
        assert response.context["form"].share_rows() == [{"pk": member.pk, "name": "Bramblewick", "share": 100}]

    def it_shows_each_artists_share_on_the_list(piece_sales_on):
        creator = SellerFactory(preferred_name="Bramblewick")
        partner = SellerFactory(preferred_name="Corvella")
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner], [70, 30])
        html = signed_in(creator).get(LIST).content.decode()
        assert "<span>Bramblewick 70%</span> · <span>Corvella 30%</span>" in html
