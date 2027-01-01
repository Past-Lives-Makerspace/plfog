"""Back from the payment page (#1951): the unpaid sign-up is kept, cancelled, and everything else is as before.

What it frees and gives back, who it does not email, signing up again at once, and a payment that still lands
on the closed Checkout. What the Checkout page shows of it is ``tests/hub/abandoned_carts_spec.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.utils import timezone

from billing.models import Credit, GiftCertificate
from classes.factories import DiscountCodeFactory, RegistrationFactory, UserFactory
from classes.models import (
    FAILED_PAYMENT_CANCEL_REASON,
    WENT_BACK_CANCEL_REASON,
    ClassOffering,
    Registration,
    RegistrationAnswer,
    RegistrationQuestion,
    Waiver,
)
from classes.webhook_handlers import handle_checkout_session_completed, handle_checkout_session_expired
from core.models import SiteActivity
from membership.models import Member
from tests.classes.price_options import me, options_class
from tests.classes.seat_orders import (
    BUYER,
    CHECKOUT,
    EXPIRE,
    JORDAN,
    SAM,
    checkout_session,
    order,
    paid_class,
    paid_event,
    seats_on,
)

pytestmark = pytest.mark.django_db

Status = Registration.Status


@pytest.fixture
def checkout() -> Iterator[Any]:
    with patch(CHECKOUT, return_value=checkout_session("cs_first")) as mock:
        yield mock


@pytest.fixture(autouse=True)
def expire() -> Iterator[Any]:
    with patch(EXPIRE) as mock:
        yield mock


@pytest.fixture
def member(client: Client) -> Member:
    """Signed in as the buyer, with $20 of credit."""
    user = UserFactory(username=BUYER["email"], email=BUYER["email"])
    client.force_login(user)
    result: Member = user.member
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=2000, member=result, kind=Credit.Kind.REDEEMED)
    return result


def _signup(**extra: str) -> dict[str, str]:
    return {**BUYER, "liability_signature": "Kristen Alvarez", "accepts_liability": "on", **extra}


def _go_back(client: Client, checkout: Any) -> int:
    """Press Back on the payment page, as Stripe's own link does."""
    url = checkout.call_args.kwargs["cancel_url"].removeprefix("http://testserver")
    return client.get(url).status_code


def _gift_code(cents: int) -> GiftCertificate:
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Kristen Alvarez",
        recipient_email=BUYER["email"],
        from_name="Ana",
        buyer_name="Ana Ruiz",
        buyer_email="ana@example.com",
        code="PL-7KQ4-M2XD",
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _admin() -> None:
    admin = UserFactory(username="admin@example.com", email="admin@example.com").member  # type: ignore[attr-defined]
    admin.fog_role = Member.FogRole.ADMIN
    admin.save(update_fields=["fog_role"])


def describe_the_record_it_keeps():
    def it_keeps_the_sign_up_cancelled_with_its_answers_and_waiver(checkout: Any, client: Client):
        question = RegistrationQuestion.objects.create(prompt="Any injuries?", is_active=True)
        offering = paid_class()
        client.post(offering.register_path, _signup(**{f"custom_q_{question.pk}": "A sore wrist"}))
        assert _go_back(client, checkout) == 200
        row = offering.registrations.get()
        assert (row.status, row.cancellation_reason) == (Status.CANCELLED, WENT_BACK_CANCEL_REASON)
        assert row.cancelled_at is not None and row.stripe_session_id == "cs_first"
        assert (row.amount_paid_cents, row.released_credit_cents) == (4500, 0)
        assert RegistrationAnswer.objects.get(registration=row).answer_text == "A sore wrist"
        assert Waiver.objects.filter(registration=row).exists()

    def it_closes_the_checkout_and_goes_on_when_stripe_will_not(checkout: Any, client: Client, expire: Any):
        expire.side_effect = RuntimeError("Stripe is down")
        offering = paid_class()
        client.post(offering.register_path, _signup())
        assert _go_back(client, checkout) == 200
        expire.assert_called_once_with(session_id="cs_first")
        assert offering.registrations.get().status == Status.CANCELLED

    def it_changes_nothing_when_pressed_twice_or_when_stripe_reports_it_expired(checkout: Any, client: Client):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        _go_back(client, checkout)
        first = offering.registrations.values().get()
        _go_back(client, checkout)
        metadata = {"kind": "class_registration", "registration_id": str(first["id"])}
        handle_checkout_session_expired({"data": {"object": {"id": "cs_first", "metadata": metadata}}})
        assert offering.registrations.values().get() == first


def describe_what_it_frees():
    def it_frees_the_seat(checkout: Any, client: Client):
        offering = paid_class(capacity=1)
        client.post(offering.register_path, _signup())
        assert ClassOffering.objects.get(pk=offering.pk).spots_remaining == 0
        _go_back(client, checkout)
        assert ClassOffering.objects.get(pk=offering.pk).spots_remaining == 1

    def it_gives_held_credit_back_once_and_notes_it(checkout: Any, client: Client, member: Member):
        offering = paid_class()
        client.post(offering.register_path, _signup(use_credit="on", credit_shown_cents="2000"))
        assert Credit.objects.dollar_balance(member) == 0
        for _ in range(2):
            _go_back(client, checkout)
            assert Credit.objects.dollar_balance(member) == 2000
        row = offering.registrations.get()
        assert (row.amount_paid_cents, row.credit_cents, row.released_credit_cents) == (4500, 0, 2000)

    def it_gives_a_gift_code_back_across_a_group_order(checkout: Any, client: Client):
        seats_on(gifts=True)
        certificate = _gift_code(6000)
        offering = paid_class()
        client.post(offering.register_path, order(JORDAN, SAM, gift_code="PL-7KQ4-M2XD", gift_shown_cents="6000"))
        assert Credit.objects.code_balance(certificate) == 0
        _go_back(client, checkout)
        assert Credit.objects.code_balance(certificate) == 6000
        rows = offering.registrations.all()
        assert [(row.status, row.released_credit_cents) for row in rows] == [(Status.CANCELLED, 3000)] * 2

    def it_never_counts_a_discount_code_as_used(checkout: Any, client: Client):
        code = DiscountCodeFactory(code="TENOFF", discount_pct=10, class_offering=None)
        client.post(paid_class().register_path, _signup(discount_code="TENOFF"))
        _go_back(client, checkout)
        code.refresh_from_db()
        assert code.use_count == 0


def describe_who_hears_about_it():
    @pytest.mark.parametrize("seats", [False, True])
    def it_emails_nobody_not_even_the_next_person_waiting(
        checkout: Any, client: Client, seats: bool, django_capture_on_commit_callbacks: Any
    ):
        _admin()
        if seats:
            seats_on()
        offering = paid_class(capacity=2)
        client.post(offering.register_path, order("me", JORDAN) if seats else _signup())
        waiting = RegistrationFactory(class_offering=offering, status=Status.WAITLISTED)
        mail.outbox.clear()
        before = SiteActivity.objects.count()
        with django_capture_on_commit_callbacks(execute=True):
            _go_back(client, checkout)
        waiting.refresh_from_db()
        assert mail.outbox == [] and waiting.waitlist_notified_at is None
        assert SiteActivity.objects.count() == before

    def it_still_offers_the_seat_when_a_checkout_expires(checkout: Any, client: Client):
        offering = paid_class(capacity=1)
        client.post(offering.register_path, _signup())
        waiting = RegistrationFactory(class_offering=offering, status=Status.WAITLISTED)
        metadata = {"kind": "class_registration", "registration_id": str(offering.registrations.earliest("pk").pk)}
        handle_checkout_session_expired({"data": {"object": {"id": "cs_first", "metadata": metadata}}})
        waiting.refresh_from_db()
        assert waiting.waitlist_notified_at is not None

    def it_stays_off_the_roster_as_an_expired_checkout_does(checkout: Any, client: Client):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        _go_back(client, checkout)
        offering = ClassOffering.objects.get(pk=offering.pk)
        assert (offering.seats_taken, offering.waitlisted_count) == (0, 0)
        assert offering.live_registration_for_email(BUYER["email"]) is None
        assert not offering.registrations.seat_holding().exists()


def describe_signing_up_again():
    def it_opens_a_new_checkout_at_once_for_the_same_email(checkout: Any, client: Client):
        offering = paid_class(capacity=1)
        client.post(offering.register_path, _signup())
        _go_back(client, checkout)
        checkout.return_value = checkout_session("cs_second")
        response = client.post(offering.register_path, _signup())
        assert response["Location"].endswith("cs_second")
        assert [row.status for row in offering.registrations.order_by("pk")] == [Status.CANCELLED, Status.PENDING]

    def it_holds_the_same_credit_again(checkout: Any, client: Client, member: Member):
        offering = paid_class()
        paying = _signup(use_credit="on", credit_shown_cents="2000")
        client.post(offering.register_path, paying)
        _go_back(client, checkout)
        checkout.return_value = checkout_session("cs_second")
        client.post(offering.register_path, paying)
        assert checkout.call_args.kwargs["amount_cents"] == 2500
        assert Credit.objects.dollar_balance(member) == 0
        assert offering.registrations.get(stripe_session_id="cs_second").credit_cents == 2000

    def it_resumes_the_second_try_as_before(checkout: Any, client: Client):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        _go_back(client, checkout)
        checkout.return_value = checkout_session("cs_second")
        client.post(offering.register_path, _signup())
        session = {**checkout_session("cs_second"), "status": "open", "payment_status": "unpaid", "amount_total": 4500}
        with patch("billing.stripe_utils.retrieve_checkout_session", return_value=session):
            response = client.post(offering.register_path, _signup())
        assert response["Location"].endswith("cs_second") and checkout.call_count == 2
        assert offering.registrations.count() == 2

    def it_fills_in_a_members_details_as_before(checkout: Any, client: Client, member: Member):
        offering = paid_class()
        before = client.get(offering.register_path).context["form"].initial
        client.post(offering.register_path, _signup())
        _go_back(client, checkout)
        after = client.get(offering.register_path).context["form"].initial
        assert after["email"] == before["email"] == BUYER["email"]
        assert (after["first_name"], after["last_name"]) == (before["first_name"], before["last_name"])

    def it_takes_a_whole_group_order_again(checkout: Any, client: Client):
        seats_on()
        offering = paid_class(capacity=3)
        client.post(offering.register_path, order("me", JORDAN, SAM))
        _go_back(client, checkout)
        checkout.return_value = checkout_session("cs_second")
        response = client.post(offering.register_path, order("me", JORDAN, SAM))
        assert response["Location"].endswith("cs_second")
        assert offering.registrations.filter(status=Status.PENDING).count() == 3


def describe_a_payment_that_still_lands():
    def _late(client: Client, checkout: Any, capture: Any, offering: ClassOffering, sent: dict[str, str]) -> Any:
        """Go to payment and Back; returns what makes the closed Checkout's payment land."""
        client.post(offering.register_path, sent)
        event = paid_event(checkout, payment_intent="pi_late")
        _go_back(client, checkout)

        def pay() -> None:
            mail.outbox.clear()
            with capture(execute=True):
                handle_checkout_session_completed(event)

        return pay

    def it_gives_the_seat_back_with_its_credit(
        checkout: Any, client: Client, member: Member, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class(capacity=1)
        sent = _signup(use_credit="on", credit_shown_cents="2000")
        _late(client, checkout, django_capture_on_commit_callbacks, offering, sent)()
        row = offering.registrations.get()
        assert (row.status, row.amount_paid_cents, row.credit_cents) == (Status.CONFIRMED, 4500, 2000)
        assert Credit.objects.dollar_balance(member) == 0

    def it_alerts_the_admins_when_the_class_filled_meanwhile(
        checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        _admin()
        offering = paid_class(capacity=1)
        pay = _late(client, checkout, django_capture_on_commit_callbacks, offering, _signup())
        RegistrationFactory(class_offering=offering, status=Status.CONFIRMED)
        pay()
        row = offering.registrations.get(email=BUYER["email"])
        assert (row.status, row.stripe_payment_id) == (Status.CANCELLED, "pi_late")
        [alert] = [message for message in mail.outbox if message.subject.startswith("Payment needs a decision:")]
        assert alert.to == ["admin@example.com"] and "the class has no room left for it" in alert.body

    def it_alerts_when_the_same_person_already_signed_up_again(
        checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        _admin()
        offering = paid_class()
        pay = _late(client, checkout, django_capture_on_commit_callbacks, offering, _signup())
        again = RegistrationFactory(class_offering=offering, email=BUYER["email"], status=Status.CONFIRMED)
        pay()
        again.refresh_from_db()
        assert again.status == Status.CONFIRMED
        assert offering.registrations.filter(status=Status.CONFIRMED).count() == 1
        assert [m for m in mail.outbox if m.subject.startswith("Payment needs a decision:")]

    def it_checks_the_options_places_on_a_class_with_options(
        checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering, walnut = options_class()
        _late(client, checkout, django_capture_on_commit_callbacks, offering, me(walnut))()
        assert offering.registrations.get().status == Status.CONFIRMED


def describe_which_sign_ups_are_abandoned_carts():
    def _row(**fields: Any) -> Registration:
        row: Registration = RegistrationFactory(
            **{
                "status": Status.CANCELLED,
                "cancellation_reason": WENT_BACK_CANCEL_REASON,
                "stripe_session_id": "cs_row",
                "cancelled_at": timezone.now() - timedelta(hours=1),
                **fields,
            }
        )
        return row

    def it_takes_one_that_reached_payment_and_ended_unpaid():
        rows = {_row().pk, _row(cancellation_reason=FAILED_PAYMENT_CANCEL_REASON).pk}
        assert set(Registration.objects.abandoned_carts().values_list("pk", flat=True)) == rows

    @pytest.mark.parametrize(
        "fields",
        [
            {"stripe_session_id": ""},
            {"stripe_payment_id": "pi_late"},
            {"status": Status.CONFIRMED},
            {"cancellation_reason": "self-serve"},
        ],
    )
    def it_leaves_out_one_that_never_got_there_was_paid_or_was_cancelled(fields: dict[str, str]):
        _row(**fields)
        assert not Registration.objects.abandoned_carts().exists()
