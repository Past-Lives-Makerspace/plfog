"""The public piece page's URLs, ``/p/<uuid>/`` and its Checkout's (#1484, parts 3 and 4), and its label's print sheet (#1585). A printed label carries the first for years: never change it."""

from __future__ import annotations

from django.urls import path

from sell import public_views

app_name = "sell_public"

urlpatterns = [
    # A str, not a uuid converter: an address with a mistyped id gets the wrong-piece help, not a bare 404.
    path("<str:token>/", public_views.piece_page, name="piece"),
    path("<str:token>/buy/", public_views.buy, name="buy"),
    path("<str:token>/bought/", public_views.bought, name="bought"),
    path("<str:token>/label/", public_views.label_sheet, name="label"),
]
