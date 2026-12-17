"""End-to-end: a member changes their own orientation to another open time (#1738).

A member with a request presses Change time on its guild page card, picks a time in the
picker and lands back with the card at the new time, still a request. A member with a
confirmed booking asks for another time, the card shows the waiting change and keeps its time,
and Keep my current time withdraws it. Waits are on what the page shows, never a snapshot after
it (the boosted arrival trap). Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import dateformat, timezone
from playwright.sync_api import expect

from membership.models import OrientationBooking
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

MEMBER_EMAIL = "change-member@example.com"


def _at(days: int) -> datetime:
    local = timezone.localtime(timezone.now() + timedelta(days=days))
    return local.replace(hour=14, minute=0, second=0, microsecond=0)


def _booked(login_via_code, status: str) -> tuple[OrientationBooking, datetime]:
    """Sign a member in with a booking five days out; another time seven days out is open."""
    MembershipPlanFactory()
    login_via_code(MEMBER_EMAIL)
    member = get_user_model().objects.get(username=MEMBER_EMAIL).member
    guild = GuildFactory(name="Change Woodshop", guild_lead=MemberFactory())
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
    orientation_type = OrientationTypeFactory(guild=guild, name="Bandsaw Basics", duration_minutes=60)
    old, new = _at(5), _at(7)
    slot = OrientationSlotFactory(
        guild=guild, orientation_type=orientation_type, starts_at=old, ends_at=old + timedelta(hours=1)
    )
    OrientationSlotFactory(
        guild=guild, orientation_type=orientation_type, starts_at=new, ends_at=new + timedelta(hours=1)
    )
    return OrientationBookingFactory(slot=slot, member=member, status=status), new


def _pick(page, booking: OrientationBooking) -> None:
    page.locator(f'[data-change-time="{booking.pk}"]').click()
    dialog = page.locator(f'[aria-labelledby="change-time-{booking.pk}-title"]')
    expect(dialog).to_be_visible()
    dialog.locator("[data-change-option]").first.check()
    dialog.get_by_role("button", name="Change time").click()


def describe_changing_my_orientation_time():
    def it_moves_a_request_from_the_guild_page(live_server, page, login_via_code):
        booking, new = _booked(login_via_code, OrientationBooking.Status.REQUESTED)
        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[booking.guild.slug])}?tab=orientations")

        _pick(page, booking)

        expected_day = dateformat.format(new, "l, F j")
        expect(page.locator(".pl-orient-card__booked")).to_contain_text(f"{expected_day} at 2:00 PM")
        expect(page.get_by_text("Requested", exact=True)).to_be_visible()
        booking.refresh_from_db()
        assert booking.slot.starts_at == new
        assert booking.status == OrientationBooking.Status.REQUESTED

    def it_asks_for_a_confirmed_booking_and_keeps_the_time(live_server, page, login_via_code):
        booking, new = _booked(login_via_code, OrientationBooking.Status.CONFIRMED)
        old_slot = booking.slot_id
        page.goto(f"{live_server.url}{reverse('hub_orientations')}")

        _pick(page, booking)

        waiting = page.locator(f'[data-orientation-change="{booking.pk}"]')
        expect(waiting).to_contain_text("Your time stays the same until an Orientor confirms.")
        booking.refresh_from_db()
        assert booking.slot_id == old_slot
        assert booking.change_starts_at == new

        waiting.get_by_role("button", name="Keep my current time").click()

        expect(page.locator(f'[data-orientation-change="{booking.pk}"]')).to_have_count(0)
        booking.refresh_from_db()
        assert booking.change_requested_at is None
