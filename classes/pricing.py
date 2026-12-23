"""What a buyer can pick when a class has price options (#1842, part 2).

A class sells at one price until its instructor adds options. Then the class's own price, people per
sign-up and Standard texts are its first choice and each live :class:`~classes.models.ClassPriceOption`
is another. :class:`PriceChoice` is one of them as a buyer reads it, whichever row it came from, so
the class page, Register, the API and search data never ask which kind they hold.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from classes.models import ClassOffering, Registration

#: The key of the class's own price among its choices; an added option's key is its pk.
STANDARD_KEY = "standard"
#: What the class's own price is called until the instructor names it.
STANDARD_NAME = "Standard"
#: The query string and form field that carry the picked choice.
CHOICE_PARAM = "price_option"

EVENTBRITE_REFUSAL = (
    "A class with price options sells only on our site for now, not on Eventbrite. "
    "Take the class off Eventbrite first, or remove the price options."
)
EVENTBRITE_REFUSAL_ON_COMPOSER = "A class with price options sells only on our site for now. Untick Submit to Eventbrite, or remove the price options."


def people_label(people: int) -> str:
    """ "For 1 person", "For 2 people"."""
    return "For 1 person" if people == 1 else f"For {people} people"


@dataclass(frozen=True)
class PriceChoice:
    """One price of a class: what it is called, costs, covers and includes. ``pk`` is None for the class's own."""

    pk: int | None
    name: str
    price_cents: int
    sale_price_cents: int
    people: int
    included: str

    @property
    def key(self) -> str:
        return STANDARD_KEY if self.pk is None else str(self.pk)

    @property
    def people_label(self) -> str:
        return people_label(self.people)

    @classmethod
    def agreed(cls, registration: Registration) -> PriceChoice:
        """The choice ``registration`` was made with, at the price it was offered at, whatever the option says now."""
        offering: ClassOffering = registration.class_offering
        price = registration.option_price_cents or 0
        return cls(
            pk=registration.price_option_id,
            name=registration.option_name,
            price_cents=price,
            sale_price_cents=offering.option_sale_price(price),
            people=registration.places,
            included=registration.option_included,
        )

    @classmethod
    def paid(cls, metadata: dict[str, Any]) -> PriceChoice | None:
        """The choice a paid Checkout was opened for (``Registration.option_metadata``); None for a class with one price."""
        if "option_name" not in metadata:
            return None
        price = int(metadata["option_price_cents"])
        return cls(
            pk=None if metadata["option_id"] == STANDARD_KEY else int(metadata["option_id"]),
            name=metadata["option_name"],
            price_cents=price,
            sale_price_cents=price,
            people=int(metadata["option_people"]),
            included=metadata.get("option_included", ""),
        )
