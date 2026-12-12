"""The public piece page a Shopper opens from a piece's QR label (#1484, part 3).

``/p/<uuid>/`` on the classes host, for anyone, with no account. The members host sends the same
path there (``PUBLIC_ONLY_PATH_PREFIXES``), so a printed label keeps working for years. Part 4 adds
**Yes, buy it**, its Checkout (behind the Piece sales switch) and the page the Shopper returns to.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.contrib import messages
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST, require_safe

from billing.models import BillingSettings
from membership.models import Member
from sell import sales
from sell.models import Piece

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

logger = logging.getLogger(__name__)

WRONG_PIECE_TEMPLATE = "sell/public/wrong_piece.html"

#: Tells the public topbar no tab of its own is open, so Classes is not marked current.
NAV = {"public_nav": "piece"}

#: What the Shopper reads when Stripe could not open the payment page.
CHECKOUT_FAILED = "We couldn't open the payment page just now. Try again in a minute."


def _not_for_sale(request: HttpRequest, piece: Piece | None) -> HttpResponse:
    """The 404 a Shopper reads instead of a piece: the wrong-piece help for an address no piece has, or
    "no longer for sale" for a hidden piece (#1585)."""
    return render(request, WRONG_PIECE_TEMPLATE, {"no_longer_for_sale": piece is not None, **NAV}, status=404)


@require_safe
def piece_page(request: HttpRequest, token: str) -> HttpResponse:
    """The piece, the wrong-piece help, or "no longer for sale".

    The help answers **No, this isn't it** (``?wrong=1``) as a page and an address no piece has as a
    404; a hidden piece says it is no longer for sale, with the support email (#1585).
    """
    if "wrong" in request.GET:
        return render(request, WRONG_PIECE_TEMPLATE, NAV)
    piece = Piece.objects.on_public_page(token)
    if piece is None or piece.is_hidden:
        return _not_for_sale(request, piece)
    return render(request, "sell/public/piece.html", {"piece": piece, "can_buy": piece.open_for_checkout(), **NAV})


@require_POST
def buy(request: HttpRequest, token: str) -> HttpResponse:
    """**Yes, buy it**: open the Stripe Checkout that holds the Shopper's card.

    Refused with no session made unless :meth:`Piece.open_for_checkout`: an unknown address gets the
    wrong-piece help, a hidden piece "no longer for sale", and the switch off or none left goes back to
    the piece's page.
    """
    piece = Piece.objects.on_public_page(token)
    if piece is None or piece.is_hidden:
        return _not_for_sale(request, piece)
    if not piece.open_for_checkout():
        return redirect("sell_public:piece", token=piece.uuid)
    try:
        checkout_url = sales.start_checkout(piece)
    except Exception:
        logger.exception("Piece sale: Checkout failed to open for piece %s.", piece.pk)
        messages.error(request, CHECKOUT_FAILED)
        return redirect("sell_public:piece", token=piece.uuid)
    return redirect(checkout_url)


@require_safe
def bought(request: HttpRequest, token: str) -> HttpResponse:
    """Stripe's return page: settle the Checkout if the webhook has not, then say how it went.

    Thank you when the Shopper's card was charged; "just sold" when the last copy went to someone
    else and the hold was released; still confirming when Stripe has not answered yet.
    """
    piece = Piece.objects.on_return_page(token)
    if piece is None:
        return render(request, WRONG_PIECE_TEMPLATE, NAV, status=404)
    outcome = sales.settle_landed(piece, request.GET.get("session_id", ""))
    return render(request, "sell/public/bought.html", {"piece": piece, "outcome": outcome, **NAV})


@require_safe
def label_sheet(request: HttpRequest, token: str) -> HttpResponse:
    """A piece's shelf tag alone on a page that opens the print dialog (#1585): Print Label's **Print**.

    On the public host, so the app shells open it in the phone's own browser, which prints or saves a
    PDF. Shows only what the tag carries. A hidden piece says it is no longer for sale, as its page
    does, so the sheet never shows what the page hides; an artist relists it before printing.
    """
    piece = Piece.objects.on_public_page(token)
    if piece is None or piece.is_hidden:
        return _not_for_sale(request, piece)
    return render(request, "sell/public/label_sheet.html", {"piece": piece, "qr_svg": piece.qr_svg()})


def _shops_on() -> None:
    """Shop pages exist only while the Piece sales switch is on, like every Sell Your Work page (#1609).

    Raises:
        Http404: The switch is off.
    """
    if not BillingSettings.piece_sales_on():
        raise Http404


@require_safe
def artist_shop(request: HttpRequest, artist_slug: str) -> HttpResponse:
    """``/shop/<artist>/``: an artist's pieces for sale, each opening its piece page (#1609).

    A 404 for an address no artist has, an artist whose shop is Off, or the switch off. Unlisted still opens.
    """
    _shops_on()
    artist = Member.objects.shop_owner(artist_slug)
    if artist is None:
        raise Http404
    pieces = Piece.objects.in_shop_of(artist)
    return render(request, "sell/public/shop.html", {"artist": artist, "pieces": pieces, **NAV})


@require_safe
def past_lives_shop(request: HttpRequest) -> HttpResponse:
    """``/shop/``: every Listed artist's pieces for sale, each card naming its artists (#1609)."""
    _shops_on()
    pieces = Piece.objects.in_past_lives_shop()
    return render(request, "sell/public/shop.html", {"artist": None, "pieces": pieces, **NAV})
