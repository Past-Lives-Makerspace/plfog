"""BDD specs for the orientation Checkout webhook handlers and the billing fan-in router."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from django.core import mail

from core.models import SiteActivity
from membership import webhook_handlers
from membership.models import OrientationBooking, OrientationSlot
from tests.membership.stripe_intents import charged_at_once
from tests.membership.factories import (
    GuildOrientationSettingsFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _charged_at_once():
    """Every session here charged the card at once, as checkouts did before #1128.

    The card hold road (manual capture) has its own spec: ``orientation_card_hold_spec.py``.
    """
    with charged_at_once():
        yield


def _event(kind: str = "orientation_booking", *, booking_id=None, payment_status: str = "paid", **extra):
    session = {
        "id": "cs_hook_1",
        "metadata": {"kind": kind},
        "payment_status": payment_status,
        "payment_intent": "pi_hook_1",
        "amount_total": 1500,
        **extra,
    }
    if booking_id is not None:
        session["metadata"]["booking_id"] = str(booking_id)
    return {"data": {"object": session}}


def _hold(**overrides):
    from tests.membership.factories import MemberFactory

    from django.contrib.auth.models import User
    from django.db.models.signals import post_save
    from factory.django import mute_signals

    settings_obj = GuildOrientationSettingsFactory()
    OrientationTypeFactory(guild=settings_obj.guild, price_cents=1500)
    # The lead has a login: the request reaches only people who hold switches (#524).
    # Signals muted so create_user does not provision a second Member for the user.
    lead = MemberFactory()
    with mute_signals(post_save):
        lead.user = User.objects.create_user(username=f"hold_lead_{lead.pk}", email=f"hold_lead_{lead.pk}@example.com")
    lead.save(update_fields=["user"])
    settings_obj.guild.guild_lead = lead
    settings_obj.guild.save(update_fields=["guild_lead"])
    slot = OrientationSlotFactory(guild=settings_obj.guild)
    defaults = {
        "slot": slot,
        "status": OrientationBooking.Status.PENDING_PAYMENT,
        "amount_paid_cents": 1500,
        "stripe_session_id": "cs_hook_1",
    }
    defaults.update(overrides)
    return OrientationBookingFactory(**defaults)


def describe_handle_checkout_session_completed():
    def it_flips_the_hold_to_requested_and_fires_the_full_fan_out():
        hold = _hold()
        mail.outbox.clear()

        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk))

        hold.refresh_from_db()
        assert hold.status == OrientationBooking.Status.REQUESTED
        assert hold.stripe_payment_id == "pi_hook_1"
        assert hold.amount_paid_cents == 1500
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.ORIENTATION_REQUESTED).exists()
        subjects = [m.subject.lower() for m in mail.outbox]
        assert any("request received" in s for s in subjects)  # member email
        assert any("new orientation request" in s for s in subjects)  # lead/orientor email

    def it_stamps_the_webhooks_amount_total_as_canonical():
        hold = _hold(amount_paid_cents=1500)
        with charged_at_once(1600):
            webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk, amount_total=1600))
        hold.refresh_from_db()
        assert hold.amount_paid_cents == 1600

    def it_is_idempotent_on_redelivery():
        hold = _hold()
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk))
        first_email_count = len(mail.outbox)

        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk))

        hold.refresh_from_db()
        assert hold.status == OrientationBooking.Status.REQUESTED
        assert len(mail.outbox) == first_email_count  # status guard: no second send

    def it_dedupes_the_fan_out_even_past_the_status_guard():
        # Force the fan-out to run twice; the emit period makes the emails single-send.
        from membership import orientations

        hold = _hold()
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk))
        count = len(mail.outbox)
        orientations._fan_out_request(hold)
        assert len(mail.outbox) == count

    def it_ignores_an_unpaid_session():
        hold = _hold()
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk, payment_status="unpaid"))
        hold.refresh_from_db()
        assert hold.status == OrientationBooking.Status.PENDING_PAYMENT

    def _billing_approver():
        from django.contrib.auth.models import User
        from django.db.models.signals import post_save
        from factory.django import mute_signals

        from membership.models import AdminCapability
        from tests.membership.factories import MemberFactory

        member = MemberFactory(_pre_signup_email="billing-approver@example.com")
        with mute_signals(post_save):
            user = User.objects.create_user(username=f"ba{member.pk}", email="billing-approver@example.com")
        member.user = user
        member.save(update_fields=["user"])
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
        return member

    def it_logs_and_alerts_billing_admins_on_a_missing_booking(caplog):
        import logging

        _billing_approver()
        mail.outbox.clear()
        with caplog.at_level(logging.ERROR, logger="membership.webhook_handlers"):
            webhook_handlers.handle_checkout_session_completed(_event(booking_id=999999))
        assert any("no in-app trace" in record.getMessage() for record in caplog.records)
        alert = next(m for m in mail.outbox if "Orphaned orientation payment" in m.subject)
        assert "billing-approver@example.com" in alert.to

    def it_alerts_when_a_paid_session_lands_on_a_booking_with_no_recorded_payment():
        # Not a re-delivery: the booking resolved without money ever being stamped.
        _billing_approver()
        booking = _hold(status=OrientationBooking.Status.DECLINED, amount_paid_cents=0, stripe_payment_id="")
        mail.outbox.clear()

        webhook_handlers.handle_checkout_session_completed(_event(booking_id=booking.pk))

        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.DECLINED  # untouched
        assert any("Orphaned orientation payment" in m.subject for m in mail.outbox)

    def it_reaches_a_billing_administrator_who_switched_the_email_off():
        # Money with no in-app home: the email is forced, so no switch can stop it.
        from core.models import NotificationPreference, TransactionalEmailLog

        approver = _billing_approver()
        NotificationPreference.objects.create(
            user=approver.user, event_key="membership.orientation_orphan_payment", channel="email", enabled=False
        )
        mail.outbox.clear()

        webhook_handlers.handle_checkout_session_completed(_event(booking_id=999999))

        alerts = [m for m in mail.outbox if "Orphaned orientation payment" in m.subject]
        assert [m.to for m in alerts] == [["billing-approver@example.com"]]
        assert TransactionalEmailLog.objects.filter(trigger_kind="membership.orientation_orphan_payment").count() == 1

    def it_alerts_once_per_checkout_session():
        # The dedupe trap: the period is the session, so a second orphaned session is its
        # own alert while a Stripe re-delivery of the first is not re-sent.
        _billing_approver()
        mail.outbox.clear()

        webhook_handlers.handle_checkout_session_completed(_event(booking_id=999998, id="cs_orphan_a"))
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=999998, id="cs_orphan_b"))
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=999998, id="cs_orphan_b"))

        alerts = [m for m in mail.outbox if "Orphaned orientation payment" in m.subject]
        assert len(alerts) == 2
        assert {line for m in alerts for line in m.body.splitlines() if line.startswith("Checkout session:")} == {
            "Checkout session: cs_orphan_a",
            "Checkout session: cs_orphan_b",
        }

    def it_stays_quiet_on_a_true_redelivery():
        _billing_approver()
        hold = _hold()
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk))
        mail.outbox.clear()

        webhook_handlers.handle_checkout_session_completed(_event(booking_id=hold.pk))

        assert not any("Orphaned orientation payment" in m.subject for m in mail.outbox)

    def it_ignores_other_kinds():
        hold = _hold()
        webhook_handlers.handle_checkout_session_completed(_event(kind="class_registration", booking_id=hold.pk))
        hold.refresh_from_db()
        assert hold.status == OrientationBooking.Status.PENDING_PAYMENT

    def it_ignores_a_session_with_no_booking_id():
        webhook_handlers.handle_checkout_session_completed(_event())  # no booking_id — logs and returns


def describe_handle_checkout_session_expired():
    def it_deletes_the_still_pending_hold():
        hold = _hold()
        webhook_handlers.handle_checkout_session_expired(_event(booking_id=hold.pk))
        assert not OrientationBooking.objects.filter(pk=hold.pk).exists()

    def it_deletes_the_orphan_custom_slot_too():
        settings_obj = GuildOrientationSettingsFactory()
        OrientationTypeFactory(guild=settings_obj.guild, price_cents=1500)
        slot = OrientationSlotFactory(guild=settings_obj.guild, seats=1, source=OrientationSlot.Source.CUSTOM)
        hold = OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.PENDING_PAYMENT)
        webhook_handlers.handle_checkout_session_expired(_event(booking_id=hold.pk))
        assert not OrientationSlot.objects.filter(pk=slot.pk).exists()

    def it_never_touches_a_booking_that_already_advanced():
        booking = _hold(status=OrientationBooking.Status.REQUESTED)
        webhook_handlers.handle_checkout_session_expired(_event(booking_id=booking.pk))
        assert OrientationBooking.objects.filter(pk=booking.pk).exists()

    def it_ignores_other_kinds():
        hold = _hold()
        webhook_handlers.handle_checkout_session_expired(_event(kind="class_registration", booking_id=hold.pk))
        assert OrientationBooking.objects.filter(pk=hold.pk).exists()

    def it_ignores_a_session_with_no_booking_id():
        webhook_handlers.handle_checkout_session_expired(_event())


def describe_billing_fan_in_router():
    def it_calls_every_registered_completed_handler_in_turn():
        from unittest.mock import Mock

        from billing import views as billing_views

        first, second = Mock(), Mock()
        event = _event(booking_id=1)
        with patch.object(billing_views, "_CHECKOUT_COMPLETED_HANDLERS", [first, second]):
            billing_views._dispatch_checkout_completed(event)
        first.assert_called_once_with(event)
        second.assert_called_once_with(event)

    def it_registers_the_classes_orientation_reservation_and_late_fee_handlers_for_completed_sessions():
        from billing import views as billing_views
        from billing import webhook_handlers as billing_handlers
        from classes import webhook_handlers as classes_handlers
        from sell import webhook_handlers as sell_handlers

        assert billing_views._CHECKOUT_COMPLETED_HANDLERS == [
            classes_handlers.handle_checkout_session_completed,
            webhook_handlers.handle_checkout_session_completed,
            webhook_handlers.handle_reservation_checkout_completed,
            webhook_handlers.handle_cubby_checkout_completed,
            billing_handlers.handle_late_fee_checkout_completed,
            billing_handlers.handle_orientation_bill_checkout_completed,
            billing_handlers.handle_fine_checkout_completed,
            billing_handlers.handle_gift_certificate_checkout_completed,
            sell_handlers.handle_checkout_session_completed,
        ]

    def it_routes_an_orientation_session_through_the_real_fan_in():
        # The classes handler self-filters on kind and passes the event through untouched.
        from billing import views as billing_views

        hold = _hold()
        billing_views._dispatch_checkout_completed(_event(booking_id=hold.pk))
        hold.refresh_from_db()
        assert hold.status == OrientationBooking.Status.REQUESTED

    def it_routes_expired_sessions_to_the_orientation_handler():
        from billing import views as billing_views

        hold = _hold()
        billing_views._dispatch_checkout_expired(_event(booking_id=hold.pk))
        assert not OrientationBooking.objects.filter(pk=hold.pk).exists()

    def it_registers_both_checkout_events_in_the_webhook_map():
        from billing import views as billing_views

        assert (
            billing_views._WEBHOOK_HANDLERS["checkout.session.completed"] is billing_views._dispatch_checkout_completed
        )
        assert billing_views._WEBHOOK_HANDLERS["checkout.session.expired"] is billing_views._dispatch_checkout_expired


def describe_orphan_alert_edges():
    def it_sends_no_alert_when_nobody_holds_billing_administrator():
        mail.outbox.clear()
        webhook_handlers.handle_checkout_session_completed(_event(booking_id=999999))
        assert not any("Orphaned orientation payment" in m.subject for m in mail.outbox)


def describe_delete_hold_guard():
    def it_never_deletes_a_booking_that_already_advanced():
        from membership import orientations

        booking = _hold(status=OrientationBooking.Status.REQUESTED, stripe_payment_id="pi_live")
        orientations._delete_hold(booking, expire_session=False)
        assert OrientationBooking.objects.filter(pk=booking.pk).exists()
