"""The public piece page's URL, ``/p/<uuid>/`` (#1484, part 3). A printed label carries it for years: never change it."""

from __future__ import annotations

from django.urls import path

from sell import public_views

app_name = "sell_public"

urlpatterns = [
    # A str, not a uuid converter: an address with a mistyped id gets the wrong-piece help, not a bare 404.
    path("<str:token>/", public_views.piece_page, name="piece"),
]
