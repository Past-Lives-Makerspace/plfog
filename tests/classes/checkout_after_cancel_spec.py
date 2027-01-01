"""BDD specs for a class Checkout that outlives its signup: a self cancel, Back from Stripe, a short credit.

A self-cancelled unpaid signup closes its Checkout, and a payment that lands anyway is never given the
seat its released credit or gift code no longer pays for: the admins are alerted instead. Back from
Stripe closes the Checkout before letting the signup go, and a payment naming a signup that is gone
alerts the admins. A paid checkout whose released credit was spent elsewhere alerts billing.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.utils import timezone

from billing.models import BillingSettings, Credit, GiftCertificate
from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, InstructorFactory, UserFactory
from classes.models import (
    EXPIRED_HOLD_CANCEL_REASON,
    WENT_BACK_CANCEL_REASON,
    ClassOffering,
    CmsActivity,
    Registration,
)
from classes.webhook_handlers import apply_paid_class_session, handle_checkout_session_completed
from membership.models import AdminCapability, Member
from tests.classes.seat_orders import JORDAN, order, seats_on

pytestmark = pytest.mark.django_db

_CHECKOUT = "billing.stripe_utils.create_class_checkout_session"
_EXPIRE = "billing.stripe_utils.expire_checkout_session"


@pytest.fixture(autouse=True)
def _no_admin_notify_list(settings: Any) -> None:
    settings.CLASS_ADMIN_NOTIFY_EMAILS = ""


@pytest.fixture
def member_user(db: None) -> Any:
    """A signed up member whose email is the one the register posts below type."""
    from membership.models import MembershipPlan

    plan, _ = MembershipPlan.objects.get_or_create(name="Standard", defaults={"monthly_price": "50.00"})
    user = UserFactory(username="member@example.com", email="member@example.com")
    member = user.member
    member.full_legal_name = "Plain Member"
    member.membership_plan = plan
    member.save(update_fields=["full_legal_name", "membership_plan"])
    return user


def _offering(price: int, slug: str) -> ClassOffering:
    offering: ClassOffering = ClassOfferingFactory(
        title=slug.replace("-", " ").title(),
        slug=slug,
        category=CategoryFactory(),
        instructor=InstructorFactory(),
        status=ClassOffering.Status.PUBLISHED,
        price_cents=price,
        capacity=4,
    )
    start = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    return offering


def _admin(email: str) -> Member:
    member: Member = UserFactory(username=email, email=email).member  # type: ignore[attr-defined]
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


def _billing_approver(email: str = "billing@example.com") -> Member:
    member: Member = UserFactory(username=email, email=email).member  # type: ignore[attr-defined]
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _member_post(credit_shown: int, **extra: str) -> dict[str, str]:
    return {
        "first_name": "Tamsin",
        "last_name": "Lee",
        "email": "member@example.com",
        "liability_signature": "Tamsin Lee",
        "accepts_liability": "on",
        "use_credit": "on",
        "credit_shown_cents": str(credit_shown),
        **extra,
    }


def _code(cents: int, code: str) -> GiftCertificate:
    settings_obj = BillingSettings.load()
    settings_obj.gift_certificates_enabled = True
    settings_obj.save(update_fields=["gift_certificates_enabled"])
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Sam",
        recipient_email="sam@example.com",
        from_name="J",
        buyer_name="J L",
        buyer_email="j@example.com",
        code=code,
        issued_at=timezone.now(),
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _guest_post(email: str, code: str, gift_shown: int) -> dict[str, str]:
    return {
        "first_name": "Guest",
        "last_name": "Person",
        "email": email,
        "liability_signature": "Guest Person",
        "accepts_liability": "on",
        "gift_code": code,
        "gift_shown_cents": str(gift_shown),
    }


def _paid(mock_checkout: Any, session_id: str, payment_intent: str) -> dict[str, Any]:
    kwargs = mock_checkout.call_args.kwargs
    return {
        "id": session_id,
        "payment_status": "paid",
        "payment_intent": payment_intent,
        "amount_total": kwargs["amount_cents"],
        "metadata": dict(kwargs["metadata"]),
    }


def _alerts(prefix: str) -> list[Any]:
    return [m for m in mail.outbox if m.subject.startswith(prefix)]


def describe_a_self_cancelled_unpaid_signup():
    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_closes_its_checkout_so_the_open_tab_cannot_pay(
        mock_checkout: Any, mock_expire: Any, client: Any, member_user: Any
    ):
        client.force_login(member_user)
        offering = _offering(6000, "forge-welding")
        mock_checkout.return_value = {"id": "cs_close", "url": "https://checkout.stripe.com/close"}
        client.post(offering.register_path, data=_member_post(0, use_credit=""))
        registration = Registration.objects.get(class_offering=offering)

        client.post(f"/classes/my/{registration.self_serve_token}/cancel/")

        mock_expire.assert_called_once_with(session_id="cs_close")

    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_never_seats_a_late_payment_after_the_members_credit_was_spent_elsewhere(
        mock_checkout: Any, mock_expire: Any, client: Any, member_user: Any
    ):
        _admin("admin@example.com")
        client.force_login(member_user)
        member = member_user.member
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, member=member, kind=Credit.Kind.REDEEMED)
        expensive = _offering(6000, "expensive-class")
        other = _offering(5000, "other-class")
        mock_checkout.return_value = {"id": "cs_member", "url": "https://checkout.stripe.com/member"}
        client.post(expensive.register_path, data=_member_post(5000))
        registration = Registration.objects.get(class_offering=expensive)
        session = _paid(mock_checkout, "cs_member", "pi_member")
        assert session["amount_total"] == 1000
        client.post(f"/classes/my/{registration.self_serve_token}/cancel/")
        client.post(other.register_path, data=_member_post(5000))
        assert Credit.objects.dollar_balance(member) == 0
        mail.outbox.clear()

        outcome = apply_paid_class_session(registration.pk, session)

        registration.refresh_from_db()
        assert outcome == "orphaned"
        assert registration.status == Registration.Status.CANCELLED
        # The row records what the card paid, so a refund cannot ask Stripe for more.
        assert (registration.stripe_payment_id, registration.amount_paid_cents) == ("pi_member", 1000)
        assert Credit.objects.dollar_balance(member) == 0
        activity = CmsActivity.objects.get(kind=CmsActivity.Kind.DUPLICATE_PAYMENT, registration=registration)
        assert activity.payload["payment_intent"] == "pi_member"
        [alert] = _alerts("Payment needs a decision:")
        assert alert.to == ["admin@example.com"]
        assert "cancelled this signup themselves before paying" in alert.body
        assert "$10.00" in alert.body

    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_never_seats_a_guest_whose_gift_code_was_spent_again(mock_checkout: Any, mock_expire: Any, client: Any):
        certificate = _code(5000, "PL-7KQ4-M2XD")
        first = _offering(6000, "class-a")
        second = _offering(5000, "class-b")
        mock_checkout.return_value = {"id": "cs_guest", "url": "https://checkout.stripe.com/guest"}
        client.post(first.register_path, data=_guest_post("guest@example.com", "PL-7KQ4-M2XD", 5000))
        registration = Registration.objects.get(class_offering=first)
        session = _paid(mock_checkout, "cs_guest", "pi_guest")
        client.post(f"/classes/my/{registration.self_serve_token}/cancel/")
        mock_expire.assert_called_once_with(session_id="cs_guest")
        client.post(second.register_path, data=_guest_post("guest2@example.com", "PL-7KQ4-M2XD", 5000))
        assert Credit.objects.code_balance(certificate) == 0

        with patch("classes.webhook_handlers.send_orphaned_payment_alert") as alert:
            outcome = apply_paid_class_session(registration.pk, session)

        registration.refresh_from_db()
        assert outcome == "orphaned"
        assert registration.status == Registration.Status.CANCELLED
        assert Credit.objects.code_balance(certificate) == 0
        alert.assert_called_once()

    @patch(_EXPIRE)
    def it_alerts_on_the_cancelled_seat_of_a_paid_order_and_seats_the_rest(mock_expire: Any, client: Any):
        seats_on()
        offering = _offering(4500, "group-class")
        with patch(
            _CHECKOUT, return_value={"id": "cs_order", "url": "https://checkout.stripe.com/order"}
        ) as mock_checkout:
            client.post(offering.register_path, order("me", JORDAN))
        me = Registration.objects.get(class_offering=offering, email="kristen@example.com")
        jordan = Registration.objects.get(class_offering=offering, email=JORDAN["email"])
        me.cancel_by_registrant(actor=None)
        mock_expire.assert_called_once_with(session_id="cs_order")

        with patch("classes.webhook_handlers.send_orphaned_payment_alert") as alert:
            handle_checkout_session_completed({"data": {"object": _paid(mock_checkout, "cs_order", "pi_order")}})

        me.refresh_from_db()
        jordan.refresh_from_db()
        assert me.status == Registration.Status.CANCELLED
        assert jordan.status == Registration.Status.CONFIRMED
        assert [c.args[0].pk for c in alert.call_args_list] == [me.pk]

    def it_leaves_an_expired_checkout_alone_when_its_hold_is_released(member_user: Any):
        registration = Registration.objects.create(
            class_offering=_offering(4500, "expiry-class"),
            first_name="Tamsin",
            last_name="Lee",
            email="member@example.com",
            status=Registration.Status.PENDING,
            stripe_session_id="cs_dead",
        )
        with patch(_EXPIRE) as mock_expire:
            assert registration.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        mock_expire.assert_not_called()


def describe_a_paid_checkout_short_of_the_credit_it_planned():
    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_confirms_the_seat_and_alerts_billing_with_what_is_owed(
        mock_checkout: Any, mock_expire: Any, client: Any, member_user: Any, django_capture_on_commit_callbacks: Any
    ):
        _billing_approver()
        client.force_login(member_user)
        member = member_user.member
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, member=member, kind=Credit.Kind.REDEEMED)
        expensive = _offering(6000, "short-class")
        other = _offering(5000, "spent-class")
        mock_checkout.return_value = {"id": "cs_short", "url": "https://checkout.stripe.com/short"}
        client.post(expensive.register_path, data=_member_post(5000))
        registration = Registration.objects.get(class_offering=expensive)
        session = _paid(mock_checkout, "cs_short", "pi_short")
        # The checkout ran out (#419's self healing confirm still takes a late payment), and the credit moved on.
        registration.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        client.post(other.register_path, data=_member_post(5000))
        mail.outbox.clear()

        with django_capture_on_commit_callbacks(execute=True):
            outcome = apply_paid_class_session(registration.pk, session)

        registration.refresh_from_db()
        assert outcome == "confirmed"
        assert registration.balance_due_cents == 5000
        [alert] = _alerts("Class payment short of its credit:")
        assert alert.to == ["billing@example.com"]
        assert "$50.00 still owed" in alert.body
        assert "https://dashboard.stripe.com/payments/pi_short" in alert.body

    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_sends_no_alert_when_the_credit_is_still_there(
        mock_checkout: Any, mock_expire: Any, client: Any, member_user: Any, django_capture_on_commit_callbacks: Any
    ):
        _billing_approver()
        client.force_login(member_user)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=5000, member=member_user.member, kind=Credit.Kind.REDEEMED
        )
        offering = _offering(6000, "covered-class")
        mock_checkout.return_value = {"id": "cs_ok", "url": "https://checkout.stripe.com/ok"}
        client.post(offering.register_path, data=_member_post(5000))
        registration = Registration.objects.get(class_offering=offering)
        registration.release_hold(reason=EXPIRED_HOLD_CANCEL_REASON)
        mail.outbox.clear()

        with django_capture_on_commit_callbacks(execute=True):
            outcome = apply_paid_class_session(registration.pk, _paid(mock_checkout, "cs_ok", "pi_ok"))

        registration.refresh_from_db()
        assert outcome == "confirmed"
        assert registration.balance_due_cents == 0
        assert not _alerts("Class payment short of its credit:")


def describe_back_from_stripe():
    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_closes_the_checkout_before_letting_the_signup_go(
        mock_checkout: Any, mock_expire: Any, client: Any, member_user: Any
    ):
        client.force_login(member_user)
        offering = _offering(6000, "back-class")
        mock_checkout.return_value = {"id": "cs_back", "url": "https://checkout.stripe.com/back"}
        client.post(offering.register_path, data=_member_post(0, use_credit=""))
        cancel_url = mock_checkout.call_args.kwargs["cancel_url"]

        client.get(cancel_url.split("testserver")[1])

        assert Registration.objects.get(class_offering=offering).cancellation_reason == WENT_BACK_CANCEL_REASON
        mock_expire.assert_called_once_with(session_id="cs_back")

    @patch(_EXPIRE)
    def it_closes_a_group_orders_one_checkout_before_letting_its_seats_go(mock_expire: Any, client: Any):
        seats_on()
        offering = _offering(4500, "back-order")
        with patch(
            _CHECKOUT, return_value={"id": "cs_back_order", "url": "https://checkout.stripe.com/bo"}
        ) as mock_checkout:
            client.post(offering.register_path, order("me", JORDAN))
        cancel_url = mock_checkout.call_args.kwargs["cancel_url"]

        client.get(cancel_url.split("testserver")[1])

        seats = Registration.objects.filter(class_offering=offering)
        assert [seat.cancellation_reason for seat in seats] == [WENT_BACK_CANCEL_REASON] * 2
        mock_expire.assert_called_once_with(session_id="cs_back_order")

    @patch(_EXPIRE)
    @patch(_CHECKOUT)
    def it_alerts_the_admins_when_a_payment_names_a_signup_that_is_gone(
        mock_checkout: Any, mock_expire: Any, client: Any, member_user: Any
    ):
        _admin("admin@example.com")
        client.force_login(member_user)
        offering = _offering(6000, "gone-class")
        mock_checkout.return_value = {"id": "cs_gone", "url": "https://checkout.stripe.com/gone"}
        client.post(offering.register_path, data=_member_post(0, use_credit=""))
        registration = Registration.objects.get(class_offering=offering)
        registration_pk = registration.pk
        registration.delete()  # by an admin, by hand
        mail.outbox.clear()

        outcome = apply_paid_class_session(registration_pk, _paid(mock_checkout, "cs_gone", "pi_gone"))

        assert outcome == "orphaned"
        [alert] = _alerts("Payment needs a decision:")
        assert alert.to == ["admin@example.com"]
        assert f"signup #{registration_pk}, which no longer exists" in alert.body
        assert "$60.00" in alert.body
        assert "https://dashboard.stripe.com/payments/pi_gone" in alert.body
        assert "gone-class" in alert.body

    def it_alerts_without_a_payment_link_when_the_session_names_no_payment(db: None):
        _admin("admin@example.com")
        mail.outbox.clear()

        outcome = apply_paid_class_session(
            987654,
            {"id": "cs_nopi", "payment_status": "paid", "metadata": {"kind": "class_registration"}},
        )

        assert outcome == "orphaned"
        [alert] = _alerts("Payment needs a decision:")
        assert "paid an unknown amount" in alert.body
        assert "Stripe payment: https://dashboard.stripe.com/payments\n" in alert.body
