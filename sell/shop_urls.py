"""The shop pages' URLs, ``/shop/`` and ``/shop/<artist>/``, on the public host (#1609)."""

from __future__ import annotations

from django.urls import path

from sell import public_views

app_name = "sell_shop"

urlpatterns = [
    path("", public_views.past_lives_shop, name="all"),
    path("<slug:artist_slug>/", public_views.artist_shop, name="artist"),
]
