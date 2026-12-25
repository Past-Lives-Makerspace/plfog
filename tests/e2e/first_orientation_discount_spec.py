"""The first orientation discount in a real browser (#1856, part 2).

A guild lead puts a percent beside an orientation's price on the guild's Orientations page, which saves
itself; the control leaves with the price and comes back holding what was saved. A new member then sees
the chip by the price, reads what they pay on the confirm step and books at it (Stripe is stubbed),
after which the guild's other orientation is at its regular price, and a member who was already
oriented there never sees a discount at all.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from membership.models import Guild, Member, OrientationBooking, OrientationType
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

LEAD_EMAIL = "first-discount-lead-e2e@example.com"
NEW_EMAIL = "first-discount-new-e2e@example.com"
ORIENTED_EMAIL = "first-discount-oriented-e2e@example.com"
DESKTOP = {"width": 1280, "height": 900}
LINE = "The regular price is $50. Your first Tech Guild orientation is 50% off, so you pay $25."


def _member_for(email: str) -> Member:
    user, _ = get_user_model().objects.get_or_create(username=email, defaults={"email": email})
    return Member.objects.filter(user=user).first() or MemberFactory(user=user)


def _guild(lead: Member | None = None, **fields: Any) -> tuple[Guild, OrientationType, OrientationType]:
    guild = GuildFactory(name="Tech Guild", guild_lead=lead)
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True, allow_custom_requests=True)
    start = (timezone.now() + timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
    types = [
        OrientationTypeFactory(guild=guild, name=name, price_cents=5000, sort_order=index, **fields)
        for index, name in enumerate(("Basic Printer Orientation", "Laser Cutter"))
    ]
    for index, orientation_type in enumerate(types):
        OrientationSlotFactory(
            guild=guild,
            orientation_type=orientation_type,
            starts_at=start + timedelta(days=index),
            ends_at=start + timedelta(days=index, hours=1),
        )
    return guild, types[0], types[1]


def _saves(page: Any, name: str, value: str) -> Any:
    """The autosave that posts ``name`` as ``value``."""
    sent = f'name="{name}"\r\n\r\n{value}\r\n'.encode()
    return page.expect_response(
        lambda r: r.request.method == "POST" and r.status == 200 and sent in (r.request.post_data_buffer or b"")
    )


def describe_the_first_orientation_discount():
    def it_is_set_beside_the_price_and_saves_itself(page, live_server, login_via_code):
        guild, printer, _laser = _guild(_member_for(LEAD_EMAIL))
        login_via_code(LEAD_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_guild_orientations', args=[guild.pk])}")
        row = page.locator("[data-otype-row]").first
        row.get_by_role("button", name="Edit").click()
        percent = row.locator('input[name="otypes-0-first_discount_percent"]')
        price = row.locator('input[name="otypes-0-price"]')
        who = row.locator("[data-first-scope]")
        percent.wait_for(state="visible")
        assert who.is_hidden()

        with _saves(page, "otypes-0-first_discount_percent", "50"):
            percent.fill("50")
        who.wait_for(state="visible")
        with _saves(page, "otypes-0-first_discount_scope", "past_lives"):
            who.get_by_text("New to Past Lives").click()
        printer.refresh_from_db()
        assert (printer.first_discount_percent, printer.first_discount_scope) == (50, "past_lives")

        # A price taken off hides both, and the save that follows neither trips on them nor clears them.
        with _saves(page, "otypes-0-price", ""):
            price.fill("")
        percent.wait_for(state="hidden")
        assert who.is_hidden()
        printer.refresh_from_db()
        assert (printer.price_cents, printer.first_discount_percent) == (0, 50)
        assert printer.first_discount_scope == "past_lives"
        with _saves(page, "otypes-0-price", "50"):
            price.fill("50")
        percent.wait_for(state="visible")
        assert percent.input_value() == "50"

    def it_is_shown_to_a_new_member_who_books_at_it(page, live_server, login_via_code):
        guild, printer, laser = _guild(first_discount_percent=50)
        member = _member_for(NEW_EMAIL)
        login_via_code(NEW_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_orientations')}")
        chips = page.locator("[data-first-price]")
        assert chips.all_inner_texts() == ["First orientation 50% off, $25"] * 2

        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations")
        page.get_by_role("button", name="Schedule an Orientation").click()
        custom = page.locator(f'form[action="{reverse("hub_guild_orientation_request_custom", args=[guild.pk])}"]')
        custom.locator("select[name=orientation_type]").select_option(str(laser.pk))
        custom.locator(f'[data-first-price-for="{laser.pk}"]').wait_for(state="visible")
        assert custom.locator(f'[data-first-price-for="{printer.pk}"]').is_hidden()
        assert custom.locator("[name=quote]").input_value() == laser.price_at(None, member).quote

        slot = printer.slots.get()
        page.locator(f'button[\\@click*="book-slot-{slot.pk}"]').first.click()
        dialog = page.locator(".pl-modal-backdrop:visible")
        line = dialog.locator("[data-price-line]")
        line.wait_for(state="visible")
        assert line.inner_text() == LINE

        landing = f"{live_server.url}{reverse('hub_orientations')}?stripe=1"
        with patch(
            "billing.stripe_utils.create_checkout_session", return_value={"id": "cs_e2e_first", "url": landing}
        ) as checkout:
            dialog.get_by_role("button", name="Continue to Payment").click()
            page.wait_for_url("**?stripe=1")
        assert checkout.call_args.kwargs["amount_cents"] == 2500
        booking = OrientationBooking.objects.get(member=member)
        assert (booking.regular_price_cents, booking.discount_kind, booking.discount_percent) == (5000, "first", 50)
        # Holding that one, the guild's other orientation is no longer a first.
        page.locator(f"#orientation-type-{laser.pk}").wait_for(state="visible")
        assert page.locator("[data-first-price]").count() == 0

    def it_is_not_shown_to_a_member_already_oriented_there(page, live_server, login_via_code):
        guild, printer, laser = _guild(first_discount_percent=50)
        OrientationRecordFactory(member=_member_for(ORIENTED_EMAIL), orientation_type=laser)
        login_via_code(ORIENTED_EMAIL)
        for path in (
            reverse("hub_orientations"),
            f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations",
        ):
            page.goto(f"{live_server.url}{path}")
            card = page.locator(f"#orientation-type-{printer.pk}")
            card.wait_for(state="visible")
            assert re.search(r"\$50", card.inner_text())
            assert page.locator("[data-first-price], [data-price-line]").count() == 0
