"""End-to-end: price options (#1842 part 2) in a real browser.

The editor is an Alpine component posting one hidden field and the picker quotes through an HTMX refresh, so
neither proves itself in a Django client. Stripe is mocked in this process, which the live server shares.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import patch

from django.urls import reverse
from playwright.sync_api import Page, expect

from classes.factories import InstructorFactory, UserFactory
from tests.classes.price_options import options_class, signup
from tests.classes.seat_orders import CHECKOUT, paid_class, seats_on


def describe_picking_an_option():
    def it_quotes_the_option_picked_and_charges_it(live_server: Any, page: Page):
        seats_on()
        offering, walnut = options_class(capacity=5)
        page.goto(f"{live_server.url}{offering.register_path}")
        expect(page.locator("#reg-submit-label")).to_have_text("$100.00")

        page.locator(f'[data-price-option="{walnut.pk}"] label').click()
        expect(page.locator("#reg-submit-label")).to_have_text("$150.00")
        expect(page.locator(".pl-seats-count__left")).to_have_text(
            "1 seat covers 2 people. 3 of 5 spots left after yours"
        )
        expect(page.locator("[data-option-covers]")).to_contain_text("already covers 2 people")
        more = page.get_by_role("button", name="One more seat")
        more.click()
        expect(more).to_be_disabled()  # five spots hold two pairs
        page.get_by_role("button", name="One fewer seat").click()
        expect(page.locator("#reg-submit-label")).to_have_text("$150.00")

        page.fill('#reg-form input[name="first_name"]', "Kristen")
        page.fill('#reg-form input[name="last_name"]', "Alvarez")
        page.fill('#reg-form input[name="email"]', "kristen@example.com")
        page.fill('#reg-form input[name="liability_signature"]', "Kristen Alvarez")
        page.check('#reg-form input[name="accepts_liability"]')
        landing = reverse("classes:register_success", kwargs=offering.register_kwargs)
        with patch(CHECKOUT, return_value={"id": "cs_e2e", "url": f"{live_server.url}{landing}"}) as mock_checkout:
            page.locator('#reg-form button[type="submit"]').click()
            expect(page).to_have_url(re.compile(re.escape(landing)))
        assert mock_checkout.call_args.kwargs["amount_cents"] == 15000
        assert offering.registrations.get().option_name == "Walnut frame"

    def it_says_what_the_option_needs_as_the_pick_changes_on_the_waitlist(live_server: Any, page: Page):
        offering, walnut = options_class(capacity=2)
        signup(offering)
        page.goto(f"{live_server.url}{offering.register_path}?waitlist=1&price_option={walnut.pk}")
        summary = page.locator("#reg-price-summary")
        expect(summary).to_contain_text("1 spot left. This option needs 2.")
        page.locator('[data-price-option="standard"] label').click()
        expect(summary).to_contain_text("Only 1 spot left")
        page.locator(f'[data-price-option="{walnut.pk}"] label').click()
        expect(summary).to_contain_text("1 spot left. This option needs 2.")


def describe_setting_options_up():
    def it_adds_redraws_a_mistake_and_deletes_on_a_live_class(live_server: Any, page: Page, login_via_code: Any):
        user = UserFactory(username="teacher@example.com", email="teacher@example.com")
        offering = paid_class(price_cents=10000, instructor=InstructorFactory(user=user))
        login_via_code("teacher@example.com")
        edit = f"{live_server.url}{reverse('classes:teach_class_edit', args=[offering.pk])}"
        page.goto(edit)
        editor = page.locator("[data-price-options]")
        editor.get_by_role("button", name="+ Add a price option").click()
        editor.get_by_label("Name").nth(1).fill("Two people, walnut frame")
        editor.get_by_label("Price ($)").fill("0.50")
        editor.get_by_label("People").fill("2")
        page.get_by_role("button", name="Save", exact=True).click()
        expect(editor.get_by_text("Classes cost at least $1.00.")).to_be_visible()
        expect(editor.get_by_label("Name").nth(1)).to_have_value("Two people, walnut frame")

        editor.get_by_label("Price ($)").fill("150")
        page.get_by_role("button", name="Save", exact=True).click()
        expect(page.get_by_text("Class updated.")).to_be_visible()
        assert [choice.price_cents for choice in offering.price_choices] == [10000, 15000]

        page.goto(edit)
        editor.get_by_role("button", name="Delete this option").click()
        expect(page.get_by_text("Class updated.")).to_be_visible()
        assert not offering.has_price_options
