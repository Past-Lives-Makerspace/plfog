"""factory-boy factories for Sell Your Work (#1484)."""

from __future__ import annotations

from decimal import Decimal

import factory

from sell.models import Piece, PieceArtist, PiecePhoto, Sale
from tests.membership.factories import MemberFactory


class SellerFactory(MemberFactory):
    """An active member: every one of them may sell their work while Piece sales is on (#1752)."""


class PieceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Piece
        skip_postgeneration_save = True

    created_by = factory.SubFactory(SellerFactory)
    title = "Speckled Moon Mug"
    description = "A stoneware mug with a speckled white glaze."
    price = Decimal("28.00")

    @factory.post_generation
    def creator_share(self, create: bool, extracted: object, **kwargs: object) -> None:
        """The creator is the piece's one artist at 100%, as listing it makes them."""
        if create:
            PieceArtist.objects.get_or_create(piece=self, member=self.created_by, defaults={"share_percent": 100})


class PiecePhotoFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = PiecePhoto

    piece = factory.SubFactory(PieceFactory)
    image = factory.django.ImageField(filename="mug.jpg", width=40, height=30)
    sort_order = factory.Sequence(lambda n: n)


class SaleFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Sale

    piece = factory.SubFactory(PieceFactory)
    price = Decimal("28.00")
    stripe_payment_intent_id = factory.Sequence(lambda n: f"pi_sale_{n}")
