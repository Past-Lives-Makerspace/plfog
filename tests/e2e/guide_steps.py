"""Walk the guide, "Reserve or Create an Event" (#1952), to the step a spec is about.

A new event is made there, so a spec about one of its boxes opens the guide and goes through the steps before it.
"""

from __future__ import annotations

from typing import Any

NEXT = "[data-reserve-next]"
SAVE = "[data-reserve-save]"
BACK = "[data-reserve-back]"
SOMEWHERE_ELSE = "Somewhere Else"


def pick_time(page: Any, start: str, end: str) -> None:
    """Set the date and both times from two local stamps, ``2037-12-30T18:00``, on one day."""
    page.locator("#reserve-day").fill(start[:10])
    page.locator("#reserve-start").select_option(start[11:])
    page.locator("#reserve-end").select_option(end[11:])


def open_event_details(page: Any, start: str, end: str, *, place: str = SOMEWHERE_ELSE) -> None:
    """From the guide opened on Create an event, pass Start and Where and When."""
    page.locator(NEXT).click()
    page.locator("#id_area").select_option(label=place)
    pick_time(page, start, end)
    page.locator(NEXT).click()
    page.locator("#id_title").wait_for(state="visible")
