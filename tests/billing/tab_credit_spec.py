"""BDD specs for dollar credit on My Tab (#1490 part 7).

``bill_tabs`` takes the member's dollar credit off the pending total before charging the card, the
card pays only the rest (nothing when credit covers it, never a part under $0.50), the receipt names
both parts, a charge whose card fails keeps its credit, and a rerun spends nothing twice. My Tab
shows the next charge with the credit that comes off and a Use my credit box. Reconciliation shows
a tab charge's credit part and counts it spent. Names are factory strings no changelog could contain.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.management.commands.bill_tabs import Command
from billing.models import (
    BillingSettings,
    Credit,
    GiftCertificate,
    Tab,
    TabCharge,
    cents_to_dollars,
    dollars_to_cents,
)
from billing.notifications import _receipt_line
from billing.payments_panel import PanelWindow
from billing.reconciliation import build_reconciliation, gift_credit_summary
from membership.models import Member
from tests.billing.factories import BillingSettingsFactory, TabEntryFactory, TabEntrySplitFactory, TabFactory
from tests.features import hide
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

_PAID = {"id": "pi_tabcredit", "status": "succeeded", "charge_id": "ch_tabcredit", "receipt_url": "https://r.example/1"}


def _tab(amount: str, *, credit: int = 0, member: Member | None = None, **kwargs: Any) -> Tab:
    """An active member's tab with one pending entry of ``amount`` and ``credit`` cents of dollar credit."""
    member = member or MemberFactory(status="active")
    kwargs.setdefault("stripe_customer_id", "cus_tabcredit")
    tab: Tab = TabFactory(member=member, **kwargs)
    TabEntryFactory(tab=tab, amount=Decimal(amount), description="Kestrelwood offcuts")
    if credit:
        Credit.objects.create(unit=Credit.Unit.DOLLARS, member=member, amount=credit, kind=Credit.Kind.REFUNDED)
    return tab


def _bill(tab: Tab) -> int:
    return Command()._process_tab(tab, BillingSettings.load())


def _balance(tab: Tab) -> int:
    return Credit.objects.dollar_balance(tab.member)


def describe_the_cents_boundary():
    def it_turns_tab_dollars_into_cents_and_back_exactly():
        assert dollars_to_cents(Decimal("65.50")) == 6550
        assert dollars_to_cents(Decimal("0.01")) == 1
        assert cents_to_dollars(6550) == Decimal("65.50")

    def it_splits_a_charge_into_its_credit_and_card_parts():
        charge = TabCharge(amount=Decimal("65.50"), credit_cents=4000)
        assert (charge.amount_cents, charge.card_cents, charge.credit_display, charge.card_display) == (
            6550,
            2550,
            "$40.00",
            "$25.50",
        )


def describe_bill_tabs_with_credit():
    @pytest.fixture(autouse=True)
    def _settings() -> None:
        BillingSettingsFactory()

    @patch("billing.stripe_utils.create_payment_intent", return_value=_PAID)
    def it_takes_credit_first_and_charges_the_card_the_rest(mock_stripe):
        tab = _tab("65.50", credit=4000)

        assert _bill(tab) == 1

        assert mock_stripe.call_args.kwargs["amount_cents"] == 2550
        assert mock_stripe.call_args.kwargs["idempotency_key"].startswith("tab-charge-")
        charge = TabCharge.objects.get(tab=tab)
        assert (charge.status, charge.amount, charge.credit_cents) == (
            TabCharge.Status.SUCCEEDED,
            Decimal("65.50"),
            4000,
        )
        spent = Credit.objects.dollars().get(kind=Credit.Kind.SPENT)
        assert (spent.amount, spent.tab_charge, spent.words.text) == (-4000, charge, "Used on your tab")
        assert _balance(tab) == 0
        receipt = mail.outbox[-1]
        assert "Your credit: -$40.00" in receipt.body
        assert "Charged to your card: $25.50" in receipt.body

    @patch("billing.stripe_utils.create_payment_intent")
    def it_makes_no_stripe_call_when_credit_covers_it(mock_stripe):
        tab = _tab("30.00", credit=5000)

        assert _bill(tab) == 1

        mock_stripe.assert_not_called()
        charge = TabCharge.objects.get(tab=tab)
        assert (charge.status, charge.credit_cents, charge.card_cents) == (TabCharge.Status.SUCCEEDED, 3000, 0)
        assert charge.charged_at is not None
        assert charge.stripe_payment_intent_id == ""
        assert _balance(tab) == 2000
        assert "Your credit paid it all, so nothing was charged to your card." in mail.outbox[-1].body

    @patch("billing.stripe_utils.create_payment_intent", return_value=_PAID)
    def it_charges_the_whole_tab_when_use_credit_is_off(mock_stripe):
        tab = _tab("65.50", credit=4000, use_credit=False)
        _bill(tab)
        assert mock_stripe.call_args.kwargs["amount_cents"] == 6550
        assert TabCharge.objects.get(tab=tab).credit_cents == 0
        assert _balance(tab) == 4000

    @patch("billing.stripe_utils.create_payment_intent", return_value=_PAID)
    def it_uses_a_little_less_credit_so_the_card_part_is_fifty_cents(mock_stripe):
        tab = _tab("20.00", credit=1980)
        _bill(tab)
        assert mock_stripe.call_args.kwargs["amount_cents"] == 50
        assert TabCharge.objects.get(tab=tab).credit_cents == 1950
        assert _balance(tab) == 30

    @patch("billing.stripe_utils.create_payment_intent")
    def it_bills_a_tab_under_fifty_cents_that_credit_covers(mock_stripe):
        tab = _tab("0.30", credit=100)
        assert _bill(tab) == 1
        mock_stripe.assert_not_called()
        assert TabCharge.objects.get(tab=tab).credit_cents == 30

    @patch("billing.stripe_utils.create_payment_intent")
    def it_still_skips_a_tab_under_fifty_cents_credit_does_not_cover(mock_stripe):
        tab = _tab("0.30")
        assert _bill(tab) == 0
        assert not TabCharge.objects.exists()

    @patch("billing.stripe_utils.create_payment_intent")
    def it_bills_a_covered_tab_with_no_card_on_file(mock_stripe):
        tab = _tab("12.00", credit=1200, stripe_payment_method_id="", stripe_customer_id="")
        assert _bill(tab) == 1
        mock_stripe.assert_not_called()
        assert TabCharge.objects.get(tab=tab).status == TabCharge.Status.SUCCEEDED

    @pytest.mark.parametrize("missing", ["stripe_payment_method_id", "stripe_customer_id"])
    def it_skips_a_tab_the_card_must_help_pay_without_a_card(missing):
        tab = _tab("12.00", credit=500, **{missing: ""})
        assert _bill(tab) == 0
        assert not TabCharge.objects.exists()
        assert _balance(tab) == 500

    @patch("billing.stripe_utils.create_payment_intent", side_effect=RuntimeError("card declined"))
    def it_keeps_the_credit_on_a_charge_whose_card_fails_and_retries_only_the_card_part(mock_stripe):
        tab = _tab("65.50", credit=4000)

        assert _bill(tab) == 0

        charge = TabCharge.objects.get(tab=tab)
        assert (charge.status, charge.credit_cents) == (TabCharge.Status.FAILED, 4000)
        assert _balance(tab) == 0
        mock_stripe.side_effect = None
        mock_stripe.return_value = _PAID
        TabCharge.objects.filter(pk=charge.pk).update(next_retry_at=timezone.now() - timedelta(minutes=1))
        Command()._process_retries(BillingSettings.load())
        assert mock_stripe.call_args.kwargs["amount_cents"] == 2550
        charge.refresh_from_db()
        assert charge.status == TabCharge.Status.SUCCEEDED
        assert Credit.objects.dollars().filter(kind=Credit.Kind.SPENT).count() == 1

    @patch("billing.stripe_utils.create_payment_intent", return_value=_PAID)
    def it_spends_nothing_twice_on_a_rerun(mock_stripe):
        tab = _tab("65.50", credit=4000)
        _bill(tab)
        assert _bill(tab) == 0
        assert TabCharge.objects.count() == 1
        assert Credit.objects.dollars().filter(kind=Credit.Kind.SPENT).count() == 1


def describe_the_receipt_line():
    def it_names_what_the_card_paid_and_what_credit_paid():
        assert _receipt_line(TabCharge(amount=Decimal("10.00"))) == "$10.00 was charged to your tab."
        assert (
            _receipt_line(TabCharge(amount=Decimal("10.00"), credit_cents=1000))
            == "Your credit paid your $10.00 tab. Nothing was charged to your card."
        )
        assert (
            _receipt_line(TabCharge(amount=Decimal("10.00"), credit_cents=400))
            == "$4.00 of credit came off your $10.00 tab; $6.00 was charged to your card."
        )

    def it_shows_both_parts_in_the_html_receipt():
        from django.template.loader import render_to_string

        charge = TabCharge(amount=Decimal("65.50"), credit_cents=4000)
        html = render_to_string("billing/email/receipt.html", {"charge": charge, "entries": [], "member": None})
        assert "Your credit" in html
        assert "&minus;$40.00" in html
        assert "Charged to Your Card" in html


def _signed_in(client: Client, username: str = "brindlecott") -> Member:
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    client.login(username=username, password="pass")
    member: Member = user.member
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["status"])
    return member


def describe_my_tab_next_charge():
    @pytest.fixture(autouse=True)
    def _monthly() -> None:
        BillingSettingsFactory(charge_frequency=BillingSettings.ChargeFrequency.MONTHLY, charge_day_of_month=15)

    def it_shows_the_pending_charges_the_credit_and_what_the_card_pays(client: Client):
        member = _signed_in(client)
        _tab("65.50", credit=4000, member=member)

        content = client.get(reverse("hub_tab_detail")).content.decode()

        assert "data-tab-next-charge" in content
        assert " Charge</h2>" in content
        assert "data-tab-pending>$65.50<" in content
        assert "<b>$40.00 credit</b> will come off" in content
        assert "data-tab-card>$25.50<" in content
        assert "Visa ending in 4242" in content
        assert ">Payment Method<" not in content

    def it_unticks_and_reticks_use_my_credit(client: Client):
        member = _signed_in(client)
        tab = _tab("65.50", credit=4000, member=member)

        content = client.post(reverse("hub_tab_use_credit")).content.decode()

        tab.refresh_from_db()
        assert tab.use_credit is False
        assert "data-tab-card>$65.50<" in content
        assert "checked" not in content
        content = client.post(reverse("hub_tab_use_credit"), {"use_credit": "on"}).content.decode()
        tab.refresh_from_db()
        assert tab.use_credit is True
        assert "data-tab-card>$25.50<" in content

    def it_shows_no_credit_line_without_credit_and_no_panel_without_pending(client: Client):
        member = _signed_in(client)
        tab = TabFactory(member=member)
        content = client.get(reverse("hub_tab_detail")).content.decode()
        assert "data-tab-next-charge" not in content
        assert ">Payment Method<" in content
        TabEntryFactory(tab=tab, amount=Decimal("9.00"))
        content = client.get(reverse("hub_tab_detail")).content.decode()
        assert "data-tab-next-charge" in content
        assert "data-tab-use-credit" not in content

    def it_keeps_the_payment_method_card_without_a_card_on_file(client: Client):
        member = _signed_in(client)
        _tab("9.00", member=member, stripe_payment_method_id="")
        content = client.get(reverse("hub_tab_detail")).content.decode()
        assert "data-tab-next-charge" in content
        assert "Add a card" in content

    def it_refuses_the_box_while_my_tab_is_off_or_for_a_get(client: Client):
        _signed_in(client)
        assert client.get(reverse("hub_tab_use_credit")).status_code == 405
        hide("my_tab")
        assert client.post(reverse("hub_tab_use_credit")).status_code == 404

    def it_refuses_the_box_with_no_member(client: Client):
        from django.db.models.signals import post_save

        from membership.signals import ensure_user_has_member

        post_save.disconnect(ensure_user_has_member, sender=User)
        try:
            User.objects.create_user(username="nomemberwren", password="pass")
        finally:
            post_save.connect(ensure_user_has_member, sender=User)
        client.login(username="nomemberwren", password="pass")
        assert client.post(reverse("hub_tab_use_credit")).status_code == 404

    def it_hides_the_panel_while_billing_is_off(client: Client):
        BillingSettings.objects.filter(pk=1).update(
            charge_frequency=BillingSettings.ChargeFrequency.OFF, charge_day_of_month=None
        )
        member = _signed_in(client)
        _tab("9.00", credit=500, member=member)
        assert "data-tab-next-charge" not in client.get(reverse("hub_tab_detail")).content.decode()


def describe_reconciliation_of_a_tab_charge():
    def it_shows_the_credit_part_and_counts_the_spend():
        BillingSettingsFactory()
        member = MemberFactory(status="active")
        certificate = GiftCertificate.objects.create(
            amount_cents=5000,
            recipient_name="Ivo Penhallow",
            recipient_email="ivo@example.com",
            from_name="Rue",
            buyer_name="Rue Calloway",
            buyer_email="rue@example.com",
            code="PL-TEST-T7A1",
            stripe_payment_id="pi_cert_t7",
            issued_at=timezone.now() - timedelta(days=5),
        )
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=5000, member=member, certificate=certificate, kind=Credit.Kind.REDEEMED
        )
        tab = TabFactory(member=member, stripe_customer_id="cus_t7")
        entry = TabEntryFactory(tab=tab, amount=Decimal("30.00"))
        TabEntrySplitFactory(entry=entry, amount=Decimal("30.00"))
        _bill(tab)
        today = timezone.localdate()
        window = PanelWindow(start=today - timedelta(days=1), end=today + timedelta(days=1))

        line = next(line for line in build_reconciliation(window=window).lines if line.source_kind == "tab")

        assert (line.gross_cents, line.credit_cents, line.card_cents, line.stripe_fee_cents) == (3000, 3000, 0, 0)
        summary = gift_credit_summary(window)
        assert summary is not None
        assert (summary.spent_cents, summary.spent_count, summary.end_members_cents) == (3000, 1, 2000)


def describe_credit_sources():
    def it_names_the_ledger_field_for_each_thing_credit_pays_for():
        from billing.credit_spend import source_field

        assert source_field(TabCharge()) == "tab_charge"
        with pytest.raises(TypeError, match="Credit does not pay for object"):
            source_field(object())  # type: ignore[arg-type]

    def it_homes_a_tab_charges_credit_with_its_member():
        from billing.credit_spend import refund_home

        BillingSettingsFactory()
        tab = _tab("10.00", credit=1000)
        _bill(tab)
        assert refund_home(TabCharge.objects.get(tab=tab)) == (tab.member_id, None)


def describe_a_locked_tab_charge_in_gift_credit():
    @patch("billing.stripe_utils.create_payment_intent", side_effect=RuntimeError("card declined"))
    def it_counts_its_credit_spent_from_when_it_locked_and_never_again(mock_stripe):
        BillingSettingsFactory(max_retry_attempts=1)
        member = MemberFactory(status="active")
        certificate = GiftCertificate.objects.create(
            amount_cents=5000,
            recipient_name="Odessa Fennick",
            recipient_email="odessa@example.com",
            from_name="Brin",
            buyer_name="Brin Halloway",
            buyer_email="brin@example.com",
            code="PL-TEST-T7L1",
            stripe_payment_id="pi_cert_t7l",
            issued_at=timezone.now() - timedelta(days=5),
        )
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS, amount=5000, member=member, certificate=certificate, kind=Credit.Kind.REDEEMED
        )
        tab = _tab("65.50", member=member)
        _bill(tab)
        charge = TabCharge.objects.get(tab=tab)
        TabCharge.objects.filter(pk=charge.pk).update(next_retry_at=timezone.now() - timedelta(minutes=1))
        Command()._process_retries(BillingSettings.load())
        charge.refresh_from_db()
        tab.refresh_from_db()
        assert (charge.status, tab.is_locked, charge.credit_cents) == (TabCharge.Status.FAILED, True, 5000)
        assert charge.gave_up_at is not None
        today = timezone.localdate()
        window = PanelWindow(start=today - timedelta(days=1), end=today + timedelta(days=1))

        summary = gift_credit_summary(window)

        assert summary is not None
        assert (summary.spent_cents, summary.spent_count, summary.end_members_cents) == (5000, 1, 0)
        # A later success after the lock is the same spend: it is not counted a second time.
        TabCharge.objects.filter(pk=charge.pk).update(status=TabCharge.Status.SUCCEEDED, charged_at=timezone.now())
        summary = gift_credit_summary(window)
        assert summary is not None
        assert (summary.spent_cents, summary.end_members_cents) == (5000, 0)
