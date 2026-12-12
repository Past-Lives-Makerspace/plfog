"""#1484 part 6: a piece sale's money, net of the fixed card fee (#1586), between Past Lives and the artists.

Past Lives takes its percent of the price less 2.9% plus 30 cents ($1.11 on $28); the artists split
the rest by the whole percent shares frozen on the sale, the first listed taking the odd cents, so
every line sums exactly to the net. The Past Lives percent is frozen on each sale when it sells.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from billing.models import BillingSettings
from sell import sales
from sell.models import Piece, Sale, split_net
from tests.membership.factories import MemberFactory
from tests.sell.factories import PieceFactory, SaleFactory

pytestmark = pytest.mark.django_db


def _piece(shares: list[int]) -> Piece:
    """A $28.00 piece whose creator and co-artists hold ``shares``, creator first."""
    piece = PieceFactory(created_by=MemberFactory(full_legal_name="Marigold Ashcombe", preferred_name=""))
    co_artists = [MemberFactory() for _ in shares[1:]]
    piece.set_artists(co_artists, shares)
    return piece


def _sold(piece: Piece, pi: str = "pi_split") -> Sale:
    return Sale.record(piece, payment_intent=pi, session_id="cs_split", amount_cents=2800)


def describe_split_net():
    def it_takes_past_lives_percent_of_the_net_and_gives_the_artists_the_rest():
        assert split_net(2689, 20, [100]) == (538, [2151])

    def it_gives_the_artists_the_whole_net_at_zero_percent():
        assert split_net(2689, 0, [100]) == (0, [2689])

    def it_gives_the_first_listed_artist_the_odd_cents_on_uneven_shares():
        past_lives, artists = split_net(2689, 20, [34, 33, 33])
        assert (past_lives, artists) == (538, [733, 709, 709])
        assert past_lives + sum(artists) == 2689

    def it_splits_an_odd_net_between_two_even_artists_first_taking_the_cent():
        assert split_net(2151, 0, [50, 50]) == (0, [1076, 1075])

    def it_refuses_shares_that_do_not_total_100():
        with pytest.raises(ValueError, match="total 100"):
            split_net(2689, 20, [60, 30])

    def it_refuses_a_negative_net():
        with pytest.raises(ValueError, match="negative"):
            split_net(-5, 20, [100])


def describe_sale_split():
    def it_takes_the_fee_first_then_past_lives_percent():
        sale = _sold(_piece([100]))
        split = sale.split()
        assert (
            split.price_cents,
            split.fee_cents,
            split.net_cents,
            split.past_lives_cents,
            sum(c for _, c in split.artists),
        ) == (
            2800,
            111,
            2689,
            538,
            2151,
        )
        [(row, cents)] = split.artists
        assert (row.member, cents) == (sale.piece.created_by, 2151)

    def it_splits_three_co_artists_by_their_frozen_shares():
        sale = _sold(_piece([34, 33, 33]))
        split = sale.split()
        assert [(row.share_percent, cents) for row, cents in split.artists] == [(34, 733), (33, 709), (33, 709)]
        assert split.past_lives_cents + sum(cents for _row, cents in split.artists) == split.net_cents

    def it_gives_past_lives_nothing_at_zero_percent():
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_artist_percent": 100, "piece_pl_percent": 0})
        sale = _sold(_piece([100]))
        split = sale.split()
        assert (split.past_lives_cents, [cents for _row, cents in split.artists]) == (0, [2689])

    def it_names_its_payment_intent_and_price_in_cents():
        sale = SaleFactory(price=Decimal("28.00"), stripe_payment_intent_id="pi_named")
        assert (sale.stripe_payment_id, sale.price_cents) == ("pi_named", 2800)


def describe_the_frozen_percent():
    def it_freezes_billing_settings_percent_when_the_piece_sells():
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_artist_percent": 75, "piece_pl_percent": 25})
        sale = _sold(_piece([100]))
        assert sale.past_lives_percent == 25

    def it_keeps_the_frozen_percent_after_a_later_settings_change():
        sale = _sold(_piece([100]))
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_artist_percent": 50, "piece_pl_percent": 50})
        sale = Sale.objects.get(pk=sale.pk)
        assert sale.past_lives_percent == 20
        assert sale.split().past_lives_cents == 538
        assert sales.past_lives_percent() == 50  # the next sale's, not this one's

    def it_reads_billing_settings_for_a_sale_not_made_yet():
        BillingSettings.objects.update_or_create(pk=1, defaults={"piece_artist_percent": 90, "piece_pl_percent": 10})
        assert sales.past_lives_percent() == 10
