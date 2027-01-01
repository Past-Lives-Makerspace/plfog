"""Buying a class with price options (#1842 part 2): what is charged, what is kept, and who gets the last places."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.emails import send_registration_confirmation
from classes.factories import DiscountCodeFactory
from classes.forms import RegistrationForm
from classes.models import ClassOffering, ClassPriceOption, Registration
from classes.webhook_handlers import handle_checkout_session_completed
from tests.classes.price_options import add_option, me, options_class, signup
from tests.classes.seat_orders import (
    BUYER,
    CHECKOUT,
    EXPIRE,
    JORDAN,
    checkout_session,
    order,
    paid_class,
    paid_event,
    seats_on,
)

pytestmark = pytest.mark.django_db

RETRIEVE = "billing.stripe_utils.retrieve_checkout_session"


@pytest.fixture
def checkout() -> Any:
    with patch(CHECKOUT) as mock:
        mock.return_value = checkout_session("cs_one")
        yield mock


def _price_summary(page: str) -> str:
    """The part of Register that is swapped when a buyer picks another option."""
    return page.split('id="reg-price-summary"')[1].split('id="reg-form"')[0]


def _errors(response: Any) -> list[str]:
    form = response.context["form"]
    return [str(error) for found in form.errors.values() for error in found]


def describe_the_register_page():
    def it_lists_each_option_and_starts_on_the_first(client: Client):
        offering, walnut = options_class()
        response = client.get(offering.register_path)
        html = response.content.decode()
        assert response.context["form"].choice.name == "Pine frame"
        assert html.count('name="price_option"') == 2
        assert "Two canvases, one walnut frame" in html
        assert f'value="{walnut.pk}"' in html

    def it_starts_on_the_option_in_the_link_and_quotes_it(client: Client):
        offering, walnut = options_class()
        response = client.get(offering.register_path, {"price_option": walnut.pk})
        assert response.context["quoted_price_cents"] == 15000
        assert "[name=price_option]" in response.context["form"].refresh_include

    def it_does_not_ask_on_a_class_with_one_price(client: Client):
        response = client.get(paid_class().register_path)
        assert 'name="price_option"' not in response.content.decode()

    def it_offers_the_waitlist_for_an_option_that_no_longer_fits(client: Client):
        offering, walnut = options_class(capacity=1)
        ClassOffering.objects.filter(pk=offering.pk).update(capacity=2)
        signup(offering)
        response = client.get(offering.register_path, {"price_option": walnut.pk})
        assert response.context["form"].choice.name == "Pine frame"
        assert f"?waitlist=1&amp;price_option={walnut.pk}" in response.content.decode()

    def it_is_the_waitlist_once_no_option_fits(client: Client):
        offering, _walnut = options_class(capacity=3, people_per_signup=2)
        signup(offering)
        assert client.get(offering.register_path).context["is_waitlist"] is True


def describe_paying():
    def it_charges_the_option_and_keeps_what_was_agreed(checkout, client: Client):
        offering, walnut = options_class()
        response = client.post(offering.register_path, me(walnut))
        assert response.status_code == 302
        kwargs = checkout.call_args.kwargs
        assert kwargs["amount_cents"] == 15000
        assert kwargs["product_name"] == "Intro to Blacksmithing: Walnut frame (2 people)"
        # The instructor changes the option, then takes it off sale, before the payment lands.
        walnut.name, walnut.price_cents, walnut.people, walnut.included = "Gold frame", 99900, 5, "Gold"
        walnut.removed_at = timezone.now()
        walnut.save()
        handle_checkout_session_completed(paid_event(checkout))
        row = Registration.objects.get()
        assert row.status == Registration.Status.CONFIRMED
        assert row.amount_paid_cents == row.option_price_cents == 15000
        assert (row.option_name, row.places) == ("Walnut frame", 2)
        assert row.option_included == "Two canvases, one walnut frame"
        assert offering.spots_remaining == 8

    def it_takes_the_sale_and_the_code_off_the_option(checkout, client: Client):
        offering, walnut = options_class(
            sale_enabled=True, sale_kind="fixed", sale_amount_cents=3000, sale_allow_discount_codes=True
        )
        DiscountCodeFactory(code="HALF", discount_pct=50)
        client.post(offering.register_path, me(walnut, discount_code="HALF"))
        assert checkout.call_args.kwargs["amount_cents"] == 6000

    def it_shows_the_options_full_price_beside_its_sale(client: Client):
        offering, walnut = options_class(sale_enabled=True, sale_kind="percent", sale_percent=10)
        response = client.get(offering.register_path, {"price_option": walnut.pk})
        assert '<span class="reg-was">$150</span> $135' in response.content.decode()

    def it_asks_for_a_pick(client: Client):
        offering, walnut = options_class()
        data = me(walnut)
        del data["price_option"]
        assert _errors(client.post(offering.register_path, data)) == ["Pick an option."]

    def it_refuses_an_option_taken_off_sale_since(client: Client):
        offering, walnut = options_class()
        add_option(offering, name="Oak frame")
        walnut.removed_at = timezone.now()
        walnut.save()
        response = client.post(offering.register_path, me(walnut))
        assert _errors(response) == ["That option is no longer offered. Pick another."]
        assert not Registration.objects.exists()

    def it_refuses_a_pair_when_one_spot_is_left(client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering)
        response = client.post(offering.register_path, me(walnut))
        assert _errors(response) == [
            "Only 1 spot is left and Walnut frame needs 2. Pick another option, or join the waitlist for it."
        ]

    def it_reads_the_places_again_under_the_lock(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        real = RegistrationForm.is_valid

        def slow(form: RegistrationForm) -> bool:
            ok = real(form)
            signup(offering, walnut, email="faster@example.com")
            return ok

        with patch.object(RegistrationForm, "is_valid", slow):
            response = client.post(offering.register_path, me(walnut))
        assert response.status_code == 200
        assert "This class is sold out." in response.content.decode()
        assert Registration.objects.count() == 1
        checkout.assert_not_called()

    @pytest.mark.postgres_only
    def it_locks_the_class_before_it_counts_and_writes(checkout, client: Client):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        offering, walnut = options_class(capacity=2)
        with CaptureQueriesContext(connection) as queries:
            client.post(offering.register_path, me(walnut))
        sql = [query["sql"] for query in queries.captured_queries]
        lock = next(i for i, q in enumerate(sql) if "FOR UPDATE" in q and '"classes_classoffering"' in q)
        insert = next(i for i, q in enumerate(sql) if q.startswith('INSERT INTO "classes_registration" '))
        count = max(i for i, q in enumerate(sql[:insert]) if "SUM(" in q)
        assert lock < count < insert


def describe_going_back_before_paying():
    @pytest.fixture
    def unpaid(checkout, client: Client) -> tuple[ClassOffering, Any, Registration]:
        offering, walnut = options_class(capacity=2)
        client.post(offering.register_path, me(None))
        return offering, walnut, Registration.objects.get()

    def _open(status: str = "open", payment_status: str = "unpaid") -> dict[str, Any]:
        url = "https://checkout.stripe.com/c/pay/cs_one"
        return {"status": status, "payment_status": payment_status, "amount_total": 10000, "url": url}

    def it_goes_back_to_the_same_page_for_the_same_option(unpaid, checkout, client: Client):
        offering, _walnut, _row = unpaid
        with patch(RETRIEVE, return_value=_open()):
            response = client.post(offering.register_path, me(None))
        assert response.url.endswith("cs_one")
        assert checkout.call_count == 1

    def it_changes_the_option_counting_the_place_already_held(unpaid, checkout, client: Client):
        offering, walnut, row = unpaid
        checkout.return_value = checkout_session("cs_two")
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE) as expire:
            response = client.post(offering.register_path, me(walnut))
        expire.assert_called_once_with(session_id="cs_one")
        assert response.url.endswith("cs_two")
        assert checkout.call_args.kwargs["amount_cents"] == 15000
        row.refresh_from_db()
        assert (row.option_name, row.places, row.option_price_cents) == ("Walnut frame", 2, 15000)

    def it_starts_on_the_option_already_held(unpaid, client: Client):
        offering, walnut, row = unpaid
        row.take_choice(offering.price_choices[1])
        row.save()
        response = client.get(offering.register_path, {"email": row.email})
        assert response.context["form"].choice.pk == walnut.pk

    def it_keeps_the_first_option_when_the_places_are_gone(unpaid, checkout, client: Client):
        offering, walnut, row = unpaid
        signup(offering)
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE) as expire:
            response = client.post(offering.register_path, me(walnut))
        assert response.url == offering.register_path
        expire.assert_not_called()
        row.refresh_from_db()
        assert row.option_name == "Pine frame"

    def it_keeps_the_first_option_when_the_places_go_while_it_asks_stripe(unpaid, client: Client):
        offering, walnut, row = unpaid

        def someone_else(**_: Any) -> dict[str, Any]:
            signup(offering)
            return _open()

        with patch(RETRIEVE, side_effect=someone_else), patch(EXPIRE) as expire:
            client.post(offering.register_path, me(walnut))
        expire.assert_not_called()
        row.refresh_from_db()
        assert row.option_name == "Pine frame"

    def it_opens_the_new_page_even_when_the_old_one_will_not_close(unpaid, checkout, client: Client):
        offering, walnut, row = unpaid
        checkout.return_value = checkout_session("cs_two")
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE, side_effect=RuntimeError):
            response = client.post(offering.register_path, me(walnut))
        assert response.url.endswith("cs_two")

    def it_keeps_the_first_option_while_a_bank_payment_is_on_its_way(unpaid, checkout, client: Client):
        offering, walnut, row = unpaid
        with patch(RETRIEVE, return_value=_open("complete")):
            client.post(offering.register_path, me(walnut))
        assert checkout.call_count == 1
        row.refresh_from_db()
        assert row.option_name == "Pine frame"

    def it_goes_back_to_the_class_price_when_the_options_are_gone(unpaid, checkout, client: Client):
        offering, walnut, row = unpaid
        walnut.removed_at = timezone.now()
        walnut.save()
        with patch(RETRIEVE, return_value=_open("expired")):
            client.post(offering.register_path, me(None))
        row.refresh_from_db()
        assert (row.option_name, row.option_price_cents, row.places) == ("", None, 1)


def describe_several_seats():
    def it_gives_every_seat_the_one_option(checkout, client: Client):
        seats_on()
        offering, walnut = options_class(capacity=5)
        response = client.post(offering.register_path, order("me", JORDAN, price_option=str(walnut.pk)))
        assert response.status_code == 302
        assert checkout.call_args.kwargs["amount_cents"] == 30000
        assert checkout.call_args.kwargs["product_name"].endswith("Walnut frame (2 people) × 2")
        assert {row.option_name for row in Registration.objects.all()} == {"Walnut frame"}
        assert offering.spots_remaining == 1
        handle_checkout_session_completed(paid_event(checkout))
        receipt = next(m for m in mail.outbox if m.subject.startswith("Your receipt"))
        assert "Walnut frame (2 people) x 2: $300.00" in receipt.body

    def it_offers_as_many_seats_as_the_option_leaves_room_for(client: Client):
        seats_on()
        offering, walnut = options_class(capacity=5)
        form = client.get(offering.register_path, {"price_option": walnut.pk}).context["form"]
        assert form.seat_cap == 2
        assert form.seats_state()["people"] == 2

    def it_refuses_more_people_than_there_are_spots(client: Client):
        seats_on()
        offering, walnut = options_class(capacity=3)
        response = client.post(offering.register_path, order("me", JORDAN, price_option=str(walnut.pk)))
        assert _errors(response) == [
            "Only 3 spots are left and this order needs 4. Lower the number of seats or pick another option."
        ]

    def it_reads_the_spots_again_under_the_lock(client: Client):
        seats_on()
        offering, walnut = options_class(capacity=4)
        real = RegistrationForm.is_valid

        def slow(form: RegistrationForm) -> bool:
            ok = real(form)
            signup(offering)
            return ok

        with patch.object(RegistrationForm, "is_valid", slow):
            response = client.post(offering.register_path, order("me", JORDAN, price_option=str(walnut.pk)))
        assert "Only 3 spots are left" in response.content.decode()
        assert Registration.objects.count() == 1


def describe_the_waitlist():
    def it_keeps_the_option_picked_when_joining(client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering, walnut)
        page = client.get(f"{offering.register_path}?waitlist=1").content.decode()
        assert "data-option-waitlist" in page
        assert "Join the Waitlist</span>" in page
        client.post(f"{offering.register_path}?waitlist=1", me(walnut))
        row = Registration.objects.get(status=Registration.Status.WAITLISTED)
        assert (row.option_name, row.option_price_cents) == ("Walnut frame", 15000)
        assert "Your option: Walnut frame (2 people)" in mail.outbox[-1].body

    @pytest.mark.parametrize(
        ("taken", "people", "line"),
        [
            (3, 2, "1 spot left. This option needs 2."),
            (2, 3, "2 spots left. This option needs 3."),
            (0, 5, "4 spots left. This option needs 5."),
        ],
    )
    def it_says_how_many_spots_an_option_that_does_not_fit_needs(client: Client, taken: int, people: int, line: str):
        offering, walnut = options_class(capacity=4)
        ClassPriceOption.objects.filter(pk=walnut.pk).update(people=people)
        for _ in range(taken):
            signup(offering)
        page = client.get(offering.register_path, {"waitlist": "1", "price_option": walnut.pk}).content.decode()
        assert line in page
        assert "Only " not in _price_summary(page)

    def it_keeps_the_usual_line_when_the_option_picked_fits(client: Client):
        offering, _walnut = options_class(capacity=2)
        signup(offering)
        for query in ({}, {"waitlist": "1", "price_option": "standard"}):
            page = client.get(offering.register_path, query).content.decode()
            assert "Only 1 spot left" in _price_summary(page)
            assert "data-option-too-big" not in page

    def it_never_says_so_to_someone_already_holding_the_option(checkout, client: Client):
        offering, walnut = options_class(capacity=3)
        client.post(offering.register_path, me(walnut))
        response = client.get(offering.register_path, {"price_option": walnut.pk, "email": BUYER["email"]})
        assert response.context["form"].holds_seat
        assert "data-option-too-big" not in response.content.decode()

    def it_says_on_the_class_page_when_no_option_fits_what_is_left(client: Client):
        offering, _walnut = options_class(capacity=3, people_per_signup=2)
        signup(offering)
        page = " ".join(client.get(offering.public_path).content.decode().split())
        assert "1 spot left. The smallest option needs&nbsp;2." in page
        assert "Only 1 spot left" not in page

    def it_charges_a_claim_the_price_agreed_when_joining(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        row = signup(
            offering,
            walnut,
            status=Registration.Status.WAITLISTED,
            waitlist_notified_at=timezone.now(),
            email="kristen@example.com",
        )
        walnut.price_cents = 20000
        walnut.removed_at = timezone.now()
        walnut.save()
        url = f"{offering.register_path}?waitlist_token={row.self_serve_token}"
        page = client.get(url)
        assert "data-claimed-option" in page.content.decode()
        assert page.context["quoted_price_cents"] == 15000
        client.post(url, me(None))
        assert checkout.call_args.kwargs["amount_cents"] == 15000
        row.refresh_from_db()
        assert (row.status, row.option_name, row.places) == (Registration.Status.PENDING, "Walnut frame", 2)

    def it_lets_someone_who_joined_before_the_options_pick_one(checkout, client: Client):
        offering = paid_class(price_cents=10000)
        row = signup(offering, status=Registration.Status.WAITLISTED, email="kristen@example.com")
        walnut = add_option(offering)
        client.post(f"{offering.register_path}?waitlist_token={row.self_serve_token}", me(walnut))
        row.refresh_from_db()
        assert (row.option_name, row.places) == ("Walnut frame", 2)

    def it_keeps_their_place_when_a_pair_no_longer_fits(client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering)
        row = signup(
            offering,
            walnut,
            status=Registration.Status.WAITLISTED,
            waitlist_notified_at=timezone.now(),
            email="kristen@example.com",
        )
        url = f"{offering.register_path}?waitlist_token={row.self_serve_token}"
        assert _errors(client.post(url, me(None))) == [
            "Only 1 spot is left and your option needs 2. You keep your place on the waitlist."
        ]
        row.refresh_from_db()
        assert row.status == Registration.Status.WAITLISTED

    def it_keeps_their_place_when_the_spots_go_under_the_lock(client: Client):
        offering, walnut = options_class(capacity=2)
        row = signup(
            offering,
            walnut,
            status=Registration.Status.WAITLISTED,
            waitlist_notified_at=timezone.now(),
            email="kristen@example.com",
        )
        real = RegistrationForm.is_valid

        def slow(form: RegistrationForm) -> bool:
            ok = real(form)
            signup(offering)
            return ok

        with patch.object(RegistrationForm, "is_valid", slow):
            response = client.post(f"{offering.register_path}?waitlist_token={row.self_serve_token}", me(None))
        assert "You keep your place on the waitlist." in response.content.decode()
        row.refresh_from_db()
        assert row.status == Registration.Status.WAITLISTED


def describe_what_people_read():
    def it_names_the_option_in_the_confirmation_and_on_their_page(client: Client):
        offering, walnut = options_class()
        row = signup(offering, walnut)
        send_registration_confirmation(row)
        assert "Walnut frame (2 people).\nTwo canvases, one walnut frame" in mail.outbox[-1].body
        page = client.get(reverse("classes:my_registration", args=[row.self_serve_token])).content.decode()
        assert "data-price-option" in page

    def it_lists_the_options_on_the_class_page_and_from_on_the_card(client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering)
        page = client.get(offering.public_path).content.decode()
        assert "From $100" in page
        assert "Needs 2 spots." in page
        assert f"price_option={walnut.pk}" in page
        assert "Each spot is for" not in page
        assert "From $100" in client.get(reverse("classes:public_list")).content.decode()

    def it_offers_the_waitlist_when_a_spot_is_left_and_no_option_fits(client: Client):
        offering, _walnut = options_class(capacity=3, people_per_signup=2)
        signup(offering)
        assert "cp-detail__cta--waitlist" in client.get(offering.public_path).content.decode()

    def it_finds_the_class_by_any_of_its_prices(client: Client):
        offering, _walnut = options_class()
        for query, found in (({"min_price": "140"}, True), ({"min_price": "110", "max_price": "140"}, False)):
            html = client.get(reverse("classes:public_list"), query).content.decode()
            assert (offering.public_path in html) is found

    def it_gives_search_engines_one_named_offer_each():
        offering, _walnut = options_class()
        event = offering.booking_event_json_ld(3)
        assert event is not None
        assert [(o["name"], o["price"]) for o in event["offers"]] == [
            ("Pine frame", "100.00"),
            ("Walnut frame", "150.00"),
        ]
        assert all(o["url"].endswith(offering.register_path) for o in event["offers"])
        offering.spots_left = 3
        course = offering.class_record.course_json_ld(offering, [offering], register_links=True)
        assert [o["category"] for o in course["offers"]] == ["Paid", "Paid"]
