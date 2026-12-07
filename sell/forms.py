"""New Piece and Edit on Sell Your Work (#1484)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q

from membership.models import Member
from sell.models import MIN_PRICE, Piece

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile

#: The name gallery_manager's create mode posts its photos under.
PHOTOS_FIELD = "gallery_images"

#: Inputs sized to what they hold (FRONTEND rule 28): a price or a count, and a line of text.
_NARROW = "pl-sell-input--narrow"
_TEXT = "pl-sell-input--text"


class CoArtistsField(forms.ModelMultipleChoiceField):
    """Members picked by the name other members see."""

    def label_from_instance(self, obj: Member) -> str:  # type: ignore[override]
        return obj.display_name


class PieceForm(forms.ModelForm):
    """Every field of a piece. Photos are read on New Piece only: once listed they are fixed.

    ``artist`` is the signed in member. On New Piece they become the creator; on Edit the creator
    stays whoever listed it, and is never offered as a co-artist, so no edit can remove them.
    """

    co_artists = CoArtistsField(
        queryset=Member.objects.none(),
        required=False,
        label="Co-artists",
        help_text="Other members who made this piece with you. They can edit, hide and relist it too.",
    )

    class Meta:
        model = Piece
        fields = ["title", "description", "price", "quantity", "co_artists", "thank_you_line"]
        labels = {"price": "Price ($)", "thank_you_line": "Thank-you line"}
        help_texts = {
            "title": "What the piece is called.",
            "description": "A sentence or two about it: what it is, what it's made of.",
            "price": "At least $1.",
            "quantity": "How many you're putting on the shelf. Set it to 0 when they're all gone.",
            "thank_you_line": "Optional. A note for the person who buys it.",
        }
        widgets = {
            "title": forms.TextInput(attrs={"class": _TEXT}),
            "description": forms.Textarea(attrs={"rows": 3}),
            "price": forms.NumberInput(attrs={"step": "0.01", "min": str(MIN_PRICE), "class": _NARROW}),
            "quantity": forms.NumberInput(attrs={"min": "0", "class": _NARROW}),
            "thank_you_line": forms.TextInput(attrs={"class": _TEXT}),
        }

    def __init__(self, *args: Any, artist: Member, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.artist = artist
        creator_pk = self.instance.created_by_id if self.instance.pk else artist.pk
        current = list(self.instance.co_artists.values_list("pk", flat=True)) if self.instance.pk else []
        self.fields["co_artists"].queryset = (  # type: ignore[attr-defined]
            Member.objects.filter(Q(status=Member.Status.ACTIVE) | Q(pk__in=current))
            .exclude(pk=creator_pk)
            .order_by("preferred_name", "full_legal_name")
        )
        self.photos: list[UploadedFile] = []
        if not self.instance.pk and self.files:
            self.photos = list(self.files.getlist(PHOTOS_FIELD))

    def clean(self) -> dict[str, Any]:
        super().clean()
        if not self.instance.pk:
            try:
                Piece.check_photo_files(self.photos)
            except ValidationError as exc:
                self.add_error(None, exc.messages[0])
        return self.cleaned_data

    def list_new(self) -> Piece:
        """List the new piece with the photos that were posted, the first as the cover."""
        data = self.cleaned_data
        return Piece.list_new(
            created_by=self.artist,
            co_artists=list(data["co_artists"]),
            photos=self.photos,
            title=data["title"],
            description=data["description"],
            price=data["price"],
            quantity=data["quantity"],
            thank_you_line=data["thank_you_line"],
        )
