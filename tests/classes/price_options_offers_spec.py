"""A price agreed on the waitlist is kept only while a place is really offered (#1842 part 2)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from classes.models import ClassOffering, CmsActivity, Registration
from classes.webhook_handlers import handle_checkout_session_completed
from tests.classes.price_options import choice, expired_claim, me, options_class, signup
from tests.classes.seat_orders import CHECKOUT, EXPIRE, checkout_session, paid_class, paid_event

pytestmark = pytest.mark.django_db

RETRIEVE = "billing.stripe_utils.retrieve_checkout_session"
Status = Registration.Status
WAITING = Status.WAITLISTED
ME = "kristen@example.com"


@pytest.fixture
def checkout() -> Any:
    with patch(CHECKOUT) as mock:
        mock.return_value = checkout_session("cs_one")
        yield mock


def _open() -> dict[str, Any]:
    return {"id": "cs_one", "status": "open", "payment_status": "unpaid", "amount_total": 1, "url": "https://x.test"}


def _link(row: Registration) -> str:
    return f"{row.class_offering.register_path}?waitlist_token={row.self_serve_token}"


def _dearer(offering: ClassOffering, walnut: Any) -> None:
    walnut.price_cents = 20000
    walnut.save()


def describe_the_price_agreed_on_the_waitlist():
    @pytest.mark.parametrize("told", [None, expired_claim])
    def it_is_todays_price_without_a_live_offer(told: Any, checkout, client: Client):
        offering, walnut = options_class()
        row = signup(offering, walnut, status=WAITING, email=ME, waitlist_notified_at=told and told())
        _dearer(offering, walnut)
        assert client.get(_link(row)).context["form"].claimed_choice is None
        client.post(_link(row), me(walnut))
        assert checkout.call_args.kwargs["amount_cents"] == 20000
        row.refresh_from_db()
        assert (row.status, row.option_price_cents) == (Status.PENDING, 20000)
        assert offering.registrations.count() == 1

    def it_is_kept_while_the_offer_lasts(checkout, client: Client):
        offering, walnut = options_class()
        row = signup(offering, walnut, status=WAITING, email=ME, waitlist_notified_at=timezone.now())
        _dearer(offering, walnut)
        client.post(_link(row), me(walnut))
        assert checkout.call_args.kwargs["amount_cents"] == 15000


def describe_the_cutoff():
    @pytest.fixture(params=["options", "one price"])
    def closed(request: Any) -> ClassOffering:
        fields = {"registration_cutoff_hours": 24 * 8}
        return options_class(**fields)[0] if request.param == "options" else paid_class(**fields)

    @pytest.mark.parametrize("told", [None, expired_claim])
    def it_holds_for_a_link_without_a_live_offer(told: Any, closed, checkout, client: Client):
        row = signup(closed, status=WAITING, email=ME, waitlist_notified_at=told and told())
        response = client.post(_link(row), me(None))
        assert response.url == closed.public_path
        row.refresh_from_db()
        assert row.status == WAITING

    def it_lets_a_live_offer_through(closed, checkout, client: Client):
        row = signup(closed, status=WAITING, email=ME, waitlist_notified_at=timezone.now())
        assert client.post(_link(row), me(None)).url == checkout.return_value["url"]


def describe_a_link_without_an_offer_on_a_full_class():
    def it_keeps_them_on_the_waitlist(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering, walnut)
        row = signup(offering, walnut, status=WAITING, email=ME)
        client.post(_link(row), me(walnut))
        row.refresh_from_db()
        assert row.status == WAITING
        checkout.assert_not_called()


def describe_places_offered_to_someone_else():
    def it_does_not_give_them_to_a_link_without_an_offer(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering, walnut, status=WAITING, waitlist_notified_at=timezone.now())
        row = signup(offering, walnut, status=WAITING, email=ME)
        response = client.post(_link(row), me(walnut))
        assert "offered to someone on the waitlist" in response.content.decode()
        row.refresh_from_db()
        assert row.status == WAITING

    def it_does_not_give_them_to_a_signup_changing_to_a_bigger_option(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        client.post(offering.register_path, me(None))
        signup(offering, status=WAITING, waitlist_notified_at=timezone.now())
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE) as expire:
            client.post(offering.register_path, me(walnut))
        assert Registration.objects.get(email=ME).option_name == "Pine frame"
        expire.assert_not_called()

    def it_lets_a_signup_change_within_what_it_holds(checkout, client: Client):
        offering, walnut = options_class(capacity=3)
        client.post(offering.register_path, me(walnut))
        signup(offering, status=WAITING, waitlist_notified_at=timezone.now())
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE):
            client.post(offering.register_path, me(None))
        assert Registration.objects.get(email=ME).option_name == "Pine frame"

    def it_never_makes_two_live_offers_block_each_other(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering, walnut, status=WAITING, waitlist_notified_at=timezone.now())
        row = signup(offering, walnut, status=WAITING, email=ME, waitlist_notified_at=timezone.now())
        client.post(_link(row), me(walnut))
        row.refresh_from_db()
        assert row.status == Status.PENDING


def describe_joining_the_waitlist():
    def it_is_refused_for_an_option_with_room(checkout, client: Client):
        offering, walnut = options_class()
        response = client.post(f"{offering.register_path}?waitlist=1", me(walnut))
        assert "still has room" in response.content.decode()
        assert not Registration.objects.exists()

    def it_takes_an_option_that_no_longer_fits(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        signup(offering)
        client.post(f"{offering.register_path}?waitlist=1", me(walnut))
        assert Registration.objects.get(email=ME).status == WAITING


def describe_claiming_twice_at_once():
    def it_takes_a_class_with_one_price_once(checkout, client: Client):
        offering = paid_class()
        row = signup(offering, status=WAITING, email=ME, waitlist_notified_at=timezone.now())
        from classes.forms import RegistrationForm

        real = RegistrationForm.is_valid

        def first_click_wins(form: RegistrationForm) -> bool:
            ok = real(form)
            Registration.objects.update(status=Status.CONFIRMED)
            return ok

        with patch.object(RegistrationForm, "is_valid", first_click_wins):
            response = client.post(_link(row), me(None))
        assert row.self_serve_token in response.url
        row.refresh_from_db()
        assert row.status == Status.CONFIRMED
        checkout.assert_not_called()

    def it_sends_a_claim_changed_in_another_tab_back_to_the_page_that_can_pay(checkout, client: Client):
        offering, walnut = options_class()
        row = signup(offering, walnut, status=WAITING, email=ME, waitlist_notified_at=timezone.now())

        def slow(**_: Any) -> dict[str, str]:
            Registration.objects.update(stripe_session_id="cs_other")
            return checkout_session("cs_one")

        checkout.side_effect = slow
        with patch(EXPIRE):
            response = client.post(_link(row), me(walnut))
        assert response.url == f"{offering.register_path}?price_option={walnut.pk}"


def describe_a_payment_for_an_option_with_no_room_left():
    def it_is_only_noted_on_a_signup_still_unpaid(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        client.post(offering.register_path, me(walnut))
        event = paid_event(checkout, payment_intent="pi_old")
        row = Registration.objects.get()
        row.take_choice(choice(offering))
        row.stripe_session_id, row.amount_paid_cents = "cs_two", 10000
        row.save()
        signup(offering)
        with patch("classes.webhook_handlers.send_orphaned_payment_alert") as alert:
            handle_checkout_session_completed(event)
            handle_checkout_session_completed(event)
        alert.assert_called_once()
        row.refresh_from_db()
        assert (row.status, row.stripe_payment_id, row.amount_paid_cents) == (Status.PENDING, "", 10000)
        noted = CmsActivity.objects.get(kind=CmsActivity.Kind.DUPLICATE_PAYMENT, registration=row)
        assert (noted.payload["payment_intent"], noted.payload["amount_cents"]) == ("pi_old", 15000)
