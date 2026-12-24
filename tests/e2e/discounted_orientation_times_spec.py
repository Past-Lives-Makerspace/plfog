"""Discounted orientation times in a real browser (#1856, part 1).

An Orientor opens a set of hours on My Hours, picks Percent off under Price for these times (only the
picked option's fields show, and the control leaves with an orientation that has no price), and the
set saves itself. A member then sees the discount on that time alone and both prices on the confirm
step, and books it at the discounted price (Stripe is stubbed). ``CAPTURE_1856_DIR=<dir>`` saves the
editor and the member's screens, dark and light, at desktop and phone widths.
"""

from __future__ import annotations

import os
from datetime import time, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from membership import orientations
from membership.models import Guild, Member, OrientationAvailability, OrientationBooking, OrientationType
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    OrientationAvailabilityFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

ORIENTOR_EMAIL = "discount-orientor-e2e@example.com"
MEMBER_EMAIL = "discount-member-e2e@example.com"
DESKTOP = {"width": 1280, "height": 900}
PHONE = {"width": 390, "height": 844}


def _member_for(email: str) -> Member:
    user, _ = get_user_model().objects.get_or_create(username=email, defaults={"email": email})
    return Member.objects.filter(user=user).first() or MemberFactory(user=user)


def _guild(lead: Member | None = None) -> tuple[Guild, OrientationType]:
    guild = GuildFactory(name="Tech Guild", guild_lead=lead)
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
    return guild, OrientationTypeFactory(guild=guild, name="Basic Printer Orientation", price_cents=5000)


def _capture(page: Any, name: str, anchor: Any = None) -> None:
    folder = os.environ.get("CAPTURE_1856_DIR")
    if not folder:
        return
    Path(folder).mkdir(parents=True, exist_ok=True)
    for width, size in (("desktop", DESKTOP), ("phone", PHONE)):
        page.set_viewport_size(size)
        page.evaluate("(v) => { Alpine.$data(document.body).sidebarOpen = v; }", size is DESKTOP)
        if anchor is not None:
            page.wait_for_timeout(300)
            anchor.evaluate("el => el.scrollIntoView({block: 'center'})")
        for theme in ("dark", "light"):
            page.evaluate(
                "(t) => t === 'light' ? document.documentElement.setAttribute('data-theme', 'light')"
                " : document.documentElement.removeAttribute('data-theme')",
                theme,
            )
            page.wait_for_timeout(300)
            page.screenshot(path=str(Path(folder) / f"1856-{name}-{width}-{theme}.png"))
    page.set_viewport_size(DESKTOP)
    page.evaluate("() => document.documentElement.removeAttribute('data-theme')")


def describe_discounted_orientation_times():
    def it_lets_an_orientor_set_a_percent_off_time(page, live_server, login_via_code):
        orientor = _member_for(ORIENTOR_EMAIL)
        guild, orientation_type = _guild(orientor)
        free = OrientationTypeFactory(guild=guild, name="Space Tour", price_cents=0)
        rule = OrientationAvailabilityFactory(
            guild=guild,
            orientation_type=orientation_type,
            orienter=orientor,
            weekday=(timezone.localdate() + timedelta(days=3)).weekday(),
            start_time=time(10),
            end_time=time(12),
        )
        login_via_code(ORIENTOR_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hours:my_hours')}")
        page.locator("[data-hours-set-edit]").first.click()

        lead = f"weekly-0-guild-{guild.pk}-"
        control = page.locator("[data-hours-weekly] [data-price-terms]").first
        percent = page.locator(f'input[name="{lead}percent_off"]').first
        suggested = page.locator(f'input[name="{lead}sliding_suggested"]').first
        control.wait_for(state="visible")
        assert percent.is_hidden() and suggested.is_hidden()

        picker = page.locator(f'select[name="{lead}orientation_type"]').first
        control.get_by_text("Sliding scale").click()
        suggested.wait_for(state="visible")
        assert percent.is_hidden()
        control.get_by_text("Percent off", exact=True).first.click()
        percent.wait_for(state="visible")
        assert suggested.is_hidden()
        # Nothing is posted, and nothing refused, until there is a number to save.
        page.wait_for_function("(name) => document.activeElement.name === name", arg=f"{lead}percent_off")
        page.wait_for_function("() => document.querySelector('[data-guild-autosave]').plGuildAutosave.pending === 0")
        assert page.get_by_text("Couldn't save that").count() == 0

        with page.expect_response(
            lambda r: (
                r.url.endswith("/hours/save/")
                and r.status == 200
                and f'name="{lead}percent_off"\r\n\r\n50\r\n'.encode() in (r.request.post_data_buffer or b"")
            )
        ):
            percent.fill("50")
            percent.blur()
        saved = OrientationAvailability.objects.get(pk=rule.pk)
        assert (saved.price_kind, saved.percent_off) == ("percent", 50)
        assert "50% off" in page.locator("[data-hours-set-kinds]").first.inner_text()
        _capture(page, "orientor-percent-off", control)

        picker.select_option(str(free.pk))
        control.wait_for(state="hidden")
        assert "50% off" not in page.locator("[data-hours-set-kinds]").first.inner_text()

        page.goto(f"{live_server.url}{reverse('hub_guild_orientations', args=[guild.pk])}")
        page.get_by_role("button", name="+ Add a one off").click()
        one_off = page.locator(f'form[action="{reverse("hub_guild_orientation_slot_add", args=[guild.pk])}"]')
        one_off.get_by_text("Sliding scale").click()
        one_off.locator('input[name="sliding_suggested"]').wait_for(state="visible")
        assert one_off.locator('input[name="percent_off"]').is_hidden()
        _capture(page, "one-off-sliding", one_off.locator("[data-price-terms]"))
        one_off.locator('select[name="orientation_type"]').select_option("")
        one_off.locator("[data-price-terms]").wait_for(state="hidden")

    def it_shows_a_member_the_discount_and_books_at_it(page, live_server, login_via_code):
        guild, orientation_type = _guild()
        start = (timezone.now() + timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
        regular, half, sliding = (
            OrientationSlotFactory(
                guild=guild,
                orientation_type=orientation_type,
                starts_at=start + timedelta(days=index),
                ends_at=start + timedelta(days=index, hours=1),
                **terms,
            )
            for index, terms in enumerate(
                (
                    {},
                    {"price_kind": "percent", "percent_off": 50},
                    {"price_kind": "sliding", "sliding_suggested_cents": 2500},
                )
            )
        )
        _member_for(MEMBER_EMAIL)
        login_via_code(MEMBER_EMAIL)
        page.set_viewport_size(DESKTOP)
        page.goto(f"{live_server.url}{reverse('hub_orientations')}")
        chips = page.locator(f"#orientation-type-{orientation_type.pk} [data-time-price]")
        assert chips.all_inner_texts() == ["50% off, $25", "Sliding scale, $25 suggested"]
        _capture(page, "member-card", chips.first)

        page.goto(f"{live_server.url}{reverse('hub_guild_detail', args=[guild.slug])}?tab=orientations")
        page.locator(f'button[\\@click*="book-slot-{sliding.pk}"]').first.click()
        amount = page.locator(f"#book-slot-{sliding.pk}-amount")
        amount.wait_for(state="visible")
        assert amount.input_value() == "25"
        _capture(page, "member-confirm-sliding")
        page.keyboard.press("Escape")
        amount.wait_for(state="hidden")
        _capture(page, "member-guild-page", page.locator("#guild-orientation [data-time-price]").first)

        page.locator(f'button[\\@click*="book-slot-{half.pk}"]').first.click()
        dialog = page.locator(".pl-modal-backdrop:visible")
        line = dialog.locator("[data-price-line]")
        line.wait_for(state="visible")
        assert line.inner_text() == "The regular price is $50. This time is 50% off, so you pay $25."
        _capture(page, "member-confirm-percent")

        landing = f"{live_server.url}{reverse('hub_orientations')}?stripe=1"
        with patch(
            "billing.stripe_utils.create_checkout_session", return_value={"id": "cs_e2e_1856", "url": landing}
        ) as checkout:
            dialog.get_by_role("button", name="Continue to Payment").click()
            page.wait_for_url("**?stripe=1")
        assert checkout.call_args.kwargs["amount_cents"] == 2500
        booking = OrientationBooking.objects.get(slot=half)
        assert (booking.regular_price_cents, booking.discount_percent) == (5000, 50)
        assert not regular.bookings.exists()
        assert orientations.change_options(booking) == []
