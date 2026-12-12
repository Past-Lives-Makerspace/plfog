"""BDD specs for dollar credit on equipment bookings (#1490 part 7).

A paid booking takes machine hours on the item first, then the member's dollar credit, then the
card. Either credit can be unticked; a booking credit covers in full books with no Stripe; the
unpaid hold's release gives the dollars back with the hours; cancel and decline send each part back
where it came from; End Early stays hours; the payee is paid in full from the certificate's charge;
Reconciliation shows the credit part. Names are factory strings no changelog could contain.
"""

from __future__ import annotations

import threading
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.utils import timezone

from billing.models import BillingSettings, Credit, GiftCertificate, PaymentRefund, Payout, PayoutAccount
from billing.payments_panel import PanelWindow
from billing.reconciliation import build_reconciliation, gift_credit_summary
from membership import equipment as equipment_service
from membership.models import Equipment, EquipmentError, EquipmentReservation, Member
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentReservationFactory,
    EquipmentStaffMembershipFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

HOLD = EquipmentReservation.Status.PENDING_PAYMENT
_SESSION = {"id": "cs_dollars_1", "url": "https://checkout.stripe.example/cs_dollars_1"}
CHANGED = r"^Your credit here just changed\. Please pick your time again\.$"


def _day(offset: int = 2):
    return timezone.localdate() + timedelta(days=offset)


def _at(day, hour: int):
    return timezone.make_aware(datetime.combine(day, time(hour, 0)))


def _hourly(**kwargs: Any) -> Equipment:
    """A $20 an hour item open 8 to 5 two days out."""
    kwargs.setdefault("name", "Wrenfold Plasma Table")
    equipment = EquipmentFactory(
        pricing=Equipment.Pricing.HOURLY, hourly_rate_cents=2000, max_duration_minutes=480, **kwargs
    )
    EquipmentHoursFactory(equipment=equipment, weekday=_day().weekday(), start_time=time(8, 0), end_time=time(17, 0))
    return equipment


def _member(username: str = "quillamore") -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="x")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["status"])
    return member


def _hours(equipment: Equipment, member: Member, minutes: int) -> None:
    Credit.objects.create(
        unit=Credit.Unit.HOURS, equipment=equipment, member=member, amount=minutes, kind=Credit.Kind.GRANTED
    )


def _dollars(member: Member, cents: int, certificate: GiftCertificate | None = None) -> None:
    Credit.objects.create(
        unit=Credit.Unit.DOLLARS, member=member, amount=cents, certificate=certificate, kind=Credit.Kind.REFUNDED
    )


def _balance(member: Member) -> int:
    return Credit.objects.dollar_balance(member)


def describe_quote_booking():
    def it_takes_hours_then_dollars_then_card():
        table = _hourly()
        quote = equipment_service.quote_booking(table, 180, None, hours_balance=120, dollar_balance=2000)
        assert (quote.full_cents, quote.hours_minutes, quote.hours_cents) == (6000, 120, 4000)
        assert (quote.dollars_cents, quote.card_cents, quote.price_cents) == (2000, 0, 2000)

    def it_never_leaves_the_card_a_part_under_fifty_cents():
        table = _hourly()
        quote = equipment_service.quote_booking(table, 60, None, hours_balance=0, dollar_balance=1980)
        assert (quote.dollars_cents, quote.card_cents) == (1950, 50)


def describe_the_free_road():
    def it_books_a_time_hours_and_dollars_cover_with_no_stripe():
        table = _hourly()
        member = _member()
        _hours(table, member, 120)
        _dollars(member, 3000)

        booking = equipment_service.reserve(
            table, member, _at(_day(), 9), 180, credit_expected=120, use_dollars=True, dollars_expected=2000
        )

        assert booking.status == EquipmentReservation.Status.CONFIRMED
        assert (booking.credit_minutes, booking.credit_cents, booking.amount_paid_cents) == (120, 2000, 2000)
        assert booking.stripe_payment_id == ""
        assert _balance(member) == 1000
        spent = Credit.objects.dollars().get(kind=Credit.Kind.SPENT)
        assert (spent.amount, spent.reservation, spent.member) == (-2000, booking, member)
        assert spent.words.text == "Used on your Wrenfold Plasma Table booking"

    def it_refuses_when_the_dollars_shown_differ():
        table = _hourly()
        member = _member()
        _dollars(member, 6000)
        with pytest.raises(EquipmentError, match=CHANGED):
            equipment_service.reserve(table, member, _at(_day(), 9), 180, use_dollars=True, dollars_expected=5000)
        assert _balance(member) == 6000
        assert not EquipmentReservation.objects.exists()

    def it_uses_no_dollars_when_unticked():
        table = _hourly()
        member = _member()
        _dollars(member, 6000)
        with pytest.raises(EquipmentError, match="price for this time just changed"):
            equipment_service.reserve(table, member, _at(_day(), 9), 180, use_dollars=False, dollars_expected=6000)
        assert _balance(member) == 6000

    def it_pays_by_dollars_alone_when_the_hours_are_unticked():
        table = _hourly()
        member = _member()
        _hours(table, member, 180)
        _dollars(member, 6000)
        booking = equipment_service.reserve(
            table,
            member,
            _at(_day(), 9),
            180,
            credit_expected=180,
            use_hours=False,
            use_dollars=True,
            dollars_expected=6000,
        )
        assert (booking.credit_minutes, booking.credit_cents) == (0, 6000)
        assert Credit.objects.balance_for(member, table) == 180
        assert _balance(member) == 0

    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_spends_one_balance_once_when_a_booking_and_a_tab_charge_race():
        from billing.management.commands.bill_tabs import Command
        from tests.billing.factories import BillingSettingsFactory, TabEntryFactory, TabFactory

        BillingSettingsFactory()
        table = _hourly()
        member = _member()
        _dollars(member, 6000)
        tab = TabFactory(member=member, stripe_customer_id="cus_race")
        TabEntryFactory(tab=tab, amount=Decimal("60.00"))
        outcomes: list[str] = []

        def book() -> None:
            try:
                equipment_service.reserve(table, member, _at(_day(), 9), 180, use_dollars=True, dollars_expected=6000)
                outcomes.append("booked")
            except EquipmentError:
                outcomes.append("refused")
            finally:
                connection.close()

        def bill() -> None:
            try:
                Command()._process_tab(tab, BillingSettings.load())
                outcomes.append("billed")
            finally:
                connection.close()

        threads = [threading.Thread(target=book), threading.Thread(target=bill)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert _balance(member) == 0
        assert -sum(Credit.objects.dollars().filter(kind=Credit.Kind.SPENT).values_list("amount", flat=True)) == 6000


def describe_the_checkout_road():
    @patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION)
    def it_charges_the_card_only_what_the_hours_and_dollars_leave(mock_create):
        table = _hourly()
        member = _member()
        _hours(table, member, 60)
        _dollars(member, 2500)

        equipment_service.start_reservation_checkout(
            table, member, _at(_day(), 8), 240, credit_expected=60, use_dollars=True, dollars_expected=2500
        )

        assert mock_create.call_args.kwargs["amount_cents"] == 3500
        hold = EquipmentReservation.objects.get(member=member)
        assert (hold.status, hold.credit_minutes, hold.credit_cents, hold.amount_paid_cents) == (HOLD, 60, 2500, 0)
        assert _balance(member) == 0

    def it_stamps_the_card_and_the_credit_when_the_hold_is_paid():
        table = _hourly()
        member = _member()
        _dollars(member, 2500)
        with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
            equipment_service.start_reservation_checkout(
                table, member, _at(_day(), 8), 240, use_dollars=True, dollars_expected=2500
            )
        hold = EquipmentReservation.objects.get(member=member)
        equipment_service.finalize_paid_reservation(hold, payment_intent="pi_dollars_1", amount_total=5500)
        hold.refresh_from_db()
        assert (hold.status, hold.amount_paid_cents, hold.card_paid_cents) == (
            EquipmentReservation.Status.CONFIRMED,
            8000,
            5500,
        )
        assert hold.took_payment
        assert hold.credit_paid_label == "$25.00 credit used"

    @patch("billing.stripe_utils.expire_checkout_session")
    @patch(
        "billing.stripe_utils.retrieve_checkout_session",
        return_value={"id": "cs_dollars_1", "status": "expired", "payment_status": "unpaid"},
    )
    def it_gives_hours_and_dollars_back_when_the_unpaid_hold_is_released(mock_retrieve, mock_expire):
        table = _hourly()
        member = _member()
        _hours(table, member, 60)
        _dollars(member, 2500)
        with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
            equipment_service.start_reservation_checkout(
                table, member, _at(_day(), 8), 240, credit_expected=60, use_dollars=True, dollars_expected=2500
            )
        hold = EquipmentReservation.objects.get(member=member)
        assert not hold.took_payment

        assert equipment_service.release_hold_if_unpaid(hold) == "released"

        assert _balance(member) == 2500
        assert Credit.objects.balance_for(member, table) == 60

    @patch("billing.stripe_utils.create_checkout_session", side_effect=RuntimeError("stripe down"))
    def it_gives_the_dollars_back_when_stripe_fails(mock_create):
        table = _hourly()
        member = _member()
        _dollars(member, 2500)
        with pytest.raises(RuntimeError):
            equipment_service.start_reservation_checkout(
                table, member, _at(_day(), 8), 240, use_dollars=True, dollars_expected=2500
            )
        assert _balance(member) == 2500


def _paid(table: Equipment, member: Member, *, card: int, credit: int, **kwargs: Any) -> EquipmentReservation:
    """A confirmed booking three days out, paid ``credit`` in dollar credit and ``card`` by card."""
    booking = EquipmentReservationFactory(
        equipment=table,
        member=member,
        starts_at=timezone.now() + timedelta(days=3),
        ends_at=timezone.now() + timedelta(days=3, hours=3),
        amount_paid_cents=card + credit,
        credit_cents=credit,
        stripe_payment_id="pi_dollars_back" if card else "",
        **kwargs,
    )
    if credit:
        _dollars(member, credit)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, member=member, amount=-credit, kind=Credit.Kind.SPENT, reservation=booking
        )
    return booking


def describe_giving_it_back():
    @patch("billing.stripe_utils.create_refund", return_value={"id": "re_dollars_1", "status": "succeeded"})
    def it_returns_the_credit_to_credit_and_the_card_to_the_card_on_a_cancel(mock_refund):
        table = _hourly()
        member = _member()
        booking = _paid(table, member, card=3500, credit=2500)

        booking.cancel(member)

        assert mock_refund.call_args.kwargs["amount_cents"] == 3500
        assert _balance(member) == 2500
        restored = Credit.objects.dollars().get(kind=Credit.Kind.RESTORED)
        assert (restored.amount, restored.reservation) == (2500, booking)
        refund = PaymentRefund.objects.get(reservation=booking)
        assert (refund.amount_cents, refund.credit_cents) == (6000, 2500)
        assert booking.refund_outcome == "refunded"
        line = equipment_service.refund_line(booking)
        assert line.startswith("Your $25.00 credit is back on My Tab. Your $35.00 has been refunded to your card.")

    @patch("billing.stripe_utils.create_refund")
    def it_returns_an_all_credit_booking_with_no_stripe_call(mock_refund):
        table = _hourly(requires_approval=True)
        member = _member()
        manager = _member("hollowmere")
        EquipmentStaffMembershipFactory(equipment=table, member=manager)
        booking = _paid(table, member, card=0, credit=6000, status=EquipmentReservation.Status.PENDING_APPROVAL)

        booking.decline(manager, reason="Torch head cracked")

        mock_refund.assert_not_called()
        assert _balance(member) == 6000
        assert booking.refund_outcome == "refunded"
        assert equipment_service.refund_line(booking) == "Your $60.00 credit is back on My Tab. "

    def it_refuses_all_as_credit_on_a_booking():
        from billing.exceptions import RefundNotPossibleError

        booking = _paid(_hourly(), _member(), card=3500, credit=2500)
        with pytest.raises(RefundNotPossibleError):
            booking.refund_split(6000, all_as_credit=True)

    @patch("billing.stripe_utils.create_refund", return_value={"id": "re_dollars_2", "status": "succeeded"})
    def it_splits_a_partial_refund_from_payments_the_way_it_was_paid(mock_refund):
        booking = _paid(_hourly(), _member(), card=3000, credit=3000)
        booking.issue_refund(amount_cents=2000)
        assert mock_refund.call_args.kwargs["amount_cents"] == 1000
        booking.refresh_from_db()
        assert (booking.credit_left_cents, booking.card_left_cents, booking.refundable_here_cents) == (2000, 2000, 4000)

    def it_keeps_end_early_as_hours_on_a_dollar_paid_booking():
        table = _hourly(early_end_credit=True)
        member = _member()
        starts = timezone.now() - timedelta(hours=1)
        booking = EquipmentReservationFactory(
            equipment=table,
            member=member,
            starts_at=starts,
            ends_at=starts + timedelta(hours=4),
            amount_paid_cents=8000,
            credit_cents=8000,
        )
        _dollars(member, 8000)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, member=member, amount=-8000, kind=Credit.Kind.SPENT, reservation=booking
        )

        minutes = booking.end_early(member)

        assert minutes == 180
        assert Credit.objects.balance_for(member, table) == 180
        assert _balance(member) == 0  # no dollar line came back
        assert not PaymentRefund.objects.exists()


def describe_payee_and_reconciliation():
    NOW = timezone.now()

    def _turn_on(payee: Member) -> None:
        BillingSettings.objects.filter(pk=1).update(connect_enabled=True, payouts_on_since=NOW - timedelta(days=60))
        PayoutAccount.objects.create(
            member=payee,
            stripe_account_id=f"acct_{payee.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=NOW - timedelta(days=50),
        )

    def _certificate() -> GiftCertificate:
        certificate = GiftCertificate.objects.create(
            amount_cents=10000,
            recipient_name="Odo Fernhill",
            recipient_email="odo@example.com",
            from_name="Pell",
            buyer_name="Pell Ashgrove",
            buyer_email="pell@example.com",
            code="PL-TEST-P7A1",
            stripe_payment_id="pi_cert_p7",
            issued_at=NOW - timedelta(days=30),
        )
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=10000, certificate=certificate, kind=Credit.Kind.BOUGHT)
        return certificate

    def it_counts_a_credit_paid_booking_as_through_stripe_and_splits_its_transfers():
        from billing.payouts import Earning

        BillingSettings.load()
        payee = _member("tamblewick")
        table = _hourly(payee=payee)
        _turn_on(payee)
        certificate = _certificate()
        member = _member()
        booking = _paid(table, member, card=3000, credit=0)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            member=member,
            certificate=certificate,
            amount=-3000,
            kind=Credit.Kind.SPENT,
            reservation=booking,
        )
        EquipmentReservation.objects.filter(pk=booking.pk).update(amount_paid_cents=6000, credit_cents=3000)
        booking.refresh_from_db()

        earning = Earning(
            kind="reservation",
            source=booking,
            payee=payee,
            item="x",
            payer="y",
            taught_at=booking.starts_at,
            paid_at=booking.created_at,
            share_cents=4200,
        )
        assert earning.paid_through_stripe
        payout = Payout.objects.create(
            reservation=booking, payee=payee, amount_cents=4200, due_at=NOW, status=Payout.Status.PENDING
        )
        assert [(part.certificate_id, part.cents) for part in payout.transfer_parts()] == [
            (None, 2100),
            (certificate.pk, 2100),
        ]

    def it_owes_a_booking_paid_with_credit_no_certificate_backs_by_hand():
        from billing.payouts import Earning

        member = _member()
        booking = _paid(_hourly(), member, card=0, credit=6000)
        earning = Earning(
            kind="reservation",
            source=booking,
            payee=member,
            item="x",
            payer="y",
            taught_at=booking.starts_at,
            paid_at=booking.created_at,
            share_cents=4200,
        )
        assert not earning.paid_through_stripe

    def it_shows_the_credit_part_on_the_reservation_line_and_counts_it_spent():
        member = _member()
        certificate = _certificate()
        booking = _paid(_hourly(), member, card=0, credit=0)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            member=member,
            certificate=certificate,
            amount=-6000,
            kind=Credit.Kind.SPENT,
            reservation=booking,
        )
        EquipmentReservation.objects.filter(pk=booking.pk).update(amount_paid_cents=6000, credit_cents=6000)
        today = timezone.localdate()
        window = PanelWindow(start=today - timedelta(days=1), end=today + timedelta(days=1))

        result = build_reconciliation(window=window)

        line = next(line for line in result.lines if line.source_kind == "reservation")
        assert (line.gross_cents, line.credit_cents, line.card_cents, line.stripe_fee_cents) == (6000, 6000, 0, 0)
        summary = gift_credit_summary(window)
        assert summary is not None
        assert (summary.spent_cents, summary.spent_count) == (6000, 1)


def describe_refund_home():
    def it_homes_a_bookings_extra_credit_with_its_member():
        from billing.credit_spend import refund_home

        member = _member()
        booking = _paid(_hourly(), member, card=3000, credit=0)
        assert refund_home(booking) == (member.pk, None)

    def it_homes_a_signups_extra_credit_with_its_payer():
        from billing.credit_spend import refund_home
        from classes.factories import RegistrationFactory

        member = _member()
        registration = RegistrationFactory(member=member)
        assert refund_home(registration) == (registration.payer_member_id, None)


def describe_review_round_one_fixes():
    def it_tells_the_cancel_message_which_part_goes_back_to_credit_and_which_to_the_card():
        from hub.equipment_views import _refund_sentence

        all_credit = _paid(_hourly(), _member(), card=0, credit=2000)
        all_credit.refund_outcome = "refunded"
        assert _refund_sentence(all_credit) == " Your $20.00 credit is back on My Tab."
        mixed = _paid(_hourly(name="Ribbonmoor Lathe"), _member("ribbonmoor"), card=3500, credit=2500)
        mixed.refund_outcome = "refunded"
        assert _refund_sentence(mixed) == (
            " Your $25.00 credit is back on My Tab. Your $35.00 is being refunded to your card."
        )
        card_only = _paid(_hourly(name="Sallowmere Saw"), _member("sallowmere"), card=3500, credit=0)
        card_only.refund_outcome = "refunded"
        assert _refund_sentence(card_only) == " Your $35.00 is being refunded to your card."

    def it_offers_payments_a_refund_on_a_booking_paid_only_with_credit():
        from billing.payments_panel import build_payments_ledger

        booking = _paid(_hourly(), _member(), card=0, credit=6000)
        today = timezone.localdate()
        ledger = build_payments_ledger(
            window=PanelWindow(start=today - timedelta(days=1), end=today + timedelta(days=1)), source="reservation"
        )
        row = next(row for row in ledger.rows if row.source_pk == booking.pk)
        assert row.can_refund is True

    def it_counts_the_credit_part_when_a_hold_is_finalized_with_no_total():
        table = _hourly()
        member = _member()
        _dollars(member, 3000)
        with patch("billing.stripe_utils.create_checkout_session", return_value=_SESSION):
            equipment_service.start_reservation_checkout(
                table, member, _at(_day(), 8), 240, use_dollars=True, dollars_expected=3000
            )
        hold = EquipmentReservation.objects.get(member=member)

        equipment_service.finalize_paid_reservation(hold, payment_intent="pi_no_total", amount_total=None)

        hold.refresh_from_db()
        assert (hold.amount_paid_cents, hold.credit_cents, hold.card_paid_cents) == (3000, 3000, 0)
        with patch("billing.stripe_utils.create_refund") as refund:
            hold.cancel(member)
        refund.assert_not_called()
        assert _balance(member) == 3000
