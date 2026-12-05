"""factory-boy factories for Sell Your Work (#1484)."""

from __future__ import annotations

from decimal import Decimal

import factory

from sell.models import Piece, PiecePhoto
from tests.membership.factories import MemberFactory


class PieceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Piece

    created_by = factory.SubFactory(MemberFactory)
    title = "Speckled Moon Mug"
    description = "A stoneware mug with a speckled white glaze."
    price = Decimal("28.00")


class PiecePhotoFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PiecePhoto

    piece = factory.SubFactory(PieceFactory)
    image = factory.django.ImageField(filename="mug.jpg", width=40, height=30)
    sort_order = factory.Sequence(lambda n: n)
