"""The price charged, the places held and the option recorded never disagree (#1842 part 2, security review).

Someone else's waitlist claim, a sale set after a price was agreed, and an older Checkout page paid after the
option changed: each could sell a seat for another option's price.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from billing.credit_spend import hold_for_registration
from classes.emails import send_orphaned_payment_alert
from classes.factories import DiscountCodeFactory
from classes.forms import RegistrationForm
from classes.models import ClassOffering, ClassSettings, CmsActivity, Registration
from classes.pricing import PriceChoice
from classes.webhook_handlers import handle_checkout_session_completed
from tests.classes.price_options import add_option, choice, instructor_of, me, options_class, signup
from tests.classes.seat_orders import (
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
WAITING = Registration.Status.WAITLISTED


@pytest.fixture
def checkout() -> Any:
    with patch(CHECKOUT) as mock:
        mock.return_value = checkout_session("cs_one")
        yield mock


def _open(session_id: str = "cs_one") -> dict[str, Any]:
    return {"id": session_id, "status": "open", "payment_status": "unpaid", "amount_total": 1, "url": "https://x.test"}


def describe_a_waitlist_claim():
    @pytest.fixture
    def claim() -> tuple[ClassOffering, Any, Registration, str]:
        """Kristen joined for the walnut frame at $150; it costs $200 now."""
        offering, walnut = options_class()
        row = signup(offering, walnut, status=WAITING, email="kristen@example.com", waitlist_notified_at=timezone.now())
        walnut.price_cents = 20000
        walnut.save()
        return offering, walnut, row, f"{offering.register_path}?waitlist_token={row.self_serve_token}"

    def it_does_not_give_its_old_price_to_another_email(claim, checkout, client: Client):
        offering, walnut, row, url = claim
        client.post(url, me(walnut, email="friend@example.com"))
        assert checkout.call_args.kwargs["amount_cents"] == 20000
        row.refresh_from_db()
        assert row.status == WAITING

    def it_asks_another_email_to_pick(claim, checkout, client: Client):
        _offering, walnut, _row, url = claim
        data = me(walnut, email="friend@example.com")
        del data["price_option"]
        response = client.post(url, data)
        assert response.context["form"].errors["price_option"] == ["Pick an option."]
        checkout.assert_not_called()

    def it_knows_its_own_person_in_any_letter_case(claim, checkout, client: Client):
        offering, walnut, row, url = claim
        client.post(url, me(walnut, email="KRISTEN@Example.com"))
        assert checkout.call_args.kwargs["amount_cents"] == 15000
        row.refresh_from_db()
        assert row.status == Registration.Status.PENDING
        assert offering.registrations.count() == 1

    def it_fills_in_the_claims_own_address(claim, client: Client):
        *_, url = claim
        form = client.get(url).context["form"]
        assert form["email"].value() == "kristen@example.com"
        assert form.claimed_choice is not None

    def it_is_refused_by_the_form_itself_for_another_address(claim):
        offering, walnut, row, _url = claim
        form = RegistrationForm(
            me(walnut, email="friend@example.com"), offering=offering, settings_obj=ClassSettings.load(), claim=row
        )
        assert not form.is_valid()
        assert "sent to another email" in form.errors["email"][0]


def describe_a_sale_set_after_a_price_was_agreed():
    def it_does_not_take_an_older_price_to_nothing():
        offering, _walnut = options_class()
        cheap = add_option(offering, name="Postcard", price_cents=1500, people=1)
        row = signup(offering, cheap, status=WAITING)
        cheap.removed_at = timezone.now()
        cheap.save()
        ClassOffering.objects.filter(pk=offering.pk).update(
            sale_enabled=True, sale_kind="fixed", sale_amount_cents=2000
        )
        row = Registration.objects.get(pk=row.pk)
        assert PriceChoice.agreed(row).sale_price_cents == 1500
        assert row.compute_promote_price_cents() == 1500

    def it_does_not_free_someone_moved_into_a_class_on_a_deeper_sale():
        offering, _walnut = options_class()
        cheap = add_option(offering, name="Postcard", price_cents=1500, people=1)
        row = signup(offering, cheap, status=WAITING)
        row.move_to(
            paid_class(slug="t", price_cents=9000, sale_enabled=True, sale_kind="fixed", sale_amount_cents=2000)
        )
        assert Registration.objects.get(pk=row.pk).compute_promote_price_cents() == 1500

    def it_still_takes_a_sale_the_older_price_can_bear():
        offering, walnut = options_class(sale_enabled=True, sale_kind="fixed", sale_amount_cents=2000)
        row = signup(offering, walnut, status=WAITING)
        assert row.compute_promote_price_cents() == 13000


def describe_an_older_checkout_paid_after_the_option_changed():
    def _switched(checkout: Any, client: Client, *, capacity: int = 10) -> tuple[ClassOffering, Any, Registration]:
        """Started at the $100 pine frame (cs_one), then changed to the $150 walnut one for two (cs_two)."""
        offering, walnut = options_class(capacity=capacity)
        client.post(offering.register_path, me(None))
        event = paid_event(checkout, payment_intent="pi_old")
        checkout.return_value = checkout_session("cs_two")
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE):
            client.post(offering.register_path, me(walnut))
        return offering, event, Registration.objects.get()

    def it_records_the_option_that_was_paid_for(checkout, client: Client):
        offering, event, row = _switched(checkout, client)
        assert row.option_name == "Walnut frame"
        handle_checkout_session_completed(event)
        row.refresh_from_db()
        assert row.status == Registration.Status.CONFIRMED
        assert (row.option_name, row.option_price_cents, row.places) == ("Pine frame", 10000, 1)
        assert row.option_included == "Canvas and a pine frame"
        assert row.amount_paid_cents == 10000
        assert offering.seats_taken == 1

    def it_hands_a_bigger_option_with_no_room_left_to_a_person(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        client.post(offering.register_path, me(walnut))
        event = paid_event(checkout, payment_intent="pi_old")
        checkout.return_value = checkout_session("cs_two")
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE):
            client.post(offering.register_path, me(None))
        signup(offering)
        with patch("classes.webhook_handlers.send_orphaned_payment_alert") as alert:
            handle_checkout_session_completed(event)
        alert.assert_called_once()
        with patch("core.events.senders.emit_flat_email") as email:
            send_orphaned_payment_alert(*alert.call_args.args, **alert.call_args.kwargs)
        assert "the option this payment was for has no room left" in email.call_args.kwargs["text_body"]
        row = Registration.objects.get(email="kristen@example.com")
        assert (row.status, row.option_name, row.places) == (Registration.Status.PENDING, "Pine frame", 1)
        assert CmsActivity.objects.filter(kind=CmsActivity.Kind.DUPLICATE_PAYMENT, registration=row).exists()

    def it_reads_a_page_opened_before_the_class_had_options_as_the_class_price(checkout, client: Client):
        offering = paid_class(price_cents=10000)
        client.post(offering.register_path, me(None))
        event = paid_event(checkout)
        walnut = add_option(offering)
        row = Registration.objects.get()
        row.take_choice(choice(offering, walnut))
        row.save()
        handle_checkout_session_completed(event)
        row.refresh_from_db()
        assert (row.status, row.option_name, row.amount_paid_cents) == (Registration.Status.CONFIRMED, "", 10000)

    def it_keeps_the_name_and_price_when_the_option_itself_is_gone(checkout, client: Client):
        offering, walnut = options_class()
        client.post(offering.register_path, me(walnut))
        event = paid_event(checkout)
        Registration.objects.update(option_name="Pine frame", option_price_cents=10000, price_option=None)
        walnut.delete()
        handle_checkout_session_completed(event)
        row = Registration.objects.get()
        assert (row.price_option, row.option_name, row.option_price_cents) == (None, "Walnut frame", 15000)

    def it_carries_the_option_on_a_group_orders_checkout(checkout, client: Client):
        seats_on()
        offering, walnut = options_class()
        client.post(offering.register_path, order("me", JORDAN, price_option=str(walnut.pk)))
        event = paid_event(checkout)
        Registration.objects.update(option_name="Pine frame", option_price_cents=10000, places=1, price_option=None)
        handle_checkout_session_completed(event)
        assert {(r.option_name, r.places) for r in Registration.objects.all()} == {("Walnut frame", 2)}


def describe_two_tabs_at_once():
    def it_keeps_only_the_checkout_of_the_option_on_the_row(checkout, client: Client):
        """While the first tab waits on Stripe for its page, the second changes the option."""
        offering, walnut = options_class()

        def slow(**kwargs: Any) -> dict[str, str]:
            row = Registration.objects.get()
            row.take_choice(choice(offering, walnut))
            row.stripe_session_id = "cs_second_tab"
            row.save()
            return checkout_session("cs_first_tab")

        checkout.side_effect = slow
        with patch(EXPIRE) as expire:
            response = client.post(offering.register_path, me(None))
        expire.assert_called_once_with(session_id="cs_first_tab")
        assert "stripe.com" not in response.url
        row = Registration.objects.get()
        assert (row.stripe_session_id, row.option_name) == ("cs_second_tab", "Walnut frame")

    def it_leaves_the_webhook_to_sort_out_a_page_that_will_not_close(checkout, client: Client):
        offering, _walnut = options_class()

        def slow(**kwargs: Any) -> dict[str, str]:
            Registration.objects.update(stripe_session_id="cs_second_tab")
            return checkout_session("cs_first_tab")

        checkout.side_effect = slow
        with patch(EXPIRE, side_effect=RuntimeError):
            client.post(offering.register_path, me(None))
        assert Registration.objects.get().stripe_session_id == "cs_second_tab"

    def it_opens_no_page_for_a_row_another_tab_already_moved(checkout, client: Client):
        offering, walnut = options_class()
        real = RegistrationForm.save

        def slow(form: RegistrationForm, commit: bool = True) -> Registration:
            row = real(form, commit)
            Registration.objects.filter(pk=row.pk).update(option_name="Walnut frame", places=2)
            return row

        with patch.object(RegistrationForm, "save", slow):
            client.post(offering.register_path, me(None))
        checkout.assert_not_called()

    def it_takes_a_claim_once_on_a_double_click(checkout, client: Client):
        offering, walnut = options_class()
        row = signup(offering, walnut, status=WAITING, email="kristen@example.com", waitlist_notified_at=timezone.now())
        real = RegistrationForm.is_valid

        def first_click_wins(form: RegistrationForm) -> bool:
            ok = real(form)
            Registration.objects.update(status=Registration.Status.PENDING)
            return ok

        with patch.object(RegistrationForm, "is_valid", first_click_wins):
            response = client.post(f"{offering.register_path}?waitlist_token={row.self_serve_token}", me(walnut))
        assert row.self_serve_token in response.url
        checkout.assert_not_called()

    def it_does_not_change_the_option_of_a_signup_paid_meanwhile(checkout, client: Client):
        offering, walnut = options_class()
        client.post(offering.register_path, me(None))

        def paid(**_: Any) -> dict[str, Any]:
            Registration.objects.update(status=Registration.Status.CONFIRMED)
            return _open()

        with patch(RETRIEVE, side_effect=paid), patch(EXPIRE):
            client.post(offering.register_path, me(walnut))
        assert checkout.call_count == 1
        assert Registration.objects.get().option_name == "Pine frame"

    def it_quotes_the_new_option_before_its_page_opens(checkout, client: Client):
        offering, walnut = options_class()
        client.post(offering.register_path, me(None))
        checkout.side_effect = RuntimeError("Stripe is down")
        with patch(RETRIEVE, return_value=_open()), patch(EXPIRE), pytest.raises(RuntimeError):
            client.post(offering.register_path, me(walnut))
        row = Registration.objects.get()
        row.confirm_pending_payment(None)
        assert (row.option_name, row.payment_due_cents) == ("Walnut frame", 15000)


def describe_what_the_second_review_found():
    @pytest.fixture
    def unpaid(checkout, client: Client) -> tuple[ClassOffering, Any, Registration]:
        offering, walnut = options_class(capacity=2)
        client.post(offering.register_path, me(walnut))
        return offering, walnut, Registration.objects.get()

    def it_leaves_the_option_of_a_checkout_another_tab_opened(checkout, client: Client):
        offering, walnut = options_class()
        gold = add_option(offering, name="Gold frame", price_cents=30000, people=1)
        client.post(offering.register_path, me(None))

        def other_tab(**_: Any) -> dict[str, Any]:
            row = Registration.objects.get()
            row.take_choice(choice(offering, walnut))
            row.stripe_session_id = "cs_other_tab"
            row.save()
            return _open()

        with patch(RETRIEVE, side_effect=other_tab), patch(EXPIRE):
            response = client.post(offering.register_path, me(gold))
        # Back to the page that can pay, on the option the signup holds, never a dead end.
        assert response.url == f"{offering.register_path}?price_option={walnut.pk}"
        row = Registration.objects.get()
        assert (row.option_name, row.stripe_session_id) == ("Walnut frame", "cs_other_tab")

    def it_does_not_confirm_another_tabs_option_at_this_ones_price(client: Client):
        offering, walnut = options_class()
        DiscountCodeFactory(code="FREE", discount_pct=100)
        real = hold_for_registration

        def slow(registration: Registration, *args: Any, **kwargs: Any) -> Any:
            spend = real(registration, *args, **kwargs)
            Registration.objects.update(option_name="Walnut frame", option_price_cents=15000, places=2)
            return spend

        with patch("billing.credit_spend.hold_for_registration", slow):
            client.post(offering.register_path, me(None, discount_code="FREE"))
        assert Registration.objects.get().status == Registration.Status.PENDING

    def it_counts_signups_again_once_the_last_option_goes():
        offering = paid_class(capacity=6, people_per_signup=2)
        for _ in range(3):
            signup(offering)
        base = {"name": "Oak frame", "price_cents": 15000, "people": 1, "included": "", "removed": False}
        offering.save_price_options([{**base, "id": None}])
        assert offering.spots_remaining == 0
        pair = signup(offering, offering.live_price_options[0], status=WAITING)
        offering.save_price_options([{"id": offering.live_price_options[0].pk, "removed": True}])
        assert offering.spots_remaining == 3
        pair.refresh_from_db()
        assert pair.option_name == "Oak frame"

    def it_offers_the_place_a_smaller_option_frees(
        unpaid, checkout, client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering, _walnut, _row = unpaid
        waiting = signup(offering, status=WAITING, email="next@example.com")
        checkout.return_value = checkout_session("cs_two")
        with (
            patch(RETRIEVE, return_value=_open()),
            patch(EXPIRE),
            django_capture_on_commit_callbacks(execute=True),
        ):
            client.post(offering.register_path, me(None))
        waiting.refresh_from_db()
        assert waiting.waitlist_notified_at is not None

    def it_offers_the_place_a_payment_for_a_smaller_option_frees(
        checkout, client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering, walnut = options_class(capacity=2)
        client.post(offering.register_path, me(None))
        row = Registration.objects.get()
        row.take_choice(choice(offering, walnut))
        row.save()
        waiting = signup(offering, status=WAITING, email="next@example.com")
        with django_capture_on_commit_callbacks(execute=True):
            handle_checkout_session_completed(paid_event(checkout))
        waiting.refresh_from_db()
        assert waiting.waitlist_notified_at is not None

    def it_sends_a_double_click_on_the_last_places_to_its_own_signup(checkout, client: Client):
        offering, walnut = options_class(capacity=2)
        real = RegistrationForm.is_valid

        def first_click_wins(form: RegistrationForm) -> bool:
            ok = real(form)
            signup(offering, walnut, status=Registration.Status.PENDING, email="kristen@example.com")
            return ok

        with patch.object(RegistrationForm, "is_valid", first_click_wins):
            response = client.post(offering.register_path, me(walnut))
        assert response.status_code == 302
        assert Registration.objects.count() == 1

    @pytest.mark.postgres_only
    def it_locks_signups_before_the_class_as_the_webhook_does():
        offering = paid_class()
        signup(offering)
        with CaptureQueriesContext(connection) as queries:
            offering.save_price_options([])
        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        assert '"classes_registration"' in locks[0]
        assert '"classes_classoffering"' in locks[1]

    def it_previews_a_sale_on_the_cheapest_option(client: Client):
        offering, _walnut = instructor_of(client)
        add_option(offering, name="Postcard", price_cents=6000, people=1)
        html = client.get(reverse("classes:teach_class_detail", args=[offering.pk])).content.decode()
        assert "full: 6000," in html
