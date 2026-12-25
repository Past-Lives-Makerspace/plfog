"""The orientation discounts report in a real browser (#1856, part 3).

A guild lead opens Discounts from Orientations, picks a month, then a discount type, reads the totals
for just those, and downloads the same bookings as a CSV. On a phone the tab is in the section picker,
where it is a link beside buttons that switch panes.
"""

from __future__ import annotations

import csv
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from membership.models import Member, OrientationBooking
from tests.e2e.names import exact
from tests.membership.factories import (
    GuildFactory,
    MemberFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

LEAD_EMAIL = "discounts-lead-e2e@example.com"


def _lead() -> Member:
    user, _ = get_user_model().objects.get_or_create(username=LEAD_EMAIL, defaults={"email": LEAD_EMAIL})
    return Member.objects.filter(user=user).first() or MemberFactory(user=user)


def _last_month() -> datetime:
    """Noon on the 10th of last month, in Portland time."""
    first = timezone.localtime().replace(day=1, hour=12, minute=0, second=0, microsecond=0)
    return (first - timedelta(days=1)).replace(day=10)


def _seed(lead: Member) -> None:
    lathe = OrientationTypeFactory(guild=GuildFactory(name="Woodshop", guild_lead=lead), name="Lathe", price_cents=5000)
    elsewhere = OrientationTypeFactory(guild=GuildFactory(name="Ceramics"), name="Wheel", price_cents=5000)

    def _give(orientation_type: Any, name: str, kind: str, paid: int, at: datetime) -> None:
        OrientationBookingFactory(
            slot=OrientationSlotFactory(orientation_type=orientation_type, guild=orientation_type.guild),
            member=MemberFactory(full_legal_name=name),
            status=OrientationBooking.Status.CONFIRMED,
            regular_price_cents=5000,
            discount_kind=kind,
            discount_percent=50 if kind == "percent" else None,
            amount_paid_cents=paid,
            paid_at=at if paid else None,
            confirmed_at=at,
        )

    _give(lathe, "Wren Ashdown", "percent", 2500, _last_month())
    _give(lathe, "Ivy Marsh", "sliding", 1000, _last_month())
    _give(lathe, "Sol Reyes", "sliding", 0, _last_month())
    _give(elsewhere, "Not Theirs", "sliding", 0, _last_month())


def _total(page: Any, key: str) -> str:
    return page.locator(f'[data-total="{key}"]').inner_text()


def describe_the_discounts_tab():
    def it_reports_a_leads_month_by_type_and_downloads_it(page, live_server, login_via_code, tmp_path: Path):
        _seed(_lead())
        login_via_code(LEAD_EMAIL)
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(f"{live_server.url}{reverse('hub_orientations')}")
        page.get_by_role("tab", name=exact("Discounts")).click()
        page.wait_for_url(f"**{reverse('hub_orientation_discounts')}")
        page.locator("[data-discounts-report-empty]").wait_for()

        month = f"{_last_month():%Y-%m}"
        page.locator("#discounts-report-month").select_option(month)
        page.wait_for_url(re.compile(rf"month={month}"))
        page.locator("[data-discounts-report-totals]").wait_for()
        assert (_total(page, "bookings"), _total(page, "discount"), _total(page, "paid")) == ("3", "$115", "$35")
        assert page.get_by_text("Not Theirs").count() == 0

        page.locator("#discounts-report-kind").select_option(label="Sliding scale time")
        page.wait_for_url(re.compile(r"kind=sliding"))
        page.wait_for_function("document.querySelector('[data-total=bookings]')?.innerText === '2'")
        assert f"month={month}" in page.url
        assert (_total(page, "discount"), _total(page, "paid")) == ("$90", "$10")
        assert page.locator("#discounts-report-kind").input_value() == "sliding"
        assert page.locator("[data-discount-row]").count() == 2

        with page.expect_download() as download:
            page.locator("[data-discounts-report-csv]").click()
        assert download.value.suggested_filename == f"orientation-discounts-{month}.csv"
        saved = tmp_path / "discounts.csv"
        download.value.save_as(saved)
        with saved.open(newline="") as file:
            rows = list(csv.DictReader(file))
        assert sorted((row["Member"], row["Paid"], row["Discount"]) for row in rows) == [
            ("Ivy Marsh", "10.00", "40.00"),
            ("Sol Reyes", "0.00", "50.00"),
        ]

    def it_is_in_the_section_picker_on_a_phone(page, live_server, login_via_code):
        _seed(_lead())
        login_via_code(LEAD_EMAIL)
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto(f"{live_server.url}{reverse('hub_orientations')}")
        picker = page.locator(".pl-tab-picker")
        picker.locator("summary").click()
        picker.get_by_role("button", name=exact("Discounts")).click()
        page.wait_for_url(f"**{reverse('hub_orientation_discounts')}")
        assert "4 of 4" in picker.locator("summary").inner_text()
        picker.locator("summary").click()
        picker.get_by_role("link", name=exact("Bookings")).click()
        page.locator("[data-bookings-pane=staff]").wait_for()

    @pytest.mark.parametrize("width", [800, 834, 911, 1024, 1100, 1280])
    def it_shows_every_column_beside_the_open_sidebar_on_a_tablet(page, live_server, login_via_code, width: int):
        lead = _lead()
        _seed(lead)
        long_names = OrientationTypeFactory(
            guild=GuildFactory(name="Metalworking and Blacksmithing Guild", guild_lead=lead),
            name="Oxyacetylene Certification and Forge Orientation",
            price_cents=1234550,
        )
        OrientationBookingFactory(
            slot=OrientationSlotFactory(orientation_type=long_names, guild=long_names.guild),
            member=MemberFactory(full_legal_name="Maximiliana Wolfeschlegelsteinhausenberger Featherstonehaugh"),
            status=OrientationBooking.Status.CONFIRMED,
            regular_price_cents=1234550,
            discount_kind="bill",
            amount_paid_cents=123450,
            paid_at=_last_month(),
        )
        login_via_code(LEAD_EMAIL)
        page.set_viewport_size({"width": width, "height": 1100})
        first = _last_month().replace(day=1) - timedelta(days=1)
        dates = f"start={first:%Y-%m-%d}&end={_last_month():%Y-%m-%d}"
        page.goto(f"{live_server.url}{reverse('hub_orientation_discounts')}?{dates}")
        page.locator("[data-discounts-bookings]").wait_for()
        assert page.locator(".hub-sidebar").bounding_box()["x"] == 0
        # .hub-content clips, so the page's own scroll width never shows a cut column: measure each piece in its card.
        cut = page.evaluate(
            """() => {
                const out = [];
                for (const card of document.querySelectorAll('.pl-report .hub-card, .pl-discounts-scroll')) {
                    const edge = card.getBoundingClientRect().right + 0.5;
                    const parts = card.querySelectorAll('table, td, th, a, button, select, input, .pl-report-tile__value');
                    for (const part of parts) {
                        const box = part.getBoundingClientRect();
                        if (box.width && box.right > edge) out.push(part.tagName + ' ' + part.textContent.trim().slice(0, 40));
                    }
                }
                const right = document.querySelector('.hub-content').getBoundingClientRect().right;
                for (const card of document.querySelectorAll('.pl-report > *')) {
                    if (card.getBoundingClientRect().right > right) out.push(card.className);
                }
                // Nor may an amount break across lines ("$22.5" over "0").
                for (const money of document.querySelectorAll('.pl-discounts-table__money')) {
                    const text = document.createRange();
                    text.selectNodeContents(money);
                    if (text.getClientRects().length > 1) out.push('wrapped ' + money.textContent);
                }
                return out;
            }"""
        )
        assert cut == []
        for wrapper in page.locator(".pl-discounts-scroll").all():
            assert wrapper.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert page.locator("[data-discount-row]", has_text="Oxyacetylene").get_by_text("$11,111").is_visible()
