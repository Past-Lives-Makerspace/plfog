"""Sell Your Work (#1484): a member's pieces, New Piece, Edit, Hide, Relist, Post, Delete and Print Label.

Every view is behind :func:`hub.view_as.piece_sales_access_required` (an admin, or an active member
holding Sell Your Work, while the Piece sales switch is on). A piece is always looked up through ``Piece.objects.for_artist``, so a
member who is not one of its artists gets a 404. Print Label and its QR downloads also open for an
admin (by the actual role), on any piece.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from hub.view_as import piece_sales_access_required
from membership.models import Member
from sell.forms import PieceForm, ShopForm
from sell.models import Piece

if TYPE_CHECKING:
    from django.http import HttpRequest


#: New Piece and a draft's Edit post ``intent``: ``draft`` keeps the piece a hidden draft, anything else posts it
#: (#1679). A hidden field set by the pressed button, because the busy submit script disables the buttons
#: before the browser reads the form, which would drop a button's own name and value.
INTENT_FIELD = "intent"
DRAFT_INTENT = "draft"

DRAFT_SAVED = "Draft saved. It stays hidden until you post it."
POSTED = "Piece posted."


def _wants_draft(request: HttpRequest) -> bool:
    """Whether Save Draft was the button pressed."""
    return request.POST.get(INTENT_FIELD) == DRAFT_INTENT


def _member(request: HttpRequest) -> Member:
    """The signed in member; the gate has already refused an account without one."""
    member: Member = request.user.member  # type: ignore[union-attr]
    return member


def _artist_piece(request: HttpRequest, pk: int) -> Piece:
    """One of the viewer's pieces, else a 404."""
    return get_object_or_404(Piece.objects.for_artist(_member(request)), pk=pk)


def _label_piece(request: HttpRequest, pk: int) -> Piece:
    """A piece whose label the viewer may open (theirs, or any for an admin), else a 404."""
    is_admin = request.view_as.actual_is_admin  # type: ignore[attr-defined]
    pieces = Piece.objects.labels_for(_member(request), is_admin=is_admin).prefetch_related("artist_shares__member")
    return get_object_or_404(pieces, pk=pk)


@piece_sales_access_required
def pieces(request: HttpRequest) -> HttpResponse:
    """The viewer's pieces, newest first, each with its cover, price, quantity left, status and artists' shares,
    and under it each sale with the viewer's share and its payout status (#1484, part 7)."""
    from billing.payouts import artist_sales

    member = _member(request)
    mine = list(Piece.objects.for_artist(member).prefetch_related("photos", "artist_shares__member"))
    sales = artist_sales(member)
    shop_form = ShopForm(initial={"shop_visibility": member.shop_visibility})
    return render(
        request,
        "sell/pieces.html",
        {
            "pieces": mine,
            "rows": [(piece, sales[piece.pk]) for piece in mine],
            "artist": member,
            "shop_form": shop_form,
            "shop_shareable": bool(member.artist_slug) and member.shop_visibility != Member.ShopVisibility.OFF,
        },
    )


@piece_sales_access_required
@require_POST
def shop_setting(request: HttpRequest) -> HttpResponse:
    """Save the viewer's shop setting, Listed, Unlisted or Off (#1609), and go back to Sell Your Work."""
    form = ShopForm(request.POST)
    if form.is_valid():
        _member(request).set_shop_visibility(form.cleaned_data["shop_visibility"])
        messages.success(request, "Shop setting saved.")
    else:
        messages.error(request, "Pick Listed, Unlisted or Off.")
    return redirect("sell:pieces")


@piece_sales_access_required
def new_piece(request: HttpRequest) -> HttpResponse:
    """New Piece: every field and its photos; Post puts it on sale and Save Draft keeps it a hidden draft
    (#1679), then back to Sell Your Work."""
    if request.method == "POST":
        form = PieceForm(request.POST, request.FILES, artist=_member(request))
        if form.is_valid():
            draft = _wants_draft(request)
            form.list_new(draft=draft)
            messages.success(request, DRAFT_SAVED if draft else POSTED)
            return redirect("sell:pieces")
    else:
        form = PieceForm(artist=_member(request))
    return render(request, "sell/piece_form.html", {"form": form, "piece": None})


@piece_sales_access_required
def edit_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Edit every field. A posted piece's photos are fixed and an upload is never read; a draft takes a fresh
    set of photos, and its Post button puts it on sale while Save Draft keeps it a draft (#1679)."""
    piece = _artist_piece(request, pk)
    if request.method == "POST":
        was_draft = piece.is_draft
        files = request.FILES if was_draft else None
        form = PieceForm(request.POST, files, instance=piece, artist=_member(request))
        if form.is_valid():
            form.save()
            if was_draft and not _wants_draft(request):
                piece.relist()
                messages.success(request, POSTED)
            else:
                messages.success(request, DRAFT_SAVED if was_draft else "Piece saved.")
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
def post_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Post one of the viewer's drafts: it goes on sale (#1679)."""
    _artist_piece(request, pk).relist()
    messages.success(request, POSTED)
    return redirect("sell:pieces")


@piece_sales_access_required
@require_POST
def delete_piece(request: HttpRequest, pk: int) -> HttpResponse:
    """Delete one of the viewer's pieces and its photos for good, after the list's confirm.

    A piece with a sale is kept (its sales are the record of money taken); hiding it is the way off sale.
    """
    piece = _artist_piece(request, pk)
    if piece.sales.exists():
        messages.error(request, "A piece that has sold can't be deleted. Hide it instead.")
        return redirect("sell:pieces")
    piece.delete()
    messages.success(request, "Piece deleted.")
    return redirect("sell:pieces")


@piece_sales_access_required
def piece_label(request: HttpRequest, pk: int) -> HttpResponse:
    """Print Label: the shelf tag (QR, title, price, every artist, the wrong-piece line), Print and the downloads."""
    piece = _label_piece(request, pk)
    return render(request, "sell/piece_label.html", {"piece": piece, "qr_svg": piece.qr_svg()})


@piece_sales_access_required
def piece_qr_download(request: HttpRequest, pk: int, fmt: str) -> HttpResponse:
    """Download a piece's QR as SVG or PNG, as a class's QR downloads."""
    if fmt not in ("svg", "png"):
        raise Http404
    piece = _label_piece(request, pk)
    if fmt == "svg":
        resp = HttpResponse(piece.qr_svg(), content_type="image/svg+xml")
    else:
        resp = HttpResponse(piece.qr_png_bytes(), content_type="image/png")
    resp["Content-Disposition"] = f'attachment; filename="{slugify(piece.title) or "piece"}-qr.{fmt}"'
    return resp
