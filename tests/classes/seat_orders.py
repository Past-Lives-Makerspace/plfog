"""Shared builders for the Who's Coming? specs (#1671): a paid class, an order's POST, and its paid webhook."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, InstructorFactory
from classes.models import ClassOffering
from core.models import SiteConfiguration

CHECKOUT = "billing.stripe_utils.create_class_checkout_session"
EXPIRE = "billing.stripe_utils.expire_checkout_session"
BUYER = {"first_name": "Kristen", "last_name": "Alvarez", "email": "kristen@example.com", "phone": "503-555-0142"}
JORDAN = {"first_name": "Jordan", "last_name": "Reyes", "email": "jordan.reyes@example.com"}
SAM = {"first_name": "Sam", "last_name": "Okafor", "email": "sam.okafor@example.com"}


def seats_on(*, gifts: bool = False) -> None:
    """Turn on Book several seats in one checkout, and the Gift certificates switch when ``gifts``."""
    config = SiteConfiguration.load()
    config.multi_seat_registration_enabled = True
    config.save()
    if gifts:
        from billing.models import BillingSettings

        settings = BillingSettings.load()
        settings.gift_certificates_enabled = True
        settings.save()


def paid_class(*, price_cents: int = 4500, capacity: int = 6, **overrides: Any) -> ClassOffering:
    """A published class a week out, $45 a seat by default."""
    fields: dict[str, Any] = {
        "title": "Intro to Blacksmithing",
        "category": CategoryFactory(),
        "instructor": InstructorFactory(),
        "status": ClassOffering.Status.PUBLISHED,
        "price_cents": price_cents,
        "capacity": capacity,
    }
    fields.update(overrides)
    offering: ClassOffering = ClassOfferingFactory(**fields)
    starts = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=3))
    return offering


def order(*rows: dict[str, Any] | str, buyer: dict[str, str] | None = None, **extra: str) -> dict[str, str]:
    """The POST of an order: the buyer's details, then one Who's Coming? row per argument.

    A row is ``"me"`` or the person's details, with ``gift=True`` and ``message`` for a gift. The buyer
    signs their own waiver only when a row is Me.
    """
    data: dict[str, str] = dict(buyer or BUYER)
    data.update(
        {
            "seat-TOTAL_FORMS": str(len(rows)),
            "seat-INITIAL_FORMS": "0",
            "seat-MIN_NUM_FORMS": "1",
            "seat-MAX_NUM_FORMS": "10",
        }
    )
    for index, row in enumerate(rows):
        prefix = f"seat-{index}-"
        if row == "me":
            data[f"{prefix}kind"] = "me"
            data["liability_signature"] = f"{data['first_name']} {data['last_name']}"
            data["accepts_liability"] = "on"
            continue
        assert isinstance(row, dict)
        data[f"{prefix}kind"] = "other"
        for name in ("first_name", "last_name", "email"):
            data[f"{prefix}{name}"] = row[name]
        if row.get("gift"):
            data[f"{prefix}is_gift"] = "on"
            data[f"{prefix}message"] = row.get("message", "")
    data.update(extra)
    return data


def checkout_session(session_id: str = "cs_order") -> dict[str, str]:
    """What a mocked Checkout create returns."""
    return {"id": session_id, "url": f"https://checkout.stripe.com/c/pay/{session_id}"}


def paid_event(mock_checkout: Any, *, payment_intent: str = "pi_order") -> dict[str, Any]:
    """The ``checkout.session.completed`` event Stripe sends for the Checkout the mock was asked for."""
    kwargs = mock_checkout.call_args.kwargs
    session = {
        "id": mock_checkout.return_value["id"],
        "payment_status": "paid",
        "payment_intent": payment_intent,
        "amount_total": kwargs["amount_cents"],
        "metadata": dict(kwargs["metadata"]),
    }
    return {"data": {"object": session}}
