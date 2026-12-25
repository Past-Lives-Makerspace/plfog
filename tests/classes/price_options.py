"""Shared builders for the price option specs (#1842 part 2)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from django.utils import timezone

from classes.factories import InstructorFactory, UserFactory
from classes.models import ClassOffering, ClassPriceOption, ClassSettings, Registration
from classes.pricing import PriceChoice
from tests.classes.seat_orders import BUYER, paid_class


def options_class(*, capacity: int = 10, **overrides: Any) -> tuple[ClassOffering, ClassPriceOption]:
    """A live $100 class for one with a second option: $150, for two people, a walnut frame."""
    offering = paid_class(
        price_cents=10000,
        capacity=capacity,
        standard_option_name="Pine frame",
        standard_option_included="Canvas and a pine frame",
        **overrides,
    )
    return offering, add_option(offering)


def instructor_of(client: Any, **overrides: Any) -> tuple[ClassOffering, ClassPriceOption]:
    """:func:`options_class`, with its instructor signed in on ``client``."""
    user = UserFactory()
    offering, option = options_class(instructor=InstructorFactory(user=user), **overrides)
    client.force_login(user)
    return offering, option


def add_option(offering: ClassOffering, **overrides: Any) -> ClassPriceOption:
    fields = {"name": "Walnut frame", "price_cents": 15000, "people": 2, "included": "Two canvases, one walnut frame"}
    return ClassPriceOption.objects.create(class_offering=offering, **{**fields, **overrides})


def choice(offering: ClassOffering, option: ClassPriceOption | None = None) -> PriceChoice:
    """The offered choice for ``option``, or the class's own price."""
    pk = option.pk if option is not None else None
    return next(found for found in offering.price_choices if found.pk == pk)


def signup(
    offering: ClassOffering,
    option: ClassPriceOption | None = None,
    *,
    status: str = Registration.Status.CONFIRMED,
    email: str = "",
    **fields: Any,
) -> Registration:
    """Someone in the class (or on its waitlist) with ``option`` as they picked it."""
    row = Registration(
        class_offering=offering,
        first_name="Ada",
        last_name="Reed",
        email=email or f"person{Registration.objects.count()}@example.com",
        status=status,
        **fields,
    )
    if offering.has_price_options:
        row.take_choice(choice(offering, option))
    row.save()
    return row


def me(option: ClassPriceOption | None, **extra: str) -> dict[str, str]:
    """The Register POST of one person signing up for themselves with ``option``."""
    return {
        **BUYER,
        "price_option": "standard" if option is None else str(option.pk),
        "liability_signature": "Kristen Alvarez",
        "accepts_liability": "on",
        **extra,
    }


def rows(*options: dict[str, Any]) -> str:
    """The editor's hidden field: a new Walnut frame option for each dict, with its changes."""
    base = {"id": None, "name": "Walnut frame", "price": "150.00", "people": 2, "included": "", "removed": False}
    return json.dumps([{**base, **option} for option in options])


def expired_claim() -> Any:
    """When a claim link was sent whose time has run out."""
    return timezone.now() - timedelta(hours=ClassSettings.load().waitlist_claim_window_hours + 1)
