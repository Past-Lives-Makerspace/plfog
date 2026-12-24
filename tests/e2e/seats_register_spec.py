"""End-to-end: Who's Coming? on Register (#1671 part 1), in a real browser.

The rows are an Alpine component and the order's quote an HTMX refresh, and neither proves itself in a
Django client: the stepper adds and drops rows, Me hides for the others, the buyer's waiver goes when no
row is Me, a gift row shows its note, and the price summary quotes the whole order before one submit
writes every seat. Stripe is mocked in this process, which the live server shares.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import patch

from django.urls import reverse
from playwright.sync_api import Page, expect

from classes.models import Registration
from tests.classes.seat_orders import CHECKOUT, paid_class, seats_on


def _fill_buyer(page: Page) -> None:
    page.fill('#reg-form input[name="first_name"]', "Kristen")
    page.fill('#reg-form input[name="last_name"]', "Alvarez")
    page.fill('#reg-form input[name="email"]', "kristen@example.com")


def _fill_row(page: Page, index: int, first: str, last: str, email: str) -> None:
    page.fill(f'input[name="seat-{index}-first_name"]', first)
    page.fill(f'input[name="seat-{index}-last_name"]', last)
    page.fill(f'input[name="seat-{index}-email"]', email)


def describe_whos_coming():
    def it_books_three_seats_with_one_payment(live_server: Any, page: Page):
        seats_on(gifts=True)
        offering = paid_class()
        page.goto(f"{live_server.url}{offering.register_path}")
        _fill_buyer(page)

        more = page.get_by_role("button", name="One more seat")
        more.click()
        more.click()
        expect(page.locator(".pl-seat")).to_have_count(3)
        expect(page.locator("#reg-price-summary")).to_contain_text("Class × 3")
        expect(page.locator("#reg-submit-label")).to_have_text("$135.00")

        _fill_row(page, 1, "Jordan", "Reyes", "jordan.reyes@example.com")
        _fill_row(page, 2, "Sam", "Okafor", "sam.okafor@example.com")
        page.check('input[name="seat-2-is_gift"]')
        page.fill('textarea[name="seat-2-message"]', "Wear boots.")
        page.fill('#reg-form input[name="liability_signature"]', "Kristen Alvarez")
        page.check('#reg-form input[name="accepts_liability"]')

        landing = reverse("classes:register_success", kwargs=offering.register_kwargs) + "?order=1"
        with patch(CHECKOUT, return_value={"id": "cs_e2e", "url": f"{live_server.url}{landing}"}) as mock_checkout:
            page.locator('#reg-form button[type="submit"]').click()
            expect(page).to_have_url(re.compile(r"order=1"))

        assert mock_checkout.call_args.kwargs["amount_cents"] == 13500
        rows = list(offering.registrations.order_by("pk"))
        assert [row.email for row in rows] == [
            "kristen@example.com",
            "jordan.reyes@example.com",
            "sam.okafor@example.com",
        ]
        assert {row.status for row in rows} == {Registration.Status.PENDING}
        assert rows[2].is_gift and rows[2].gift.message == "Wear boots."
        expect(page.get_by_text("Everyone you added gets their own email")).to_be_visible()

    def it_takes_the_buyers_waiver_away_when_no_seat_is_me(live_server: Any, page: Page):
        seats_on()
        offering = paid_class()
        page.goto(f"{live_server.url}{offering.register_path}")
        expect(page.locator(".reg-waiver").first).to_be_visible()

        page.get_by_role("button", name="Someone else").click()

        expect(page.locator(".reg-waiver").first).to_be_hidden()
        expect(page.get_by_text("No waiver for you to sign here.")).to_be_visible()

    def it_drops_a_row_and_the_count_with_it(live_server: Any, page: Page):
        seats_on()
        offering = paid_class()
        page.goto(f"{live_server.url}{offering.register_path}")
        page.get_by_role("button", name="One more seat").click()
        page.get_by_role("button", name="One more seat").click()
        expect(page.locator(".pl-stepper__value")).to_have_text("3")

        page.locator(".pl-seat").nth(1).get_by_role("button", name="Remove").click()

        expect(page.locator(".pl-seat")).to_have_count(2)
        expect(page.locator(".pl-stepper__value")).to_have_text("2")
        expect(page.locator("#reg-price-summary")).to_contain_text("Class × 2")

    def it_keeps_the_people_per_seat_line_true_as_seats_are_added(live_server: Any, page: Page):
        seats_on()
        offering = paid_class(people_per_signup=2)
        page.goto(f"{live_server.url}{offering.register_path}")
        note = page.locator(".pl-seats-count + .reg-people")
        expect(note).to_have_text("1 seat covers 2 people")

        page.get_by_role("button", name="Add Another Seat").click()

        expect(page.locator(".pl-stepper__value")).to_have_text("2")
        expect(page.locator("#reg-price-summary")).to_contain_text("$45.00 per seat")
        expect(note).to_be_visible()
