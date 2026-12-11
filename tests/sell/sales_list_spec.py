"""#1484 part 7: each artist sees their sales and payout status on Sell Your Work, and New Piece shows the take-home.

A sale shows under its piece with the viewer's own exact share (#1586: the fixed card fee, never
waiting on Stripe's) and the Payouts tab's own status. New Piece and Edit carry what the page needs to
show the shelf price and the viewer's exact share before saving: the card rate, the Billing Settings
Past Lives percent, the creator and every artist's share.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta

import pytest
from django.db import connection
from django.http import QueryDict
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from billing.models import BillingSettings, Payout, StripeFeeRecord
from billing.payouts import artist_sales
from sell.forms import PieceForm
from sell.models import Sale
from tests.sell.conftest import signed_in
from tests.sell.factories import PieceFactory, SellerFactory

pytestmark = pytest.mark.django_db

LIST = reverse("sell:pieces")
NEW = reverse("sell:new")


def _sale(piece, *, pi: str, days_ago: int = 3) -> Sale:
    sale = Sale.record(piece, payment_intent=pi, session_id="cs_list", amount_cents=2800)
    Sale.objects.filter(pk=sale.pk).update(sold_at=timezone.now() - timedelta(days=days_ago))
    sale.refresh_from_db()
    return sale


def _fee(sale: Sale) -> None:
    StripeFeeRecord.objects.create(
        stripe_payment_intent_id=sale.stripe_payment_intent_id,
        status=StripeFeeRecord.Status.RECORDED,
        amount_cents=2800,
        fee_cents=111,
        net_cents=2689,
    )


def _take_home(html: str) -> dict[str, object]:
    found = re.search(r'<script id="sell-take-home" type="application/json">(.*?)</script>', html)
    assert found is not None
    return json.loads(found.group(1))


def describe_sales_on_sell_your_work():
    def it_shows_each_sale_with_the_viewers_share_and_payout_status(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator, title="Marbled Ember Bowl")
        piece.set_artists([partner], [60, 40])
        newest = _sale(piece, pi="pi_list_newest", days_ago=1)
        paid = _sale(piece, pi="pi_list_paid", days_ago=5)
        _fee(paid)
        Payout.objects.create(
            sale=paid,
            payee=partner,
            amount_cents=860,
            due_at=paid.sold_at + timedelta(hours=48),
            status=Payout.Status.OWED_MANUALLY,
        )
        html = signed_in(partner).get(LIST).content.decode()
        sales = html.split(f'data-sell-sales="{piece.pk}"')[1].split("</ul>")[0]
        # Newest first, each with the exact share whether or not Stripe's fee is read yet.
        assert sales.count("Your share: $8.60") == 2
        assert "Waiting on" not in sales and "about" not in sales
        newest_on = timezone.localtime(newest.sold_at)
        assert sales.index(f"Sold {newest_on:%b} {newest_on.day}") < sales.index("Paid at month end")
        assert "for $28.00" in sales

    def it_shows_no_sales_under_a_piece_that_has_none(piece_sales_on):
        member = SellerFactory()
        piece = PieceFactory(created_by=member)
        assert f'data-sell-sales="{piece.pk}"' not in signed_in(member).get(LIST).content.decode()

    def it_never_lists_another_artists_share():
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner], [70, 30])
        _sale(piece, pi="pi_list_split")  # Stripe's fee never read
        [mine] = artist_sales(partner)[piece.pk]
        assert mine.share_cents == 645  # 30% of the artists' $21.51, rounded down
        assert artist_sales(SellerFactory())[piece.pk] == []

    def it_costs_the_same_queries_for_one_sale_or_many(piece_sales_on):
        member = SellerFactory()
        client = signed_in(member)
        piece = PieceFactory(created_by=member, quantity=9)
        _fee(_sale(piece, pi="pi_list_q0"))
        _sale(piece, pi="pi_list_q1")
        client.get(LIST)
        with CaptureQueriesContext(connection) as one:
            client.get(LIST)
        for n in range(2, 5):
            _fee(_sale(PieceFactory(created_by=member), pi=f"pi_list_q{n}"))
            _sale(piece, pi=f"pi_list_qq{n}")
        with CaptureQueriesContext(connection) as many:
            client.get(LIST)
        assert len(many) == len(one)


def describe_the_take_home_line():
    def it_gives_new_piece_the_card_rate_the_past_lives_percent_and_the_creators_whole_share(piece_sales_on):
        BillingSettings.objects.filter(pk=1).update(piece_artist_percent=85, piece_pl_percent=15)
        member = SellerFactory()
        html = signed_in(member).get(NEW).content.decode()
        assert 'data-guidance-target="sell.take-home"' in html
        assert "Enter your price to see the shelf price and your share." in html
        assert _take_home(html) == {
            "member": member.pk,
            "creator": member.pk,
            "shares": {str(member.pk): 100},
            "fee_permille": 29,
            "fee_fixed_cents": 30,
            "pl_percent": 15,
        }

    def it_gives_a_co_artist_on_edit_their_own_share(piece_sales_on):
        creator, partner = SellerFactory(), SellerFactory()
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner], [75, 25])
        html = signed_in(partner).get(reverse("sell:edit", kwargs={"pk": piece.pk})).content.decode()
        take_home = _take_home(html)
        assert (take_home["member"], take_home["creator"]) == (partner.pk, creator.pk)
        assert take_home["shares"] == {str(creator.pk): 75, str(partner.pk): 25}

    def it_reads_a_share_typed_as_something_else_as_none():
        member = SellerFactory()
        form = PieceForm(QueryDict(f"share_{member.pk}=lots"), artist=member)
        assert form.take_home()["shares"] == {member.pk: 0}


def describe_the_artists_on_each_row():
    def it_lists_the_largest_share_first(piece_sales_on):
        """#1585: the primary artist leads, even when someone else listed the piece."""
        creator = SellerFactory(preferred_name="Odile Vance")
        partner = SellerFactory(preferred_name="Marisol Quintero")
        piece = PieceFactory(created_by=creator)
        piece.set_artists([partner], [30, 70])
        html = signed_in(creator).get(LIST).content.decode()
        row = html.split(f'data-sell-artists="{piece.pk}"')[1].split("</span></span>")[0]
        assert row.index("Marisol Quintero 70%") < row.index("Odile Vance 30%")
