"""The public piece page a Shopper opens from a piece's QR label (#1484, part 3).

``/p/<uuid>/`` on the classes host, for anyone, with no account. The members host sends the same
path there (``PUBLIC_ONLY_PATH_PREFIXES``), so a printed label keeps working for years. Part 3 has
no buy control; part 4 adds Checkout behind the Piece sales switch.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.shortcuts import render
from django.views.decorators.http import require_safe

from sell.models import Piece

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

WRONG_PIECE_TEMPLATE = "sell/public/wrong_piece.html"

#: Tells the public topbar no tab of its own is open, so Classes is not marked current.
NAV = {"public_nav": "piece"}


@require_safe
def piece_page(request: HttpRequest, token: str) -> HttpResponse:
    """The piece, or the wrong-piece help.

    The help answers **No, this isn't it** (``?wrong=1``) as a page, and a hidden piece or an address no
    piece has as a 404, so the three read the same and a hidden piece gives nothing away.
    """
    if "wrong" in request.GET:
        return render(request, WRONG_PIECE_TEMPLATE, NAV)
    piece = Piece.objects.on_public_page(token)
    if piece is None:
        return render(request, WRONG_PIECE_TEMPLATE, NAV, status=404)
    return render(request, "sell/public/piece.html", {"piece": piece, **NAV})
