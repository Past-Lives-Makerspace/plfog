"""Sell Your Work's URLs, all under ``/sell/`` (#1484)."""

from __future__ import annotations

from django.urls import path

from sell import views

app_name = "sell"

urlpatterns = [
    path("", views.pieces, name="pieces"),
    path("new/", views.new_piece, name="new"),
    path("shop/", views.shop_setting, name="shop"),
    path("<int:pk>/edit/", views.edit_piece, name="edit"),
    path("<int:pk>/hide/", views.hide_piece, name="hide"),
    path("<int:pk>/relist/", views.relist_piece, name="relist"),
    path("<int:pk>/post/", views.post_piece, name="post"),
    path("<int:pk>/delete/", views.delete_piece, name="delete"),
    path("<int:pk>/label/", views.piece_label, name="label"),
    path("<int:pk>/qr.<str:fmt>/", views.piece_qr_download, name="qr"),
]
