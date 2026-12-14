"""New Piece and Edit on Sell Your Work (#1484)."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from membership.models import Member
from sell.models import MIN_PRICE, MIN_PRICE_MESSAGE, Piece

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile
    from django.http import QueryDict

#: The name gallery_manager's create mode posts its photos under.
PHOTOS_FIELD = "gallery_images"

#: Inputs sized to what they hold (FRONTEND rule 28): a price or a count, and a line of text.
_NARROW = "pl-sell-input--narrow"
_TEXT = "pl-sell-input--text"

#: Each artist's share is posted as ``share_<member pk>``.
SHARE_PREFIX = "share_"

#: Why a co-artist's post that changes the artists or their shares is refused.
ONLY_THE_CREATOR = "Only the member who listed this piece can change its artists and their shares."


class CoArtistsField(forms.ModelMultipleChoiceField):
    """Members picked by the name other members see."""

    def label_from_instance(self, obj: Member) -> str:  # type: ignore[override]
        return obj.display_name


class PieceForm(forms.ModelForm):
    """Every field of a piece. Photos are read on New Piece, and on Edit of a draft (#1679), where a
    fresh set replaces the old one and none posted keeps it; once a piece is posted they are fixed.

    ``artist`` is the signed in member. On New Piece they become the creator; on Edit the creator
    stays whoever listed it, and is never offered as a co-artist, so no edit can remove them.

    Co-artists are offered from :meth:`MemberQuerySet.piece_sellers` (admins and active Sell Your Work
    holders, #1557) plus anyone already an artist on the piece, so an edit still saves after a co-artist
    loses the permission; a posted pk outside that list fails validation.

    Each artist's share is posted as ``share_<member pk>``. Only the creator changes the co-artists and
    the shares: for anyone else the field is gone and a post that changes either is refused. With no
    shares posted, :meth:`Piece.set_artists` keeps them or splits evenly.

    Price is the artist's price, what the piece sells for before the card fee (#1586), not a model
    field: saving sets the shelf price from it (:meth:`Piece.set_artist_price`), and an unchanged price
    keeps the shelf price and skips the $1 minimum, so a piece listed before #1586 still saves.
    """

    co_artists = CoArtistsField(
        queryset=Member.objects.none(),
        required=False,
        label="Co-artists",
        help_text="Other members who made this piece with you. They can edit, hide, relist and delete it too.",
    )
    price = forms.DecimalField(
        label="Your price ($)",
        max_digits=7,
        decimal_places=2,
        help_text="What it sells for before card fees. The lowest price is $1.",
        widget=forms.NumberInput(attrs={"step": "0.01", "min": str(MIN_PRICE), "class": _NARROW}),
    )

    class Meta:
        model = Piece
        fields = ["title", "description", "quantity", "thank_you_line"]
        labels = {"thank_you_line": "Thank-you line"}
        help_texts = {
            "title": "What the piece is called.",
            "description": "A sentence or two: what it is, what it's made of.",
            "quantity": "How many you're putting on the shelf. Set it to 0 when they're all gone.",
            "thank_you_line": "Optional. A note for the person who buys it.",
        }
        widgets = {
            "title": forms.TextInput(attrs={"class": _TEXT}),
            "description": forms.Textarea(attrs={"rows": 3}),
            "quantity": forms.NumberInput(attrs={"min": "0", "class": _NARROW}),
            "thank_you_line": forms.TextInput(attrs={"class": _TEXT}),
        }

    def __init__(self, *args: Any, artist: Member, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.artist = artist
        self.creator = self.instance.created_by if self.instance.pk else artist
        #: Only the creator changes who the artists are and their shares (New Piece is always theirs).
        self.can_change_artists = self.creator.pk == artist.pk
        self.saved_shares = (
            {row.member_id: row.share_percent for row in self.instance.artist_shares.all()} if self.instance.pk else {}
        )
        if not self.can_change_artists:
            del self.fields["co_artists"]
        else:
            self.fields["co_artists"].queryset = (  # type: ignore[attr-defined]
                Member.objects.filter(
                    Q(pk__in=Member.objects.piece_sellers().values("pk")) | Q(pk__in=list(self.saved_shares))
                )
                .exclude(pk=self.creator.pk)
                .order_by("preferred_name", "full_legal_name")
            )
            if self.instance.pk:
                self.fields["co_artists"].initial = [pk for pk in self.saved_shares if pk != self.creator.pk]
        if self.instance.pk:
            self.fields["price"].initial = Decimal(self.instance.artist_price_cents).scaleb(-2)
            if self.instance.artist_price_cents < MIN_PRICE * 100:
                # A piece listed under $1 before #1586 keeps its price, so the browser must not refuse it.
                del self.fields["price"].widget.attrs["min"]
        self.photos: list[UploadedFile] = []
        #: New Piece and a draft's Edit take photos; a posted piece's are fixed, so an upload is never read.
        self.takes_photos = not self.instance.pk or self.instance.is_draft
        if self.takes_photos and self.files:
            self.photos = list(self.files.getlist(PHOTOS_FIELD))
        self.shares: list[int] | None = None

    def _posted_co_artists(self) -> list[int]:
        """The member pks posted as co-artists, anything that is not a number dropped."""
        values = cast("QueryDict", self.data).getlist("co_artists")
        return [int(value) for value in values if str(value).isdigit()]

    def _posted_shares(self) -> dict[int, str]:
        """The raw ``share_<member pk>`` values posted, by member pk."""
        posted: dict[int, str] = {}
        for key in self.data:
            name, _, pk = key.partition(SHARE_PREFIX)
            if not name and pk.isdigit():
                posted[int(pk)] = self.data[key]
        return posted

    def clean(self) -> dict[str, Any]:
        super().clean()
        if not self.instance.pk or self.photos:
            try:
                Piece.check_photo_files(self.photos)
            except ValidationError as exc:
                self.add_error(None, exc.messages[0])
        posted = self._posted_shares()
        if not self.can_change_artists:
            changed_artists = "co_artists" in self.data and set(self._posted_co_artists()) != (
                set(self.saved_shares) - {self.creator.pk}
            )
            changed_shares = any(str(self.saved_shares.get(pk)) != value.strip() for pk, value in posted.items())
            if changed_artists or changed_shares:
                self.add_error(None, ONLY_THE_CREATOR)
            return self.cleaned_data
        if "co_artists" in self.cleaned_data and posted:
            self._clean_shares(posted)
        return self.cleaned_data

    def _clean_shares(self, posted: dict[int, str]) -> None:
        """Read one whole percent per artist, the creator first, and hold them to a total of 100."""
        members = [self.creator, *self.cleaned_data["co_artists"]]
        try:
            shares = [int(posted[member.pk]) for member in members]
        except (KeyError, ValueError):
            self.add_error("co_artists", "Give every artist a share in whole percent.")
            return
        try:
            Piece.check_shares(shares)
        except ValidationError as exc:
            self.add_error("co_artists", exc.messages[0])
            return
        self.shares = shares

    def share_rows(self) -> list[dict[str, Any]]:
        """One row per artist for the page, the creator first: ``pk``, ``name`` and ``share``.

        Bound to a post, the rows are what was posted, so a refused total shows as typed; otherwise the
        saved shares, or the creator alone at 100 on New Piece.
        """
        if self.is_bound and self.can_change_artists:
            picked = self.fields["co_artists"].queryset.filter(  # type: ignore[attr-defined]
                pk__in=self._posted_co_artists()
            )
            members = [self.creator, *picked]
            posted = self._posted_shares()
            fallback = Piece.even_split(len(members))
            return [
                {"pk": m.pk, "name": m.display_name, "share": posted.get(m.pk, fallback[i])}
                for i, m in enumerate(members)
            ]
        if self.instance.pk:
            return [
                {"pk": row.member_id, "name": row.member.display_name, "share": row.share_percent}
                for row in self.instance.artist_shares.select_related("member")
            ]
        return [{"pk": self.creator.pk, "name": self.creator.display_name, "share": 100}]

    def clean_price(self) -> Decimal:
        """The artist's price, $1 or more unless it is the price the piece already has (#1586)."""
        price: Decimal = self.cleaned_data["price"]
        unchanged = self.instance.pk and int(price * 100) == self.instance.artist_price_cents
        if price < MIN_PRICE and not unchanged:
            raise ValidationError(MIN_PRICE_MESSAGE)
        return price

    def _shares_by_artist(self) -> dict[int, int]:
        """Each artist's whole percent as the page stands, by member pk, the creator first; a share typed as
        something other than a whole number reads 0."""
        return {row["pk"]: int(share) if (share := str(row["share"])).isdigit() else 0 for row in self.share_rows()}

    def take_home(self) -> dict[str, Any]:
        """What the line under Price needs (#1586): the viewer and the creator, each artist's share as it
        stands, the Billing Settings Past Lives percent and the card rate in tenths of a percent.

        The page reads the live price and share inputs over these and works out the shelf price and
        the viewer's share with the same whole cent rules as ``sell.sales.shelf_price_cents`` and
        ``sell.models.split_net``, so it shows what the sale pays at today's Past Lives percent.
        """
        from sell.sales import STRIPE_CARD_FIXED_CENTS, STRIPE_CARD_PERCENT, past_lives_percent

        return {
            "member": self.artist.pk,
            "creator": self.creator.pk,
            "shares": self._shares_by_artist(),
            "fee_permille": int(STRIPE_CARD_PERCENT * 10),
            "fee_fixed_cents": STRIPE_CARD_FIXED_CENTS,
            "pl_percent": past_lives_percent(),
        }

    def save(self, commit: bool = True) -> Piece:
        """Save the fields and the shelf price, then the artists and shares when the creator is the one saving,
        then a draft's fresh photos when some were posted."""
        self.instance.set_artist_price(self.cleaned_data["price"])
        with transaction.atomic():
            piece = super().save(commit=commit)
            if self.can_change_artists:
                piece.set_artists(list(self.cleaned_data["co_artists"]), self.shares)
            if self.photos:
                piece.replace_photos(self.photos)
        return piece

    def list_new(self, *, draft: bool = False) -> Piece:
        """List the new piece with its artists' shares and the photos that were posted, the first as the cover;
        ``draft`` saves it hidden as a draft instead (#1679)."""
        from sell.sales import shelf_price_cents

        data = self.cleaned_data
        shelf = Decimal(shelf_price_cents(int(data["price"] * 100))) / 100
        return Piece.list_new(
            created_by=self.artist,
            co_artists=list(data["co_artists"]),
            shares=self.shares,
            photos=self.photos,
            draft=draft,
            title=data["title"],
            description=data["description"],
            price=shelf,
            quantity=data["quantity"],
            thank_you_line=data["thank_you_line"],
        )


class ShopForm(forms.Form):
    """The shop setting on Sell Your Work (#1609): Listed, Unlisted or Off."""

    shop_visibility = forms.ChoiceField(
        label="Your shop",
        choices=Member.ShopVisibility.choices,
        widget=forms.RadioSelect,
        help_text="Your shop page lists every piece of yours for sale. Each one opens its own page to buy it.",
    )

    #: One line under each choice.
    choice_hints = {
        Member.ShopVisibility.LISTED.value: "Your own shop page, and your pieces on the Past Lives shop.",
        Member.ShopVisibility.UNLISTED.value: "Your own shop page for anyone with its link. Not on the Past Lives shop.",
        Member.ShopVisibility.OFF.value: "No shop page. Your pieces sell by their QR labels only.",
    }


class CodeBuyerForm(forms.Form):
    """Who is buying, asked on the piece page when a gift code pays it all and no Stripe page asks (#1490 part 8).

    Both required (Felix, 2026-12-13): the name goes on the sale as Stripe's would, the email gets the receipt.
    """

    buyer_name = forms.CharField(
        label="Your name",
        max_length=255,
        widget=forms.TextInput(attrs={"autocomplete": "name", "class": _TEXT}),
        error_messages={"required": "Enter your name."},
    )
    buyer_email = forms.EmailField(
        label="Email for your receipt",
        widget=forms.EmailInput(attrs={"autocomplete": "email", "class": _TEXT}),
        error_messages={"required": "Enter the email your receipt goes to."},
    )
