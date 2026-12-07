"""Pieces members sell from a shelf by their QR code (#1484, part 1: the listing alone, no money)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import Q

from core.images import image_upload_refusal, normalize_field_if_uploaded
from core.validators import validate_image_size

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile

    from membership.models import Member

#: The lowest price a piece may carry.
MIN_PRICE = Decimal("1.00")

#: The most photos one piece may carry, the gallery cap the class and event galleries use.
MAX_PHOTOS = 10


class PieceQuerySet(models.QuerySet["Piece"]):
    def for_artist(self, member: Member) -> PieceQuerySet:
        """The pieces ``member`` is an artist on: the ones they made and the ones they were added to."""
        return self.filter(Q(created_by=member) | Q(co_artists=member)).distinct()


class Piece(models.Model):
    """One item a member sells from a shelf by its QR code.

    Its artists are ``created_by`` and every ``co_artists`` member; each of them may edit, hide and
    relist it. The creator is not a co-artist row, so no edit can take them off. Photos are added
    once, when the piece is made, and are fixed from then on. Hide takes it off sale and Relist puts
    it back; Delete removes it and its photos for good.
    """

    class Status(models.TextChoices):
        LISTED = "listed", "Listed"
        HIDDEN = "hidden", "Hidden"
        SOLD = "sold", "Sold"

    uuid = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        help_text="The piece's permanent random id, the address its QR label will carry.",
    )
    created_by = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="pieces_created",
        help_text="The member who listed the piece. Always one of its artists.",
    )
    co_artists = models.ManyToManyField(
        "membership.Member",
        blank=True,
        related_name="pieces_co_created",
        help_text="Other members who made the piece. They may edit, hide and relist it too.",
    )
    title = models.CharField(max_length=120, help_text="What the piece is called on its label and page.")
    description = models.TextField(max_length=500, help_text="A short description of the piece.")
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(MIN_PRICE, message="The price must be at least $1.")],
        help_text="What one costs, in dollars. At least $1.",
    )
    quantity = models.PositiveIntegerField(default=1, help_text="How many are left on the shelf. 0 is sold out.")
    thank_you_line = models.CharField(
        max_length=200, blank=True, default="", help_text="An optional note thanking the person who buys it."
    )
    is_hidden = models.BooleanField(
        default=False, help_text="Hidden pieces are off sale until an artist relists them. An admin may hide any piece."
    )
    created_at = models.DateTimeField(auto_now_add=True, help_text="When the piece was listed.")
    updated_at = models.DateTimeField(auto_now=True, help_text="When the piece last changed.")

    objects = PieceQuerySet.as_manager()

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.CheckConstraint(condition=Q(price__gte=MIN_PRICE), name="sell_piece_price_min"),
        ]

    def __str__(self) -> str:
        return f"{self.title} by {self.created_by}"

    @property
    def status(self) -> Piece.Status:
        """Hidden first, because an artist hid it on purpose; then Sold at quantity 0; else Listed."""
        if self.is_hidden:
            return self.Status.HIDDEN
        if self.quantity == 0:
            return self.Status.SOLD
        return self.Status.LISTED

    @property
    def cover(self) -> PiecePhoto | None:
        """The first photo. Reads ``photos`` through any prefetch, so a list costs no query per piece."""
        photos = list(self.photos.all())
        return photos[0] if photos else None

    def hide(self) -> None:
        """Take the piece off sale until an artist relists it."""
        self.is_hidden = True
        self.save(update_fields=["is_hidden", "updated_at"])

    def relist(self) -> None:
        """Put a hidden piece back on sale."""
        self.is_hidden = False
        self.save(update_fields=["is_hidden", "updated_at"])

    @staticmethod
    def check_photo_files(files: Sequence[UploadedFile]) -> None:
        """Refuse a New Piece photo set that cannot be stored, whole, before anything is saved.

        Raises:
            ValidationError: No photo, more than :data:`MAX_PHOTOS`, or a file over the byte cap
                or not an image.
        """
        if not files:
            raise ValidationError("Add at least one photo.")
        if len(files) > MAX_PHOTOS:
            raise ValidationError(f"A piece can have at most {MAX_PHOTOS} photos.")
        for file in files:
            refusal = image_upload_refusal(file)
            if refusal is not None:
                raise ValidationError(refusal)

    @classmethod
    def list_new(
        cls, *, created_by: Member, co_artists: Sequence[Member], photos: Sequence[UploadedFile], **fields: Any
    ) -> Piece:
        """List a new piece with its photos in the order given (the first is the cover).

        Raises:
            ValidationError: As :meth:`check_photo_files`; nothing is saved.
        """
        cls.check_photo_files(photos)
        with transaction.atomic():
            piece = cls.objects.create(created_by=created_by, **fields)
            piece.co_artists.set([member for member in co_artists if member.pk != created_by.pk])
            for position, file in enumerate(photos):
                PiecePhoto.objects.create(piece=piece, image=file, sort_order=position)
        return piece


class PiecePhoto(models.Model):
    """One photo of a piece, fixed once the piece is listed. The lowest ``sort_order`` is the cover."""

    piece = models.ForeignKey(
        Piece, on_delete=models.CASCADE, related_name="photos", help_text="The piece this photo shows."
    )
    image = models.ImageField(
        upload_to="sell/pieces/", validators=[validate_image_size], help_text="A photo of the piece."
    )
    sort_order = models.PositiveIntegerField(default=0, help_text="Ascending; 0 is the cover.")

    class Meta:
        ordering = ["sort_order", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["piece", "sort_order"], name="sell_photo_piece_order_uniq"),
        ]

    def __str__(self) -> str:
        return f"Photo {self.sort_order + 1} of {self.piece.title}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize a fresh upload (HEIC from a phone becomes JPEG, the long edge capped) before storing it."""
        from django.conf import settings

        normalize_field_if_uploaded(self, "image", settings.IMAGE_MAX_LONG_EDGE_GALLERY)
        super().save(*args, **kwargs)
