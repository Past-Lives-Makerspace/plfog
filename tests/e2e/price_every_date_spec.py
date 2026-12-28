"""End-to-end: changing a live class's price opens the question of which dates get it (#1898)."""

from __future__ import annotations

from typing import Any

from django.urls import reverse
from playwright.sync_api import Page, expect

from classes.factories import InstructorFactory, UserFactory
from tests.classes.price_every_date_spec import _another_date, _price
from tests.classes.seat_orders import paid_class


def describe_a_price_change_on_a_class_with_two_dates():
    def it_asks_refuses_no_answer_and_reprices_every_date(live_server: Any, page: Page, login_via_code: Any):
        user = UserFactory(username="teacher@example.com", email="teacher@example.com")
        offering = paid_class(price_cents=18500, instructor=InstructorFactory(user=user))
        other = _another_date(offering)
        login_via_code("teacher@example.com")
        page.goto(f"{live_server.url}{reverse('classes:teach_class_edit', args=[offering.pk])}")
        price, question = page.locator('[name="price_cents"]'), page.locator("[data-price-scope]")
        expect(page.locator("[data-price-dates]")).to_contain_text(f"{other.short_dates}: $185")
        expect(question).to_be_hidden()
        price.fill("235")
        expect(question).to_be_visible()
        price.fill("185")
        expect(question).to_be_hidden()

        price.fill("235")
        page.get_by_role("button", name="Save", exact=True).click()
        expect(question.get_by_text("Choose which dates get the new price.")).to_be_visible()
        assert _price(offering) == 18500
        question.get_by_text("All upcoming dates").click()
        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Class updated.")).to_be_visible()
        assert (_price(offering), _price(other)) == (23500, 23500)
