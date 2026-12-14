"""A gifted seat's mail and money (#1490 part 6): the recipient gets the class, the buyer the receipt and any refund.

Since #1671 a gift is a row of an order: the buyer's receipt is the order's (``send_order_receipt``), and the
recipient signs their own waiver from the gift email.

The sweep (the plan's Risk line) runs every send and refund path for a gift row and holds two promises:
the recipient never sees a price, a pay link or a refund, and the buyer never gets a class reminder.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import PropertyMock, patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.mail import EmailMessage
from django.utils import timezone

from billing.models import Credit, GiftCertificate
from billing.refunds import issue_refund
from classes.emails import (
    send_order_receipt,
    send_payment_link_email,
    send_registration_confirmation,
    send_removal_notice,
)
from classes.factories import ClassOfferingFactory, ClassSessionFactory, InstructorFactory, RegistrationFactory
from classes.models import ClassOffering, ClassSettings, Registration, RegistrationGift, Waiver
from core.models import Notification
from classes.tasks import cancel_classes_under_minimum, class_reminder_occurrences
from core.events.scheduler import run_daily
from core.events.scheduling import daily_batch
from membership.models import Member

pytestmark = pytest.mark.django_db

SAM = "sam.okafor@example.com"
TAMSIN = "tamsin.lee@example.com"


@pytest.fixture(autouse=True)
def _mail(settings: Any) -> None:
    settings.DEFAULT_FROM_EMAIL = "noreply@pastlives.space"
    mail.outbox.clear()


@pytest.fixture(autouse=True)
def stripe_refund() -> Any:
    with patch("billing.stripe_utils.create_refund") as mocked:
        mocked.side_effect = lambda **kwargs: {"id": "re_gift", "status": "succeeded", "amount": kwargs["amount_cents"]}
        yield mocked


def _offering(starts_in: timedelta = timedelta(days=7), **overrides: Any) -> ClassOffering:
    defaults: dict[str, Any] = {
        "title": "Wheel Throwing Basics",
        "instructor": InstructorFactory(),
        "status": ClassOffering.Status.PUBLISHED,
        "price_cents": 8500,
        "materials_to_bring": "Clothes that can get muddy, and a towel.",
    }
    defaults.update(overrides)
    offering: ClassOffering = ClassOfferingFactory(**defaults)
    starts = timezone.now() + starts_in
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=3))
    return offering


def _gift(
    offering: ClassOffering | None = None, *, message: str = "Make me a mug?", buyer: Member | None = None, **row: Any
) -> Registration:
    fields: dict[str, Any] = {
        "class_offering": offering or _offering(),
        "first_name": "Sam",
        "last_name": "Okafor",
        "email": SAM,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 8500,
        "stripe_payment_id": "pi_gift_class",
        "confirmed_at": timezone.now(),
    }
    fields.update(row)
    registration: Registration = RegistrationFactory(**fields)
    RegistrationGift.objects.create(
        registration=registration,
        buyer_first_name="Tamsin",
        buyer_last_name="Lee",
        buyer_email=TAMSIN,
        buyer_member=buyer,
        message=message,
    )
    return Registration.objects.get(pk=registration.pk)


def _to(address: str) -> list[EmailMessage]:
    return [message for message in mail.outbox if message.to == [address]]


def _html(message: EmailMessage) -> str:
    return str(message.alternatives[0][0])  # type: ignore[attr-defined]


def _assert_recipient_sees_no_money() -> None:
    """Nothing to the recipient names a price, carries a pay link or is a refund."""
    for message in _to(SAM):
        for text in (message.body, _html(message)):
            assert "$" not in text
            assert "/pay/" not in text
        assert "refund" not in message.subject.lower()


def _assert_buyer_gets_no_manage_link(registration: Registration) -> None:
    """No mail to the buyer links the recipient's page, which can cancel their seat (the pay page is no such page)."""
    for message in _to(TAMSIN):
        for text in (message.body, _html(message)):
            assert registration.manage_path + '"' not in text
            assert registration.manage_path + "\n" not in text
            assert "Manage your registration" not in text


def _buyer() -> Member:
    member: Member = User.objects.create_user(username="tamsin", email=TAMSIN).member  # type: ignore[attr-defined]
    return member


def describe_confirming_a_gift():
    def it_sends_the_recipient_the_gift_email_in_place_of_the_confirmation():
        registration = _gift()
        send_registration_confirmation(registration)

        (gift_email,) = _to(SAM)
        assert gift_email.subject == "Tamsin gave you a class: Wheel Throwing Basics"
        html = _html(gift_email)
        assert "Tamsin gave you a class" in html and "Tamsin Lee booked you a seat in" in html
        assert "A Note from Tamsin" in html and "Make me a mug?" in html
        assert "What to Bring" in html and "Clothes that can get muddy, and a towel." in html
        assert "Paid and ready" in html and "Nothing is owed." in html
        assert f"/classes/my/{registration.self_serve_token}/" in html and "Manage Registration" in html
        assert "the class is refunded to Tamsin" in gift_email.body
        assert "You're confirmed for" not in gift_email.subject
        _assert_recipient_sees_no_money()

    def it_asks_the_recipient_to_sign_their_own_waiver():
        registration = _gift()
        send_registration_confirmation(registration)

        gift_email = _to(SAM)[0]
        assert "sign your waiver and answer the class questions" in gift_email.body
        assert "Sign Your Waiver" in _html(gift_email)
        assert "signed the Past Lives waiver for you" not in gift_email.body

    def it_drops_the_waiver_ask_once_the_recipient_has_signed():
        registration = _gift()
        Waiver.objects.create(registration=registration, kind=Waiver.Kind.LIABILITY, signature_text="Sam Okafor")
        send_registration_confirmation(registration)
        assert "Sign Your Waiver" not in _html(_to(SAM)[0])

    def it_leaves_the_buyers_receipt_to_the_order():
        send_registration_confirmation(_gift())
        assert _to(TAMSIN) == []

    def it_sends_the_buyer_a_receipt_for_the_recipients_class():
        registration = _gift()
        send_order_receipt([registration], key="cs_gift")

        (receipt,) = _to(TAMSIN)
        assert receipt.subject == "Your receipt: Wheel Throwing Basics, 1 seat"
        html = _html(receipt)
        assert "1 seat booked" in html and "Sam Okafor (a gift)" in html
        assert "Card</td>" in html and "$85.00" in html
        assert "that seat's refund goes back to your card." in html
        _assert_buyer_gets_no_manage_link(registration)

    def it_sends_neither_twice_on_a_webhook_replay():
        registration = _gift()
        send_registration_confirmation(registration)
        send_registration_confirmation(registration)
        send_order_receipt([registration], key="cs_gift")
        send_order_receipt([registration], key="cs_gift")
        assert len(_to(SAM)) == 1 and len(_to(TAMSIN)) == 1

    def it_resends_only_the_gift_email_on_a_restore():
        send_registration_confirmation(_gift(), period="restore:1")
        assert len(_to(SAM)) == 1 and _to(TAMSIN) == []

    def it_itemises_the_buyers_credit_the_gift_code_and_the_card():
        registration = _gift(credit_cents=6000)
        certificate = GiftCertificate.objects.create(
            amount_cents=2000,
            recipient_name="Tamsin Lee",
            recipient_email=TAMSIN,
            from_name="Ana",
            buyer_name="Ana Ruiz",
            buyer_email="ana@example.com",
            code="PL-7KQ4-M2XD",
            issued_at=timezone.now(),
        )
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=-2000,
            certificate=certificate,
            registration=registration,
            kind=Credit.Kind.SPENT,
        )
        send_order_receipt([registration], key="cs_gift")

        html = _html(_to(TAMSIN)[0])
        assert "Your credit</td>" in html and "&minus;$40.00" in html
        assert "Gift code</td>" in html and "&minus;$20.00" in html
        assert "Card</td>" in html and "$25.00" in html
        assert "that seat's refund goes back to your card, your My Tab and the gift code." in html

    def it_says_where_a_credit_only_refund_goes():
        send_order_receipt([_gift(credit_cents=8500, stripe_payment_id="")], key="free:1")
        html = _html(_to(TAMSIN)[0])
        assert "Card</td>" not in html and "that seat's refund goes back to your My Tab." in html

    def it_names_no_refund_home_for_a_free_class():
        send_order_receipt([_gift(_offering(price_cents=0), amount_paid_cents=0, stripe_payment_id="")], key="free:1")
        assert "we let you know." in _html(_to(TAMSIN)[0])

    def it_says_a_seat_with_money_owed_is_held_not_paid():
        registration = _gift(payment_due_cents=8500, amount_paid_cents=4000)
        send_registration_confirmation(registration)
        send_order_receipt([registration], key="cs_gift")

        gift_html = _html(_to(SAM)[0])
        assert "Your seat is held" in gift_html and "Nothing is owed." not in gift_html
        assert "It's paid for" not in gift_html
        receipt = _html(_to(TAMSIN)[0])
        assert "Still to pay</td>" in receipt and "$45.00" in receipt
        _assert_recipient_sees_no_money()

    def it_leaves_out_the_note_and_what_to_bring_when_there_are_none():
        send_registration_confirmation(_gift(_offering(materials_to_bring=""), message=""))
        html = _html(_to(SAM)[0])
        assert "A Note from" not in html and "What to Bring" not in html

    def it_says_dates_are_to_be_announced_when_none_are_set():
        offering = _offering()
        offering.sessions.all().delete()
        send_registration_confirmation(_gift(offering))
        assert "To be announced." in _html(_to(SAM)[0])

    def it_leads_with_the_class_photo_made_absolute():
        with patch.object(
            ClassOffering, "card_photo_url", new_callable=PropertyMock, return_value="/media/classes/wheel.jpg"
        ):
            send_registration_confirmation(_gift())
        html = _html(_to(SAM)[0])
        assert '<img src="http' in html and "/media/classes/wheel.jpg" in html
        assert 'alt="Wheel Throwing Basics"' in html

    def it_keeps_a_storage_photo_url_as_it_is():
        url = "https://media.pastlives.space/classes/wheel.jpg"
        with patch.object(ClassOffering, "card_photo_url", new_callable=PropertyMock, return_value=url):
            send_registration_confirmation(_gift())
        assert f'src="{url}"' in _html(_to(SAM)[0])

    def it_shows_the_navy_band_when_the_class_has_no_photo():
        with patch.object(ClassOffering, "card_photo_url", new_callable=PropertyMock, return_value=""):
            registration = _gift()
            send_registration_confirmation(registration)
            send_order_receipt([registration], key="cs_gift")
        html = _html(_to(SAM)[0])
        assert "<img src" not in html.split("Hi Sam,")[0]
        assert "background-color: #0d4876; padding: 28px; text-align: center;" in html
        assert "<img src" not in _html(_to(TAMSIN)[0]).split("Your Payment")[0].split("Hi Tamsin,")[1]

    def it_sends_an_ordinary_signup_the_confirmation_as_before():
        registration = RegistrationFactory(class_offering=_offering(), email=SAM, status=Registration.Status.CONFIRMED)
        send_registration_confirmation(registration)
        (confirmation,) = _to(SAM)
        assert confirmation.subject == "You're confirmed for Wheel Throwing Basics"


def describe_the_sweep():
    def it_reminds_the_recipient_and_never_the_buyer():
        cfg = ClassSettings.load()
        cfg.reminder_hours_before = 24
        cfg.save()
        starts = daily_batch(timezone.now())[0] + timedelta(hours=25)
        _gift(_offering(starts_in=starts - timezone.now()))

        assert run_daily([class_reminder_occurrences], now=timezone.now()) == 1

        assert len(_to(SAM)) == 1 and _to(TAMSIN) == []
        _assert_recipient_sees_no_money()

    def it_sends_the_payment_link_to_the_buyer_worded_for_them():
        buyer = _buyer()
        registration = _gift(buyer=buyer, payment_due_cents=8500, amount_paid_cents=4000)

        send_payment_link_email(registration, actor=None)

        (link,) = _to(TAMSIN)
        assert link.subject == "Finish paying for Sam Okafor's seat in Wheel Throwing Basics"
        assert "Hi Tamsin," in link.body and "Sam Okafor's seat" in link.body and "/pay/" in link.body
        assert "hold their seat" in link.body
        assert _to(SAM) == []
        _assert_buyer_gets_no_manage_link(registration)
        # The buyer's bell opens the pay page, not the recipient's page.
        assert Notification.objects.get(user=buyer.user).url == registration.manage_path + "pay/"

    def it_keeps_a_restored_refunded_gift_a_gift_with_the_link_to_the_buyer(django_capture_on_commit_callbacks):
        buyer = _buyer()
        registration = _gift(buyer=buyer)
        Waiver.objects.create(
            registration=registration,
            kind=Waiver.Kind.LIABILITY,
            waiver_text="Waiver",
            signature_text="Tamsin Lee",
            signed_for="Sam Okafor",
        )
        with django_capture_on_commit_callbacks(execute=True):
            registration.issue_refund()
        mail.outbox.clear()

        seat = registration.restore(actor=None, charge=Registration.RestoreCharge.PAYMENT_LINK)

        assert seat.pk != registration.pk and seat.is_gift
        assert (seat.payer_email, seat.payer_member, seat.gift.message) == (TAMSIN, buyer, "Make me a mug?")
        assert seat.waivers.get().signed_for == "Sam Okafor"
        (link,) = _to(TAMSIN)
        assert link.subject == "Finish paying for Sam Okafor's seat in Wheel Throwing Basics"
        assert _to(SAM) == []
        _assert_buyer_gets_no_manage_link(seat)

    def it_sends_an_ordinary_payment_link_to_the_registrant_as_before():
        registration = RegistrationFactory(
            class_offering=_offering(),
            email=SAM,
            status=Registration.Status.CONFIRMED,
            payment_due_cents=8500,
            amount_paid_cents=0,
        )
        send_payment_link_email(registration, actor=None)
        (link,) = _to(SAM)
        assert link.subject == "You're in! Complete your payment for Wheel Throwing Basics"
        assert "hold your seat" in link.body

    def it_tells_a_removed_recipient_nothing_of_money():
        send_removal_notice(_gift(), was_waitlisted=False)
        (notice,) = _to(SAM)
        assert "You paid" not in notice.body
        _assert_recipient_sees_no_money()

    def it_sends_a_refund_receipt_to_the_buyer_alone(django_capture_on_commit_callbacks):
        registration = _gift()
        with django_capture_on_commit_callbacks(execute=True):
            registration.issue_refund()

        assert _to(SAM) == []
        (receipt,) = _to(TAMSIN)
        assert "Wheel Throwing Basics" in receipt.subject and "Hi Tamsin" in receipt.body
        assert registration.self_serve_token not in receipt.body + _html(receipt)
        assert registration.class_offering.public_url in receipt.body + _html(receipt)

    def it_refunds_the_buyer_when_the_recipient_cancels_ahead(stripe_refund, django_capture_on_commit_callbacks):
        registration = _gift()
        with django_capture_on_commit_callbacks(execute=True):
            registration.cancel_by_registrant(actor=None)

        assert stripe_refund.call_args.kwargs["amount_cents"] == 8500
        assert len(_to(TAMSIN)) == 1
        _assert_recipient_sees_no_money()

    def it_tells_the_recipient_of_a_minimum_cancel_and_refunds_the_buyer(django_capture_on_commit_callbacks):
        offering = _offering(starts_in=timedelta(hours=40), minimum_signups=4, registration_cutoff_hours=48)
        registration = _gift(offering)

        with django_capture_on_commit_callbacks(execute=True):
            cancel_classes_under_minimum(timezone.now())

        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED
        assert len(_to(SAM)) == 1 and "cancel" in _to(SAM)[0].subject.lower()
        assert len(_to(TAMSIN)) == 1
        _assert_recipient_sees_no_money()

    def it_returns_a_card_gift_refunded_as_credit_to_the_signed_in_buyer():
        buyer = _buyer()
        recipient: Member = User.objects.create_user(username="sam", email=SAM).member  # type: ignore[attr-defined]
        registration = _gift(buyer=buyer, member=recipient)

        issue_refund(registration, all_as_credit=True)

        assert Credit.objects.dollar_balance(buyer) == 8500
        assert Credit.objects.dollar_balance(recipient) == 0


def describe_the_payer():
    def it_is_the_registrant_on_an_ordinary_signup():
        member: Member = User.objects.create_user(username="sam", email=SAM).member  # type: ignore[attr-defined]
        registration = RegistrationFactory(class_offering=_offering(), email=SAM, first_name="Sam", member=member)
        assert registration.gift_or_none is None and not registration.is_gift
        assert (registration.payer_email, registration.payer_first_name) == (SAM, "Sam")
        assert registration.payer_member == member and registration.payer_member_id == member.pk

    def it_is_the_buyer_on_a_gift():
        registration = _gift()
        assert registration.is_gift
        assert (registration.payer_email, registration.payer_first_name, registration.full_name) == (
            TAMSIN,
            "Tamsin",
            "Sam Okafor",
        )
        assert str(registration.gift) == f"Gift from Tamsin Lee for registration {registration.pk}"

    def it_names_the_buyer_on_the_refund_receipt():
        context = _gift().refund_receipt_context()
        assert (context["recipient_email"], context["recipient_name"], context["payer_name"]) == (
            TAMSIN,
            "Tamsin",
            "Tamsin Lee",
        )
        assert context["member"] is None

    def it_names_a_signed_in_buyer_by_their_member_label():
        buyer = _buyer()
        context = _gift(buyer=buyer).refund_receipt_context()
        assert context["member"] == buyer and context["payer_name"] == buyer.staff_label
