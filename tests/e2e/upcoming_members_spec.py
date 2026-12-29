"""End-to-end: an upcoming member (#1895), from Book It Later to Active, driven the way an admin does.

Only a browser proves the date and orientation switch, that picking them in Add a Member's list says their membership
starts, and that Mark Oriented's confirm makes them Active. Every step waits on what the page shows. Run with
``pytest -m e2e``.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from membership import orientations
from membership.models import Member, MembershipPlan, OrientationBooking
from tests.membership.factories import (
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

ADMIN_EMAIL = "upcoming-admin@example.com"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "size", [{"width": 1280, "height": 900}, {"width": 390, "height": 844}], ids=["desktop", "phone"]
)
def it_adds_books_and_marks_an_upcoming_member_who_becomes_active(live_server, page, login_via_code, size):
    page.set_viewport_size(size)
    MembershipPlan.objects.no_plan()  # A plan must exist so the login signal makes the admin's member.
    MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))
    MemberFactory(full_legal_name="Alex Demo")
    guild = GuildFactory(name="Wood Shop")
    starts = timezone.now() + timedelta(days=3)
    OrientationSlotFactory(
        guild=guild,
        orientation_type=OrientationTypeFactory(guild=guild, name="Bench Basics"),
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
    )
    login_via_code(ADMIN_EMAIL)
    user = get_user_model().objects.get(username=ADMIN_EMAIL)
    user.is_staff = user.is_superuser = True
    user.save()
    Member.objects.filter(user=user).update(
        status=Member.Status.ACTIVE, fog_role=Member.FogRole.ADMIN, full_legal_name="Ada Admin"
    )

    page.goto(f"{live_server.url}{reverse('hub_admin_memberships')}")
    page.get_by_role("link", name="+ Add Upcoming Member").click()
    page.get_by_label("Full Legal Name").fill("Morgan Upcoming")
    page.get_by_label("Email", exact=True).fill("morgan@example.com")
    page.get_by_label("Plan", exact=True).select_option(label="Standard, $130 a month")
    start_date, orientation = page.get_by_label("Start Date"), page.get_by_label("Orientation", exact=True)
    expect(start_date).to_be_hidden()
    page.get_by_role("button", name="On a Date").click()
    expect(start_date).to_be_visible()
    expect(orientation).to_be_hidden()
    page.get_by_role("button", name="After an Orientation").click()
    expect(orientation).to_be_visible()
    expect(page.get_by_text("Morgan becomes a member when someone presses Mark Oriented")).to_be_visible()
    page.get_by_role("button", name="Add Upcoming Member").click()
    row = page.locator("[data-upcoming-member]")
    expect(row).to_contain_text("No Orientation Yet")

    page.goto(f"{live_server.url}{reverse('hub_orientations')}?view=bookings")
    page.get_by_role("button", name="Add Member").click()
    window = page.get_by_role("dialog", name="Add a Member")
    note = window.get_by_text("Morgan's membership starts when this orientation is marked oriented.")
    window.get_by_label("Person").fill("alex")
    expect(window.get_by_text("Upcoming Members", exact=True)).to_be_hidden()
    window.get_by_role("option", name="Alex Demo").click()
    expect(note).to_be_hidden()
    window.get_by_label("Person").fill("morgan@")
    window.get_by_role("option", name="Morgan Upcoming").click()
    expect(note).to_be_visible()
    window.get_by_label("Slot").select_option(index=1)
    window.get_by_role("button", name="Add to Orientation").click()
    booked = page.locator("[data-booking-row]")
    expect(booked).to_contain_text("Membership starts when marked oriented")
    orientations.confirm_orientation(OrientationBooking.objects.get())

    page.reload()
    booked.get_by_role("button", name="Actions for").click()
    page.get_by_role("menuitem", name="Mark Oriented").click()
    confirm = page.get_by_role("dialog").filter(has_text="starts their membership today")
    confirm.get_by_role("button", name="Mark Oriented").click()
    expect(booked).to_contain_text("Membership started")

    page.goto(f"{live_server.url}{reverse('hub_admin_memberships')}?q=morgan")
    expect(page.locator("[data-membership]")).to_contain_text("Active")
    expect(row).to_have_count(0)
