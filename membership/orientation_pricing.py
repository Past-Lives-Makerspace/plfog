"""What an orientation costs at a time (#1856): the terms a time carries, and the price they come to.

The orientation type holds the regular price. A discount belongs to the time, never to a second
type: :class:`HoldsPriceTerms` puts the same :class:`PriceTerms` on an hours row, an open window
and a slot. A member's first orientation discount belongs to the type, and applies at the times
that carry none of their own. :meth:`membership.models.OrientationType.price_at` is the one rule
that reads them all and answers with an :class:`OrientationPrice`, which every page, booking road
and Stripe Checkout asks. Nothing else works out a percentage.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, ClassVar

from django.db import models
from django.db.models import Q

#: Any amount above $0 is at least this much (#636): a smaller charge is refused, on the
#: minimum staff set and on what a member enters alike, and percent off never goes under it.
AMOUNT_FLOOR_CENTS = 100
#: The most a member may choose to pay, the same $500 ceiling a fixed price has
#: (``OrientationTypeForm.clean_price``), so a slip like 1500 for $15 never charges $1,500.
AMOUNT_CEILING_CENTS = 50000
AMOUNT_CEILING_MESSAGE = "Enter an amount up to $500."
#: The refusal when a time's price is no longer the one the member was shown.
PRICE_CHANGED_MESSAGE = "The price for this time just changed. Check the new price and book again."


def dollars(cents: int) -> str:
    """``cents`` as member copy: "$0", "$15" or "$12.50"."""
    whole, remainder = divmod(cents, 100)
    return f"${whole}" if remainder == 0 else f"${whole}.{remainder:02d}"


class PriceKind(models.TextChoices):
    """How a time is priced: the orientation's own price, the member's choice, or a percent off."""

    REGULAR = "regular", "Regular price"
    SLIDING = "sliding", "Sliding scale"
    PERCENT = "percent", "Percent off"


class DiscountKind(models.TextChoices):
    """Why a booking cost less than the regular price. Blank on a booking with no discount."""

    SLIDING = "sliding", "Sliding scale time"
    PERCENT = "percent", "Percent off time"
    BILL = "bill", "Bill below the regular price"
    FIRST = "first", "First orientation"


class FirstDiscountScope(models.TextChoices):
    """Who counts as first-time for an orientation's first orientation discount."""

    GUILD = "guild", "New to this guild"
    PAST_LIVES = "past_lives", "New to Past Lives"


@dataclass(frozen=True)
class PriceTerms:
    """One time's price terms, as stored: two times cost the same way when their terms are equal."""

    price_kind: str = PriceKind.REGULAR.value
    percent_off: int | None = None
    sliding_minimum_cents: int = 0
    sliding_suggested_cents: int | None = None

    def fields(self) -> dict[str, Any]:
        """The terms as model fields, to create or update a row with."""
        return dict(vars(self))


class HoldsPriceTerms(models.Model):
    """The price terms an hours row, an open window and a slot each carry (#1856).

    A row's terms are copied onto what it generates, and a window's onto the segment carved from
    it. They count only while the orientation has a fixed price above $0
    (:meth:`membership.models.OrientationType.price_at`).
    """

    # db_default throughout: the migration runs while the previous release still inserts rows.
    price_kind = models.CharField(
        max_length=8,
        choices=PriceKind.choices,
        default=PriceKind.REGULAR,
        db_default=PriceKind.REGULAR,
        help_text="What members pay at this time: the orientation's regular price, a sliding scale or a percent off.",
    )
    percent_off = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Percent off the regular price, 1 to 99. Only on a percent off time."
    )
    sliding_minimum_cents = models.PositiveIntegerField(
        default=0,
        db_default=0,
        help_text="The least a member may pay on a sliding scale time, in cents: 0 or at least 100.",
    )
    sliding_suggested_cents = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "The amount a sliding scale time's booking form starts with, in cents. Empty for none; "
            "when set, at least the minimum and at least 100."
        ),
    )

    class Meta:
        abstract = True

    @property
    def terms(self) -> PriceTerms:
        """This row's terms as one comparable value."""
        return PriceTerms(
            price_kind=str(self.price_kind),
            percent_off=self.percent_off,
            sliding_minimum_cents=self.sliding_minimum_cents,
            sliding_suggested_cents=self.sliding_suggested_cents,
        )

    @terms.setter
    def terms(self, terms: PriceTerms) -> None:
        for name, value in terms.fields().items():
            setattr(self, name, value)

    @property
    def discount_label(self) -> str:
        """ "50% off" or "Sliding scale" for a schedule line, "" while this time is at the regular price."""
        orientation_type = self.orientation_type  # type: ignore[attr-defined]  # every subclass has one
        if orientation_type is None:
            return ""
        return str(orientation_type.price_at(self).short_label)


def price_terms_check(name: str) -> models.CheckConstraint:
    """The database's half of the rule: a kind carries its own numbers and no other's.

    A CHECK passes on NULL, so a number that must be there is asked for by name.
    """
    no_percent = Q(percent_off__isnull=True)
    no_sliding = Q(sliding_minimum_cents=0, sliding_suggested_cents__isnull=True)
    floor, ceiling = AMOUNT_FLOOR_CENTS, AMOUNT_CEILING_CENTS
    minimum = Q(sliding_minimum_cents=0) | Q(sliding_minimum_cents__gte=floor, sliding_minimum_cents__lte=ceiling)
    suggested = Q(sliding_suggested_cents__isnull=True) | (
        Q(sliding_suggested_cents__gte=floor, sliding_suggested_cents__lte=ceiling)
        & Q(sliding_suggested_cents__gte=models.F("sliding_minimum_cents"))
    )
    return models.CheckConstraint(
        condition=(
            (Q(price_kind=PriceKind.REGULAR.value) & no_percent & no_sliding)
            | (
                Q(price_kind=PriceKind.PERCENT.value, percent_off__isnull=False)
                & Q(percent_off__gte=1, percent_off__lte=99)
                & no_sliding
            )
            | (Q(price_kind=PriceKind.SLIDING.value) & no_percent & minimum & suggested)
        ),
        name=name,
        violation_error_message="The price for these times does not match its numbers.",
    )


def any_orientation_regular_check(name: str) -> models.CheckConstraint:
    """Hours for Any orientation have no one price to discount, so they carry no terms."""
    return models.CheckConstraint(
        condition=Q(orientation_type__isnull=False) | Q(price_kind=PriceKind.REGULAR.value),
        name=name,
        violation_error_message="Any orientation has no single price to discount. Pick one orientation first.",
    )


@dataclass(frozen=True)
class OrientationPrice:
    """What a member pays for one orientation at one time, and what a booking of it records.

    ``regular_cents`` is the type's fixed price, 0 when it has none (free or sliding scale).
    ``cents`` is what the member pays, or ``None`` when they choose (:attr:`member_chooses`).
    """

    regular_cents: int
    cents: int | None
    minimum_cents: int = 0
    suggested_cents: int | None = None
    discount_kind: str = ""
    discount_percent: int | None = None
    #: Whose first orientation is discounted, for :attr:`explainer`: "Tech Guild". Words only, so a
    #: guild renamed while a member decides is still the price they were shown (:attr:`quote`).
    first_with: str = field(default="", compare=False)

    CHOOSE_LABEL: ClassVar[str] = "Pay what you can"

    @property
    def member_chooses(self) -> bool:
        """True on a sliding scale: the member enters the amount, $0 or up as the minimum allows."""
        return self.cents is None

    @property
    def is_time_discount(self) -> bool:
        """True when the discount is the time's own, which its chip names. A first orientation's sits by the price."""
        return self.discount_kind in (DiscountKind.PERCENT, DiscountKind.SLIDING)

    @property
    def is_first_discount(self) -> bool:
        """True when the member pays less because this is their first orientation."""
        return self.discount_kind == DiscountKind.FIRST

    @property
    def pays(self) -> str:
        """A fixed charge as member copy, "$25"; "" while the member chooses."""
        return "" if self.cents is None else dollars(self.cents)

    @property
    def short_label(self) -> str:
        """The discount alone: "50% off", "First orientation 50% off", "Sliding scale", or "" at the regular price."""
        if self.is_first_discount:
            return f"First orientation {self.discount_percent}% off"
        if self.discount_kind == DiscountKind.PERCENT:
            return f"{self.discount_percent}% off"
        if self.discount_kind == DiscountKind.SLIDING:
            return "Sliding scale"
        return ""

    @property
    def label(self) -> str:
        """What a chip shows: "$50", "Free", "50% off, $25", "First orientation 50% off, $25",
        "Sliding scale, $25 suggested" or "Pay what you can"."""
        if self.cents is None:
            if self.suggested_cents is None:
                return self.CHOOSE_LABEL
            return f"Sliding scale, {dollars(self.suggested_cents)} suggested"
        if self.discount_kind:
            return f"{self.short_label}, {dollars(self.cents)}"
        return dollars(self.cents) if self.cents else "Free"

    @property
    def explainer(self) -> str:
        """The confirm step's line at a discount: the regular price, then what the member pays. Else ""."""
        if not self.discount_kind:
            return ""
        regular = f"The regular price is {dollars(self.regular_cents)}."
        if self.cents is None:
            return f"{regular} This time is on a sliding scale."
        if self.is_first_discount:
            return (
                f"{regular} Your first {self.first_with} orientation is {self.discount_percent}% off, "
                f"so you pay {dollars(self.cents)}."
            )
        return f"{regular} This time is {self.short_label}, so you pay {dollars(self.cents)}."

    @property
    def suggested_dollars(self) -> str:
        """The suggestion as a plain number for an amount input ("15", "12.50"), or "" for none."""
        if self.suggested_cents is None:
            return ""
        return dollars(self.suggested_cents).removeprefix("$")

    @property
    def amount_hint(self) -> str:
        """The line under a member's amount input: the least it takes, and what $0 does."""
        if self.minimum_cents:
            return f"At least {dollars(self.minimum_cents)}, paid by card when you book."
        return (
            f"$0 sends a free request. Any other amount is at least {dollars(AMOUNT_FLOOR_CENTS)}, "
            "paid by card when you book."
        )

    def charge_cents(self, entered_cents: int | None) -> int:
        """What booking at this price charges, in cents: 0 books a free request, anything above goes to checkout.

        A fixed price is charged whatever the member sent. On a sliding scale the member's amount
        is charged once it clears the floors (#636): it must be given, at least the minimum, $0 or
        at least :data:`AMOUNT_FLOOR_CENTS`, and no more than :data:`AMOUNT_CEILING_CENTS`.

        Args:
            entered_cents: The member's amount in cents, or ``None`` when the form sent none.

        Raises:
            OrientationError: With member copy, when an amount is missing, too low or too high.
        """
        from membership.models import OrientationError

        if self.cents is not None:
            return self.cents
        minimum = self.minimum_cents
        if entered_cents is None:
            if minimum:
                raise OrientationError(f"Enter what you'd like to pay, {dollars(minimum)} or more.")
            raise OrientationError("Enter what you'd like to pay. $0 is fine.")
        if entered_cents < 0:
            raise OrientationError("Enter $0 or more.")
        if entered_cents > AMOUNT_CEILING_CENTS:
            raise OrientationError(AMOUNT_CEILING_MESSAGE)
        if entered_cents < minimum:
            raise OrientationError(f"The minimum for this orientation is {dollars(minimum)}.")
        if 0 < entered_cents < AMOUNT_FLOOR_CENTS:
            raise OrientationError(
                f"Any amount above $0 has to be at least {dollars(AMOUNT_FLOOR_CENTS)}. Enter $0 to book for free."
            )
        return entered_cents

    @property
    def quote(self) -> str:
        """This price's identity, posted by the confirm step it was shown on."""
        return "-".join(str(getattr(self, part.name)) for part in fields(self) if part.compare)

    def ensure_quoted(self, quote: str) -> None:
        """Refuse a booking whose member was shown another price.

        An Orientor may edit it while they decide, and booking another orientation, or cancelling
        one, changes whether this is their first.

        ``quote`` is "" when nothing was shown (a page from before this release), which passes: the
        charge is always this price, never the posted one.

        Raises:
            OrientationError: The price changed since ``quote`` was drawn.
        """
        from membership.models import OrientationError

        if quote and quote != self.quote:
            raise OrientationError(PRICE_CHANGED_MESSAGE)

    def booking_fields(self) -> dict[str, Any]:
        """What a booking made at this price records, for good: later price edits never touch it."""
        return {
            "regular_price_cents": self.regular_cents,
            "discount_kind": str(self.discount_kind),
            "discount_percent": self.discount_percent,
        }


def percent_off_cents(regular_cents: int, percent: int) -> int:
    """``regular_cents`` less ``percent``, to the nearest cent, never under $1 nor above the regular price."""
    reduced = (regular_cents * (100 - percent) + 50) // 100
    return min(regular_cents, max(AMOUNT_FLOOR_CENTS, reduced))
