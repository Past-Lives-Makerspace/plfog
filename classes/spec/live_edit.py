"""The live class edit form's facts as a browser posts them, for specs that save that form (#1067)."""

from __future__ import annotations

from classes.models import ClassOffering


def live_facts(offering: ClassOffering, **overrides: str) -> dict[str, str]:
    """The title, class type, price, capacity, cutoff, location, age minimum and window ``offering`` holds, as POST values.

    The live class edit page renders these filled in, so a save that changes none of them posts
    them back unchanged. Capacity is left out for a flexible class, whose form has no such field.

    Args:
        offering: The live class the form edits.
        **overrides: Values to post in place of the stored ones.
    """
    facts = {
        "title": offering.title,
        "category": str(offering.category_id),
        "price_cents": f"{offering.price_cents / 100:.2f}",
        "area": str(offering.area_id or ""),
        "age_minimum": "" if offering.age_minimum is None else str(offering.age_minimum),
    }
    if not offering.is_flexible:
        facts["capacity"] = str(offering.capacity)
        # The cutoff posts from its own instructors' page (#1827): the box always, the switch only when on.
        hours = offering.registration_cutoff_hours
        facts["registration_cutoff_hours"] = "48" if hours is None else str(hours)
        if hours is not None:
            facts["registration_cutoff_enabled"] = "on"
    else:
        # A flexible class's window posts from its own instructors' page (#1186); nobody else reads it.
        facts["flexible_starts_on"] = offering.flexible_starts_on.isoformat() if offering.flexible_starts_on else ""
        facts["flexible_ends_on"] = offering.flexible_ends_on.isoformat() if offering.flexible_ends_on else ""
    facts.update(overrides)
    return facts
