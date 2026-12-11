"""End-to-end: the booking confirm's bill with machine hours and dollar credit (#1490 part 7).

A member holds 2 hours on a $20 an hour table and $25.00 of dollar credit. They pick 3 hours, and
the Reserve confirm shows the bill: 3 hrs × $20.00, "2 hrs machine credit will come off −$40.00",
"$20.00 credit will come off" and "Your card pays $0.00", titled Reserve this time?. Unticking the
dollars moves $20.00 to the card and turns the confirm into Reserve and pay? with Continue to
Payment; ticking it back covers it again, and Reserve books it with no Stripe. A second spec does
My Tab: the next charge takes $40.00 of credit off $65.50 and the card pays $25.50, and unticking
Use my credit makes the card pay it all. Waits are on what the page shows. Run with
``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from billing.models import BillingSettings, Credit, Tab
from membership.models import Equipment, EquipmentReservation, Member
from tests.billing.factories import TabEntryFactory, TabFactory
from tests.features import turn_on
from tests.membership.factories import EquipmentFactory, EquipmentHoursFactory, MembershipPlanFactory

MEMBER_EMAIL = "equipment-dollar-credit@example.com"
TAB_EMAIL = "my-tab-next-charge@example.com"


def _active_member(email: str, name: str) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=email, email=email)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = name
    member.save(update_fields=["status", "full_legal_name"])
    return member


def _dollars(member: Member, cents: int) -> None:
    Credit.objects.create(unit=Credit.Unit.DOLLARS, member=member, amount=cents, kind=Credit.Kind.REFUNDED)


def describe_the_booking_bill():
    def it_takes_hours_then_dollars_and_follows_the_boxes(live_server, page, login_via_code):
        member = _active_member(MEMBER_EMAIL, "Perrin Ashdown")
        table = EquipmentFactory(
            name="Corriwick Plasma Table", pricing=Equipment.Pricing.HOURLY, hourly_rate_cents=2000
        )
        day = timezone.localdate() + timedelta(days=2)
        EquipmentHoursFactory(equipment=table, weekday=day.weekday(), start_time=time(9, 0), end_time=time(17, 0))
        Credit.objects.create(
            unit=Credit.Unit.HOURS, equipment=table, member=member, amount=120, kind=Credit.Kind.GRANTED
        )
        _dollars(member, 2500)
        page.set_viewport_size({"width": 1280, "height": 800})

        login_via_code(MEMBER_EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_equipment_detail', args=[table.slug])}")
        form = page.locator("#equip-reserve-form")
        form.locator("select[name=starts_at]").select_option(label="9:00 AM")
        form.locator("select[name=duration_minutes]").select_option(label="3 hours")
        expect(page.locator("[data-reserve-total]")).to_contain_text("Covered by your credit")

        with patch("billing.stripe_utils.create_checkout_session") as create:
            page.get_by_role("button", name="Reserve", exact=True).click()
            dialog = page.get_by_role("dialog").filter(has=page.locator("[data-confirm-bill]"))
            expect(dialog.locator(".pl-modal__title")).to_have_text("Reserve this time?")
            bill = dialog.locator("[data-confirm-bill]")
            expect(bill).to_contain_text("3 hrs × $20.00")
            expect(bill.locator("[data-confirm-hours]")).to_contain_text("2 hrs machine credit will come off")
            expect(bill.locator("[data-confirm-hours]")).to_contain_text("−$40.00")
            expect(bill.locator("[data-confirm-dollars]")).to_contain_text("$20.00 credit will come off")
            expect(bill.locator("[data-confirm-card]")).to_have_text("$0.00")

            # Untick the dollars: the card pays the $20.00 and the confirm goes to payment.
            bill.locator("[data-confirm-dollars] input[type=checkbox]").uncheck()
            expect(bill.locator("[data-confirm-card]")).to_have_text("$20.00")
            expect(dialog.locator(".pl-modal__title")).to_have_text("Reserve and pay?")
            expect(dialog.get_by_role("button", name="Continue to Payment")).to_be_visible()

            # Untick the hours too: the dollars cover what they can and the card the rest.
            bill.locator("[data-confirm-dollars] input[type=checkbox]").check()
            bill.locator("[data-confirm-hours] input[type=checkbox]").uncheck()
            expect(bill.locator("[data-confirm-dollars]")).to_contain_text("$25.00 credit will come off")
            expect(bill.locator("[data-confirm-card]")).to_have_text("$35.00")

            bill.locator("[data-confirm-hours] input[type=checkbox]").check()
            expect(bill.locator("[data-confirm-card]")).to_have_text("$0.00")
            dialog.get_by_role("button", name="Reserve", exact=True).click()
            expect(page.locator('[data-my-reservation-state="confirmed"]')).to_contain_text("$20.00 credit used")
        create.assert_not_called()

        booking = EquipmentReservation.objects.get(member=member)
        assert (booking.status, booking.credit_minutes, booking.credit_cents, booking.amount_paid_cents) == (
            EquipmentReservation.Status.CONFIRMED,
            120,
            2000,
            2000,
        )
        assert Credit.objects.dollar_balance(member) == 500


def describe_my_tab_next_charge():
    def it_takes_credit_off_and_unticks_to_card(live_server, page, login_via_code):
        turn_on("my_tab")
        BillingSettings.load()
        BillingSettings.objects.filter(pk=1).update(
            charge_frequency=BillingSettings.ChargeFrequency.MONTHLY, charge_day_of_month=15
        )
        member = _active_member(TAB_EMAIL, "Wynna Coldbrook")
        tab = TabFactory(member=member, stripe_customer_id="cus_e2e_tab")
        TabEntryFactory(tab=tab, amount=Decimal("65.50"), description="Burl offcuts, 4 ft")
        _dollars(member, 4000)
        page.set_viewport_size({"width": 1280, "height": 800})

        login_via_code(TAB_EMAIL)
        page.goto(f"{live_server.url}{reverse('hub_tab_detail')}")
        panel = page.locator("[data-tab-next-charge]")
        expect(panel.locator("[data-tab-pending]")).to_have_text("$65.50")
        expect(panel).to_contain_text("$40.00 credit will come off")
        expect(panel.locator("[data-tab-card]")).to_have_text("$25.50")

        panel.locator("[data-tab-use-credit]").uncheck()
        expect(page.locator("[data-tab-card]")).to_have_text("$65.50")
        expect(page.locator("[data-tab-use-credit]")).not_to_be_checked()
        assert Tab.objects.get(pk=tab.pk).use_credit is False

        page.locator("[data-tab-use-credit]").check()
        expect(page.locator("[data-tab-card]")).to_have_text("$25.50")
        assert Tab.objects.get(pk=tab.pk).use_credit is True
