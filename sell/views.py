"""Sell Your Work (#1484, part 1): a member's pieces, New Piece, Edit, Hide, Relist and Delete.

Every view is behind :func:`hub.view_as.piece_sales_access_required` (an active member, while the
Piece sales switch is on). A piece is always looked up through ``Piece.objects.for_artist``, so a
member who is not one of its artists gets a 404.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from hub.view_as import piece_sales_access_required
from sell.forms import PieceForm
from sell.models import Piece

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from membership.models import Member


def _member(request: HttpRequest) -> Member:
    """The signed in member; the gate has already refused an account without one."""
    member: Member = request.user.member  # type: ignore[union-attr]
    return member


def _artist_piece(request: HttpRequest, pk: int) -> Piece:
    """One of the viewer's pieces, else a 404."""
    return get_object_or_404(Piece.objects.for_artist(_member(request)), pk=pk)


@piece_sales_access_required
def pieces(request: HttpRequest) -> HttpResponse:
    """The viewer's pieces, newest first, each with its cover, price, quantity left, status and artists' shares."""
    mine = Piece.objects.for_artist(_member(request)).prefetch_related("photos", "artist_shares__member")
    return render(request, "sell/pieces.html", {"pieces": mine})


@piece_sales_access_required
def new_piece(request: HttpRequest) -> HttpResponse:
    """New Piece: every field and its photos; Save lists it and goes back to Sell Your Work."""
    if request.method == "POST":
        form = PieceForm(request.POST, request.FILES, artist=_member(request))
        if form.is_valid():
            form.list_new()
            messages.success(request, "Piece listed.")
            return redirect("sell:pieces")
    else:
        form = PieceForm(artist=_member(request))
    return render(request, "sell/piece_form.html", {"form": form, "piece": None})


@piece_sales_access_required
def edit_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Edit every field but the photos, which are fixed once a piece is listed. Uploads are never read."""
    piece = _artist_piece(request, pk)
    if request.method == "POST":
        form = PieceForm(request.POST, instance=piece, artist=_member(request))
        if form.is_valid():
            form.save()
            messages.success(request, "Piece saved.")
            return redirect("sell:pieces")
    else:
        form = PieceForm(instance=piece, artist=_member(request))
    return render(request, "sell/piece_form.html", {"form": form, "piece": piece})


@piece_sales_access_required
@require_POST
def hide_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Hide one of the viewer's pieces."""
    _artist_piece(request, pk).hide()
    messages.success(request, "Piece hidden.")
    return redirect("sell:pieces")


@piece_sales_access_required
@require_POST
def relist_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Relist one of the viewer's hidden pieces."""
    _artist_piece(request, pk).relist()
    messages.success(request, "Piece listed again.")
    return redirect("sell:pieces")


@piece_sales_access_required
@require_POST
def delete_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete one of the viewer's pieces and its photos for good, after the list's confirm."""
    _artist_piece(request, pk).delete()
    messages.success(request, "Piece deleted.")
    return redirect("sell:pieces")
