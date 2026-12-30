"""BDD specs for Payments and Reports scoped to what each viewer may see (#1294).

One makerspace with two guilds, Wood and Metal, each with a paid class registration, orientation,
equipment reservation, late fee, cubby invoice and My Tab purchase, plus classes taught by an
instructor who leads nothing. Each persona opens the same pages and sees only their own rows.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import (
    BillingSettings,
    LateCancellationFee,
    PaymentRefund,
    ReconciliationSnapshot,
    TabCharge,
    TabEntrySplit,
)
from billing.payments_panel import build_payments_ledger, parse_window
from billing.reconciliation import RecipientKind, build_reconciliation
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from membership import financials
from membership.models import AdminCapability, Member, OrientationBooking
from tests.billing.factories import (
    LateCancellationFeeFactory,
    PaymentRefundFactory,
    TabChargeFactory,
    TabEntryFactory,
    TabEntrySplitFactory,
    TabFactory,
)
from tests.membership.factories import (
    CubbyFactory,
    CubbyPaymentFactory,
    CubbyRentalFactory,
    EquipmentFactory,
    EquipmentReservationFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    ShelfUnitFactory,
)

pytestmark = pytest.mark.django_db

_DASHBOARD = "/billing/admin/dashboard/"
_PAYMENTS = f"{_DASHBOARD}?tab=payments"
_REPORTS = f"{_DASHBOARD}?tab=reconciliation"
_TRANSACTIONS = f"{_DASHBOARD}?tab=transactions"
_PAYMENTS_TABLE = "/billing/admin/payments/table/"
_PAYMENTS_CSV = "/billing/admin/payments/export/csv/"
_REPORTS_TABLE = "/billing/admin/reconciliation/table/"
_REPORTS_CSV = "/billing/admin/reconciliation/export/csv/"
_REPORTS_PRINT = "/billing/admin/reconciliation/print/"


def _user(username: str) -> User:
    return User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")


def _login(client: Client, user: User) -> Member:
    client.login(username=user.username, password="pass")
    return user.member  # type: ignore[attr-defined]


def _teacher(username: str) -> User:
    """A member granted teaching, as the teaching portal's gate admits."""
    user = _user(username)
    Member.objects.filter(user=user).update(
        instructor_slug=username, instructor_oriented_at=timezone.now(), status=Member.Status.ACTIVE
    )
    return user


def _registration(*, guild: Any, title: str, instructors: list[Member], cents: int = 10000) -> Any:
    from classes.factories import CategoryFactory, ClassOfferingFactory, RegistrationFactory

    offering = ClassOfferingFactory(category=CategoryFactory(guild=guild), instructor=instructors[0], title=title)
    if len(instructors) > 1:
        offering.set_instructors(instructors)
    registration = RegistrationFactory(class_offering=offering, amount_paid_cents=cents)
    registration.confirmed_at = timezone.now()
    registration.save(update_fields=["confirmed_at"])
    return registration


def _orientation(guild: Any, cents: int = 4000) -> OrientationBooking:
    return OrientationBookingFactory(
        slot=OrientationSlotFactory(guild=guild), amount_paid_cents=cents, status=OrientationBooking.Status.CONFIRMED
    )


def _reservation(guild: Any, name: str, cents: int = 3000) -> Any:
    return EquipmentReservationFactory(
        equipment=EquipmentFactory(guild=guild, name=name), amount_paid_cents=cents, stripe_payment_id=f"pi_{name}"
    )


def _late_fee(guild: Any, name: str) -> LateCancellationFee:
    reservation = EquipmentReservationFactory(equipment=EquipmentFactory(guild=guild, name=name), status="cancelled")
    return LateCancellationFeeFactory(
        orientation_booking=None,
        reservation=reservation,
        member=reservation.member,
        status=LateCancellationFee.Status.PAID,
        paid_at=timezone.now(),
    )


def _cubby_payment(guild: Any) -> Any:
    rental = CubbyRentalFactory(cubby=CubbyFactory(unit=ShelfUnitFactory(guild=guild)))
    return CubbyPaymentFactory(rental=rental, payee=MemberFactory(), amount_cents=2000)


def _tab_charge(wood: Any, metal: Any) -> tuple[TabCharge, Any, Any]:
    """One succeeded charge carrying a Wood purchase ($20, 80% Wood) and a Metal purchase ($50, all Metal)."""
    tab = TabFactory()
    charge = TabChargeFactory(tab=tab, status=TabCharge.Status.SUCCEEDED, amount=Decimal("70.00"))
    TabCharge.objects.filter(pk=charge.pk).update(charged_at=timezone.now())
    wood_entry = TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("20.00"), description="Wood Glue Bottle")
    TabEntrySplitFactory(
        entry=wood_entry,
        recipient_type=TabEntrySplit.RecipientType.ADMIN,
        guild=None,
        percent=Decimal("20"),
        amount=Decimal("4.00"),
    )
    TabEntrySplitFactory(
        entry=wood_entry,
        recipient_type=TabEntrySplit.RecipientType.GUILD,
        guild=wood,
        percent=Decimal("80"),
        amount=Decimal("16.00"),
    )
    metal_entry = TabEntryFactory(tab=tab, tab_charge=charge, amount=Decimal("50.00"), description="Metal Rod Bundle")
    TabEntrySplitFactory(
        entry=metal_entry,
        recipient_type=TabEntrySplit.RecipientType.GUILD,
        guild=metal,
        percent=Decimal("100"),
        amount=Decimal("50.00"),
    )
    return charge, wood_entry, metal_entry


@pytest.fixture
def world() -> dict[str, Any]:
    """Two guilds' money, an instructor who leads nothing, and every persona's account."""
    BillingSettings.load()
    lead = _user("wood_lead")
    staff = _user("wood_staff")
    teacher = _teacher("teacher")
    lead_teacher = _teacher("lead_teacher")
    payee = MemberFactory(full_legal_name="Paula Payee")
    wood = GuildFactory(name="Wood", guild_lead=lead.member)  # type: ignore[attr-defined]
    metal = GuildFactory(name="Metal", guild_lead=lead_teacher.member)  # type: ignore[attr-defined]
    GuildStaffMembershipFactory(guild=wood, member=staff.member)  # type: ignore[attr-defined]
    charge, wood_entry, metal_entry = _tab_charge(wood, metal)
    return {
        "lead": lead,
        "staff": staff,
        "teacher": teacher,
        "lead_teacher": lead_teacher,
        "wood": wood,
        "metal": metal,
        "wood_class": _registration(guild=wood, title="Wood Spoon Carving", instructors=[payee]),
        "metal_class": _registration(guild=metal, title="Metal Forging", instructors=[payee]),
        # The teacher co-teaches a Metal class someone else is paid for, and is the payee of a class with no guild.
        "co_taught": _registration(
            guild=metal,
            title="Metal Co Taught",
            instructors=[payee, teacher.member],  # type: ignore[attr-defined]
        ),
        "own_class": _registration(guild=None, title="Teacher Own Class", instructors=[teacher.member]),  # type: ignore[attr-defined]
        # The Metal lead teaches a Wood class: the union adds it to their Metal rows.
        "lead_teaches": _registration(
            guild=wood,
            title="Wood Lead Taught",
            instructors=[lead_teacher.member],  # type: ignore[attr-defined]
        ),
        "wood_orientation": _orientation(wood),
        "metal_orientation": _orientation(metal),
        "wood_reservation": _reservation(wood, "Wood Lathe"),
        "metal_reservation": _reservation(metal, "Metal Mill"),
        "wood_late_fee": _late_fee(wood, "Wood Bandsaw"),
        "metal_late_fee": _late_fee(metal, "Metal Welder"),
        "wood_cubby": _cubby_payment(wood),
        "metal_cubby": _cubby_payment(metal),
        "charge": charge,
        "wood_entry": wood_entry,
        "metal_entry": metal_entry,
    }


def _ledger_keys(client: Client, url: str = _PAYMENTS) -> set[tuple[str, int]]:
    response = client.get(url)
    assert response.status_code == 200
    return {(row.source_kind, row.source_pk) for row in response.context["ledger"].rows}


def _report_keys(client: Client, url: str = _REPORTS) -> set[tuple[str, int]]:
    response = client.get(url)
    assert response.status_code == 200
    return {(line.source_kind, line.source_pk) for line in response.context["reconciliation"].lines}


def _wood_payment_keys(w: dict[str, Any]) -> set[tuple[str, int]]:
    return {
        ("class", w["wood_class"].pk),
        ("class", w["lead_teaches"].pk),
        ("orientation", w["wood_orientation"].pk),
        ("reservation", w["wood_reservation"].pk),
        ("late_fee", w["wood_late_fee"].pk),
        ("cubby", w["wood_cubby"].pk),
        ("tab", w["wood_entry"].pk),
    }


def _wood_report_keys(w: dict[str, Any]) -> set[tuple[str, int]]:
    return {
        ("class", w["wood_class"].pk),
        ("class", w["lead_teaches"].pk),
        ("orientation", w["wood_orientation"].pk),
        ("reservation", w["wood_reservation"].pk),
        ("cubby", w["wood_cubby"].pk),
        ("tab", w["wood_entry"].pk),
    }


def _metal_report_keys(w: dict[str, Any]) -> set[tuple[str, int]]:
    return {
        ("class", w["metal_class"].pk),
        ("class", w["co_taught"].pk),
        ("orientation", w["metal_orientation"].pk),
        ("reservation", w["metal_reservation"].pk),
        ("cubby", w["metal_cubby"].pk),
        ("tab", w["metal_entry"].pk),
    }


def _recipients(client: Client) -> set[tuple[str, int | None]]:
    result = client.get(_REPORTS).context["reconciliation"]
    return {(kind.value, alloc.recipient_id) for kind, rows in result.groups.items() for alloc in rows}


def describe_a_guild_lead():
    def it_sees_only_its_guild_s_payments(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        assert _ledger_keys(client) == _wood_payment_keys(world)

    def it_sees_each_purchase_of_its_products_never_the_whole_tab_charge(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        rows = client.get(f"{_PAYMENTS}&source=tab").context["ledger"].rows
        assert [(row.item, row.amount_cents, row.status, row.tab_pk) for row in rows] == [
            ("Wood Glue Bottle", 2000, "paid", None)
        ]

    def it_sees_totals_of_its_rows_only(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        ledger = client.get(_PAYMENTS).context["ledger"]
        assert ledger.collected_cents == sum(row.amount_cents for row in ledger.rows)
        assert ledger.collected_cents == 10000 + 10000 + 4000 + 3000 + world["wood_late_fee"].amount_cents + 2000 + 2000

    def it_lists_its_cubby_rent_and_counts_a_refunded_one_as_refunded(client: Client, world: dict[str, Any]):
        from membership.models import CubbyPayment

        CubbyPayment.objects.filter(pk=world["wood_cubby"].pk).update(stripe_refund_id="re_cubby")
        _login(client, world["lead"])
        response = client.get(f"{_PAYMENTS}&source=cubby")
        ledger = response.context["ledger"]
        assert [(row.source_pk, row.status, row.direct_refunded_cents, row.can_refund) for row in ledger.rows] == [
            (world["wood_cubby"].pk, "refunded", 2000, False)
        ]
        assert (ledger.collected_cents, ledger.refunded_cents, ledger.net_cents) == (2000, 2000, 0)
        body = response.content.decode()
        assert "− $20.00 refunded" in body
        assert 'data-payments-source="cubby"' in body

    def it_gets_payments_transactions_and_reports_and_no_other_tab(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        response = client.get(_DASHBOARD)
        assert response.context["active_tab"] == "payments"
        assert response.context["dashboard_tabs"] == [
            ("payments", "Payments"),
            ("transactions", "Transactions"),
            ("reconciliation", "Reports"),
        ]
        for tab in ("overview", "open-tabs"):
            assert client.get(f"{_DASHBOARD}?tab={tab}").context["active_tab"] == "payments"
        for tab in ("credits", "snapshots", "settings", "stripe"):
            assert client.get(f"{_DASHBOARD}?tab={tab}").status_code == 403

    def it_keeps_the_tab_ledger_tabs_away_while_my_tab_is_on(client: Client, world: dict[str, Any]):
        from tests.features import turn_on

        turn_on("my_tab")
        _login(client, world["lead"])
        response = client.get(_DASHBOARD)
        assert response.context["active_tab"] == "payments"
        assert "overview" not in dict(response.context["dashboard_tabs"])

    def it_sees_its_guild_s_reports_and_share(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        assert _report_keys(client) == _wood_report_keys(world)
        assert _recipients(client) == {("guild", world["wood"].pk), ("cubby_payee", world["wood_cubby"].payee_id)}
        result = client.get(_REPORTS).context["reconciliation"]
        tab_line = next(line for line in result.lines if line.source_kind == "tab")
        assert (tab_line.gross_cents, tab_line.viewer_share_cents) == (2000, 1600)
        assert result.viewer_share_total_cents == sum(line.viewer_share_cents for line in result.lines)
        cubby_line = next(line for line in result.lines if line.source_kind == "cubby")
        assert cubby_line.viewer_share_cents == 1700
        assert result.grand_total_cents == sum(line.net_cents for line in result.lines)

    def it_reads_reports_with_no_treasurer_controls(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        body = client.get(_REPORTS).content.decode()
        assert "data-reports-scoped" in body
        body += client.get(_TRANSACTIONS).content.decode()
        assert "data-recon-viewer-share" in body
        for marker in (
            "recon-snapshot-modal",
            "data-recon-mark-all",
            "reconciliation/adjust/",
            "data-payouts-attention",
        ):
            assert marker not in body, marker

    def it_shows_no_refund_control(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        response = client.get(_PAYMENTS)
        assert response.context["viewer_has_refund_authority"] is False
        assert "refund/form/" not in response.content.decode()

    def it_cannot_reach_another_guild_with_a_crafted_filter(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        metal = world["metal"].pk
        for query in (f"&guild={metal}", f"&guilds={metal}", f"&source=orientation&guild={metal}"):
            keys = _ledger_keys(client, _PAYMENTS + query)
            assert not keys & {("orientation", world["metal_orientation"].pk), ("class", world["metal_class"].pk)}
        assert not _report_keys(client, f"{_REPORTS}&guild={metal}") & _metal_report_keys(world)
        assert _ledger_keys(client, f"{_PAYMENTS}&source=class&guild={metal}") == {
            ("class", world["wood_class"].pk),
            ("class", world["lead_teaches"].pk),
        }

    def it_exports_only_its_rows(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        payments = b"".join(client.get(_PAYMENTS_CSV).streaming_content).decode()  # type: ignore[attr-defined]
        assert "Wood Spoon Carving" in payments
        assert "Metal Forging" not in payments
        assert "Metal Rod Bundle" not in payments
        report = list(csv.reader(io.StringIO(b"".join(client.get(_REPORTS_CSV).streaming_content).decode())))  # type: ignore[attr-defined]
        recipients = report[1 : report.index([])]
        assert [row[:2] for row in recipients] == [
            ["Guilds", "Wood"],
            ["Cubby Payees", world["wood_cubby"].payee.finance_name],
        ]
        items = {row[3] for row in report if len(row) == 8}
        assert "Metal Forging" not in items
        assert "Metal Rod Bundle" not in items

    def it_serves_the_table_refreshes_and_print_scoped(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        assert {(row.source_kind, row.source_pk) for row in client.get(_PAYMENTS_TABLE).context["ledger"].rows} == (
            _wood_payment_keys(world)
        )
        table = client.get(_REPORTS_TABLE)
        assert {(line.source_kind, line.source_pk) for line in table.context["reconciliation"].lines} == (
            _wood_report_keys(world)
        )
        printed = client.get(_REPORTS_PRINT)
        assert printed.status_code == 200
        body = printed.content.decode()
        assert "Your Report" in body
        assert "Metal" not in body

    def it_follows_the_retired_reports_url_to_its_reports(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        response = client.get("/billing/admin/reports/", follow=True)
        assert response.status_code == 200
        assert response.context["active_tab"] == "reconciliation"


def describe_guild_staff():
    def it_sees_what_its_lead_sees(client: Client, world: dict[str, Any]):
        _login(client, world["staff"])
        assert _ledger_keys(client) == _wood_payment_keys(world)
        assert _report_keys(client) == _wood_report_keys(world)
        assert _recipients(client) == {("guild", world["wood"].pk), ("cubby_payee", world["wood_cubby"].payee_id)}


def describe_an_instructor():
    def it_sees_every_class_they_teach_and_nothing_else(client: Client, world: dict[str, Any]):
        _login(client, world["teacher"])
        taught = {("class", world["co_taught"].pk), ("class", world["own_class"].pk)}
        assert _ledger_keys(client) == taught
        assert _report_keys(client) == taught

    def it_sees_its_own_part_of_a_class_it_co_teaches(client: Client, world: dict[str, Any]):
        # #780: the two instructors split the $70.00 instructor share evenly.
        member = _login(client, world["teacher"])
        result = client.get(_REPORTS).context["reconciliation"]
        shares = {line.source_pk: line.viewer_share_cents for line in result.lines}
        assert shares[world["co_taught"].pk] == 3500
        assert shares[world["own_class"].pk] == 7000
        assert _recipients(client) == {("instructor", member.pk)}
        assert result.producers_total_cents == 10500
        assert result.viewer_share_total_cents == 10500

    def it_has_no_tab_rows_and_no_guild_payout_card(client: Client, world: dict[str, Any]):
        _login(client, world["teacher"])
        assert client.get(f"{_PAYMENTS}&source=tab").context["ledger"].rows == ()
        assert "Guild Payout (Tab Charges)" not in client.get(_REPORTS).content.decode()


def describe_a_guild_lead_who_teaches():
    def it_sees_the_union_of_its_guild_and_its_classes(client: Client, world: dict[str, Any]):
        member = _login(client, world["lead_teacher"])
        payments = _ledger_keys(client)
        assert ("class", world["lead_teaches"].pk) in payments
        assert ("class", world["metal_class"].pk) in payments
        assert ("class", world["wood_class"].pk) not in payments
        assert _report_keys(client) == _metal_report_keys(world) | {("class", world["lead_teaches"].pk)}
        assert _recipients(client) == {
            ("guild", world["metal"].pk),
            ("instructor", member.pk),
            ("cubby_payee", world["metal_cubby"].payee_id),
        }

    def it_lists_a_class_in_its_guild_that_it_teaches_once(client: Client, world: dict[str, Any]):
        from classes.models import Registration

        member = _login(client, world["lead_teacher"])
        both = _registration(guild=world["metal"], title="Metal Lead Taught", instructors=[member])
        rows = [row for row in client.get(_PAYMENTS).context["ledger"].rows if row.source_kind == "class"]
        assert [row.source_pk for row in rows].count(both.pk) == 1
        assert Registration.objects.filter(pk=both.pk).exists()


def describe_a_billing_administrator():
    def it_sees_every_payment_as_before(client: Client, world: dict[str, Any]):
        member = _login(client, _user("biller"))
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
        everything = build_payments_ledger(window=parse_window("", ""))
        assert _ledger_keys(client) == {(row.source_kind, row.source_pk) for row in everything.rows}
        assert ("tab", world["charge"].pk) in _ledger_keys(client)
        assert {("cubby", world["wood_cubby"].pk), ("cubby", world["metal_cubby"].pk)} <= _ledger_keys(client)
        assert client.get(_PAYMENTS).context["payments_scoped"] is False

    def it_still_has_no_reconciliation_when_it_runs_nothing(client: Client, world: dict[str, Any]):
        member = _login(client, _user("biller2"))
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
        assert client.get(_REPORTS).status_code == 403
        assert "reconciliation" not in dict(client.get(_DASHBOARD).context["dashboard_tabs"])

    def it_gets_its_own_guild_s_reports_when_it_leads_one(client: Client, world: dict[str, Any]):
        member = _login(client, world["lead"])
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
        assert client.get(_PAYMENTS).context["payments_scoped"] is False
        assert _report_keys(client) == _wood_report_keys(world)


def describe_a_holder_of_financials():
    def it_sees_every_payment_and_the_full_reconciliation(client: Client, world: dict[str, Any]):
        give_financials(User.objects.create_superuser(username="boss", password="pass", email="boss@example.com"))
        client.login(username="boss", password="pass")
        everything = build_payments_ledger(window=parse_window("", ""), viewer_is_admin=True)
        assert _ledger_keys(client) == {(row.source_kind, row.source_pk) for row in everything.rows}
        full = build_reconciliation(window=parse_window("", ""))
        assert _report_keys(client) == {(line.source_kind, line.source_pk) for line in full.lines}
        response = client.get(_REPORTS)
        assert response.context["reconciliation_scoped"] is False
        assert response.context["reconciliation"].groups[RecipientKind.PL]
        assert dict(response.context["dashboard_tabs"])["reconciliation"] == "Reconciliation"
        assert "recon-snapshot-modal" in client.get(f"{_DASHBOARD}?tab=snapshots").content.decode()


def describe_a_plain_member():
    @pytest.mark.parametrize(
        "url",
        [_DASHBOARD, _PAYMENTS, _REPORTS, _PAYMENTS_TABLE, _PAYMENTS_CSV, _REPORTS_TABLE, _REPORTS_CSV, _REPORTS_PRINT],
    )
    def it_is_refused_every_page(client: Client, world: dict[str, Any], url: str):
        _login(client, _user("plain"))
        assert client.get(url).status_code == 403

    def it_is_refused_the_retired_reports_url(client: Client, world: dict[str, Any]):
        _login(client, _user("plain2"))
        assert client.get("/billing/admin/reports/").status_code == 403
        assert client.get("/billing/admin/reports/export/csv/").status_code == 403


def describe_money_changing_controls():
    """A scoped viewer may look, never move money: every such endpoint answers 403."""

    def _urls(w: dict[str, Any]) -> list[str]:
        reg, booking = w["wood_class"].pk, w["wood_orientation"].pk
        reservation, fee = w["wood_reservation"].pk, w["wood_late_fee"].pk
        return [
            f"/classes/admin/registrations/{reg}/refund/",
            f"/classes/admin/registrations/{reg}/refund/form/",
            f"/billing/admin/orientations/{booking}/refund/",
            f"/billing/admin/orientations/{booking}/refund/form/",
            f"/billing/admin/reservations/{reservation}/refund/",
            f"/billing/admin/reservations/{reservation}/refund/form/",
            f"/billing/admin/late-fees/{fee}/refund/",
            f"/billing/admin/late-fees/{fee}/refund/form/",
            "/billing/admin/refunds/1/retry/",
            f"/billing/admin/retry-charge/{w['charge'].pk}/",
            f"/billing/admin/tab/{w['charge'].tab_id}/detail/",
            "/billing/admin/save-settings/",
            "/billing/admin/reconciliation/settings/save/",
            f"/billing/admin/reconciliation/adjust/class/{reg}/form/",
            f"/billing/admin/reconciliation/adjust/class/{reg}/",
            f"/billing/admin/reconciliation/clear/class/{reg}/",
            f"/billing/admin/reconciliation/paid-by-hand/class/{reg}/",
            f"/billing/admin/reconciliation/paid-by-hand/class/{reg}/undo/",
            reverse("billing_reconciliation_send_credits", args=[1]),
            "/billing/admin/reconciliation/snapshots/take/",
            "/billing/admin/connect-platform/save/",
        ]

    @pytest.mark.parametrize("persona", ["lead", "staff", "teacher", "lead_teacher"])
    def it_refuses_every_one_to_a_scoped_viewer(client: Client, world: dict[str, Any], persona: str):
        _login(client, world[persona])
        for url in _urls(world):
            assert client.post(url).status_code == 403, url


def describe_payments_scope():
    def it_owns_a_tab_charge_only_when_every_purchase_on_it_is_theirs(world: dict[str, Any]):
        charge, wood, metal = world["charge"], world["wood"].pk, world["metal"].pk
        assert PaymentsScope(everything=True, guild_ids=frozenset({wood})).own_pks("tab", [charge.pk]) == set()
        assert PaymentsScope(everything=True, guild_ids=frozenset({wood, metal})).own_pks("tab", [charge.pk]) == {
            charge.pk
        }

    def it_refuses_an_unknown_source(world: dict[str, Any]):
        with pytest.raises(ValueError, match="Unknown payment source"):
            PaymentsScope(everything=True).restrict("gift_card", LateCancellationFee.objects.all())

    def it_matches_nothing_for_an_empty_scope(world: dict[str, Any]):
        from classes.models import Registration

        scope = PaymentsScope(everything=False)
        assert scope.is_empty
        assert not scope.restrict("class", Registration.objects.all()).exists()
        assert not scope.restrict("cubby", world["wood_cubby"].__class__.objects.all()).exists()

    def it_leaves_an_unscoped_reconciliation_alone(world: dict[str, Any]):
        result = build_reconciliation(window=parse_window("", ""))
        assert PaymentsScope(everything=True).scope_reconciliation(result) is result

    def it_counts_omitted_purchases_as_no_share(world: dict[str, Any]):
        from billing.models import TransactionAdjustment

        TransactionAdjustment.objects.create(source_kind="tab", source_pk=world["charge"].pk, is_omitted=True)
        scope = PaymentsScope(everything=False, guild_ids=frozenset({world["wood"].pk}))
        result = scope.scope_reconciliation(build_reconciliation(window=parse_window("", "")))
        tab_line = next(line for line in result.lines if line.source_kind == "tab")
        assert (tab_line.omitted, tab_line.viewer_share_cents) == (True, 0)
        assert result.omitted_count == 1

    def it_has_no_tab_lines_in_a_window_with_no_charges(world: dict[str, Any]):
        from datetime import date

        from billing.payments_panel import PanelWindow

        scope = PaymentsScope(everything=False, guild_ids=frozenset({world["wood"].pk}))
        old = PanelWindow(start=date(2020, 1, 1), end=date(2020, 1, 31))
        assert scope.scope_reconciliation(build_reconciliation(window=old)).lines == []


def _csv(client: Client, url: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(b"".join(client.get(url).streaming_content).decode())))  # type: ignore[attr-defined]


def describe_review_round():
    """#1297 review: the tile, the table and the CSVs agree, and scoped viewers see none of the treasurer's notes."""

    def it_keeps_its_guild_s_cubby_payee_row_so_the_tile_matches_the_rows(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        result = client.get(_REPORTS).context["reconciliation"]
        payee_rows = result.groups[RecipientKind.CUBBY_PAYEE]
        assert [(row.recipient_id, row.total_cents, row.transaction_count) for row in payee_rows] == [
            (world["wood_cubby"].payee_id, 1700, 1)
        ]
        assert result.producers_total_cents == result.viewer_share_total_cents

    def it_shows_a_guild_with_only_cubby_income_its_row_and_csv_line(client: Client):
        BillingSettings.load()
        lead = _user("cubby_only_lead")
        guild = GuildFactory(name="Cubby Only", guild_lead=lead.member)  # type: ignore[attr-defined]
        payment = _cubby_payment(guild)
        _login(client, lead)
        result = client.get(_REPORTS).context["reconciliation"]
        assert [(row.recipient_id, row.total_cents) for row in result.groups[RecipientKind.CUBBY_PAYEE]] == [
            (payment.payee_id, 1700)
        ]
        assert result.viewer_share_total_cents == 1700
        rows = _csv(client, _REPORTS_CSV)
        assert ["Cubby Payees", payment.payee.finance_name] == rows[1][:2]

    def it_recounts_a_payee_also_paid_by_another_guild_from_its_own_lines(client: Client, world: dict[str, Any]):
        from membership.models import CubbyPayment

        CubbyPayment.objects.filter(pk=world["metal_cubby"].pk).update(payee=world["wood_cubby"].payee)
        _login(client, world["lead"])
        result = client.get(_REPORTS).context["reconciliation"]
        (row,) = result.groups[RecipientKind.CUBBY_PAYEE]
        assert (row.total_cents, row.transaction_count) == (1700, 1)
        # Every column comes from Wood's one cubby line (just paid, so Not yet due); Metal's $17.00 is in none.
        assert (row.stripe_cents, row.owed_now_cents, row.not_due_cents, row.paid_by_hand_cents) == (0, 0, 1700, 0)
        assert row.retrying_cents == 0
        assert result.producers_total_cents == result.viewer_share_total_cents

    def it_writes_the_lines_and_your_share_into_the_scoped_reports_csv(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        result = client.get(_REPORTS).context["reconciliation"]
        rows = _csv(client, _REPORTS_CSV)
        start = rows.index(["Transactions"])
        assert rows[start + 1] == ["Date", "Source", "Payer", "Item", "Gross", "Refunded", "Net", "Your Share"]
        detail = rows[start + 2 : start + 2 + len(result.lines)]
        assert {row[3] for row in detail} >= {"Wood Spoon Carving", "Wood Glue Bottle"}
        assert sum(round(float(row[7]) * 100) for row in detail) == result.viewer_share_total_cents
        assert rows[-1][0] == "Your Share"
        assert rows[-1][7] == f"{result.viewer_share_total_cents / 100:.2f}"

    def it_adds_paid_earlier_lines_under_their_own_heading(world: dict[str, Any]):
        from dataclasses import replace

        from billing.reconciliation import stream_reconciliation_csv

        scope = PaymentsScope(everything=False, guild_ids=frozenset({world["wood"].pk}))
        result = scope.scope_reconciliation(build_reconciliation(window=parse_window("", "")))
        result = replace(result, due_earlier_lines=result.lines[:1])
        body = b"".join(stream_reconciliation_csv(result, scoped=True).streaming_content).decode()  # type: ignore[attr-defined]
        assert "Paid Earlier, Fell Due in These Dates" in body

    def it_keeps_the_admin_reconciliation_csv_to_its_recipient_rows(client: Client, world: dict[str, Any]):
        give_financials(User.objects.create_superuser(username="csvboss", password="pass", email="csvboss@example.com"))
        client.login(username="csvboss", password="pass")
        rows = _csv(client, _REPORTS_CSV)
        assert ["Transactions"] not in rows
        assert all(row and row[0] != "Your Share" for row in rows)

    def it_writes_a_refunded_cubby_into_the_payments_csv_refund_columns(client: Client, world: dict[str, Any]):
        from membership.models import CubbyPayment

        CubbyPayment.objects.filter(pk=world["wood_cubby"].pk).update(stripe_refund_id="re_csv")
        _login(client, world["lead"])
        ledger = client.get(_PAYMENTS).context["ledger"]
        rows = _csv(client, _PAYMENTS_CSV)
        cubby = [row for row in rows if row[1] == "Cubby"]
        assert [row[6:] for row in cubby] == [["Refunded", "Succeeded", "20.00", "", "Cubbies", "", "", ""]]
        refunded = sum(round(float(row[8]) * 100) for row in rows[1:] if row[7] == "Succeeded")
        assert refunded == ledger.refunded_cents

    def it_hides_notes_kept_shares_and_payout_badges_from_a_scoped_viewer(client: Client, world: dict[str, Any]):
        _login(client, world["lead"])
        body = client.get(_REPORTS).content.decode()
        assert "unset -&gt; Past Lives" not in body
        assert "data-line-payout-state" not in body
        assert "Payee kept share" not in body

    def it_still_shows_them_to_an_admin(client: Client, world: dict[str, Any]):
        give_financials(
            User.objects.create_superuser(username="noteboss", password="pass", email="noteboss@example.com")
        )
        client.login(username="noteboss", password="pass")
        assert "unset -&gt; Past Lives" in client.get(_TRANSACTIONS).content.decode()

    def it_builds_each_scope_once_per_request(client: Client, world: dict[str, Any], monkeypatch):
        calls: list[bool] = []
        real = PaymentsScope._build.__func__  # type: ignore[attr-defined]

        def counting(cls: type[PaymentsScope], request: Any, *, reports: bool) -> PaymentsScope:
            calls.append(reports)
            return real(cls, request, reports=reports)

        monkeypatch.setattr(PaymentsScope, "_build", classmethod(counting))
        _login(client, world["lead"])
        assert client.get(_REPORTS).status_code == 200
        assert sorted(calls) == [False, True]


def describe_personal_shares():
    """Felix (#1297): Your Share counts a staffer's own orientor fee and equipment manager share beside the guild cut."""

    def it_adds_a_staffer_s_own_orientor_share_to_the_guild_cut(client: Client, world: dict[str, Any]):
        staff = world["staff"].member  # type: ignore[attr-defined]
        booking = world["wood_orientation"]
        OrientationBooking.objects.filter(pk=booking.pk).update(oriented_by=staff)
        _login(client, world["staff"])
        result = client.get(_REPORTS).context["reconciliation"]
        line = next(item for item in result.lines if (item.source_kind, item.source_pk) == ("orientation", booking.pk))
        guild_cut = line.shares[("guild", world["wood"].pk)]
        orientor = line.shares[("orientator", staff.pk)]
        assert (guild_cut, orientor) == (600, 2800)
        assert line.viewer_share_cents == guild_cut + orientor
        assert [(row.recipient_id, row.total_cents) for row in result.groups[RecipientKind.ORIENTATOR]] == [
            (staff.pk, orientor)
        ]
        assert result.producers_total_cents == result.viewer_share_total_cents
        rows = _csv(client, _REPORTS_CSV)
        assert ["Orientors", staff.finance_name] in [row[:2] for row in rows]

    def it_adds_an_equipment_manager_s_own_share(client: Client, world: dict[str, Any]):
        lead = world["lead"].member  # type: ignore[attr-defined]
        reservation = world["wood_reservation"]
        reservation.equipment.payee = lead
        reservation.equipment.save(update_fields=["payee"])
        _login(client, world["lead"])
        result = client.get(_REPORTS).context["reconciliation"]
        line = next(i for i in result.lines if (i.source_kind, i.source_pk) == ("reservation", reservation.pk))
        assert line.viewer_share_cents == line.shares[("guild", world["wood"].pk)] + line.shares[("manager", lead.pk)]
        assert [row.recipient_id for row in result.groups[RecipientKind.MANAGER]] == [lead.pk]
        assert result.producers_total_cents == result.viewer_share_total_cents

    def it_counts_only_the_orientations_in_scope_for_an_orientor_of_another_guild(
        client: Client, world: dict[str, Any]
    ):
        staff = world["staff"].member  # type: ignore[attr-defined]
        OrientationBooking.objects.filter(pk__in=[world["wood_orientation"].pk, world["metal_orientation"].pk]).update(
            oriented_by=staff
        )
        _login(client, world["staff"])
        result = client.get(_REPORTS).context["reconciliation"]
        (row,) = result.groups[RecipientKind.ORIENTATOR]
        assert row.transaction_count == 1
        assert result.producers_total_cents == result.viewer_share_total_cents

    def it_opens_nothing_to_an_orientor_who_runs_no_guild(client: Client, world: dict[str, Any]):
        orientor = _user("lone_orientor")
        OrientationBooking.objects.filter(pk=world["wood_orientation"].pk).update(oriented_by=orientor.member)  # type: ignore[attr-defined]
        _login(client, orientor)
        assert client.get(_REPORTS).status_code == 403


def describe_scoped_producer_rows_rebuilt():
    """#1297 delta review: every producer row a scoped viewer sees is built from the scoped lines alone."""

    def _window() -> tuple[Any, Any, str]:
        from datetime import datetime, time, timedelta

        today = timezone.localdate()
        start = today - timedelta(days=10)
        start_dt = datetime.combine(start, time.min, tzinfo=timezone.get_current_timezone())
        return start_dt, today, f"&start={start.isoformat()}&end={today.isoformat()}"

    def it_never_shows_another_guild_s_cubby_money_through_a_shared_payee(client: Client):
        from datetime import timedelta

        BillingSettings.load()
        start_dt, _today, query = _window()
        lead = _user("shared_payee_lead")
        guild_a = GuildFactory(name="Guild A", guild_lead=lead.member)  # type: ignore[attr-defined]
        guild_b = GuildFactory(name="Guild B")
        payee = MemberFactory(full_legal_name="Shared Payee")
        own = CubbyPaymentFactory(
            rental=CubbyRentalFactory(cubby=CubbyFactory(unit=ShelfUnitFactory(guild=guild_a))),
            payee=payee,
            amount_cents=2000,
            paid_at=start_dt + timedelta(days=1),
        )
        # Guild B's rent, paid before the dates, falls due inside them: Owed now for the payee, never Guild A's.
        CubbyPaymentFactory(
            rental=CubbyRentalFactory(cubby=CubbyFactory(unit=ShelfUnitFactory(guild=guild_b))),
            payee=payee,
            amount_cents=3000,
            paid_at=start_dt - timedelta(hours=1),
        )
        full = build_reconciliation(window=parse_window(*query.replace("&start=", "").split("&end=")))
        (payee_row,) = full.groups[RecipientKind.CUBBY_PAYEE]
        assert payee_row.owed_now_cents == 1700 + 2550

        _login(client, lead)
        result = client.get(_REPORTS + query).context["reconciliation"]
        (row,) = result.groups[RecipientKind.CUBBY_PAYEE]
        assert (row.recipient_id, row.total_cents, row.transaction_count) == (own.payee_id, 1700, 1)
        assert (row.owed_now_cents, row.paid_by_hand_cents, row.retrying_cents, row.not_due_cents) == (1700, 0, 0, 0)
        assert result.due_earlier_lines == []
        body = client.get(_REPORTS + query).content.decode()
        assert "$25.50" not in body
        assert "$42.50" not in body
        report = _csv(client, _REPORTS_CSV + "?" + query.lstrip("&"))
        (csv_row,) = [row for row in report if row[:1] == ["Cubby Payees"]]
        assert csv_row[3] == "17.00"
        assert csv_row[7] == "17.00"
        assert not any("25.50" in cell or "42.50" in cell for row in report for cell in row)

    def it_counts_a_fully_refunded_orientation_as_no_transaction_and_owes_the_rest(client: Client):
        from datetime import timedelta

        from billing.models import PaymentRefund
        from tests.billing.factories import PaymentRefundFactory

        BillingSettings.load()
        start_dt, _today, query = _window()
        staff = _user("refund_orientor")
        guild = GuildFactory(name="Refund Guild")
        GuildStaffMembershipFactory(guild=guild, member=staff.member)  # type: ignore[attr-defined]
        bookings = []
        for _ in range(2):
            booking = OrientationBookingFactory(
                slot=OrientationSlotFactory(
                    guild=guild,
                    starts_at=start_dt + timedelta(days=1),
                    ends_at=start_dt + timedelta(days=1, hours=1),
                ),
                oriented_by=staff.member,  # type: ignore[attr-defined]
                amount_paid_cents=4000,
                status=OrientationBooking.Status.CONFIRMED,
            )
            OrientationBooking.objects.filter(pk=booking.pk).update(requested_at=start_dt + timedelta(hours=2))
            bookings.append(booking)
        PaymentRefundFactory(
            registration=None,
            orientation_booking=bookings[1],
            amount_cents=4000,
            status=PaymentRefund.Status.SUCCEEDED,
        )
        _login(client, staff)
        result = client.get(_REPORTS + query).context["reconciliation"]
        (row,) = result.groups[RecipientKind.ORIENTATOR]
        assert (row.transaction_count, row.total_cents, row.owed_now_cents) == (1, 2800, 2800)
        assert result.producers_total_cents == result.viewer_share_total_cents

    def it_keeps_a_producer_row_whose_only_activity_fell_due_from_earlier(client: Client):
        from datetime import timedelta

        BillingSettings.load()
        start_dt, _today, query = _window()
        staff = _user("earlier_orientor")
        guild = GuildFactory(name="Earlier Guild")
        GuildStaffMembershipFactory(guild=guild, member=staff.member)  # type: ignore[attr-defined]
        booking = OrientationBookingFactory(
            slot=OrientationSlotFactory(
                guild=guild,
                starts_at=start_dt - timedelta(hours=2),
                ends_at=start_dt - timedelta(hours=1),
            ),
            oriented_by=staff.member,  # type: ignore[attr-defined]
            amount_paid_cents=4000,
            status=OrientationBooking.Status.CONFIRMED,
        )
        OrientationBooking.objects.filter(pk=booking.pk).update(requested_at=start_dt - timedelta(days=3))
        _login(client, staff)
        result = client.get(_REPORTS + query).context["reconciliation"]
        assert [(line.source_kind, line.source_pk) for line in result.due_earlier_lines] == [
            ("orientation", booking.pk)
        ]
        (row,) = result.groups[RecipientKind.ORIENTATOR]
        assert (row.recipient_id, row.total_cents, row.transaction_count, row.owed_now_cents) == (
            staff.member.pk,  # type: ignore[attr-defined]
            0,
            0,
            2800,
        )


def _boss(client: Client, username: str = "plainboss") -> Member:
    """An admin without Financials, signed in."""
    return _login(client, User.objects.create_superuser(username=username, password="pass", email=f"{username}@x.com"))


def _biller(client: Client) -> Member:
    member = _login(client, _user("hiddenbiller"))
    member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
    return member


def _viewer(client: Client, kind: str) -> Member:
    return _boss(client) if kind == "admin" else _biller(client)


#: Money as any surface writes it: $12.00 on a page, 12.00 in a CSV or JSON.
_FIGURE = re.compile(r"\$\s?\d|\b\d[\d,]*\.\d\d\b")


def _figures(response: Any) -> list[str]:
    body = b"".join(response.streaming_content) if response.streaming else response.content
    text = body.decode()
    if 'class="pl-dashboard"' in text:
        # The dashboard itself: not the site's chrome and icons, the page's scripts, nor the empty Add Charge form.
        text = text.split('class="pl-dashboard"', 1)[1].split("<script", 1)[0].split('id="add-charge-modal"', 1)[0]
    return _FIGURE.findall(text)


def _shown(client: Client) -> dict[tuple[str, int], int]:
    """The amounts Payments still shows, by row."""
    rows = client.get(_PAYMENTS).context["ledger"].rows
    return {(row.source_kind, row.source_pk): row.amount_cents for row in rows if not row.amount_hidden}


_both = pytest.mark.parametrize("kind", ["admin", "biller"])


def describe_an_admin_or_billing_administrator_without_financials():
    """#1892: every payment on Payments, none of the money but for what they run or teach."""

    @_both
    def it_sees_every_payment_with_no_figure_on_the_page(client: Client, world: dict[str, Any], kind: str):
        everything = build_payments_ledger(window=parse_window("", ""))
        _viewer(client, kind)
        assert _ledger_keys(client) == {(row.source_kind, row.source_pk) for row in everything.rows}
        response = client.get(_PAYMENTS)
        ledger = response.context["ledger"]
        assert (ledger.collected_cents, ledger.refunded_cents, ledger.net_cents) == (None, None, None)
        assert _figures(response) == []
        content = response.content.decode()
        assert content.count("data-money-value>Hidden<") == 3
        assert content.count("data-payments-hidden") == len(everything.rows)
        assert "Wood Spoon Carving" in content and "Paid" in content

    @_both
    @pytest.mark.parametrize(
        "query", ["", "?source=class", "?status=paid", "?sort=amount&order=desc&q=100.00&amount=100"]
    )
    def it_gets_no_figure_from_a_filter_refresh_or_the_csv(
        client: Client, world: dict[str, Any], kind: str, query: str
    ):
        _viewer(client, kind)
        assert _figures(client.get(f"{_PAYMENTS_TABLE}{query}")) == []
        assert _figures(client.get(f"{_PAYMENTS_CSV}{query}")) == []

    def it_learns_nothing_from_asking_for_an_order_or_an_amount(client: Client, world: dict[str, Any]):
        _boss(client)
        plain = _ledger_keys(client)
        assert _ledger_keys(client, f"{_PAYMENTS}&sort=amount&q=100.00&min=1&max=2") == plain

    def it_hides_refunds_and_credit_but_keeps_their_status(client: Client, world: dict[str, Any]):
        refunded = _registration(guild=world["wood"], title="Refunded Class", instructors=[MemberFactory()], cents=8877)
        PaymentRefundFactory(registration=refunded, amount_cents=8877, status=PaymentRefund.Status.SUCCEEDED)
        cubby = world["wood_cubby"]
        cubby.stripe_refund_id = "re_hidden"
        cubby.save(update_fields=["stripe_refund_id"])
        _boss(client)
        response = client.get(_PAYMENTS)
        assert _figures(response) == []
        rows = {(row.source_kind, row.source_pk): row for row in response.context["ledger"].rows}
        assert (rows["class", refunded.pk].status, rows["cubby", cubby.pk].status) == ("refunded", "refunded")
        assert rows["class", refunded.pk].refunded_cents == 0
        assert rows["cubby", cubby.pk].collected_cents == 0
        lines = _csv(client, _PAYMENTS_CSV)
        [class_line] = [line for line in lines if line[3] == "Refunded Class"]
        assert class_line[4:9] == ["Hidden", "Hidden", "Refunded", "Succeeded", "Hidden"]
        assert class_line[12] == "Hidden"
        [cubby_line] = [line for line in lines if line[1] == "Cubby" and line[7]]
        assert cubby_line[7:9] == ["Succeeded", "Hidden"]

    def it_gets_no_stripe_receipt_because_that_page_prints_the_amount(client: Client, world: dict[str, Any]):
        TabCharge.objects.filter(pk=world["charge"].pk).update(stripe_receipt_url="https://pay.stripe.com/receipts/x")
        _boss(client)
        assert "pay.stripe.com" not in client.get(_PAYMENTS).content.decode()

    def it_keeps_the_stripe_dashboard_link(client: Client, world: dict[str, Any]):
        TabCharge.objects.filter(pk=world["charge"].pk).update(stripe_receipt_url="", stripe_payment_intent_id="pi_tab")
        _boss(client)
        assert "https://dashboard.stripe.com/payments/pi_tab" in client.get(_PAYMENTS).content.decode()

    @_both
    def it_still_shows_the_amounts_of_a_guild_they_run_and_a_class_they_teach(
        client: Client, world: dict[str, Any], kind: str
    ):
        member = _viewer(client, kind)
        world["wood"].guild_lead = member
        world["wood"].save(update_fields=["guild_lead"])
        taught = _registration(guild=world["metal"], title="Taught Here", instructors=[member], cents=4321)
        # The one tab charge also carries another guild's purchase, so its total stays hidden.
        assert set(_shown(client)) == (_wood_payment_keys(world) - {("tab", world["wood_entry"].pk)}) | {
            ("class", taught.pk)
        }
        response = client.get(_PAYMENTS)
        assert "$43.21" in response.content.decode()
        assert response.context["ledger"].collected_cents is None

    def it_is_not_changed_by_view_as(client: Client, world: dict[str, Any]):
        _boss(client)
        session = client.session
        session["view_as_role"] = "member"
        session.save()
        assert _shown(client) == {}
        assert client.get(_PAYMENTS).status_code == 200

    def it_hides_everything_from_a_superuser_with_no_member_record(client: Client, world: dict[str, Any]):
        _boss(client)
        Member.objects.filter(user__username="plainboss").delete()
        assert _shown(client) == {}
        assert _report_keys(client) == set()

    @_both
    def it_hides_the_tab_ledger_figures(client: Client, world: dict[str, Any], kind: str):
        tab = world["charge"].tab
        TabEntryFactory(tab=tab, amount=Decimal("12.34"), description="Pending Clamp")
        TabChargeFactory(tab=tab, status=TabCharge.Status.FAILED, amount=Decimal("56.78"))
        _viewer(client, kind)
        for name in ("overview", "open-tabs"):
            response = client.get(f"{_DASHBOARD}?tab={name}")
            assert response.context["active_tab"] == name
            assert _figures(response) == [], name
            assert "Hidden" in response.content.decode()
        assert client.get(_DASHBOARD).context["total_outstanding"] is None

    @_both
    def it_hides_every_figure_in_a_tab_s_detail(client: Client, world: dict[str, Any], kind: str):
        tab = world["charge"].tab
        TabEntryFactory(tab=tab, amount=Decimal("12.34"), description="Pending Clamp")
        TabCharge.objects.filter(tab=tab).update(stripe_receipt_url="https://pay.stripe.com/receipts/x")
        _viewer(client, kind)
        response = client.get(f"/billing/admin/tab/{tab.pk}/detail/")
        data = response.json()
        assert _figures(response) == []
        assert (data["amounts_hidden"], data["balance"], data["limit"]) == (True, "Hidden", "Hidden")
        assert data["pending_entries"][0]["amount"] == "Hidden"
        assert (data["charge_history"][0]["amount"], data["charge_history"][0]["receipt_url"]) == ("Hidden", "")

    def it_says_a_tab_is_over_its_limit_without_the_figures(client: Client, world: dict[str, Any]):
        tab = world["charge"].tab
        tab.tab_limit = Decimal("33.33")
        tab.save(update_fields=["tab_limit"])
        TabEntryFactory(tab=tab, amount=Decimal("22.22"), description="Pending Clamp")
        post = {
            "member": tab.member.pk,
            "description": "Big Clamp",
            "amount": "99.00",
            "splits-TOTAL_FORMS": "1",
            "splits-INITIAL_FORMS": "0",
            "splits-0-recipient_type": "admin",
            "splits-0-percent": "100",
        }
        _boss(client)
        content = client.post("/billing/admin/add-entry/", post).content.decode()
        assert "This entry would take the tab over its limit." in content
        assert "33.33" not in content and "22.22" not in content
        give_financials(User.objects.get(username="plainboss"))
        assert "33.33" in client.post("/billing/admin/add-entry/", post).content.decode()

    def it_gets_only_its_own_share_on_reports(client: Client, world: dict[str, Any]):
        member = _boss(client)
        world["wood"].guild_lead = member
        world["wood"].save(update_fields=["guild_lead"])
        assert _report_keys(client) == _wood_report_keys(world)
        response = client.get(_REPORTS)
        assert response.context["reconciliation_scoped"] is True
        assert dict(response.context["dashboard_tabs"])["reconciliation"] == "Reports"
        assert "recon-snapshot-modal" not in response.content.decode()

    def it_opens_an_empty_reports_when_they_run_nothing(client: Client, world: dict[str, Any]):
        _boss(client)
        for url in (_REPORTS, _REPORTS_TABLE, _REPORTS_PRINT, _REPORTS_CSV):
            response = client.get(url)
            assert response.status_code == 200
            # $0.00 is the empty report's own total, and nobody's money.
            assert set(_figures(response)) <= {"$0", "0.00", "$0.00"}, url
        assert _report_keys(client) == set()

    def it_is_refused_the_reconciliation_actions_and_snapshots(client: Client, world: dict[str, Any]):
        reg = world["wood_class"].pk
        snapshot = ReconciliationSnapshot.take(period_start=date(2026, 8, 1), period_end=date(2026, 8, 31))
        base = "/billing/admin/reconciliation"
        _boss(client)
        for url in (
            f"{base}/settings/save/",
            f"{base}/adjust/class/{reg}/",
            f"{base}/clear/class/{reg}/",
            f"{base}/paid-by-hand/class/{reg}/",
            f"{base}/paid-by-hand/class/{reg}/undo/",
            f"{base}/paid-by-hand/row/instructor/1/",
            reverse("billing_reconciliation_send_credits", args=[1]),
            f"{base}/snapshots/take/",
            f"{base}/snapshots/{snapshot.pk}/delete/",
        ):
            assert client.post(url).status_code == 403, url
        for url in (
            f"{base}/adjust/class/{reg}/form/",
            f"{base}/snapshots/{snapshot.pk}/",
            f"{_REPORTS_PRINT}?snapshot={snapshot.pk}",
        ):
            assert client.get(url).status_code == 403, url
        assert ReconciliationSnapshot.objects.filter(pk=snapshot.pk).exists()

    def it_reads_the_splits_and_cannot_change_them(client: Client, world: dict[str, Any]):
        _boss(client)
        response = client.get(f"{_DASHBOARD}?tab=settings")
        assert "data-splits-locked" in response.content.decode()
        fields = response.context["reconciliation_settings_form"].fields.values()
        assert all(field.disabled for field in fields)
        give_financials(User.objects.get(username="plainboss"))
        response = client.get(f"{_DASHBOARD}?tab=settings")
        assert "data-splits-locked" not in response.content.decode()

    def it_can_still_open_the_refund_of_one_payment(client: Client, world: dict[str, Any]):
        _boss(client)
        reservation = world["wood_reservation"]
        form = f"/billing/admin/reservations/{reservation.pk}/refund/form/"
        assert form in client.get(_PAYMENTS).content.decode()
        assert "30.00" in client.get(form).content.decode()


def describe_a_holder_who_is_not_an_admin():
    def it_sees_every_amount_reconciliation_and_its_tools(client: Client, world: dict[str, Any]):
        member = _login(client, give_financials(_user("bookkeeper")))
        assert member.fog_role == Member.FogRole.MEMBER
        ledger = client.get(_PAYMENTS).context["ledger"]
        everything = build_payments_ledger(window=parse_window("", ""))
        assert (ledger.collected_cents, ledger.net_cents) == (everything.collected_cents, everything.net_cents)
        assert client.get(_REPORTS).context["reconciliation_scoped"] is False
        assert client.get(f"/billing/admin/tab/{world['charge'].tab_id}/detail/").json()["amounts_hidden"] is False
        assert client.get(f"{_DASHBOARD}?tab=stripe").status_code == 403
        tools = client.get(reverse("hub_admin_tools"))
        assert (tools.context["tool_payments"], tools.context["tool_reports"]) == (True, True)

    def it_loses_the_amounts_with_its_membership(world: dict[str, Any]):
        user = give_financials(_user("lapsed"))
        Member.objects.filter(user=user).update(status=Member.Status.FORMER)
        assert not financials.is_holder(user)
