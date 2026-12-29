"""BDD specs for fines on Payments, Transactions, Reconciliation and the monthly money report, and the real Stripe webhook (#1676, part 2)."""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse

from billing import fines, refunds
from billing.models import (
    Fine,
    PaymentRefund,
    Payout,
    ReconciliationSnapshot,
    StripeFeeRecord,
    TransactionAdjustment,
)
from billing.money_report import MoneyReport
from billing.payments_panel import PanelWindow, build_payments_ledger
from billing.reconciliation import (
    RecipientKind,
    ReconciliationResult,
    build_reconciliation,
    reconciliation_csv_text,
    snapshot_audit_result,
)
from billing.spec.financials import give_financials
from membership.models import AdminCapability, Guild, Member
from tests.billing.fine_payments_spec import FakeStripe, _invoiced
from tests.billing.fines_spec import _executor, _person
from tests.billing.stripe_fees_spec import _post_event
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db

D = Decimal
PAID = datetime(2026, 11, 12, 20, 0, tzinfo=UTC)
NOVEMBER = PanelWindow(start=date(2026, 11, 1), end=date(2026, 11, 30))
DECEMBER = PanelWindow(start=date(2026, 12, 1), end=date(2026, 12, 31))
IN_NOVEMBER = "start=2026-11-01&end=2026-11-30"
DASHBOARD = "/billing/admin/dashboard/"
PAYMENTS = f"{DASHBOARD}?tab=payments&{IN_NOVEMBER}"
PAYMENTS_CSV = f"/billing/admin/payments/export/csv/?{IN_NOVEMBER}"
TRANSACTIONS = f"{DASHBOARD}?tab=transactions&{IN_NOVEMBER}"
TRANSACTIONS_CSV = f"/billing/admin/transactions/export/csv/?{IN_NOVEMBER}"
REPORTS = f"{DASHBOARD}?tab=reconciliation&{IN_NOVEMBER}"
REPORTS_CSV = f"/billing/admin/reconciliation/export/csv/?{IN_NOVEMBER}"
REPORTS_PRINT = f"/billing/admin/reconciliation/print/?{IN_NOVEMBER}"


@pytest.fixture(autouse=True)
def fake() -> Iterator[FakeStripe]:
    fake = FakeStripe()
    with fake.patched():
        yield fake


@pytest.fixture
def executor() -> Member:
    return _executor()


@pytest.fixture
def wood() -> Guild:
    return GuildFactory(name="Wood")


def _paid(**fields: Any) -> Fine:
    """A fine paid on November 12."""
    fine = _invoiced(**fields)
    fines.mark_paid(fine, payment_intent=f"pi_{fine.pk}", session_id=f"cs_{fine.pk}", amount_total=fine.owed_cents)
    Fine.objects.filter(pk=fine.pk).update(paid_at=PAID)
    mail.outbox.clear()
    return Fine.objects.get(pk=fine.pk)


def _unguilded() -> Fine:
    """A fine with no guild space involved, which only an admin can write."""
    return _paid(guild=None, issued_by=_person("Ad Min", admin=True))


def _damage(guild: Guild, **fields: Any) -> Fine:
    """$170: $100 of parts Pip bought, 20% on them, and an hour of Wendy's labor."""
    return _paid(
        guild=guild,
        tier=Fine.Tier.DAMAGE,
        parts_cost=D(100),
        parts_payee=_person("Pip Parts"),
        labor_hours=D(1),
        labor_payee=_person("Wendy Worker"),
        **fields,
    )


def _change(fine: Fine, by: Member, amount: int | None = None) -> Fine:
    decision = "void" if amount is None else "reduce"
    return fines.decide(fine, by=by, decision=decision, note="Shared.", amount=None if amount is None else D(amount))


def _shares(result: ReconciliationResult) -> dict[tuple[str, str], int]:
    return {
        (kind.value, alloc.label): alloc.total_cents for kind, rows in result.groups.items() for alloc in rows if alloc
    }


def _ties(result: ReconciliationResult) -> bool:
    """Every line sums to its net, and the audit report's own tie-out holds."""
    assert all(sum(line.shares.values()) == line.net_cents for line in result.lines)
    return result.audit_report().ties


def _as(member: Member) -> Client:
    client = Client()
    client.force_login(member.user)
    return client


def _holder() -> Client:
    member = _person("Hol Der", admin=True)
    give_financials(member.user)
    return _as(member)


def _staff(guild: Guild, role: str, **fields: Any) -> Member:
    member = _person(f"Staff {role}")
    GuildStaffMembershipFactory(guild=guild, member=member, role=role, **fields)
    return member


def _fine_lines(client: Client, url: str = TRANSACTIONS) -> list[Any]:
    """The Transactions tab's fine rows."""
    return [row for row in client.get(url).context["transactions"].rows if row.line.source_kind == "fine"]


def _payment(client: Client, fine: Fine, url: str = PAYMENTS) -> str:
    """The fine's own row on Payments, its "..." menu included."""
    return client.get(url).content.decode().split(f'data-payment="fine:{fine.pk}"')[1].split("</tr>")[0]


def _csv(client: Client, url: str) -> str:
    return b"".join(client.get(url).streaming_content).decode()  # type: ignore[attr-defined]


def _fine_rows(client: Client, url: str = PAYMENTS) -> list[Any]:
    return [row for row in client.get(url).context["ledger"].rows if row.source_kind == "fine"]


def describe_the_webhook():
    def it_records_the_payment_through_the_real_view(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        event = {**fake.pay("cs_1"), "livemode": False}
        assert _post_event(event) == 200
        assert _post_event(event) == 200
        fine.refresh_from_db()
        assert (fine.paid_cents, fine.stripe_payment_id) == (2000, "pi_cs_1")
        assert [message.subject for message in mail.outbox] == ["Receipt for your fine"]
        assert StripeFeeRecord.objects.filter(stripe_payment_intent_id="pi_cs_1").exists()

    def it_lets_the_member_pay_again_after_a_payment_in_progress_failed(fake):
        fine = _invoiced()
        fines.start_checkout(fine)
        fake.process("cs_1")
        session = {"object": fake.sessions["cs_1"]}
        assert _post_event({"type": "checkout.session.completed", "data": session, "livemode": False}) == 200
        with pytest.raises(fines.FineError, match="still processing"):
            fines.start_checkout(fine)
        assert _post_event({"type": "checkout.session.async_payment_failed", "data": session, "livemode": False}) == 200
        assert not Fine.objects.get().is_paid
        assert fines.start_checkout(fine) == "https://checkout.stripe.com/cs_2"


def describe_payments():
    def it_lists_a_fine_with_its_refund_and_filters_to_it(wood, executor):
        fine = _paid(guild=wood)
        _change(fine, executor, 5)
        client = _holder()
        [row] = _fine_rows(client)
        assert (row.source_label, row.payer_name, row.item) == ("Fine", "Member", "Fine, Tier 1: Nuisance, Wood")
        assert (row.amount_cents, row.refunded_cents, row.status) == (2000, 1500, "partial")
        page = client.get(f"{PAYMENTS}&source=fine")
        assert (page.context["ledger"].collected_cents, page.context["ledger"].net_cents) == (2000, 500)
        body = page.content.decode()
        assert 'data-payments-source="fine"' in body
        # The row opens the payment's own page (#1897), which links the fine itself.
        opens = reverse("billing_transaction", args=["fine", fine.pk])
        assert f'href="{opens}"' in body
        assert reverse("hub_fine", args=[fine.pk]) in client.get(opens).content.decode()
        assert "$15.00 refunded" in body
        assert '<option value="fine" selected data-payments-source="fine">Fine</option>' in body
        assert _fine_rows(client, f"{PAYMENTS}&source=late_fee") == []

    def it_is_found_by_its_payer_item_number_and_amounts(wood, executor):
        fine = _paid(guild=wood)
        _change(fine, executor, 5)
        client = _holder()
        for search in ("member", "nuisance", f"fine {fine.pk}", f"%23{fine.pk}", "$20.00", "15.00"):
            assert [row.source_pk for row in _fine_rows(client, f"{PAYMENTS}&search={search}")] == [fine.pk], search
        assert _fine_rows(client, f"{PAYMENTS}&search=dumpster") == []
        found = _csv(client, f"{PAYMENTS_CSV}&source=fine&search=nuisance").splitlines()
        assert len(found) == 2 and ",Fine," in found[1]

    def it_exports_the_fine_and_its_refund(wood, executor):
        _change(_paid(guild=wood), executor, 5)
        [row] = [line for line in _csv(_holder(), PAYMENTS_CSV).splitlines() if ",Fine," in line]
        assert row.startswith('2026-11-12,Fine,Member,"Fine, Tier 1: Nuisance, Wood",20.00,0.00,Partially refunded')
        assert "Succeeded,15.00" in row

    def it_offers_no_refund_and_retries_only_one_that_failed(fake, wood, executor):
        fine = _paid(guild=wood)
        client = _holder()
        table = f"/billing/admin/payments/table/?{IN_NOVEMBER}"
        assert _payment(client, fine, table).count('role="menuitem"') == 1  # View Details, and nothing to do
        fake.refusing = True
        _change(fine, executor)
        failed = PaymentRefund.objects.get()
        retry = reverse("billing_payment_refund_retry", args=[failed.pk])
        body = client.get(f"{table}&status=failed").content.decode()
        assert body.count("data-payments-fine-retry") == 1 and f'hx-post="{retry}"' in body
        # In the row's own menu, and the only thing in it beside View Details.
        row = _payment(client, fine, table)
        assert "Actions for Fine, Tier 1: Nuisance, Wood" in row
        assert row.count('role="menuitem"') == 2 and "data-payments-refund" not in row and "refund/form" not in row
        fake.refusing = False
        assert client.post(retry).status_code == 204
        assert _payment(client, fine, table).count('role="menuitem"') == 1
        assert _fine_rows(client)[0].status == "refunded"

    def it_offers_no_retry_once_the_money_went_back_another_way(fake, wood, executor):
        fine = _paid(guild=wood)
        fake.refusing = True
        _change(fine, executor)
        refunds.reconcile_dashboard_refund(fine, stripe_refund_id="re_d", amount_cents=2000, stripe_status="succeeded")
        [row] = _fine_rows(_holder())
        assert (row.status, row.retry_refund_pks) == ("refunded", ())

    def it_lands_the_failed_refund_alert_on_the_row(fake, wood, executor, django_capture_on_commit_callbacks):
        billing = _person("Bill Ing")
        for capability in (AdminCapability.Capability.BILLING_APPROVER, AdminCapability.Capability.REFUNDS):
            billing.admin_capabilities.create(capability=capability)
        fine = _paid(guild=wood)
        fake.refusing = True
        with django_capture_on_commit_callbacks(execute=True):
            _change(fine, executor)
        alert = next(message for message in mail.outbox if message.to == [billing.user.email])
        found = re.search(r"https?://[^/\s]+(/billing/admin/dashboard/\?\S+)", html.unescape(alert.body))
        assert found is not None
        page = _as(billing).get(found.group(1))
        [row] = page.context["ledger"].rows
        assert (row.source_kind, row.source_pk) == ("fine", fine.pk)
        assert row.amount_hidden and row.item_url == ""  # no Financials, and not an admin who could open the fine
        assert "data-payments-fine-retry" in page.content.decode()

    def it_hides_the_amount_from_an_admin_without_financials(wood, executor):
        _change(_paid(guild=wood), executor, 5)
        admin = _person("Plain Admin", admin=True)
        client = _as(admin)
        [row] = _fine_rows(client)
        assert row.amount_hidden and row.succeeded_refunds == [] and row.item_url
        page = client.get(f"{PAYMENTS}&source=fine").content.decode()
        assert "$20.00" not in page and "$15.00" not in page
        [line] = [line for line in _csv(client, PAYMENTS_CSV).splitlines() if ",Fine," in line]
        assert "20.00" not in line and "15.00" not in line and line.count("Hidden") >= 2
        # One for a guild they lead is theirs, amount and all.
        Guild.objects.filter(pk=wood.pk).update(guild_lead=admin)
        assert _fine_rows(client)[0].amount_cents == 2000

    def it_lets_no_search_find_a_hidden_amount(wood, executor):
        fine = _paid(guild=wood)
        _change(fine, executor, 5)
        client = _as(_person("Plain Admin", admin=True))
        assert [row.source_pk for row in _fine_rows(client, f"{PAYMENTS}&search=nuisance")] == [fine.pk]
        for amount in ("$20.00", "$15.00"):
            assert _fine_rows(client, f"{PAYMENTS}&search={amount}") == []
            assert ",Fine," not in _csv(client, f"{PAYMENTS_CSV}&search={amount}")


def describe_transactions():
    def it_lists_a_fine_with_its_split_and_what_each_payee_is_owed(wood):
        fine = _damage(wood)
        client = _holder()
        page = client.get(f"{TRANSACTIONS}&source=fine")
        [row] = page.context["transactions"].rows
        assert (row.line.source_label, row.line.source_pk) == ("Fine", fine.pk)
        assert row.goes_to == [("Pip Parts", 10000), ("Wendy Worker", 3500)]
        body = page.content.decode()
        assert 'data-transactions-source="fine">Fines</a>' in body
        assert body.count('data-line-payout-state="fine"') == 2 and body.count(">Owed, not paid out yet<") == 2
        assert "Parts at cost: Pip Parts $100.00; Labor: Wendy Worker $35.00" in body

    def it_offers_no_action_on_it(wood):
        fine = _damage(wood)
        row = _holder().get(TRANSACTIONS).content.decode().split(f'data-transaction="fine:{fine.pk}"')[1]
        row = row.split("</tr>")[0]
        assert row.count('role="menuitem"') == 1 and "data-view-details" in row
        for control in ("open-confirm", "hx-post", "hx-get", "data-recon-adjust"):
            assert control not in row, control

    def it_is_found_by_its_payees_shares_and_payout(wood):
        fine = _damage(wood)
        client = _holder()
        for query in (
            "search=wendy",
            "search=damage",
            f"search=fine {fine.pk}",
            "search=$170.00",
            "search=35.00",
            "payout=due",
            f"recipient=fine_payee:{fine.labor_payee_id}&payout=due",
        ):
            assert [row.line.source_pk for row in _fine_lines(client, f"{TRANSACTIONS}&{query}")] == [fine.pk], query
        for query in ("payout=owed", "payout=hand", "payout=sent", "source=class"):
            assert _fine_lines(client, f"{TRANSACTIONS}&{query}") == [], query

    def it_opens_from_a_payees_count_with_their_share(wood):
        fine = _damage(wood)
        client = _holder()
        row = client.get(REPORTS).content.decode().split(f'data-recon-row="fine_payee:{fine.labor_payee_id}"')[1]
        found = re.search(r'<a href="([^"]+)" class="pl-tx-count"[^>]*>1</a>', row.split("</tr>")[0])
        assert found is not None
        page = client.get(html.unescape(found.group(1)))
        ledger = page.context["transactions"]
        assert ([row.line.source_pk for row in ledger.rows], ledger.total) == ([fine.pk], "$35.00")
        assert "1 transaction for Wendy Worker" in page.content.decode()

    def it_exports_what_the_tab_lists(wood):
        fine = _damage(wood)
        [heading, row] = _csv(_holder(), f"{TRANSACTIONS_CSV}&source=fine").splitlines()
        assert row.startswith(f'2026-11-12,Fine,{fine.pk},Member,"Fine, Tier 3: Negligent damage, Wood",170.00,0.00')
        assert "Pip Parts: Owed, not paid out yet; Wendy Worker: Owed, not paid out yet" in row


def describe_who_sees_a_fine():
    @pytest.fixture
    def world(wood) -> dict[str, Any]:
        """A Wood fine, a Metal one, and one with no guild space involved."""
        return {"wood": _paid(guild=wood), "metal": _paid(guild=GuildFactory(name="Metal")), "none": _unguilded()}

    @pytest.mark.parametrize("role", ["co_lead", "secretary", "treasurer"])
    def it_is_the_officers_of_its_guild(world, wood, role):
        client = _as(_staff(wood, role))
        [row] = _fine_rows(client)
        assert (row.source_pk, row.amount_cents) == (world["wood"].pk, 2000)
        assert client.get(row.item_url).status_code == 200
        result = client.get(REPORTS).context["reconciliation"]
        [line] = result.lines
        assert (line.source_pk, line.viewer_share_cents) == (world["wood"].pk, 1600)
        assert _shares(result) == {("guild", "Wood"): 1600}
        assert "Fine, Tier 1: Nuisance, Wood" in _csv(client, REPORTS_CSV)
        assert 'data-payments-source="fine"' in client.get(PAYMENTS).content.decode()
        page = client.get(TRANSACTIONS)
        [listed] = page.context["transactions"].rows
        assert (listed.line.source_pk, listed.share_cents) == (world["wood"].pk, 1600)
        assert 'data-transactions-source="fine"' in page.content.decode()
        assert ",Fine," in _csv(client, TRANSACTIONS_CSV)

    def it_does_not_name_a_payee_to_an_officer(wood):
        """What the officer sees is their guild's share; who else is paid, and how, is the treasurer's (#1294)."""
        _damage(wood)
        client = _as(_staff(wood, "treasurer"))
        page = client.get(TRANSACTIONS).content.decode()
        assert "Fine, Tier 3: Negligent damage, Wood" in page and "$23.50" in page
        for text in (page, _csv(client, TRANSACTIONS_CSV), client.get(REPORTS).content.decode()):
            assert "Wendy" not in text and "Pip" not in text and "not paid out yet" not in text
        assert _fine_lines(client, f"{TRANSACTIONS}&search=wendy") == []
        assert _fine_lines(client, f"{TRANSACTIONS}&search=35.00") == []

    @pytest.mark.parametrize(("role", "title"), [("orienter", ""), ("", "Dust Wizard")])
    def it_is_nowhere_for_an_orientor_or_a_custom_title(world, wood, role, title):
        member = _staff(wood, role, **({"custom_title": title} if title else {}))
        client = _as(member)
        assert client.get(reverse("hub_fine", args=[world["wood"].pk])).status_code == 404
        assert _fine_rows(client) == [] and _fine_rows(client, f"{PAYMENTS}&source=fine") == []
        assert 'data-payments-source="fine"' not in client.get(PAYMENTS).content.decode()
        assert ",Fine," not in _csv(client, PAYMENTS_CSV)
        page = client.get(f"{TRANSACTIONS}&source=fine")
        assert page.context["transactions"].rows == [] and page.context["transactions"].in_dates == 0
        assert 'data-transactions-source="fine"' not in page.content.decode()
        assert ",Fine," not in _csv(client, TRANSACTIONS_CSV)
        result = client.get(REPORTS).context["reconciliation"]
        # Nor is its money left in the guild's own row, where it could be read off.
        assert (result.lines, _shares(result), result.grand_total_cents) == ([], {}, 0)
        assert "16.00" not in _csv(client, REPORTS_CSV)
        assert "16.00" not in client.get(REPORTS_PRINT).content.decode()

    def it_leaves_the_rest_of_a_guilds_row_alone(world, wood):
        from tests.billing.scoped_payments_spec import _registration

        registration = _registration(guild=wood, title="Spoons", instructors=[_person("Tea Cher")])
        type(registration).objects.filter(pk=registration.pk).update(confirmed_at=PAID)
        result = _as(_staff(wood, "orienter")).get(REPORTS).context["reconciliation"]
        [alloc] = result.groups[RecipientKind.GUILD]
        assert (alloc.total_cents, alloc.transaction_count) == (1000, 1)
        assert result.viewer_share_total_cents == 1000

    def it_leaves_no_trace_in_the_order_of_two_guilds(wood):
        """Largest first: a hidden fine's cents must not lift the smaller guild above the larger."""
        from tests.billing.scoped_payments_spec import _registration

        metal = GuildFactory(name="Metal")
        for guild, cents in ((wood, 5000), (metal, 10000)):
            registration = _registration(
                guild=guild, title=f"In {guild}", instructors=[_person("Tea Cher")], cents=cents
            )
            type(registration).objects.filter(pk=registration.pk).update(confirmed_at=PAID)
        _paid(guild=wood)
        member = _staff(wood, "orienter")
        GuildStaffMembershipFactory(guild=metal, member=member, role="orienter")
        rows = _as(member).get(REPORTS).context["reconciliation"].groups[RecipientKind.GUILD]
        assert [(row.label, row.total_cents) for row in rows] == [("Metal", 1000), ("Wood", 500)]

    def it_is_not_a_payees(wood):
        fine = _damage(wood)
        payee = fine.labor_payee
        assert payee is not None
        other = GuildFactory(name="Elsewhere", guild_lead=payee)
        assert other.guild_lead == payee
        client = _as(payee)
        assert _fine_rows(client) == []
        result = client.get(REPORTS).context["reconciliation"]
        assert result.lines == [] and result.groups[RecipientKind.FINE_PAYEE] == []
        assert _fine_lines(client) == [] and "Labor and Parts on Fines" not in _csv(client, REPORTS_CSV)

    def it_leaves_one_with_no_guild_to_admins(world):
        client = _as(_person("Plain Admin", admin=True))
        assert {row.source_pk for row in _fine_rows(client)} == {fine.pk for fine in world.values()}
        assert client.get(REPORTS).context["reconciliation"].lines == []  # Reports is their own share


def describe_reconciliation():
    def it_owes_labor_and_parts_to_the_member_and_never_to_a_guild_or_past_lives(wood):
        _damage(wood)
        result = build_reconciliation(window=NOVEMBER)
        assert _shares(result) == {
            ("guild", "Wood"): 1600 + 750,
            ("fine_payee", "Pip Parts"): 10000,
            ("fine_payee", "Wendy Worker"): 3500,
            ("pl", "Past Lives"): 400 + 750,
        }
        assert (result.grand_total_cents, result.not_due_total_cents, result.owed_now_total_cents) == (17000, 13500, 0)
        assert _ties(result)
        [line] = result.lines
        assert "Parts at cost: Pip Parts $100.00" in line.note and "Labor: Wendy Worker $35.00" in line.note

    def it_adds_up_one_member_who_did_both(wood):
        both = _person("Bo Th")
        _paid(guild=wood, tier=4, named_fine="sawstop", labor_payee=both, parts_payee=both)
        result = build_reconciliation(window=NOVEMBER)
        assert _shares(result) == {("fine_payee", "Bo Th"): 20000}
        assert _ties(result)

    def it_gives_past_lives_all_of_a_fine_with_no_guild():
        _unguilded()
        result = build_reconciliation(window=NOVEMBER)
        assert _shares(result) == {("pl", "Past Lives"): 2000}
        assert _ties(result)

    @pytest.mark.parametrize("amount", [85, None])
    def it_follows_a_reduction_or_a_void_once_it_is_refunded(wood, executor, amount):
        fine = _damage(wood)
        _change(fine, executor, amount)
        result = build_reconciliation(window=NOVEMBER)
        [line] = result.lines
        assert (line.gross_cents, line.refunded_cents) == (17000, 17000 - (8500 if amount else 0))
        half = {("guild", "Wood"): 1175, ("fine_payee", "Pip Parts"): 5000, ("fine_payee", "Wendy Worker"): 1750}
        assert _shares(result) == ({**half, ("pl", "Past Lives"): 575} if amount else {})
        assert _ties(result)

    @pytest.mark.parametrize("status", ["failed", "pending"])
    @pytest.mark.parametrize("amount", [85, None])
    def it_ties_out_while_a_refund_is_failed_or_pending(fake, wood, executor, amount, status):
        fine = _damage(wood)
        if status == "failed":
            fake.refusing = True
            _change(fine, executor, amount)
        else:
            answer = {"id": "re_slow", "status": "pending", "amount": 0}
            with patch("billing.stripe_utils.create_refund", return_value=answer):
                _change(fine, executor, amount)
        assert PaymentRefund.objects.get().status == status
        result = build_reconciliation(window=NOVEMBER)
        [line] = result.lines
        assert (line.refunded_cents, line.net_cents) == (0, 17000)
        # The payees are owed what the fine now gives them, never part of the member's refund.
        shares = _shares(result)
        assert shares.get(("fine_payee", "Pip Parts"), 0) == (5000 if amount else 0)
        assert shares["pl", "Past Lives"] == (575 + 8500 if amount else 17000)
        assert f"Past Lives holds ${'85.00' if amount else '170.00'} until its refund goes back" in line.note
        assert _ties(result)
        # The month frozen now ties too, on the same figures.
        ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        frozen = snapshot_audit_result(ReconciliationSnapshot.objects.get())
        assert _shares(frozen) == {key: cents for key, cents in shares.items() if cents}
        assert (frozen.not_due_total_cents, frozen.owed_now_total_cents) == (6750 if amount else 0, 0)
        assert _ties(frozen)

    def it_shares_out_a_refund_made_in_the_stripe_dashboard(wood):
        fine = _damage(wood)
        refunds.reconcile_dashboard_refund(
            fine, stripe_refund_id="re_dash", amount_cents=1700, stripe_status="succeeded"
        )
        result = build_reconciliation(window=NOVEMBER)
        assert _shares(result)["fine_payee", "Pip Parts"] == 9000
        assert _ties(result)

    def it_freezes_with_the_month_and_ties_when_the_refund_comes_in_the_next(wood, executor):
        fine = _damage(wood)
        snapshot = ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        assert not Payout.objects.exists()
        _change(fine, executor)
        assert PaymentRefund.objects.get().settled_at >= DECEMBER.start_dt
        frozen = snapshot_audit_result(ReconciliationSnapshot.objects.get(pk=snapshot.pk))
        assert (frozen.grand_total_cents, frozen.not_due_total_cents) == (17000, 13500)
        assert _shares(frozen)["fine_payee", "Wendy Worker"] == 3500
        assert _ties(frozen)
        november, december = (build_reconciliation(window=window) for window in (NOVEMBER, DECEMBER))
        assert (november.grand_total_cents, _ties(november)) == (0, True)
        assert (december.lines, december.due_earlier_lines, _ties(december)) == ([], [], True)

    def it_is_on_the_page_the_csv_and_the_print_page_with_nothing_to_mark_or_adjust(wood):
        fine = _damage(wood)
        client = _holder()
        page = client.get(REPORTS).content.decode()
        table = page.split('data-recon-group="fine_payee"')[1].split("</section>")[0]
        assert "Labor and Parts on Fines</h2>" in table
        for name, cents in (("Pip Parts", "100.00"), ("Wendy Worker", "35.00")):
            row = table.split(name, 1)[1].split("</tr>")[0]
            assert re.search(r"data-recon-owed-now>\$0\.00<", row)
            assert re.search(rf"data-recon-not-due>\${re.escape(cents)}<", row)
        [lead] = re.findall(r"<p[^>]*data-recon-pay-lead>([^<]+)</p>", page)
        assert "Labor and parts on a fine are owed to that member, but the portal doesn't pay them out yet." in lead
        posts = [f"/{action}/fine/{fine.pk}/" for action in ("adjust", "clear", "paid-by-hand")]
        for control in ("data-recon-mark-paid", "data-recon-mark-all", *posts):
            assert control not in page and control not in client.get(TRANSACTIONS).content.decode()
        assert client.get(reverse("billing_reconciliation_adjust_form", args=["fine", fine.pk])).status_code == 404
        for name in ("mark_paid", "adjust", "undo_paid"):
            url = reverse(f"billing_reconciliation_{name}", args=["fine", fine.pk])
            assert client.post(url, {"payee": fine.labor_payee_id}).status_code == 404
        row = reverse("billing_reconciliation_mark_row_paid", args=["fine_payee", fine.labor_payee_id])
        client.post(row, {"start": "2026-11-01", "end": "2026-11-30", "lines": f"fine:{fine.pk}"})
        assert not Payout.objects.exists() and not TransactionAdjustment.objects.exists()
        assert "Labor and Parts on Fines,Wendy Worker,1,35.00" in _csv(client, REPORTS_CSV)
        printed = client.get(REPORTS_PRINT).content.decode()
        assert 'data-audit-ties="yes"' in printed and 'data-audit-part="fine_payee"' in printed
        assert f'data-audit-line="fine-{fine.pk}"' in printed

    def it_is_in_the_monthly_money_report(wood):
        _damage(wood)
        report = MoneyReport.for_snapshot(
            ReconciliationSnapshot.take(period_start=NOVEMBER.start, period_end=NOVEMBER.end)
        )
        assert (report.collected_cents, report.refunded_cents, report.net_cents) == (17000, 0, 17000)
        assert report.owed_to_payees_cents == 2350 + 13500
        assert (
            "Labor and Parts on Fines,Pip Parts,1,100.00" in report.csv_text() == reconciliation_csv_text(report.result)
        )

    def it_costs_the_same_queries_for_any_number_of_fines(wood):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def _count() -> int:
            with CaptureQueriesContext(connection) as queries:
                build_reconciliation(window=NOVEMBER)
                build_payments_ledger(window=NOVEMBER)
            return len(queries)

        _damage(wood)
        _count()  # the first read also fills caches
        few = _count()
        _damage(wood), _damage(GuildFactory())
        assert _count() == few
