"""Pieces members sell from a shelf by their QR code (#1484, part 1: the listing alone, no money)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from core.images import image_upload_refusal, normalize_field_if_uploaded
from core.tasks import enqueue_on_commit
from core.validators import validate_image_size
from sell.notices import notify_sold

if TYPE_CHECKING:
    from django.core.files.uploadedfile import UploadedFile

    from core.models import ActivityLine, SiteActivity
    from membership.models import Member

#: The lowest price an artist may ask (#1586: before the card fee), so the lowest shelf price too.
MIN_PRICE = Decimal("1.00")

#: What New Piece and Edit say when the price is under :data:`MIN_PRICE`.
MIN_PRICE_MESSAGE = "The lowest price is $1."

#: The most photos one piece may carry, the gallery cap the class and event galleries use.
MAX_PHOTOS = 10

#: The bounds of one artist's share of a piece, in whole percent of the artists' portion of a sale.
MIN_SHARE = 1
MAX_SHARE = 100


class PieceQuerySet(models.QuerySet["Piece"]):
    def for_artist(self, member: Member) -> PieceQuerySet:
        """The pieces ``member`` is an artist on: the ones they made and the ones they were added to."""
        return self.filter(Q(created_by=member) | Q(artist_shares__member=member)).distinct()

    def on_public_page(self, token: str) -> Piece | None:
        """The piece a label's address ``/p/<token>/`` names, hidden or not, ready for its public page (#1484, part 3).

        ``None`` when a Shopper must see the wrong-piece help instead: ``token`` is not a uuid, no
        piece has it, or the piece is a draft (#1679), which was never on sale. A hidden piece is
        returned so its page can say it is no longer for sale (#1585).
        Its photos and its artists come in two more queries.
        """
        found = self._by_token(token)
        return None if found is None else found.filter(is_draft=False).prefetch_related("photos").first()

    def on_return_page(self, token: str) -> Piece | None:
        """The piece a Checkout return ``/p/<token>/bought/`` names, hidden or not: a Shopper who paid is
        told how it went even if an artist hid it meanwhile. ``None`` for a malformed or unknown id."""
        found = self._by_token(token)
        return None if found is None else found.first()

    def _by_token(self, token: str) -> PieceQuerySet | None:
        """The piece whose uuid is ``token``, with its artists, as a queryset; ``None`` when it is no uuid."""
        try:
            key = uuid.UUID(token)
        except ValueError:
            return None
        return self.filter(uuid=key).prefetch_related("artist_shares__member")

    def for_sale(self) -> PieceQuerySet:
        """Pieces a Shopper may buy now: not hidden, not a draft (#1679) and a copy left (#1609). The switch is the
        page's to check. A draft is always hidden too, but an admin may untick Hidden on one in the admin."""
        return self.filter(is_hidden=False, is_draft=False, quantity__gt=0)

    def in_shop_of(self, member: Member) -> PieceQuerySet:
        """``member``'s shop page (#1609): their pieces for sale, a co-artist's included, newest first,
        with their photos in one more query."""
        return self.for_sale().filter(artist_shares__member=member).distinct().prefetch_related("photos")

    def in_past_lives_shop(self) -> PieceQuerySet:
        """The Past Lives shop page (#1609): every piece for sale with an artist whose shop is Listed and
        whose account is not deleted, newest first, with its photos and artists in two more queries."""
        from membership.models import Member

        listed = Q(
            artist_shares__member__shop_visibility=Member.ShopVisibility.LISTED,
            artist_shares__member__deleted_at__isnull=True,
        )
        return self.for_sale().filter(listed).distinct().prefetch_related("photos", "artist_shares__member")

    def labels_for(self, member: Member, *, is_admin: bool) -> PieceQuerySet:
        """The pieces whose Print Label ``member`` may open: their own, or any piece for an admin."""
        return self.all() if is_admin else self.for_artist(member)


class Piece(models.Model):
    """One item a member sells from a shelf by its QR code.

    Its artists are its :class:`PieceArtist` rows, the creator's always added first, each with a
    whole percent share of the artists' portion of a sale; the shares total 100. Every artist may edit,
    hide, relist and delete it; only the creator changes who the artists are and their shares, so no
    co-artist can raise their own share or take the creator off. Photos are added
    when the piece is made and are fixed once it is posted; a draft may replace them as a set
    (:meth:`replace_photos`). A draft (#1679) is hidden too and was never on sale; Post puts it on
    sale. Hide takes a piece off sale and Relist puts it back; Delete removes it and its photos for good.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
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
    artists = models.ManyToManyField(
        "membership.Member",
        through="PieceArtist",
        related_name="pieces",
        help_text="Every member who made the piece, the creator included, each with a share of the artists' money.",
    )
    title = models.CharField(max_length=120, help_text="What the piece is called on its label and page.")
    description = models.TextField(max_length=500, help_text="A short description of the piece.")
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(MIN_PRICE, message=MIN_PRICE_MESSAGE)],
        help_text=(
            "The shelf price a Shopper pays, in dollars: the artist's price raised to cover the card fee "
            "(sell.sales.shelf_price_cents). The lowest is $1."
        ),
    )
    quantity = models.PositiveIntegerField(default=1, help_text="How many are left on the shelf. 0 is sold out.")
    thank_you_line = models.CharField(
        max_length=200, blank=True, default="", help_text="An optional note thanking the person who buys it."
    )
    is_hidden = models.BooleanField(
        default=False, help_text="Hidden pieces are off sale until an artist relists them. An admin may hide any piece."
    )
    is_draft = models.BooleanField(
        default=False,
        help_text=(
            "A draft was saved with Save Draft and never posted (#1679). It is hidden too, so it is off sale, "
            "and its photos can still be replaced. Post or Relist clears it."
        ),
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
        """Draft first, as it was never posted; then Hidden, because an artist hid it on purpose; then Sold at
        quantity 0; else Listed."""
        if self.is_draft:
            return self.Status.DRAFT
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

    @property
    def public_url(self) -> str:
        """The address its QR label carries, on the public host the class QR uses: ``/p/<uuid>/``.

        Printed labels live for years, so this never changes once printed; a host move goes
        through ``PUBLIC_REDIRECT_HOSTS``. Built from the path alone: the page is part 3's.
        """
        from core.urls_util import book_absolute_url

        return book_absolute_url(f"/p/{self.uuid}/")

    @property
    def price_cents(self) -> int:
        """The shelf price in whole cents, what a Shopper's card is held for."""
        return int(self.price * 100)

    @property
    def artist_price_cents(self) -> int:
        """What the piece sells for before the card fee (#1586): the price the artist entered."""
        from sell.sales import artist_price_cents

        return artist_price_cents(self.price_cents)

    def set_artist_price(self, artist_price: Decimal) -> None:
        """Set the shelf price from the artist's price, unsaved; an unchanged artist's price keeps the shelf
        price as it is, so a piece listed before #1586 keeps the price on its printed label."""
        from sell.sales import shelf_price_cents

        cents = int(artist_price * 100)
        if self.price is not None and cents == self.artist_price_cents:
            return
        self.price = Decimal(shelf_price_cents(cents)) / 100

    def open_for_checkout(self) -> bool:
        """Whether a Shopper may buy it now (#1484, part 4): the Piece sales switch is on, it is not
        hidden and a copy is left. **Yes, buy it** shows only then, and its Checkout refuses otherwise."""
        from billing.models import BillingSettings

        return not self.is_hidden and self.quantity > 0 and BillingSettings.piece_sales_on()

    def qr_svg(self) -> str:
        """Inline, CSS-scalable SVG QR of :attr:`public_url`."""
        from membership.qr import qr_svg

        return qr_svg(self.public_url)

    def qr_png_bytes(self) -> bytes:
        """PNG bytes of the same QR, for printing from another program."""
        from membership.qr import qr_png_bytes

        return qr_png_bytes(self.public_url)

    @property
    def label_print_url(self) -> str:
        """The label's print sheet on the public host, ``/p/<uuid>/label/`` (#1585).

        On the public host so the app shells hand it to the phone's own browser, which can print;
        their WebViews ignore ``window.print()``.
        """
        from core.urls_util import book_absolute_url

        return book_absolute_url(f"/p/{self.uuid}/label/")

    @property
    def artist_names(self) -> list[str]:
        """Every artist's name as signed out pages show it (``public_name``, never a legal name behind a
        preferred one), in :attr:`shares` order: a label is read by anyone at the shelf. Reads through any
        prefetch of ``artist_shares__member``."""
        return [row.member.public_name for row in self.shares]

    def hide(self) -> None:
        """Take the piece off sale until an artist relists it."""
        self.is_hidden = True
        self.save(update_fields=["is_hidden", "updated_at"])

    def relist(self) -> None:
        """Put a hidden piece back on sale, or post a draft: either way it is on sale and no longer a draft."""
        self.is_hidden = False
        self.is_draft = False
        self.save(update_fields=["is_hidden", "is_draft", "updated_at"])

    def replace_photos(self, photos: Sequence[UploadedFile]) -> None:
        """Replace a draft's photos with ``photos``, in the order given (the first is the cover).

        Raises:
            ValidationError: The piece is posted, whose photos are fixed, or as :meth:`check_photo_files`;
                nothing changes.
        """
        if not self.is_draft:
            raise ValidationError("Photos can't be changed after a piece is posted.")
        self.check_photo_files(photos)
        with transaction.atomic():
            self.photos.all().delete()
            for position, file in enumerate(photos):
                PiecePhoto.objects.create(piece=self, image=file, sort_order=position)

    def clean(self) -> None:
        """A saved piece's artists' shares total 100.

        Raises:
            ValidationError: As :meth:`check_shares`.
        """
        super().clean()
        if self.pk:
            shares = [row.share_percent for row in self.artist_shares.all()]
            if shares:
                self.check_shares(shares)

    @property
    def shares(self) -> list[PieceArtist]:
        """The artist rows with their members, largest share first so the primary artist leads (#1585);
        the creator first among equal shares, then the order they were added. Reads through any prefetch.

        Display order only: a sale copies its shares in the order they were added (:meth:`Sale.record`).
        """
        return sorted(
            self.artist_shares.all(),
            key=lambda row: (-row.share_percent, row.member_id != self.created_by_id, row.pk),
        )

    @property
    def public_artist_names(self) -> str:
        """Every artist's :attr:`Member.public_name`, in :attr:`shares` order, as one line ("A, B and C").

        For signed out pages, so never a legal name behind a preferred one. Reads through any prefetch.
        """
        from membership.models import join_names

        return join_names([row.member.public_name for row in self.shares])

    @staticmethod
    def even_split(count: int) -> list[int]:
        """``count`` whole percent shares totalling 100, the remainder to the first (the creator)."""
        base = 100 // count
        return [base + 100 - base * count] + [base] * (count - 1)

    @staticmethod
    def check_shares(shares: Sequence[int]) -> None:
        """Refuse shares that are not each 1 to 100 percent and together exactly 100.

        Raises:
            ValidationError: A share out of bounds, or a total other than 100.
        """
        if any(not MIN_SHARE <= share <= MAX_SHARE for share in shares):
            raise ValidationError(f"Each artist's share must be from {MIN_SHARE}% to {MAX_SHARE}%.")
        total = sum(shares)
        if total != 100:
            raise ValidationError(f"The artists' shares must add up to 100%. They add up to {total}%.")

    def set_artists(self, co_artists: Sequence[Member], shares: Sequence[int] | None = None) -> None:
        """Make the creator and ``co_artists`` the piece's artists, with ``shares`` in that order.

        With no shares, an unchanged set of artists keeps the shares it has, and a changed one is split
        evenly (:meth:`even_split`).

        Raises:
            ValidationError: As :meth:`check_shares`, or a share count that does not match the artists.
        """
        members = [self.created_by, *[member for member in co_artists if member.pk != self.created_by_id]]
        if shares is None:
            current = {row.member_id for row in self.artist_shares.all()}
            if current == {member.pk for member in members}:
                return
            shares = self.even_split(len(members))
        if len(shares) != len(members):
            raise ValidationError("Give every artist a share.")
        self.check_shares(shares)
        with transaction.atomic():
            self.artist_shares.exclude(member__in=members).delete()
            for member, share in zip(members, shares, strict=True):
                PieceArtist.objects.update_or_create(piece=self, member=member, defaults={"share_percent": share})

    @staticmethod
    def check_photo_files(files: Sequence[UploadedFile]) -> None:
        """Refuse a New Piece photo set that cannot be stored, whole, before anything is saved.

        Raises:
            ValidationError: No photo, more than :data:`MAX_PHOTOS`, or a file over the byte cap
                or not an image.
        """
        if not files:
            raise ValidationError("Add one or more photos.")
        if len(files) > MAX_PHOTOS:
            raise ValidationError(f"A piece can have at most {MAX_PHOTOS} photos.")
        for file in files:
            refusal = image_upload_refusal(file)
            if refusal is not None:
                raise ValidationError(refusal)

    @classmethod
    def list_new(
        cls,
        *,
        created_by: Member,
        co_artists: Sequence[Member],
        photos: Sequence[UploadedFile],
        shares: Sequence[int] | None = None,
        draft: bool = False,
        **fields: Any,
    ) -> Piece:
        """List a new piece with its artists and its photos in the order given (the first is the cover).

        ``shares`` follow the creator then ``co_artists``; without them the split is even. ``draft``
        saves it as a hidden draft instead of putting it on sale (#1679).

        Raises:
            ValidationError: As :meth:`check_photo_files` or :meth:`set_artists`; nothing is saved.
        """
        cls.check_photo_files(photos)
        with transaction.atomic():
            piece = cls.objects.create(created_by=created_by, is_draft=draft, is_hidden=draft, **fields)
            piece.set_artists(co_artists, shares)
            for position, file in enumerate(photos):
                PiecePhoto.objects.create(piece=piece, image=file, sort_order=position)
        return piece


class PieceArtist(models.Model):
    """One artist on a piece and their share of the artists' portion of a sale, in whole percent.

    What Past Lives or a guild takes from a sale is not modelled here; a share splits only what is
    left for the artists. The rows of one piece total 100 (:meth:`Piece.check_shares`).
    """

    piece = models.ForeignKey(
        Piece, on_delete=models.CASCADE, related_name="artist_shares", help_text="The piece this artist made."
    )
    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="piece_shares",
        help_text="The member who made it, or helped make it.",
    )
    share_percent = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(MIN_SHARE), MaxValueValidator(MAX_SHARE)],
        help_text="This artist's share of the artists' money from a sale, 1 to 100. A piece's shares total 100.",
    )

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["piece", "member"], name="sell_artist_piece_member_uniq"),
            models.CheckConstraint(
                condition=Q(share_percent__gte=MIN_SHARE) & Q(share_percent__lte=MAX_SHARE),
                name="sell_artist_share_1_to_100",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.member} {self.share_percent}% of {self.piece.title}"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Save, then give the artist a shop address if they have none (#1609)."""
        super().save(*args, **kwargs)
        self.member.ensure_artist_slug()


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


#: The Past Lives percent of a sale's net a sale made before part 6 shipped carries, and what the
#: database fills in for a sale the previous release records during the deploy (#1484, part 6).
DEFAULT_PAST_LIVES_PERCENT = 20

_HUNDRED = Decimal("100")


def split_net(net_cents: int, past_lives_percent: int, shares: Sequence[int]) -> tuple[int, list[int]]:
    """Split a sale's net (price less the card fee) between Past Lives and the artists, in whole cents.

    Past Lives takes ``past_lives_percent`` (whole percent) of ``net_cents``, rounded half up; the artists get the
    rest, split by ``shares`` (whole percents totalling 100, first listed first). Every artist but
    the first gets their percent rounded down, and the first takes what is left, so the odd cents
    go to the first listed artist and the artists' parts plus Past Lives' always equal the net.

    Returns:
        (Past Lives' cents, each artist's cents in ``shares`` order).

    Raises:
        ValueError: ``shares`` do not total 100, or the net is negative.
    """
    if sum(shares) != 100:
        raise ValueError(f"A sale's artist shares must total 100, got {sum(shares)}.")
    if net_cents < 0:
        raise ValueError(f"A sale's net cannot be negative, got {net_cents} cents.")
    past_lives = int((Decimal(net_cents) * past_lives_percent / _HUNDRED).quantize(Decimal("1"), ROUND_HALF_UP))
    artists_total = net_cents - past_lives
    rest = [artists_total * share // 100 for share in shares[1:]]
    return past_lives, [artists_total - sum(rest), *rest]


@dataclass(frozen=True)
class SaleSplit:
    """Where one sale's money goes (#1484, part 6), split with the fixed card fee (#1586).

    ``artists`` holds ``(SaleArtist, cents)`` in the order the artists are listed. The artists'
    cents plus ``past_lives_cents`` equal ``net_cents``, the price less ``fee_cents``.
    """

    price_cents: int
    fee_cents: int
    net_cents: int
    past_lives_cents: int
    artists: list[tuple[SaleArtist, int]]


class SaleQuerySet(models.QuerySet["Sale"]):
    def with_fee(self) -> SaleQuerySet:
        """Each sale annotated ``stripe_fee_cents``: the fee Stripe really charged on its card payment, or None
        until the fee sync has read it. Only Reconciliation reads it, for what Past Lives covers (#1586)."""
        from billing.models import StripeFeeRecord

        fee = StripeFeeRecord.objects.filter(
            stripe_payment_intent_id=OuterRef("stripe_payment_intent_id"), fee_cents__isnull=False
        ).values("fee_cents")[:1]
        return self.annotate(stripe_fee_cents=Subquery(fee))


class Sale(models.Model):
    """One copy of a piece a Shopper paid for (#1484, part 4).

    Made only once Stripe charged the card hold, under the piece's row lock, so a hold that was
    released (the last copy went to someone else) leaves no row. What the later parts need is
    frozen here: the amount charged, the PaymentIntent, the Past Lives percent (part 6) and each
    artist's share at the moment of the sale (:class:`SaleArtist`), so editing the piece or the
    Billing Settings afterwards never moves money already taken.

    The money is split at the sale (:meth:`split`) with the fixed card fee, 2.9% plus 30 cents (#1586):
    Past Lives takes its percent of the price less that fee, the artists the rest, so an artist's share is
    known to the cent before Stripe reports its fee. When Stripe takes more, Past Lives' cut covers it.
    Each artist's part is a ``billing.Payout`` (``Payout.sale``), made by the payouts run 48 hours after
    the sale.
    """

    piece = models.ForeignKey(
        Piece,
        on_delete=models.PROTECT,
        related_name="sales",
        help_text="The piece sold. A piece with a sale cannot be deleted; hide it instead.",
    )
    price = models.DecimalField(
        max_digits=8,
        decimal_places=2,
        help_text=(
            "What the Shopper paid, in dollars, frozen at the sale: the card's part plus any gift code's (#1490 part 8)."
        ),
    )
    credit_cents = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text=(
            "The part of the price a gift code paid, in cents (#1490 part 8); the card paid the rest. "
            "0 for a card only sale."
        ),
    )
    stripe_payment_intent_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "The Stripe PaymentIntent charged. One sale per PaymentIntent. Blank when a gift code paid it all "
            "and no card was charged (#1490 part 8)."
        ),
    )
    stripe_session_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text=(
            "The Stripe Checkout Session the Shopper paid through, or for a sale a gift code paid in full "
            "(#1490 part 8) ``code-`` and the page's one time press token, so a double tap sells once."
        ),
    )
    sold_at = models.DateTimeField(default=timezone.now, help_text="When the card was charged.")
    past_lives_percent = models.PositiveSmallIntegerField(
        default=DEFAULT_PAST_LIVES_PERCENT,
        db_default=DEFAULT_PAST_LIVES_PERCENT,
        validators=[MaxValueValidator(100)],
        help_text=(
            "The whole percent of the sale's net (the price less the card fee) Past Lives keeps, copied from Billing "
            "Settings when it sold. The artists split the rest."
        ),
    )
    buyer_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="The name the Shopper gave Stripe Checkout, or blank when Stripe had none.",
    )
    buyer_email = models.EmailField(
        blank=True,
        default="",
        help_text="The email the Shopper gave Stripe Checkout, where their receipt is sent. Blank sends none.",
    )
    refunded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the card's part was refunded in full (#1744), and its piece went back to Draft with the copy "
            "returned. Blank while any of it stands. Stamped once, so a later refund never restocks twice."
        ),
    )

    objects = SaleQuerySet.as_manager()

    class Meta:
        ordering = ["-sold_at", "-pk"]
        constraints = [
            # A covered sale has no PaymentIntent, so the one sale per PaymentIntent rule holds only when one is set.
            models.UniqueConstraint(
                fields=["stripe_payment_intent_id"],
                condition=~Q(stripe_payment_intent_id=""),
                name="sale_payment_intent_once",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.piece.title} sold for ${self.price}"

    @property
    def price_cents(self) -> int:
        """What the Shopper paid, in cents: card and gift code together."""
        return int(self.price * 100)

    @property
    def card_cents(self) -> int:
        """What the Shopper's card paid, in cents: the price less a gift code's part (#1490 part 8)."""
        return self.price_cents - self.credit_cents

    @property
    def price_display(self) -> str:
        """The price as a line names it: "$28.00"."""
        return f"${self.price:,.2f}"

    @property
    def artist_names(self) -> str:
        """The sale's artists by preferred name (:attr:`Member.activity_log_name`), first listed first: "Wren and Ada".

        Reads ``artist_shares`` with their members, so prefetch both for many sales.
        """
        from membership.models import join_names

        return join_names([row.member.activity_log_name for row in self.artist_shares.all()])

    @property
    def buyer_label(self) -> str:
        """Who bought it, by the name Stripe Checkout collected, else "A shopper"."""
        return self.buyer_name.strip() or "A shopper"

    @property
    def buyer_first_name(self) -> str:
        """The first word of :attr:`buyer_label`, so the Discord activity log never carries a legal name (#1330)."""
        return self.buyer_label.split()[0] if self.buyer_name.strip() else self.buyer_label

    def _sold_line(self, buyer: str) -> ActivityLine:
        from core.models import ActivityLine

        return ActivityLine(
            headline=f"{buyer} bought {self.piece.title} from {self.artist_names}",
            actor_unnamed=True,
        )

    def describe_activity(self, activity: SiteActivity) -> ActivityLine:
        """The Activity Feed's line (#1584): "Sam Rivera bought Moss Wall from Wren and Ada". Never the price (#1892)."""
        return self._sold_line(self.buyer_label)

    def describe_activity_log(self, activity: SiteActivity) -> ActivityLine:
        """:meth:`describe_activity` for the Discord activity log: the buyer by first name only (#1330)."""
        return self._sold_line(self.buyer_first_name)

    @property
    def activity_url(self) -> str:
        """The admin Payments tab narrowed to piece sales on this sale's day, where its row is."""
        from django.urls import reverse

        day = timezone.localtime(self.sold_at).date().isoformat()
        return f"{reverse('billing_admin_dashboard')}?tab=payments&source=piece&start={day}&end={day}"

    @property
    def stripe_payment_id(self) -> str:
        """The PaymentIntent, under the name ``billing.payouts`` reads every share source's by."""
        return self.stripe_payment_intent_id

    @property
    def refunded_cents(self) -> int:
        """What refunds sent back so far (#1744): the succeeded ``billing.PaymentRefund`` rows. Reads ``refunds``
        through any prefetch."""
        from billing.models import PaymentRefund

        return sum(row.amount_cents for row in self.refunds.all() if row.status == PaymentRefund.Status.SUCCEEDED)

    @property
    def refund_payment_intent_id(self) -> str:
        """The PaymentIntent a refund goes to (``billing.refunds.RefundableSource``)."""
        return self.stripe_payment_intent_id

    @property
    def refundable_cents(self) -> int:
        """What a refund can still send back: the card's part less what refunds already did. A gift code's part
        never goes back to a card."""
        return self.card_cents - self.refunded_cents

    @property
    def refund_state(self) -> str:
        """``"none" | "partial" | "full" | "failed"``: the Payments tab's badge vocabulary (#1771), as every
        refundable source has it. ``"full"`` is the card's part all sent back, as ``refunded_at`` records it.
        ``"failed"``: the latest refund attempt failed and nothing has since covered it. Reads ``refunds``
        through any prefetch."""
        from billing.models import PaymentRefund

        refunds = list(self.refunds.all())  # newest first per PaymentRefund.Meta.ordering
        if refunds and refunds[0].status == PaymentRefund.Status.FAILED and self.refundable_cents > 0:
            return "failed"
        if self.refunded_cents == 0:
            return "none"
        if self.refundable_cents == 0:
            return "full"
        return "partial"

    def refund_receipt_context(self) -> dict[str, Any]:
        """What ``billing.refunds`` reads to name this sale in a refund failure alert. No receipt goes to the
        Shopper for a sale (#1744: refund emails are out of scope)."""
        return {
            "item_title": self.piece.title,
            "recipient_email": "",
            "recipient_name": self.buyer_label,
            "payer_name": self.buyer_label,
            "member": None,
            "manage_url": self.piece.public_url,
            "in_app_url": self.activity_url,
        }

    def on_fully_refunded(self, reason: str, actor: Any) -> None:
        """The card's part is all refunded (#1744): the copy goes back on the shelf and the piece back to Draft,
        so an artist relists it when ready. Runs once: ``refunded_at`` guards a second refund. Called by
        ``billing.refunds`` inside its transaction."""
        if self.refunded_at is not None:
            return
        self.refunded_at = timezone.now()
        self.save(update_fields=["refunded_at"])
        piece = Piece.objects.select_for_update().get(pk=self.piece_id)
        piece.quantity += 1
        piece.is_draft = True
        piece.is_hidden = True
        piece.save(update_fields=["quantity", "is_draft", "is_hidden", "updated_at"])

    def split(self, refunded_cents: int = 0, *, fee_cents: int | None = None) -> SaleSplit:
        """This sale's money with the fixed card fee taken first (``sell.sales.card_fee_cents``, :func:`split_net`).

        The notice, Sell Your Work, the payout and Reconciliation all read this one split (#1586). Reads
        ``artist_shares`` (prefetch it for many sales), first listed first. ``refunded_cents`` (#1744) splits what
        the sale kept after refunds instead: Stripe keeps its fee, so the net is what was kept less the fee, and a
        sale refunded in full splits nothing. ``fee_cents`` replaces the fixed fee, for what the fee cost each artist
        (#1897).
        """
        from sell.sales import card_fee_cents

        rows = list(self.artist_shares.all())
        fee_cents = card_fee_cents(self.price_cents) if fee_cents is None else fee_cents
        net = max(self.price_cents - refunded_cents - fee_cents, 0)
        past_lives, parts = split_net(net, self.past_lives_percent, [row.share_percent for row in rows])
        return SaleSplit(
            price_cents=self.price_cents,
            fee_cents=fee_cents,
            net_cents=net,
            past_lives_cents=past_lives,
            artists=list(zip(rows, parts, strict=True)),
        )

    @classmethod
    def record(
        cls,
        piece: Piece,
        *,
        payment_intent: str,
        session_id: str,
        amount_cents: int,
        buyer_name: str = "",
        buyer_email: str = "",
        code_cents: int = 0,
        certificate_id: int | None = None,
    ) -> Sale:
        """Record the sale of one copy of the row locked ``piece``: the sale, the Past Lives percent and
        its artists' shares as they stand now, the Shopper Stripe named, and one fewer left (never
        below 0). The caller holds the lock and has the money.

        ``amount_cents`` is what the card paid; ``code_cents`` of ``certificate_id``'s gift code paid the
        rest (#1490 part 8), written as the code's SPENT line on the sale. The caller holds the
        certificate's lock and has read that the code holds it.

        It writes the sale's one ``piece_sold`` activity row, which posts to the activity log (#1584).
        Once the sale commits, :func:`sell.notices.notify_sold` tells its artists and the Billing
        Administrators (part 5) and sends the Shopper a receipt; a rolled back sale tells nobody."""
        from billing.models import BillingSettings, Credit
        from core.models import SiteActivity

        sale = cls.objects.create(
            piece=piece,
            price=Decimal(amount_cents + code_cents) / 100,
            credit_cents=code_cents,
            stripe_payment_intent_id=payment_intent,
            stripe_session_id=session_id,
            past_lives_percent=BillingSettings.load().piece_pl_percent,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
        )
        SaleArtist.objects.bulk_create(
            SaleArtist(sale=sale, member_id=row.member_id, share_percent=row.share_percent)
            for row in piece.artist_shares.all()
        )
        if code_cents:
            Credit.objects.create(
                unit=Credit.Unit.DOLLARS,
                amount=-code_cents,
                certificate_id=certificate_id,
                kind=Credit.Kind.SPENT,
                sale=sale,
            )
        piece.quantity = max(piece.quantity - 1, 0)
        piece.save(update_fields=["quantity", "updated_at"])
        SiteActivity.log(SiteActivity.Kind.PIECE_SOLD, target=sale)
        enqueue_on_commit(notify_sold, sale.pk)
        return sale


class SaleArtist(models.Model):
    """One artist's share of a sale, copied from the piece's :class:`PieceArtist` row when it sold.

    Part 6 splits the artists' money by these rows, so a share changed after the sale moves nothing.
    """

    sale = models.ForeignKey(
        Sale, on_delete=models.CASCADE, related_name="artist_shares", help_text="The sale this share is of."
    )
    member = models.ForeignKey(
        "membership.Member",
        on_delete=models.PROTECT,
        related_name="sale_shares",
        help_text="The artist owed this share.",
    )
    share_percent = models.PositiveSmallIntegerField(
        help_text="This artist's whole percent of the artists' money from the sale, as the piece had it then."
    )

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["sale", "member"], name="sell_saleartist_member_uniq"),
        ]

    def __str__(self) -> str:
        return f"{self.member} {self.share_percent}% of sale {self.sale_id}"
