"""#1931: gift certificates bought on Gift Up work in the portal, and Payments says which codes are redeemed.

An imported certificate has no Stripe charge, so it redeems and spends like any other while its payees' shares are
owed by hand, and it adds nothing to money collected, certificates sold or Stripe's fees.
"""

from __future__ import annotations

import csv
import io
import itertools
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing import gift_certificates, payouts, stripe_fees
from billing.credit_spend import paid_parts
from billing.exceptions import GiftCodeNotFoundError, GiftCodeTriesExceededError
from billing.models import (
    BillingSettings,
    Credit,
    GiftCertificate,
    Payout,
    PayoutAccount,
    PayoutTransfer,
    ReconciliationSnapshot,
    StripeFeeRecord,
)
from billing.payments_panel import CSV_HEADERS, PanelWindow, build_payments_ledger
from billing.reconciliation import (
    build_reconciliation,
    gift_credit_summary,
    reconciliation_csv_text,
    result_from_snapshot,
)
from billing.spec.financials import give_financials
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
)
from classes.models import ClassOffering, Registration
from membership.models import EquipmentReservation, Member
from sell.models import Sale
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentReservationFactory,
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
)
from tests.sell.factories import PieceFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
DATES = "start=2026-12-01&end=2026-12-31"
_numbers = itertools.count(1)


@pytest.fixture(autouse=True)
def _frozen_now():
    cache.clear()
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


def _imported(code: str = "FERN4821KQ7", cents: int = 5000, **fields: Any) -> GiftCertificate:
    """A certificate as the import writes it: its code already as typing it reads."""
    values: dict[str, Any] = {
        "source": GiftCertificate.Source.GIFT_UP,
        "code": gift_certificates.normalize_code(code),
        "amount_cents": cents,
        "recipient_name": "Odalys Fernwhistle",
        "buyer_name": "Pimsleur Quaintance",
        "from_name": "Pimsleur Quaintance",
        **fields,
    }
    certificate = GiftCertificate(**values)
    certificate.add_imported()
    return certificate


def _sold(code: str = "PL-7KQ4-M2XD", cents: int = 5000, **fields: Any) -> GiftCertificate:
    """A certificate the portal sold."""
    certificate = GiftCertificate.objects.create(
        amount_cents=cents,
        recipient_name="Tamsin Holloway",
        recipient_email="tamsin@example.com",
        from_name="Jordan",
        buyer_name="Jordan Merriweather",
        buyer_email="jordan@example.com",
        code=code,
        issued_at=NOW,
        stripe_payment_id=f"pi_sold{next(_numbers)}",
        **fields,
    )
    Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=cents, certificate=certificate, kind=Credit.Kind.BOUGHT)
    return certificate


def _member(username: str = "redeemer") -> Member:
    MembershipPlanFactory()
    member: Member = User.objects.create_user(username=username, password="pass").member
    Member.objects.filter(pk=member.pk).update(status=Member.Status.ACTIVE)
    member.refresh_from_db()
    return member


def _holder(client: Client) -> None:
    client.force_login(
        give_financials(User.objects.create_superuser(username="keeper", password="p", email="keeper@example.com"))
    )


def describe_where_a_certificate_was_bought():
    def it_is_the_portal_unless_it_says_otherwise():
        certificate = _sold()
        assert (certificate.source, certificate.is_imported) == ("portal", False)

    def it_is_the_portal_for_a_row_written_without_a_source():
        # The release still serving during the deploy inserts rows that never name the new column.
        assert GiftCertificate._meta.get_field("source").db_default == "portal"

    @pytest.mark.parametrize("cents", [1, 999, 50001, 250000])
    def it_lets_an_imported_one_hold_any_amount_above_zero(cents: int):
        certificate = _imported(cents=cents)
        assert Credit.objects.code_balance(certificate) == cents

    def it_refuses_an_imported_one_that_holds_nothing():
        with pytest.raises(IntegrityError), transaction.atomic():
            _imported(cents=0)

    @pytest.mark.parametrize("cents", [999, 50001])
    def it_keeps_one_bought_here_from_ten_to_five_hundred_dollars(cents: int):
        with pytest.raises(IntegrityError), transaction.atomic():
            _sold(cents=cents)


def describe_redeeming_an_imported_code():
    @pytest.mark.parametrize("typed", ["FERN4821KQ7", "fern-4821-kq7", " fern 4821 kq7 "])
    def it_goes_on_my_tab_however_it_is_typed(client: Client, typed: str):
        certificate, member = _imported(), _member()
        client.force_login(member.user)
        url = reverse("hub_tab_redeem_code")

        assert "$50.00 from Pimsleur Quaintance." in client.post(url, {"code": typed}).content.decode()
        assert client.post(url, {"code": typed, "shown": certificate.code}).status_code == 204

        assert Credit.objects.dollar_balance(member) == 5000
        assert Credit.objects.code_balance(certificate) == 0

    @pytest.mark.parametrize("typed", ["wren2468", "WREN-2468", "wr en 24 68", "PLWREN2468"])
    def it_reads_one_as_long_as_the_portals_own(typed: str):
        # Eight letters and digits read as the portal's shape, stored and typed alike.
        certificate = _imported("wren-2468")
        assert gift_certificates.find_code(_member(), typed) == certificate

    def it_leaves_a_portal_code_reading_as_before():
        _imported()
        certificate = _sold()
        assert gift_certificates.find_code(_member(), "pl 7kq4 m2xd") == certificate

    def it_never_lets_two_codes_that_read_alike_exist():
        _sold("PL-WREN-2468")
        with pytest.raises(IntegrityError), transaction.atomic():
            _imported("wren2468")

    def it_still_stops_someone_who_guesses_too_often():
        _imported()
        member = _member()
        for _ in range(gift_certificates.MISS_HOURLY_LIMIT):
            with pytest.raises(GiftCodeNotFoundError):
                gift_certificates.find_code(member, "FERN4821KQ8")
        with pytest.raises(GiftCodeTriesExceededError):
            gift_certificates.find_code(member, "FERN4821KQ7")


def describe_paying_for_a_class_with_an_imported_code():
    @pytest.fixture
    def offering() -> ClassOffering:
        settings = BillingSettings.load()
        settings.gift_certificates_enabled = True
        settings.save(update_fields=["gift_certificates_enabled"])
        offering: ClassOffering = ClassOfferingFactory(
            category=CategoryFactory(),
            instructor=InstructorFactory(),
            status=ClassOffering.Status.PUBLISHED,
            price_cents=10000,
            capacity=4,
        )
        starts_at = timezone.now() + timedelta(days=7)
        ClassSessionFactory(class_offering=offering, starts_at=starts_at, ends_at=starts_at + timedelta(hours=2))
        return offering

    @pytest.mark.parametrize("typed", ["FERN4821KQ7", "fern-4821 kq7"])
    def it_takes_it_at_checkout(client: Client, offering: ClassOffering, typed: str):
        certificate = _imported(cents=15000)
        with patch("billing.stripe_utils.create_class_checkout_session") as checkout:
            client.post(
                offering.register_path,
                {
                    "first_name": "Odalys",
                    "last_name": "Fernwhistle",
                    "email": "odalys@example.com",
                    "liability_signature": "Odalys Fernwhistle",
                    "accepts_liability": "on",
                    "gift_code": typed,
                    "gift_shown_cents": "10000",
                },
            )

        checkout.assert_not_called()
        registration = Registration.objects.get(class_offering=offering)
        assert (registration.status, registration.credit_cents) == (Registration.Status.CONFIRMED, 10000)
        assert Credit.objects.code_balance(certificate) == 5000


def describe_payees_of_what_imported_credit_paid_for():
    """Automatic payouts are on and every payee is connected, so only the credit decides."""

    @pytest.fixture(autouse=True)
    def _on() -> None:
        BillingSettings.load()
        BillingSettings.objects.filter(pk=1).update(connect_enabled=True, payouts_on_since=NOW - timedelta(days=60))

    def _payee() -> Member:
        member: Member = MemberFactory()
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=NOW - timedelta(days=50),
        )
        return member

    def _spend(cents: int, certificate: GiftCertificate, **source: Any) -> None:
        member = None if "sale" in source else next(iter(source.values())).member
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=-cents,
            member=member,
            certificate=certificate,
            kind=Credit.Kind.SPENT,
            **source,
        )

    def _class(*parts: tuple[GiftCertificate, int], card: int = 0) -> Registration:
        offering = ClassOfferingFactory(instructor=_payee())
        ClassSessionFactory(class_offering=offering, starts_at=NOW - timedelta(days=3))
        credit = sum(cents for _certificate, cents in parts)
        reg: Registration = RegistrationFactory(
            class_offering=offering,
            member=MemberFactory(),
            amount_paid_cents=credit + card,
            credit_cents=credit,
            stripe_payment_id="pi_card" if card else "",
        )
        Registration.objects.filter(pk=reg.pk).update(confirmed_at=NOW - timedelta(days=10))
        for certificate, cents in parts:
            _spend(cents, certificate, registration=reg)
        reg.refresh_from_db()
        return reg

    def _reservation() -> EquipmentReservation:
        table = EquipmentFactory(guild=GuildFactory(), payee=_payee())
        booking: EquipmentReservation = EquipmentReservationFactory(
            equipment=table,
            starts_at=NOW - timedelta(days=4),
            amount_paid_cents=6000,
            credit_cents=6000,
        )
        EquipmentReservation.objects.filter(pk=booking.pk).update(created_at=NOW - timedelta(days=6))
        _spend(6000, _imported(cents=6000), reservation=booking)
        return booking

    def _piece() -> Sale:
        piece = PieceFactory(created_by=_payee(), price=Decimal("28.00"))
        sale = Sale.record(
            piece,
            payment_intent="",
            session_id="",
            amount_cents=0,
            code_cents=2800,
            certificate_id=_imported(cents=2800).pk,
        )
        Sale.objects.filter(pk=sale.pk).update(sold_at=NOW - timedelta(days=5))
        return sale

    def _run() -> list[Any]:
        """Two runs of the job, so a retry would show, with every Stripe call it could make recorded."""
        with (
            patch("billing.stripe_utils.create_transfer") as transfer,
            patch("billing.stripe_utils.find_payout_transfers") as lookup,
            patch("billing.stripe_utils.charge_for_payment_intent") as charge,
        ):
            runs = [payouts.run_payouts(NOW), payouts.run_payouts(NOW + timedelta(days=1))]
        assert [call.called for call in (transfer, lookup, charge)] == [False, False, False]
        return runs

    @pytest.mark.parametrize(
        "make",
        [
            pytest.param(lambda: _class((_imported(), 5000)), id="class"),
            pytest.param(lambda: _class((_imported(), 5000), card=3500), id="class_partly_by_card"),
            pytest.param(lambda: _class((_sold(), 3000), (_imported(), 5000)), id="class_with_a_portal_code_too"),
            pytest.param(lambda: _reservation(), id="reservation"),
            pytest.param(lambda: _piece(), id="piece"),
        ],
    )
    def it_leaves_the_whole_share_owed_by_hand_and_never_asks_stripe(make: Any):
        source = make()

        runs = _run()

        payout = Payout.objects.get()
        assert payout.source == source
        assert (payout.status, payout.owed_reason, payout.failure_reason) == (
            Payout.Status.OWED_MANUALLY,
            Payout.OwedReason.NOT_THROUGH_STRIPE,
            "",
        )
        assert payout.amount_cents > 0
        assert [(run.sent, run.failed) for run in runs] == [(0, 0), (0, 0)]
        assert not PayoutTransfer.objects.exists()

    def it_keeps_a_portal_certificates_credit_apart_from_an_imported_ones():
        sold = _sold()
        parts = paid_parts(_class((sold, 3000), (_imported(), 5000)))
        assert parts.credit_cents_by_certificate == {sold.pk: 3000, None: 5000}
        assert parts.credit_without_certificate

    def it_reads_the_certificates_of_any_number_of_lines_at_once(django_assert_max_num_queries):
        for number in range(4):
            _class((_imported(f"FERN4821KQ{number}"), 5000))
        with django_assert_max_num_queries(12):
            assert [paid_parts(reg).credit_without_certificate for reg in payouts._registrations()] == [True] * 4


def describe_the_payments_tab():
    def _rows(**filters: str) -> list[tuple[str, str]]:
        ledger = build_payments_ledger(window=DECEMBER, **filters)
        assert ledger.total_count == len(ledger.rows)
        return sorted((row.item.removeprefix("Gift certificate for "), row.redeemed_label) for row in ledger.rows)

    @pytest.fixture
    def certificates() -> dict[str, GiftCertificate]:
        """Each source, unredeemed and redeemed, and one whose payment went back."""
        made = {
            "sold": _sold("PL-AAAA-2222"),
            "sold_used": _sold("PL-AAAA-3333"),
            "sold_frozen": _sold("PL-AAAA-4444", frozen_at=NOW),
            "gift_up": _imported("FERN0001"),
            "gift_up_used": _imported("FERN0002"),
        }
        for name, certificate in made.items():
            GiftCertificate.objects.filter(pk=certificate.pk).update(recipient_name=name)
        member = _member()
        for name in ("sold_used", "gift_up_used"):
            gift_certificates.redeem(member, made[name].code)
        return made

    def it_says_redeemed_once_the_code_holds_nothing_and_neither_when_the_payment_went_back(certificates):
        assert _rows() == [
            ("gift_up", "Unredeemed"),
            ("gift_up_used", "Redeemed"),
            ("sold", "Unredeemed"),
            ("sold_frozen", ""),
            ("sold_used", "Redeemed"),
        ]

    def it_reads_unredeemed_while_part_of_the_code_is_left(certificates):
        registration = RegistrationFactory()
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=-4999,
            certificate=certificates["gift_up"],
            kind=Credit.Kind.SPENT,
            registration=registration,
        )
        assert ("gift_up", "Unredeemed") in _rows(source="gift_up")

    def it_reads_a_partly_refunded_certificate_by_what_its_code_still_holds(certificates):
        certificate = certificates["sold"]
        certificate.freeze(3000)
        [row] = [row for row in build_payments_ledger(window=DECEMBER).rows if row.source_pk == certificate.pk]
        assert (row.status, row.redeemed_label) == ("partial", "Unredeemed")

    @pytest.mark.parametrize(
        ("filters", "listed"),
        [
            ({"source": "gift_up"}, ["gift_up", "gift_up_used"]),
            ({"source": "certificate"}, ["gift_up", "gift_up_used", "sold", "sold_frozen", "sold_used"]),
            ({"status": "redeemed"}, ["gift_up_used", "sold_used"]),
            ({"status": "unredeemed"}, ["gift_up", "sold"]),
            ({"status": "refunded"}, ["sold_frozen"]),
            ({"source": "gift_up", "status": "unredeemed"}, ["gift_up"]),
            ({"source": "gift_up", "status": "redeemed"}, ["gift_up_used"]),
            ({"source": "class", "status": "redeemed"}, []),
        ],
    )
    def it_filters_by_source_and_status_alone_and_together(
        client: Client, certificates, filters: dict[str, str], listed: list[str]
    ):
        RegistrationFactory(amount_paid_cents=4000, confirmed_at=NOW)
        assert [name for name, _label in _rows(**filters)] == listed

        _holder(client)
        query = f"{DATES}&" + "&".join(f"{key}={value}" for key, value in filters.items())
        page = client.get(f"{reverse('billing_admin_dashboard')}?tab=payments&{query}").content.decode()
        assert page.count("data-payment=") == len(listed)
        if listed:
            assert f"{len(listed)} payment{'' if len(listed) == 1 else 's'}</p>" in page
        response = client.get(f"{reverse('billing_admin_payments_csv')}?{query}")
        lines = list(csv.reader(io.StringIO(b"".join(response.streaming_content).decode())))[1:]
        assert sorted(line[3].removeprefix("Gift certificate for ") for line in lines) == listed

    def it_offers_the_new_choices_and_marks_the_rows(client: Client, certificates):
        _holder(client)
        page = client.get(f"{reverse('billing_admin_dashboard')}?tab=payments&{DATES}&source=gift_up").content.decode()
        assert '<option value="gift_up" selected data-payments-source="gift_up">Gift Up</option>' in page
        assert '<option value="redeemed">Redeemed</option>' in page
        assert '<option value="unredeemed">Unredeemed</option>' in page
        assert page.count("data-payments-gift-up>Gift Up<") == 2
        assert page.count("data-payments-redeemed>Redeemed<") == page.count("data-payments-redeemed>Unredeemed<") == 1

    def it_names_gift_up_and_the_code_state_in_the_csv(client: Client, certificates):
        _holder(client)
        response = client.get(f"{reverse('billing_admin_payments_csv')}?{DATES}")
        header, *lines = csv.reader(io.StringIO(b"".join(response.streaming_content).decode()))
        assert header == CSV_HEADERS
        assert all(len(line) == len(header) for line in lines)
        found = {line[3].removeprefix("Gift certificate for "): (line[1], line[6], line[-1]) for line in lines}
        assert found == {
            "sold": ("Gift certificate", "Paid", "Unredeemed"),
            "sold_used": ("Gift certificate", "Paid", "Redeemed"),
            "sold_frozen": ("Gift certificate", "Refunded", ""),
            "gift_up": ("Gift Up", "Paid", "Unredeemed"),
            "gift_up_used": ("Gift Up", "Paid", "Redeemed"),
        }

    def it_counts_an_import_in_no_money_collected():
        _imported()
        ledger = build_payments_ledger(window=DECEMBER)
        assert (ledger.rows[0].amount_cents, ledger.collected_cents, ledger.net_cents) == (5000, 0, 0)

    def it_hides_the_amount_and_keeps_the_state_without_financials(client: Client):
        _imported(cents=5123)
        client.force_login(User.objects.create_superuser(username="desk", password="p", email="desk@example.com"))
        page = client.get(f"{reverse('billing_admin_dashboard')}?tab=payments&{DATES}").content.decode()
        assert "data-payments-redeemed>Unredeemed<" in page and "data-payments-hidden" in page
        assert "51.23" not in page

    def it_offers_a_guild_lead_none_of_the_new_choices(client: Client):
        _imported()
        lead = _member("lead")
        GuildFactory(guild_lead=lead)
        client.force_login(lead.user)
        page = client.get(f"{reverse('billing_admin_dashboard')}?tab=payments&{DATES}").content.decode()
        assert 'id="payments-status"' in page
        for choice in ("gift_up", "redeemed", "unredeemed"):
            assert f'<option value="{choice}"' not in page

    @pytest.mark.parametrize("source", ["gift_up", "certificate"])
    def it_reads_unredeemed_while_an_unpaid_checkout_holds_the_whole_code(client: Client, source: str):
        certificate = _imported() if source == "gift_up" else _sold()
        registration = RegistrationFactory(status=Registration.Status.PENDING, confirmed_at=None)
        Credit.objects.create(
            unit=Credit.Unit.DOLLARS,
            amount=-5000,
            certificate=certificate,
            kind=Credit.Kind.SPENT,
            registration=registration,
        )
        _holder(client)
        dashboard, export = reverse("billing_admin_dashboard"), reverse("billing_admin_payments_csv")

        def seen() -> tuple[list[int], str, bool, int]:
            """How many rows each status lists, the CSV's last cell, the page's badge and what the card counts."""
            listed = [
                build_payments_ledger(window=DECEMBER, source=source, status=status).total_count
                for status in ("unredeemed", "redeemed")
            ]
            page = client.get(f"{dashboard}?tab=payments&{DATES}").content.decode()
            assert ("data-payments-redeemed>Unredeemed<" in page) is (listed == [1, 0])
            text = b"".join(client.get(f"{export}?{DATES}&source={source}").streaming_content).decode()
            own = client.get(reverse("billing_transaction", args=["certificate", certificate.pk])).content.decode()
            gift = gift_credit_summary(DECEMBER)
            assert gift is not None
            return listed, list(csv.reader(io.StringIO(text)))[1][-1], ">Unredeemed</span>" in own, gift.end_codes_cents

        assert Credit.objects.code_balance(certificate) == 0
        assert seen() == ([1, 0], "Unredeemed", True, 5000)

        Registration.objects.filter(pk=registration.pk).update(
            status=Registration.Status.CONFIRMED, confirmed_at=NOW
        )  # paid: the same line is now a spend
        assert seen() == ([0, 1], "Redeemed", False, 0)

    @pytest.mark.parametrize(
        ("search", "found"),
        [("gift up", 1), ("Gift Up", 1), ("gift certificate", 2), ("quaintance", 1), ("gift down", 0)],
    )
    def it_finds_a_row_by_its_gift_up_badge(search: str, found: int):
        _imported()
        _sold()
        assert build_payments_ledger(window=DECEMBER, search=search).total_count == found

    def it_reads_the_state_of_any_number_of_codes_at_once(django_assert_num_queries):
        for number in range(5):
            _imported(f"FERN4821KQ{number}")
        with django_assert_num_queries(3):
            assert len(build_payments_ledger(window=DECEMBER, source="gift_up").rows) == 5


def describe_an_imported_certificates_own_page():
    def _open(client: Client, certificate: GiftCertificate, name: str = "billing_transaction") -> str:
        return client.get(reverse(name, args=["certificate", certificate.pk])).content.decode()

    @pytest.mark.parametrize("name", ["billing_transaction", "billing_transaction_pane", "billing_transaction_print"])
    def it_has_no_stripe_link_and_no_refund(client: Client, name: str):
        _holder(client)
        page = _open(client, _imported(), name)
        assert "dashboard.stripe.com" not in page
        assert "data-payments-certificate-refund" not in page
        assert "Stripe payment</dt>" not in page and "Stripe&#x27;s card fee" not in page

    def it_says_where_it_came_from_and_what_is_left(client: Client):
        _holder(client)
        page = _open(client, _imported())
        assert "It was imported from Gift Up" in page
        assert "It was bought on Gift Up, so it is not in Collected and has no Stripe payment here." in page
        assert "Pimsleur Quaintance paid on Gift Up" in page
        assert ">Unredeemed</span>" in page and ">Gift Up</span>" in page

    def it_says_redeemed_once_it_is(client: Client):
        certificate = _imported()
        gift_certificates.redeem(_member(), certificate.code)
        _holder(client)
        assert ">Redeemed</span>" in _open(client, certificate)

    def it_keeps_the_stripe_link_and_refund_of_one_bought_here(client: Client):
        _holder(client)
        certificate = _sold()
        page = _open(client, certificate)
        assert "data-payments-certificate-refund>Refund in Stripe<" in page
        assert f"dashboard.stripe.com/payments/{certificate.stripe_payment_id}" in page

    def it_has_no_action_on_its_payments_row(client: Client):
        _holder(client)
        _imported()
        page = client.get(f"{reverse('billing_admin_dashboard')}?tab=payments&{DATES}").content.decode()
        assert "dashboard.stripe.com" not in page and "data-payments-certificate-refund" not in page


def describe_the_gift_credit_card():
    def _summary(window: PanelWindow = DECEMBER) -> Any:
        summary = gift_credit_summary(window)
        assert summary is not None
        return summary

    def it_counts_an_import_on_its_own_line_and_still_adds_up():
        _sold(cents=2500)
        _imported(cents=5000)
        used = _imported("WILLOW99", cents=725)
        gift_certificates.redeem(_member(), used.code)

        gift = _summary()

        assert (gift.sold_cents, gift.sold_count) == (2500, 1)
        assert (gift.imported_cents, gift.imported_count) == (5725, 2)
        assert (gift.end_members_cents, gift.end_codes_cents) == (725, 7500)
        rolled = gift.start_cents + gift.sold_cents + gift.imported_cents + gift.returned_cents - gift.spent_cents
        assert rolled == gift.end_cents == 8225
        assert not gift.is_quiet

    def it_carries_unspent_imported_credit_into_the_next_month():
        _imported()
        january = _summary(PanelWindow(start=date(2027, 1, 1), end=date(2027, 1, 31)))
        assert (january.start_cents, january.imported_cents, january.end_cents) == (5000, 0, 5000)
        assert january.is_quiet

    def it_asks_for_no_stripe_fee_on_an_import():
        certificate = _sold()
        _imported()
        assert _summary().fee_cents is None  # the portal's own is not read yet
        StripeFeeRecord.objects.create(
            stripe_payment_intent_id=certificate.stripe_payment_id,
            status=StripeFeeRecord.Status.RECORDED,
            account=StripeFeeRecord.Account.ACTIVE,
            stripe_balance_transaction_id="txn_sold",
            amount_cents=5000,
            fee_cents=175,
            net_cents=4825,
            available_on=NOW,
        )
        assert _summary().fee_cents == 175

    def it_adds_no_fee_record_for_an_import():
        _imported()
        assert stripe_fees.add_missing_records() == 0

    def it_leaves_every_total_of_the_month_as_it_was():
        _sold()
        before = build_reconciliation(window=DECEMBER)
        _imported()
        after = build_reconciliation(window=DECEMBER)
        assert after.grand_total_cents == before.grand_total_cents
        assert after.audit_report().gross_cents == before.audit_report().gross_cents
        assert after.gift_credit is not None and before.gift_credit is not None
        assert after.gift_credit.sold_cents == before.gift_credit.sold_cents

    @pytest.mark.parametrize("imports", [True, False])
    def it_draws_the_line_only_in_dates_with_an_import(client: Client, imports: bool):
        _sold()
        if imports:
            _imported(cents=4321)
        _holder(client)
        card = client.get(f"{reverse('billing_admin_dashboard')}?tab=credits&{DATES}").content.decode()
        printed = client.get(f"{reverse('billing_admin_reconciliation_print')}?{DATES}").content.decode()
        exported = reconciliation_csv_text(build_reconciliation(window=DECEMBER))

        assert ("Imported from Gift Up (1)" in card, "$43.21" in card) == (imports, imports)
        assert ("Imported from Gift Up (1)" in printed) is imports
        assert ("Imported from Gift Up,1,43.21" in exported) is imports

    def it_is_frozen_in_a_snapshot_and_opens_one_taken_before_there_were_imports(client: Client):
        _imported()
        result = build_reconciliation(window=DECEMBER)
        snapshot = ReconciliationSnapshot.objects.create(
            period_start=DECEMBER.start,
            period_end=DECEMBER.end,
            results=result.to_snapshot_dict(),
            grand_total_cents=result.grand_total_cents,
        )
        assert result_from_snapshot(snapshot).gift_credit == result.gift_credit

        frozen = snapshot.results["gift_credit"]
        del frozen["imported_cents"], frozen["imported_count"]
        snapshot.save(update_fields=["results"])

        gift = result_from_snapshot(snapshot).gift_credit
        assert gift is not None and (gift.imported_cents, gift.imported_count) == (0, 0)
        _holder(client)
        url = reverse("billing_reconciliation_snapshot_detail", args=[snapshot.pk])
        assert "Imported from Gift Up" not in client.get(url).content.decode()
