"""#1826: gift certificate sales on the Payments tab, and credit flagged so no dollar counts twice.

Each issued certificate is a row under its own chip, for admins and Billing Administrators only. A class,
reservation, tab charge or piece sale paid partly with dollar credit counts only its card or hand paid
part in Collected and Refunded. Names are factory strings no changelog could contain.
"""

from __future__ import annotations

import csv
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from billing.models import GiftCertificate, PaymentRefund, TabCharge, TabEntrySplit
from billing.payments_panel import PanelWindow, build_payments_ledger, stream_payments_csv
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from classes.factories import RegistrationFactory
from classes.models import Registration
from membership.models import AdminCapability, EquipmentReservation, Member
from sell.models import Sale
from tests.billing.factories import (
    PaymentRefundFactory,
    TabChargeFactory,
    TabEntryFactory,
    TabEntrySplitFactory,
    TabFactory,
)
from tests.membership.factories import (
    EquipmentReservationFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
)
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

_PAYMENTS = "/billing/admin/dashboard/?tab=payments"
_CSV = "/billing/admin/payments/export/csv/"


@pytest.fixture(autouse=True)
def _mid_month() -> Iterator[None]:
    """The pages open on the current month, so a sale seeded days ago needs a day well inside one (#1949)."""
    moment = timezone.make_aware(datetime(2026, 11, 18, 12))
    with patch("django.utils.timezone.now", return_value=moment):
        yield


def _days_ago(days: int) -> datetime:
    return timezone.now() - timedelta(days=days)


def _window() -> PanelWindow:
    today = timezone.localdate()
    return PanelWindow(start=today - timedelta(days=10), end=today)


def _certificate(
    *,
    buyer: Member | None = None,
    issued_at: datetime | None = None,
    code: str = "PL-AAAA-BBBB",
    pending: bool = False,
    **fields: object,
) -> GiftCertificate:
    return GiftCertificate.objects.create(
        amount_cents=5000,
        recipient_name="Odalys Fernwhistle",
        recipient_email="recipient@example.com",
        from_name="Pim",
        buyer_name="Pimsleur Quaintance",
        buyer_email="buyer@example.com",
        buyer=buyer,
        code="" if pending else code,
        issued_at=None if pending else (issued_at or _days_ago(2)),
        stripe_payment_id="" if pending else "pi_cert_1826",
        **fields,
    )


def _paid_registration(**fields: object) -> Registration:
    defaults: dict[str, object] = {
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 5000,
        "stripe_payment_id": "pi_class_1826",
        "confirmed_at": _days_ago(3),
    }
    defaults.update(fields)
    return RegistrationFactory(**defaults)


def _admin(client: Client) -> None:
    give_financials(User.objects.create_superuser(username="cert-boss", password="pass", email="cert-boss@example.com"))
    client.login(username="cert-boss", password="pass")


def _csv_rows(client: Client, query: str = "") -> list[list[str]]:
    response = client.get(f"{_CSV}?{query}")
    return list(csv.reader(StringIO(b"".join(response.streaming_content).decode())))


def describe_certificate_rows():
    def it_lists_an_issued_certificate_with_its_member_buyer_amount_and_date():
        buyer = MemberFactory(full_legal_name="Tamsin Holloway-Brisk", preferred_name="")
        certificate = _certificate(buyer=buyer)
        [row] = build_payments_ledger(window=_window()).rows
        assert (row.source_kind, row.source_pk, row.source_label) == ("certificate", certificate.pk, "Gift certificate")
        assert (row.payer_name, row.item, row.amount_cents) == (
            buyer.finance_name,
            "Gift certificate for Odalys Fernwhistle",
            5000,
        )
        assert (row.date, row.status, row.can_refund) == (certificate.issued_at, "paid", False)
        assert row.stripe_url == "https://dashboard.stripe.com/payments/pi_cert_1826"

    def it_names_a_buyer_with_no_account_by_the_name_they_typed():
        _certificate()
        [row] = build_payments_ledger(window=_window()).rows
        assert row.payer_name == "Pimsleur Quaintance"

    def it_leaves_pending_checkouts_and_certificates_outside_the_dates_out():
        _certificate(pending=True)
        _certificate(issued_at=_days_ago(30), code="PL-CCCC-DDDD")
        assert build_payments_ledger(window=_window()).rows == ()

    def it_reads_a_frozen_certificate_refunded_in_full():
        _certificate(frozen_at=_days_ago(1))
        [row] = build_payments_ledger(window=_window()).rows
        assert (row.status, row.direct_refunded_cents) == ("refunded", 5000)

    def it_reads_a_partly_refunded_certificate_partially_refunded_with_the_amount():
        _certificate(reversed_cents=1500)
        [row] = build_payments_ledger(window=_window()).rows
        assert (row.status, row.direct_refunded_cents) == ("partial", 1500)

    def it_reads_every_certificate_its_buyer_and_what_its_code_holds_in_three_queries(django_assert_num_queries):
        _certificate(buyer=MemberFactory())
        _certificate(buyer=MemberFactory(), code="PL-EEEE-FFFF")
        with django_assert_num_queries(3):
            rows = build_payments_ledger(window=_window(), source="certificate").rows
        assert len(rows) == 2


def describe_the_gift_certificates_chip():
    def it_shows_only_certificate_rows():
        certificate = _certificate()
        _paid_registration()
        rows = build_payments_ledger(window=_window(), source="certificate").rows
        assert [(row.source_kind, row.source_pk) for row in rows] == [("certificate", certificate.pk)]
        assert "certificate" not in {
            row.source_kind for row in build_payments_ledger(window=_window(), source="class").rows
        }

    def it_renders_the_chip_the_refund_line_and_the_refund_in_stripe_link(client: Client):
        _certificate(reversed_cents=1500)
        _admin(client)
        content = client.get(f"{_PAYMENTS}&source=certificate").content.decode()
        assert 'data-payments-source="certificate">Gift certificate<' in content
        assert "Gift certificate for Odalys Fernwhistle" in content
        assert "Partially refunded" in content and "$15.00 refunded" in content
        assert 'href="https://dashboard.stripe.com/payments/pi_cert_1826"' in content
        assert "Refund in Stripe" in content


def describe_totals():
    def it_counts_certificate_sales_in_collected_and_their_refunds_in_refunded():
        _certificate(frozen_at=_days_ago(1))
        _certificate(reversed_cents=1500, code="PL-GGGG-HHHH")
        ledger = build_payments_ledger(window=_window())
        assert (ledger.collected_cents, ledger.refunded_cents) == (10000, 6500)

    def it_counts_only_the_card_part_of_a_class_paid_partly_with_credit_and_of_its_refund():
        registration = _paid_registration(credit_cents=2000)
        PaymentRefundFactory(
            registration=registration, amount_cents=5000, credit_cents=2000, status=PaymentRefund.Status.SUCCEEDED
        )
        ledger = build_payments_ledger(window=_window())
        assert ledger.rows[0].credit_cents == 2000
        assert (ledger.collected_cents, ledger.refunded_cents) == (3000, 3000)

    def it_counts_only_the_card_part_of_a_reservation_a_tab_charge_and_a_piece_sale():
        EquipmentReservationFactory(
            amount_paid_cents=4000, credit_cents=1500, status=EquipmentReservation.Status.CONFIRMED
        )
        TabChargeFactory(
            status=TabCharge.Status.SUCCEEDED, charged_at=_days_ago(2), amount=Decimal("30.00"), credit_cents=1000
        )
        piece = PieceFactory(created_by=MemberFactory(), title="Brindlewick Vase")
        sale = Sale.record(piece, payment_intent="pi_piece_1826", session_id="cs_piece_1826", amount_cents=2800)
        Sale.objects.filter(pk=sale.pk).update(sold_at=_days_ago(1), credit_cents=800)
        ledger = build_payments_ledger(window=_window())
        assert {row.source_kind: row.credit_cents for row in ledger.rows} == {
            "reservation": 1500,
            "tab": 1000,
            "piece": 800,
        }
        assert ledger.collected_cents == (4000 - 1500) + (3000 - 1000) + (2800 - 800)

    def it_shows_the_credit_line_under_the_amount(client: Client):
        _paid_registration(credit_cents=2000)
        _admin(client)
        content = client.get(_PAYMENTS).content.decode()
        assert "$20.00 paid with credit, not in Collected" in content


def describe_the_csv():
    def it_carries_certificate_rows_and_a_credit_column(client: Client):
        _certificate(frozen_at=_days_ago(1))
        _paid_registration(credit_cents=2000)
        _admin(client)
        header, *rows = _csv_rows(client)
        assert header[4:6] == ["Amount", "Credit"]
        by_source = {row[1]: row for row in rows}
        assert by_source["Gift certificate"][2:7] == [
            "Pimsleur Quaintance",
            "Gift certificate for Odalys Fernwhistle",
            "50.00",
            "0.00",
            "Refunded",
        ]
        assert by_source["Gift certificate"][7:11] == ["Succeeded", "50.00", "", "Stripe"]
        assert by_source["Class"][5] == "20.00"

    def it_still_names_the_cubbies_manager_for_a_cubby_refund():
        from billing.payments_panel import PaymentRow, PaymentsLedger

        row = PaymentRow(
            source_kind="cubby",
            source_pk=1,
            payer_name="Payer",
            payer_url=None,
            item="Cubby A1",
            amount_cents=1500,
            status="refunded",
            date=timezone.now(),
            direct_refunded_cents=1500,
        )
        ledger = PaymentsLedger(rows=(row,), total_count=1, collected_cents=1500, refunded_cents=1500)
        body = b"".join(stream_payments_csv(ledger).streaming_content).decode()
        assert "Succeeded,15.00,,Cubbies," in body


def describe_who_sees_certificates():
    def it_shows_them_to_a_billing_administrator(client: Client):
        certificate = _certificate()
        user = User.objects.create_user(username="cert-biller", password="pass", email="cert-biller@example.com")
        user.member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)  # type: ignore[attr-defined]
        client.login(username="cert-biller", password="pass")
        response = client.get(_PAYMENTS)
        assert [(row.source_kind, row.source_pk) for row in response.context["ledger"].rows] == [
            ("certificate", certificate.pk)
        ]
        assert 'data-payments-source="certificate"' in response.content.decode()

    def it_shows_no_rows_and_no_chip_to_a_guild_lead(client: Client):
        _certificate()
        lead = User.objects.create_user(username="cert-lead", password="pass", email="cert-lead@example.com")
        GuildStaffMembershipFactory(guild=GuildFactory(name="Cert Lead Guild"), member=lead.member)  # type: ignore[attr-defined]
        client.login(username="cert-lead", password="pass")
        response = client.get(_PAYMENTS)
        assert response.context["ledger"].rows == ()
        assert 'data-payments-source="certificate"' not in response.content.decode()
        assert _csv_rows(client, "source=certificate")[1:] == []

    def it_restricts_an_instructor_or_staffer_to_none_and_everything_to_all():
        certificate = _certificate()
        member = MemberFactory()
        scoped = PaymentsScope(everything=False, guild_ids=frozenset({1}), instructor_id=member.pk, member_id=member.pk)
        assert not scoped.restrict("certificate", GiftCertificate.objects.all()).exists()
        assert list(PaymentsScope(everything=True).restrict("certificate", GiftCertificate.objects.all())) == [
            certificate
        ]


def describe_a_tab_charge_s_credit_split_across_its_purchases():
    def it_rounds_each_share_and_gives_the_largest_purchase_the_remainder():
        tab = TabFactory()
        charge = TabChargeFactory(tab=tab, status=TabCharge.Status.SUCCEEDED, amount=Decimal("31.00"), credit_cents=100)
        first = TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("10.00"))
        second = TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("11.00"))
        third = TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("10.00"))
        TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("5.00"), voided_at=timezone.now())
        assert charge.credit_cents_by_entry() == {first.pk: 32, second.pk: 36, third.pk: 32}

    def it_splits_nothing_without_credit():
        tab = TabFactory()
        charge = TabChargeFactory(tab=tab, status=TabCharge.Status.SUCCEEDED, amount=Decimal("10.00"))
        TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("10.00"))
        assert charge.credit_cents_by_entry() == {}

    def it_gives_a_guild_lead_s_purchase_row_its_share_of_the_credit():
        guild = GuildFactory(name="Credit Split Guild")
        tab = TabFactory()
        charge = TabChargeFactory(
            tab=tab, status=TabCharge.Status.SUCCEEDED, amount=Decimal("70.00"), credit_cents=1000
        )
        TabCharge.objects.filter(pk=charge.pk).update(charged_at=_days_ago(1))
        mine = TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("20.00"), description="Split Glue")
        TabEntrySplitFactory(
            entry=mine,
            recipient_type=TabEntrySplit.RecipientType.GUILD,
            guild=guild,
            percent=Decimal("100"),
            amount=Decimal("20.00"),
        )
        TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("50.00"), description="Other Rod")
        scope = PaymentsScope(everything=False, guild_ids=frozenset({guild.pk}))
        ledger = build_payments_ledger(window=_window(), scope=scope)
        [row] = ledger.rows
        assert (row.source_pk, row.credit_cents) == (mine.pk, 286)
        assert ledger.collected_cents == 2000 - 286


def describe_a_refund_with_a_credit_part():
    def it_says_how_much_went_back_to_credit(client: Client):
        registration = _paid_registration(credit_cents=2000)
        PaymentRefundFactory(
            registration=registration, amount_cents=5000, credit_cents=2000, status=PaymentRefund.Status.SUCCEEDED
        )
        _admin(client)
        content = client.get(_PAYMENTS).content.decode()
        assert "− $20.00 refunded to credit" in content
        assert "− $30.00 refunded" in content

    def it_puts_the_credit_part_in_the_csv_so_the_card_parts_sum_to_refunded():
        credit_paid = _paid_registration(credit_cents=2000)
        PaymentRefundFactory(
            registration=credit_paid, amount_cents=5000, credit_cents=2000, status=PaymentRefund.Status.SUCCEEDED
        )
        card_paid = _paid_registration(stripe_payment_id="pi_class_1826_b")
        PaymentRefundFactory(registration=card_paid, amount_cents=1000, status=PaymentRefund.Status.SUCCEEDED)
        ledger = build_payments_ledger(window=_window())
        header, *rows = csv.reader(StringIO(b"".join(stream_payments_csv(ledger).streaming_content).decode()))
        status, amount, credit = (header.index(name) for name in ("Refund Status", "Refund Amount", "Refund Credit"))
        assert sorted(row[credit] for row in rows) == ["0.00", "20.00"]
        card_parts = sum(
            round(float(row[amount]) * 100) - round(float(row[credit]) * 100)
            for row in rows
            if row[status] == "Succeeded"
        )
        assert card_parts == ledger.refunded_cents == 3000 + 1000
