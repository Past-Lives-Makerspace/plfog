"""Admin for pieces (#1484): find any piece and hide it."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.contrib import admin
from django.utils import timezone
from unfold.admin import ModelAdmin

from sell.models import Piece

if TYPE_CHECKING:
    from django.db.models import QuerySet
    from django.http import HttpRequest


@admin.register(Piece)
class PieceAdmin(ModelAdmin):
    """Every piece, with Hide as an action. Photos are fixed once listed, so they are not edited here."""

    list_display = ["title", "created_by", "price", "quantity", "is_hidden", "created_at"]
    list_filter = ["is_hidden"]
    search_fields = ["title", "created_by__preferred_name", "created_by__full_legal_name"]
    list_select_related = ["created_by"]
    fields = ["title", "description", "price", "quantity", "thank_you_line", "is_hidden", "uuid", "created_by"]
    readonly_fields = ["uuid", "created_by"]
    actions = ["hide_pieces"]

    @admin.action(description="Hide selected pieces")
    def hide_pieces(self, request: HttpRequest, queryset: QuerySet[Piece]) -> None:
        hidden = queryset.update(is_hidden=True, updated_at=timezone.now())
        self.message_user(request, f"Hid {hidden} piece{'' if hidden == 1 else 's'}.")
