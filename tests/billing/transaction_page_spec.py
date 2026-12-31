"""#1897 part 2: a page per transaction. Who paid, where the money goes, who pays Stripe, each payout, what happened.

One seeded makerspace (``ledger_world``) holds every kind of transaction and every payout state; the specs open each one's
page as each kind of viewer.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing import fines
from billing.models import (
    BillingSettings,
    Credit,
    Fine,
    GiftCertificate,
    PaymentRefund,
    Payout,
    PayoutAccount,
    ReconciliationSnapshot,
    ShareReversal,
    StripeFeeRecord,
    TabEntry,
    TransactionAdjustment,
)
from billing.payments_panel import PURCHASE
from billing.payouts import mark_paid_by_hand, send_credits_through_stripe, undo_paid_by_hand
from billing.reconciliation import build_reconciliation, reconciliation_csv_text, transaction_line
from billing.spec.financials import give_financials
from classes.models import CmsActivity, RegistrationSource
from membership.models import AdminCapability, Member
from tests.billing.factories import (
    FineFactory,
    LateCancellationFeeFactory,
    PaymentRefundFactory,
    TabEntryFactory,
    TabEntrySplitFactory,
)
from tests.billing.ledger_world import World, _Builder, add_settled_states, build_world
from tests.billing.fine_payments_spec import FakeStripe
from tests.billing.fines_spec import _executor
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)

_KINDS = {
    "Registration": "class",
    "OrientationBooking": "orientation",
    "EquipmentReservation": "reservation",
    "CubbyPayment": "cubby",
    "Sale": "piece",
    "TourCredit": "tour_credit",
    "TabCharge": "tab",
    "TabEntry": PURCHASE,
    "LateCancellationFee": "late_fee",
    "GiftCertificate": "certificate",
    "Fine": "fine",
}
_ADDRESSES = ("billing_transaction", "billing_transaction_pane", "billing_transaction_print")


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture
def month(db: Any) -> World:
    return build_world(NOW)


@pytest.fixture
def holder(month: World) -> User:
    """A holder of Financials; an account gets its member only once a membership plan exists, as in ``month``."""
    return give_financials(
        User.objects.create_superuser(username="keeper", password="pass", email="keeper@example.com")
    )


@pytest.fixture
def world(month: World, holder: User) -> World:
    month.rows |= add_settled_states(month, holder)
    return month


def _login(client: Client, member: Member) -> Member:
    """Sign ``member`` in, giving them an account when they have none."""
    if member.user is None:
        username = f"viewer{member.pk}"
        user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
        Member.objects.filter(user=user).delete()
        Member.objects.filter(pk=member.pk).update(user=user, status=Member.Status.ACTIVE)
        member.refresh_from_db()
    assert member.user is not None
    client.force_login(member.user)
    return member


def _lead(client: Client, world: World) -> Member:
    lead = MemberFactory(full_legal_name="Lee Dunmore", preferred_name="")
    world.metal.guild_lead = lead
    world.metal.save(update_fields=["guild_lead"])
    return _login(client, lead)


def _admin(client: Client) -> User:
    """An admin without Financials."""
    user = User.objects.create_superuser(username="desk", password="pass", email="desk@example.com")
    client.force_login(user)
    return user


def _kind(row: Any) -> str:
    return _KINDS[type(row).__name__]


def _url(row: Any, name: str = "billing_transaction") -> str:
    return reverse(name, args=[_kind(row), row.pk])


class Page:
    """One transaction's page as a viewer reads it: tags out, spaces collapsed, by section."""

    def __init__(self, client: Client, row: Any, name: str = "billing_transaction") -> None:
        response = client.get(_url(row, name))
        assert response.status_code == 200, (_kind(row), response.status_code)
        self.page = response.context["page"]
        self.raw = response.content.decode()
        self.html = self.raw.split("data-transaction-page=", 1)[-1].split('id="tab-detail-modal"', 1)[0]
        self.text = _words(self.html)

    def amount(self, key: str) -> str:
        found = re.findall(rf'<tr[^>]*data-amount="{key}">(.*?)</tr>', self.html, re.S)
        assert len(found) == 1, (key, len(found))
        return _words(found[0])

    @property
    def amounts(self) -> list[str]:
        return [_words(row) for row in re.findall(r"<tr[^>]*data-amount=[^>]*>(.*?)</tr>", self.html, re.S)]

    @property
    def log(self) -> list[str]:
        return [_words(row) for row in re.findall(r"<li[^>]*data-event>(.*?)</li>", self.html, re.S)]

    @property
    def payouts(self) -> list[str]:
        return [_words(row) for row in re.findall(r'<tr data-payout="\d+"[^>]*>(.*?)</tr>', self.html, re.S)]

    def record(self, key: str) -> str:
        found = re.findall(rf'<div data-record="{key}">(.*?)</div>', self.html, re.S)
        assert len(found) == 1, (key, len(found))
        return _words(found[0])

    @property
    def records(self) -> list[str]:
        return re.findall(r'data-record="(\w+)"', self.html)


def _words(markup: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", markup)).split())


def _everything(client: Client, row: Any) -> str:
    """The page, its refresh and its print sheet, whole responses, as one string."""
    found = []
    for name in _ADDRESSES:
        response = client.get(_url(row, name))
        assert response.status_code == 200, name
        found.append(html.unescape(response.content.decode()))
    return "\n".join(found)


# ---------------------------------------------------------------------------


def describe_the_line_for_one_transaction():
    def it_is_the_line_reconciliation_shows_for_every_line_of_the_month(world: World):
        result = build_reconciliation(window=world.window, now=NOW)
        assert {line.source_kind for line in result.lines} == set(_KINDS.values()) - {
            PURCHASE,
            "late_fee",
            "certificate",
        }
        for line in result.lines:
            alone = transaction_line(line.source_kind, line.source_pk, now=NOW)
            assert alone is not None
            same = ("source_kind", "source_pk", "date", "payer_name", "item", "gross_cents", "refunded_cents")
            same += (
                "net_cents",
                "omitted",
                "overridden",
                "unassigned",
                "note",
                "pre_cms",
                "credit_cents",
                "hand_cents",
            )
            same += ("stripe_fee_cents", "stripe_net_cents", "payee_kept_share", "percents", "held_cents", "covered")
            for name in same:
                assert getattr(alone, name) == getattr(line, name), (line.source_kind, line.item, name)
            # A tour credit is held in another row of its earner's in a month; alone it is under its own.
            held = {key: next(iter(line.shares)) if line.source_kind == "tour_credit" else key for key in alone.shares}
            assert {held[key]: cents for key, cents in alone.shares.items()} == line.shares, line.item
            assert {held[key]: name for key, name in alone.labels.items()} == line.labels, line.item
            window = (world.window.start_dt, world.window.end_dt)
            states = {held[key]: state.for_window(*window) for key, state in alone.payouts.items()}
            assert states == line.payouts, line.item

    def it_splits_one_card_charge_s_fee_between_the_signups_it_paid_for(world: World):
        fees = [transaction_line("class", world.rows[key].pk).stripe_fee_cents for key in ("seat_one", "seat_two")]  # type: ignore[union-attr]
        assert fees == [305, 305]

    def it_reads_one_of_any_date_and_one_that_is_omitted(world: World):
        assert transaction_line("class", world.rows["earlier"].pk) is not None
        omitted = transaction_line("class", world.rows["omitted"].pk)
        assert omitted is not None
        assert omitted.omitted

    @pytest.mark.parametrize(("kind", "key"), [("tab", "failed_tab"), ("cubby", "own_account")])
    def it_is_none_for_money_past_lives_never_had(world: World, kind: str, key: str):
        assert transaction_line(kind, world.rows[key].pk) is None

    def it_refuses_a_kind_with_no_line(world: World):
        with pytest.raises(KeyError):
            transaction_line("late_fee", world.rows["late_fee"].pk)


def describe_every_kind():
    def it_opens_the_page_its_refresh_and_its_print_sheet(client: Client, world: World, holder: User):
        client.force_login(holder)
        for key, row in world.rows.items():
            if _kind(row) == PURCHASE:
                continue
            page = Page(client, row)
            assert f"#{row.pk}" in page.text, key
            assert page.amounts or _kind(row) == "tour_credit", key
            assert page.log, key
            for name in _ADDRESSES:
                assert client.get(_url(row, name)).status_code == 200, (key, name)

    def it_adds_up_to_what_was_paid_less_refunds(client: Client, world: World, holder: User):
        client.force_login(holder)
        seen = set()
        for row in world.rows.values():
            if _kind(row) in ("tour_credit", PURCHASE):
                continue
            line = Page(client, row).page.transaction_row
            line = line.line if line is not None else transaction_line(_kind(row), row.pk) if _has_line(row) else None
            if line is None:
                continue
            taken = line.gross_cents - line.refunded_cents - line.net_cents
            assert sum(line.shares.values()) + taken == line.gross_cents - line.refunded_cents, line.item
            assert taken == 0 or line.source_kind == "piece"
            seen.add(line.source_kind)
        assert seen == {"class", "orientation", "reservation", "cubby", "piece", "tab", "fine"}

    def it_shows_each_of_those_shares(client: Client, world: World, holder: User):
        client.force_login(holder)
        for key in ("owed", "split", "orientation", "reservation", "cubby", "tab", "part_refunded", "no_guild"):
            page = Page(client, world.rows[key])
            shown = [amount for amount in page.page.amounts if amount.key == "share"]
            cents = sum(int(re.sub(r"\D", "", amount.value)) for amount in shown)
            line = transaction_line(_kind(world.rows[key]), world.rows[key].pk)
            assert line is not None
            assert cents == line.net_cents, key

    def it_reads_the_heading_as_the_row_does(client: Client, world: World, holder: User):
        client.force_login(holder)
        page = Page(client, world.rows["owed"])
        head = _words(page.html.split("</header>", 1)[0].split("<header", 1)[1].split(">", 1)[1])
        assert head.startswith(f"Intro to Blacksmithing Class #{world.rows['owed'].pk} . December 10, 2026")
        assert "Owed now, fell due Dec 16" in head
        # No dash in what a person reads, though the row's own item has one.
        assert Page(client, world.rows["orientation"]).page.title == f"Orientation, {world.metal.name}"


def _has_line(row: Any) -> bool:
    return _kind(row) not in ("late_fee", "certificate")


def describe_where_the_money_goes():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def it_names_each_share_with_its_percent_and_who_pays_stripe(client: Client, world: World):
        page = Page(client, world.rows["owed"])
        assert page.amounts == [
            "Ana Marsh paid by card $100.00",
            "Casey Montgomery-Lundqvist, instructor 70% of $100.00 $70.00",
            f"{world.metal.name} 10% of $100.00 $10.00",
            "Past Lives 20% of $100.00 $20.00",
            "Stripe's card fee Paid by Past Lives, out of its part −$3.20",
            "Past Lives keeps $16.80",
        ]
        assert "Past Lives pays Stripe's card fee out of its own part." in page.text
        assert "That bill covers everyone together, so it is not recorded here." in page.text
        assert page.page.split_words == (
            f"Casey Montgomery-Lundqvist, instructor $70.00, {world.metal.name} $10.00, Past Lives $20.00"
        ).replace(", instructor", "")

    def it_splits_an_instructor_share_between_two_and_works_from_what_is_left_after_a_refund(
        client: Client, world: World
    ):
        page = Page(client, world.rows["taken_back"])
        assert page.amount("refunded") == "Refunded −$60.00"
        shares = [amount for amount in page.amounts if "instructor" in amount and "even" in amount]
        assert shares == [
            "Casey Montgomery-Lundqvist, instructor An even part of the instructors' 70% of $180.00 left after the refund $63.00",
            "Alexandria Reyes, instructor An even part of the instructors' 70% of $180.00 left after the refund $63.00",
        ]
        assert "Past Lives 20% of $180.00 left after the refund $36.00" in page.amounts
        assert "Stripe kept its whole fee when the money went back" in page.amount("fee")

    @pytest.mark.parametrize(
        ("change", "says"),
        [(-100, "Stripe gave $1.00 of its fee back with the refund"), (50, "The refund cost $0.50 more")],
    )
    def it_says_what_a_refund_did_to_the_fee(client: Client, world: World, change: int, says: str):
        record = StripeFeeRecord.objects.get(stripe_payment_intent_id=world.rows["taken_back"].stripe_payment_id)
        StripeFeeRecord.objects.filter(pk=record.pk).update(refund_fee_cents=change)
        assert says in Page(client, world.rows["taken_back"]).amount("fee")
        # Two signups on one charge share the record, so the page says whose fee it is.
        shared = world.rows["seat_one"].stripe_payment_id
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=shared).update(
            refunded_cents=1, refund_fee_cents=change
        )
        assert says not in Page(client, world.rows["seat_one"]).amount("fee")  # nothing of its own went back
        PaymentRefundFactory(registration=world.rows["seat_two"], amount_cents=100, status="succeeded")
        assert f"{says} on the whole card charge" in Page(client, world.rows["seat_two"]).amount("fee")

    def it_never_reads_a_fee_nobody_has_read_as_nothing(client: Client, world: World):
        automatic = world.rows["automatic"]
        page = Page(client, automatic)
        assert (
            page.amount("fee")
            == "Stripe's card fee Paid by Past Lives. The portal reads Stripe's fees once a day Not read yet"
        )
        assert page.amount("keeps") == "Past Lives keeps Before Stripe's fee $20.00"
        StripeFeeRecord.objects.create(
            stripe_payment_intent_id=automatic.stripe_payment_id, status=StripeFeeRecord.Status.NOT_FOUND
        )
        assert "Not known" in Page(client, automatic).amount("fee")

    def it_says_a_payment_from_before_fees_were_read_has_none_on_record(client: Client, world: World):
        automatic = world.rows["automatic"]
        type(automatic).objects.filter(pk=automatic.pk).update(confirmed_at=datetime(2026, 9, 1, 12, tzinfo=UTC))
        assert "Fees are read for payments from October 1, 2026 on Not recorded" in Page(client, automatic).amount(
            "fee"
        )

    def it_says_there_is_no_fee_when_no_card_was_charged(client: Client, world: World):
        page = Page(client, world.rows["cash"])
        assert page.amount("paid") == "Jude Nash paid by hand $100.00"
        assert page.amount("fee") == "Stripe's card fee No card was charged, so there is no Stripe fee None"
        assert page.amount("keeps") == "Past Lives keeps $20.00"
        assert "pays Stripe's card fee" not in page.text
        assert page.record("stripe") == "Stripe payment None"

    def it_names_both_parts_of_a_payment_made_with_credit(client: Client, world: World):
        page = Page(client, world.rows["credit"])
        assert page.amount("paid") == "Kit Barlow paid $60.00 by card and $40.00 with credit $100.00"
        assert page.record("credit") == (f"Credit used $40.00 from gift certificate #{world.rows['certificate'].pk}")

    def it_says_a_piece_sale_takes_the_fixed_fee_first_and_who_covers_the_rest(client: Client, world: World):
        page = Page(client, world.rows["piece"])
        assert page.amount("paid") == "Shopper paid by card $28.00"
        assert page.amount("fee") == "Stripe's card fee −$1.40"
        assert "80% of what is left after the card fee $21.51" in page.amount("share")
        assert page.amounts[-1].startswith("Past Lives keeps")
        assert "takes a fixed card fee off before the split: 2.9% plus 30 cents, $1.11 here" in page.text
        assert "Stripe charged $1.40, so Past Lives covers $0.29." in page.text

    def it_says_an_unread_piece_fee_is_an_estimate(client: Client, world: World):
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=world.rows["piece"].stripe_payment_intent_id).delete()
        page = Page(client, world.rows["piece"])
        assert "An estimate until Stripe's fee is read" in page.amount("fee")
        assert "so Past Lives covers" not in page.text

    def it_never_promises_a_piece_fee_that_will_not_be_read(client: Client, world: World):
        sale = world.rows["piece"]
        record = StripeFeeRecord.objects.filter(stripe_payment_intent_id=sale.stripe_payment_intent_id)
        record.update(status=StripeFeeRecord.Status.NOT_FOUND, fee_cents=None, net_cents=None)
        said = Page(client, sale).amount("fee")
        assert "An estimate. Neither of Past Lives' Stripe accounts has this payment" in said
        assert "until" not in said
        record.delete()
        type(sale).objects.filter(pk=sale.pk).update(sold_at=datetime(2026, 9, 1, 12, tzinfo=UTC))
        assert "An estimate. Fees are read for payments from October 1, 2026 on" in Page(client, sale).amount("fee")

    def it_shows_a_refunded_piece_leaving_past_lives_short_the_fee(client: Client, world: World):
        assert Page(client, world.rows["piece_refunded"]).amounts[-1].endswith("−$1.40")

    def it_splits_a_piece_between_its_artists_by_their_own_shares(client: Client, world: World):
        sale = world.rows["piece"]
        second = MemberFactory(full_legal_name="Ines Koval", preferred_name="")
        sale.artist_shares.update(share_percent=60)
        sale.artist_shares.create(member=second, share_percent=40)
        text = Page(client, sale).text
        assert "60% of the artists' 80% of what is left after the card fee" in text
        assert "40% of the artists' 80% of what is left after the card fee" in text

    def it_says_whose_share_past_lives_has_when_nobody_is_set(client: Client, world: World):
        page = Page(client, world.rows["no_guild"])
        said = "30% of $100.00. That is its own 20% and the 10% for a guild, because none is set"
        assert f"Past Lives {said} $30.00" in page.amounts
        assert "note" not in page.records  # the same thing in the engine's shorthand is not said twice

    def it_splits_nothing_that_is_omitted_or_from_the_old_class_site(client: Client, world: World):
        for key, says in (
            ("omitted", "It is left out of Reconciliation, so nobody is owed a share"),
            ("old_site", "The old class site took it, so it is in no total and nobody is owed a share"),
        ):
            page = Page(client, world.rows[key])
            assert page.amount("not_split") == f"Not split {says} $100.00", key
            assert not page.page.split
            assert page.payouts == [], key
        assert Page(client, world.rows["old_site"]).record("old_site").startswith("Old class site Paid on the old")

    def it_shows_a_tour_credit_as_past_lives_own_cost(client: Client, world: World):
        page = Page(client, world.rows["own_credit"])
        assert page.amounts == [
            "Robin Vale, tour credit A fixed $50.00 for each new member $50.00",
            "Cost to Past Lives $50.00",
        ]
        assert "Nobody made a payment for this. Past Lives pays it, so there is no Stripe card fee." in page.text
        assert "payer" not in page.records

    def it_keeps_a_late_fee_whole_and_says_so(client: Client, world: World):
        page = Page(client, world.rows["late_fee"])
        assert page.amount("keeps") == "Past Lives keeps Before Stripe's fee $15.00"
        assert "A late fee is not split. Past Lives keeps it, and it is not in Reconciliation." in page.text
        StripeFeeRecord.objects.create(
            stripe_payment_intent_id=world.rows["late_fee"].stripe_payment_id,
            status=StripeFeeRecord.Status.RECORDED,
            amount_cents=1500,
            fee_cents=74,
            net_cents=1426,
        )
        page = Page(client, world.rows["late_fee"])
        assert page.amount("fee") == "Stripe's card fee Paid by Past Lives −$0.74"
        assert page.amount("keeps") == "Past Lives keeps $14.26"

    def it_says_where_a_gift_certificate_s_money_goes_and_what_is_left_of_it(client: Client, world: World):
        page = Page(client, world.rows["certificate"])
        assert page.amount("unspent") == "Still to spend $10.00"
        assert "paid their shares from it when the code is spent" in page.text
        assert page.record("spent") == f"Spent on class #{world.rows['credit'].pk}"
        assert f"Dec 20 $40.00 spent on class #{world.rows['credit'].pk}" in page.log
        assert world.rows["certificate"].code not in _everything(client, world.rows["certificate"])

    def it_says_rent_on_a_guild_s_own_account_is_not_past_lives_money(client: Client, world: World):
        page = Page(client, world.rows["own_account"])
        assert f"This went to {world.metal.name}'s own Stripe account." in page.text
        assert [amount.key for amount in page.page.amounts] == ["paid"]
        record = page.html.split('data-record="stripe"', 1)[1].split("</div>", 1)[0]
        assert "own Stripe account" in record
        assert "<a " not in record

    def it_collects_nothing_on_a_tab_charge_that_failed(client: Client, world: World):
        page = Page(client, world.rows["failed_tab"])
        assert page.amounts == ["Cora Finch owes $35.00", "Collected The card did not go through $0.00"]
        assert page.record("failure") == "Why it failed Your card was declined."
        assert page.record("retries") == "Tried again Once"
        assert page.log[0] == "Dec 18 Stripe tried the card and it did not go through"
        assert page.log[-1] == "Dec 21 The portal tries the card again"

    def it_lists_what_a_tab_charge_paid_for(client: Client, world: World):
        page = Page(client, world.rows["tab"])
        rows = re.findall(r"<tr data-purchase>(.*?)</tr>", page.html, re.S)
        assert [_words(row) for row in rows] == [
            f"Welding Rod Bundle $20.00 {world.metal.name}",
            f"Grinding Disc $10.00 {world.metal.name}",
            f"Walnut Offcuts $30.00 {world.wood.name}",
            "Shop Apron $20.00 Past Lives",
        ]
        assert f"{world.metal.name} 37.5% of $80.00 $30.00" in page.amounts


def describe_the_rarer_shapes():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def it_says_a_gift_code_pays_no_card_fee_on_a_piece(client: Client, world: World):
        sale = world.rows["piece"]
        type(sale).objects.filter(pk=sale.pk).update(credit_cents=2800, stripe_payment_intent_id="")
        page = Page(client, sale)
        assert page.amount("paid") == "Shopper paid with credit $28.00"
        assert "A gift code paid $28.00 with no card fee, so Past Lives keeps $1.11." in page.text
        assert "No card was charged" in page.amount("fee")

    def it_waits_for_a_credit_to_fall_due(client: Client, world: World):
        credit = world.rows["own_credit"]
        type(credit).objects.filter(pk=credit.pk).update(created_at=NOW - timedelta(hours=3))
        page = Page(client, credit)
        assert page.log[-1] == "Next Once it falls due, an admin chooses how it is paid"
        assert "Paid by Hand" not in page.text

    def it_folds_the_guilds_past_the_sixth_colour_into_one(client: Client, world: World):
        charge = world.rows["tab"]
        for number in range(5):
            entry = TabEntryFactory(tab=charge.tab, tab_charge=charge, amount=Decimal("5.00"), description="Gloves")
            TabEntrySplitFactory(
                entry=entry,
                recipient_type="guild",
                guild=GuildFactory(name=f"Guild {number}"),
                percent=Decimal("100"),
                amount=Decimal("5.00"),
            )
        split = Page(client, charge).page.split
        assert [part.slot for part in split] == [1, 2, 3, 4, 5, 6]
        assert (split[-1].label, sum(part.cents for part in split)) == ("Everyone else", 10500)

    def it_reads_no_fee_until_both_card_charges_are_read(client: Client, world: World):
        row = world.rows["balance"]
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=row.balance_payment_id).update(
            status=StripeFeeRecord.Status.PENDING
        )
        page = Page(client, row)
        assert "Not read yet" in page.amount("fee")
        assert page.record("bank").count("after Stripe's fee") == 1

    def it_opens_the_late_fee_of_a_reservation(client: Client, world: World):
        fee = LateCancellationFeeFactory(for_reservation=True, status="paid", paid_at=NOW)
        page = Page(client, fee)
        assert page.amount("paid").endswith("paid outside Stripe $15.00")
        assert "booking" not in page.records
        assert reverse("hub_equipment_detail", args=[fee.reservation.equipment.slug]) in page.html


def describe_the_payouts():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    @pytest.mark.parametrize(
        ("key", "state", "says", "happens_next"),
        [
            ("owed", "by_hand", "By hand Dec 16 Owed now, fell due Dec 16", "Pay it by hand, then mark it"),
            ("ahead", "not_due", "By hand Dec 28 Not yet due, falls due Dec 28", "once it falls due"),
            ("no_date", "not_due", "By hand No date yet Not yet due, no class date yet", "once it falls due"),
            (
                "stripe_ahead",
                "stripe_not_due",
                "Automatic, through Stripe Dec 25",
                "Stripe sends it by itself",
            ),
            ("sending", "sending", "Automatic, through Stripe", "Stripe sends it within 15 minutes"),
            ("failing", "retrying", "Stripe said: Insufficient funds in your Stripe balance.", "every day. Do not pay"),
            ("unconfirmed", "unconfirmed", "Stripe could not be reached to check", "asks Stripe again"),
            ("given_up", "by_hand", "By hand Stripe kept rejecting the transfer", "Pay it by hand, then mark it here"),
            ("kept", "sent", "$70.00 was sent tr_ledger_kept", ""),
            ("marked", "paid_by_hand", "Paid by hand Dec 20", ""),
            ("own_credit", "by_hand", "An admin chooses Dec 17 Owed now", "Choose Send through Stripe"),
            ("chosen", "sending", "$50.00 Through Stripe Dec 16", "Stripe sends it within 15 minutes"),
            ("credited", "paid_by_credit", "As credit on a membership", ""),
            ("refunded", "", "$0.00 Nothing to pay Nothing due Nothing to pay", ""),
        ],
    )
    def it_says_how_when_and_what_is_next_in_every_state(
        client: Client, world: World, key: str, state: str, says: str, happens_next: str
    ):
        page = Page(client, world.rows[key])
        assert re.findall(r'data-payout-state="(\w*)"', page.html) == [state]
        assert says in page.payouts[0]
        ahead = [line for line in page.log if line.startswith("Next")]
        assert bool(ahead) is bool(happens_next)
        assert not happens_next or happens_next in ahead[0]

    def it_gives_each_of_two_instructors_a_row(client: Client, world: World):
        page = Page(client, world.rows["taken_back"])
        casey, alex = page.payouts
        assert casey.startswith("Casey Montgomery-Lundqvist $63.00 By hand They had not set up payouts when this")
        assert "Paid by hand Dec 18" in casey
        assert alex.startswith("Alexandria Reyes $63.00 Automatic, through Stripe Dec 16 Sent through Stripe")
        assert "$84.00 was sent $21.00 was taken back after a refund tr_ledger_sent" in alex
        assert "https://dashboard.stripe.com/connect/transfers/tr_ledger_sent" in page.html
        split = Page(client, world.rows["split"])
        assert [line for line in split.log if line.startswith("Next")] == [
            "Next Casey Montgomery-Lundqvist: Pay it by hand, then mark it here",
            "Next Alexandria Reyes: Stripe sends it within 15 minutes",
        ]

    def it_links_every_transfer_of_a_share_sent_in_parts(client: Client, world: World):
        payout = Payout.objects.get(registration=world.rows["kept"])
        payout.credit_transfers.create(
            certificate=world.rows["certificate"], amount_cents=2000, stripe_transfer_id="tr_ledger_gift"
        )
        payout.credit_transfers.create(
            payment_intent_id="pi_two", amount_cents=1000, stripe_transfer_id="tr_ledger_two"
        )
        row = Page(client, world.rows["kept"]).payouts[0]
        assert f"tr_ledger_gift, $20.00 from gift certificate #{world.rows['certificate'].pk}" in row
        assert "tr_ledger_two, $10.00 from the balance payment" in row

    def it_still_shows_a_share_paid_before_the_payment_was_left_out(client: Client, world: World):
        for key, says in (("kept", "Sent through Stripe"), ("marked", "Paid by hand")):
            TransactionAdjustment.objects.create(source_kind="class", source_pk=world.rows[key].pk, is_omitted=True)
            page = Page(client, world.rows[key])
            assert says in page.payouts[0]
            assert not [line for line in page.log if line.startswith("Next")]


def describe_what_happened():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def it_tells_it_in_order_with_who_did_what(client: Client, world: World, holder: User):
        name = "keeper@example.com"
        assert Page(client, world.rows["taken_back"]).log == [
            "Dec 11 Rosa Bright paid $240.00 by card",
            "Dec 13 Stripe had $232.74 ready for Past Lives' bank",
            "Dec 14 The class met",
            "Dec 16 The shares fell due, 2 days after the class",
            "Dec 16 Stripe sent $84.00 to Alexandria Reyes",
            f"Dec 17 A refund of $60.00 went back to the card by {name}. Reason: Could not make the second day",
            "Dec 17 $21.00 was taken back from Alexandria Reyes",
            f"Dec 18 $63.00 to Casey Montgomery-Lundqvist was marked paid by hand by {name}",
        ]

    def it_mutes_what_has_not_happened(client: Client, world: World):
        page = Page(client, world.rows["ahead"])
        assert (
            re.findall(r'<li( class="pl-tx-log__ahead")? data-event>', page.html).count(' class="pl-tx-log__ahead"')
            == 3
        )
        assert page.log[1:3] == ["Dec 26 The class meets", "Dec 28 The share falls due, 2 days after the class"]

    def it_writes_the_year_of_a_day_that_is_not_this_year(client: Client, world: World):
        row = world.rows["owed"]
        type(row).objects.filter(pk=row.pk).update(confirmed_at=datetime(2025, 11, 2, 20, tzinfo=UTC))
        assert Page(client, row).log[0].startswith("Nov 2, 2025 Ana Marsh paid")

    def it_says_a_balance_was_paid_without_inventing_when(client: Client, world: World):
        page = Page(client, world.rows["balance"])
        assert page.log[0] == "Dec 12 Xena Pratt paid $50.00 by card"
        assert "No date Xena Pratt paid the balance of $70.00 by card" in page.log
        assert page.record("stripe").count("pi_ledgerx_") == 2
        assert page.amount("fee").endswith("−$4.08")  # both charges'

    def it_says_a_share_fell_due_after_the_payment_when_that_came_later(client: Client, world: World):
        row = world.rows["owed"]
        type(row).objects.filter(pk=row.pk).update(confirmed_at=NOW - timedelta(days=5))
        assert "Dec 17 The share fell due, 2 days after the payment" in Page(client, row).log

    def it_gives_each_person_their_own_due_date_when_they_differ(client: Client, world: World):
        Payout.objects.filter(registration=world.rows["taken_back"], payee=world.by_hand).update(
            due_at=NOW - timedelta(days=3)
        )
        log = Page(client, world.rows["taken_back"]).log
        assert "Dec 16 Alexandria Reyes's share fell due, 2 days after the class" in log
        assert "Dec 17 Casey Montgomery-Lundqvist's share fell due" in log

    def it_names_who_adjusted_or_left_it_out(client: Client, world: World, holder: User):
        TransactionAdjustment.objects.update(created_by=holder)
        assert "Dec 20 The split was changed by keeper@example.com" in Page(client, world.rows["adjusted"]).log
        page = Page(client, world.rows["adjusted"])
        assert page.record("reason") == "Why it was adjusted Agreed with the instructor"
        omitted = Page(client, world.rows["omitted"])
        assert "Dec 20 Left out of Reconciliation by keeper@example.com" in omitted.log
        assert omitted.record("reason") == "Why it was adjusted No reason was given"

    def it_names_who_marked_a_signup_paid(client: Client, world: World, holder: User):
        CmsActivity.objects.create(
            kind=CmsActivity.Kind.REGISTRATION_MARKED_PAID, registration=world.rows["cash"], actor=holder
        )
        assert "Dec 20 Marked paid by keeper@example.com" in Page(client, world.rows["cash"]).log

    @pytest.mark.parametrize(
        ("fields", "says"),
        [
            ({"status": "pending"}, "A refund of $10.00 was sent. Stripe has not finished it"),
            ({"status": "failed", "failure_reason": "Card closed."}, "A refund of $10.00 failed: Card closed."),
            ({"credit_cents": 1000}, "A refund of $10.00 went back as credit"),
            ({"credit_cents": 400}, "A refund of $10.00 went back, $4.00 of it as credit"),
            ({"source": "stripe_dashboard"}, "A refund of $10.00 went back to the card, made in Stripe"),
            (
                {"share_reversal_error": "No balance.", "share_decision": "take_back"},
                "Stripe refused to take the share back (No balance.), so Past Lives covered it",
            ),
            ({"share_decision": "pl_covers"}, "The share already sent was kept, so Past Lives covered it"),
        ],
    )
    def it_tells_each_refund_s_story(client: Client, world: World, fields: dict[str, Any], says: str):
        PaymentRefundFactory(
            **{"registration": world.rows["owed"], "amount_cents": 1000, "status": "succeeded", **fields}
        )
        assert says in " ".join(Page(client, world.rows["owed"]).log)

    def it_tells_a_certificate_s_story(client: Client, world: World):
        certificate, member = world.rows["certificate"], world.guide
        for kind, cents, where in (
            (Credit.Kind.REDEEMED, 1000, {}),
            (Credit.Kind.RESTORED, 500, {"registration": world.rows["credit"]}),
            (Credit.Kind.SPENT, -300, {"sale": world.rows["piece"]}),
        ):
            Credit.objects.create(
                unit=Credit.Unit.DOLLARS, amount=cents, kind=kind, member=member, certificate=certificate, **where
            )
        GiftCertificate.objects.filter(pk=certificate.pk).update(reversed_cents=1200)
        log = " ".join(Page(client, certificate).log)
        assert "Robin Vale redeemed the code" in log
        assert "$5.00 came back from class #" in log
        assert f"$3.00 spent on piece sale #{world.rows['piece'].pk}" in log
        assert "$12.00 was refunded in Stripe" in log
        GiftCertificate.objects.filter(pk=certificate.pk).update(frozen_at=NOW)
        page = Page(client, certificate)
        assert "Dec 20 The payment went back, so the certificate was frozen" in page.log
        assert page.amount("refunded") == "Refunded −$50.00"

    def it_says_a_certificate_nobody_used_is_spent_on_nothing(client: Client, world: World):
        Credit.objects.filter(kind=Credit.Kind.SPENT).delete()
        assert Page(client, world.rows["certificate"]).record("spent") == "Spent on Nothing yet"

    def it_says_when_the_portal_stopped_trying_a_card(client: Client, world: World):
        charge = world.rows["failed_tab"]
        type(charge).objects.filter(pk=charge.pk).update(next_retry_at=NOW - timedelta(hours=1), credit_cents=1500)
        page = Page(client, charge)
        assert page.log[-1] == "Next The portal tries the card again"
        assert "$15.00 of credit is set aside for it, so the card pays the rest." in page.text
        type(charge).objects.filter(pk=charge.pk).update(gave_up_at=NOW - timedelta(hours=1), retry_count=3)
        page = Page(client, charge)
        assert page.log[-1] == "Dec 20 The portal stopped trying and locked the tab"
        assert page.record("retries") == "Tried again 3 times"


def describe_records():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def it_links_the_payer_the_thing_bought_and_stripe(client: Client, world: World):
        page = Page(client, world.rows["owed"])
        registration = world.rows["owed"]
        for url in (
            reverse("classes:admin_registration_detail", args=[registration.pk]),
            reverse("classes:teach_class_detail", args=[registration.class_offering_id]),
            f"https://dashboard.stripe.com/payments/{registration.stripe_payment_id}",
        ):
            assert f'href="{url}"' in page.html
        orientation = Page(client, world.rows["orientation"]).html
        assert reverse("hub_orientation_respond", args=[world.rows["orientation"].pk]) in orientation
        assert reverse("hub_guild_detail", args=[world.metal.slug]) in orientation

    def it_keeps_every_link_the_payments_row_had(client: Client, world: World):
        for key in ("orientation", "reservation", "cubby", "piece", "late_fee"):
            page = Page(client, world.rows[key])
            row = client.get(_url(world.rows[key])).context["page"]
            urls = {link.url for fact in row.facts for link in fact.values}
            assert any(urls), key
            assert all(f'href="{html.escape(url)}"' in page.html for url in urls if url), key
            assert "item" in page.records, key

    def it_names_the_other_signups_on_the_same_card_charge(client: Client, world: World):
        page = Page(client, world.rows["seat_one"])
        other = world.rows["seat_two"]
        assert page.record("together").endswith(f"class #{other.pk}")
        assert _url(other) in page.html
        assert "$193.90 for both signups" in page.text
        assert "It is this signup's part of the fee on one card charge −$3.05" in page.amount("fee")

    def it_links_the_payout_that_reached_the_bank(client: Client, world: World):
        page = Page(client, world.rows["taken_back"])
        assert page.record("bank") == "Reached the bank $232.74 in po_ledger"
        assert "https://dashboard.stripe.com/payouts/po_ledger" in page.html
        assert "Not matched to a Stripe payout yet" in Page(client, world.rows["owed"]).record("bank")

    def it_says_which_stripe_account_holds_an_old_payment(client: Client, world: World):
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=world.rows["owed"].stripe_payment_id).update(
            account=StripeFeeRecord.Account.PREVIOUS
        )
        assert "on the previous Stripe account" in Page(client, world.rows["owed"]).record("stripe")

    def it_carries_the_note_about_a_share_its_payee_kept(client: Client, world: World):
        assert "Payee kept a share already sent" in Page(client, world.rows["kept"]).record("note")
        PaymentRefund.objects.filter(sale=world.rows["piece_refunded"]).update(share_decision="pl_covers")
        note = Page(client, world.rows["piece_refunded"]).record("note")
        assert note.startswith("Note Payee kept a share already sent")

    def it_names_credit_with_no_certificate_behind_it(client: Client, world: World):
        Credit.objects.filter(registration=world.rows["credit"]).update(certificate=None)
        assert "with no gift certificate behind it" in Page(client, world.rows["credit"]).record("credit")

    def it_says_a_seat_was_bought_on_eventbrite(client: Client, world: World):
        row = world.rows["cash"]
        type(row).objects.filter(pk=row.pk).update(source=RegistrationSource.EVENTBRITE, hand_paid_cents=0)
        assert Page(client, row).amount("paid") == "Jude Nash paid through Eventbrite $100.00"

    def it_says_a_tour_credit_was_added_by_an_admin_and_when_the_tour_was(client: Client, world: World):
        from tests.tours.factories import TourBookingFactory

        credit = world.rows["own_credit"]
        type(credit).objects.filter(pk=credit.pk).update(
            origin="admin", tour=TourBookingFactory(starts_at=datetime(2026, 11, 12, 20, tzinfo=UTC))
        )
        page = Page(client, credit)
        assert page.record("origin") == "Recorded by Added by an admin"
        assert page.record("tour") == "Tour Taken November 12, 2026"

    def it_says_which_month_rent_was_for_and_that_it_went_back(client: Client, world: World):
        row = world.rows["rent_back"]
        type(row).objects.filter(pk=row.pk).update(
            period_start=datetime(2026, 12, 1, 20, tzinfo=UTC), period_end=datetime(2027, 1, 1, 20, tzinfo=UTC)
        )
        page = Page(client, row)
        assert page.record("period") == "Rent for December 1, 2026 to January 1, 2027"
        assert page.record("refunds") == "Refunds $15.00, made in Stripe, re_rent"
        assert "No date The rent was refunded, $15.00" in page.log


def describe_a_payee_who_holds_more_than_their_share():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def _refund(row: Any, cents: int, *, days_ago: float = 0, **fields: Any) -> None:
        PaymentRefundFactory(
            registration=row,
            amount_cents=cents,
            status="succeeded",
            settled_at=NOW - timedelta(days=days_ago),
            **fields,
        )

    def _pay_by_hand(row: Any, member: Member, *, made: float, paid: float, cents: int = 7000) -> Payout:
        payout = Payout.objects.create(
            registration=row,
            payee=member,
            amount_cents=cents,
            due_at=NOW - timedelta(days=made),
            status=Payout.Status.OWED_MANUALLY,
            owed_reason=Payout.OwedReason.NOT_CONNECTED,
            paid_by_hand_at=NOW - timedelta(days=paid),
        )
        Payout.objects.filter(pk=payout.pk).update(created_at=NOW - timedelta(days=made))
        return payout

    def it_takes_a_kept_share_off_what_past_lives_keeps(client: Client, world: World):
        page = Page(client, world.rows["kept"])
        assert page.amount("kept") == ("Kept by Alexandria Reyes after the refund, covered by Past Lives −$35.00")
        assert page.amount("keeps") == "Past Lives keeps −$28.20"
        keys = [amount.key for amount in page.page.amounts]
        assert keys.index("kept") == keys.index("keeps") - 1

    def it_does_the_same_for_a_share_paid_by_hand_and_then_refunded(client: Client, world: World):
        row = world.rows["owed"]
        _pay_by_hand(row, world.by_hand, made=4, paid=3)
        _refund(row, 5000, days_ago=1)
        page = Page(client, row)
        assert page.amount("kept").endswith("−$35.00")
        assert page.amount("keeps") == "Past Lives keeps −$28.20"
        assert page.payouts[0].startswith("$35.00 By hand")
        assert "$70.00 was paid" in page.payouts[0]
        assert "Dec 17 $70.00 to Casey Montgomery-Lundqvist was marked paid by hand" in page.log

    def it_covers_a_full_refund_of_a_share_paid_by_hand(client: Client, world: World):
        row = world.rows["owed"]
        _pay_by_hand(row, world.by_hand, made=4, paid=3)
        _refund(row, 10000)
        page = Page(client, row)
        assert page.amount("kept").endswith("−$70.00")
        assert page.amount("keeps") == "Past Lives keeps −$73.20"

    def it_counts_only_what_a_refund_did_not_take_back(client: Client, world: World):
        assert "kept" not in [amount.key for amount in Page(client, world.rows["taken_back"]).page.amounts]
        ShareReversal.objects.all().delete()
        Payout.objects.filter(registration=world.rows["taken_back"]).update(reversed_cents=1000)
        page = Page(client, world.rows["taken_back"])
        assert page.amount("kept") == "Kept by Alexandria Reyes after the refund, covered by Past Lives −$11.00"
        assert page.amount("keeps") == "Past Lives keeps $17.74"

    def it_covers_a_split_changed_after_the_share_was_sent(client: Client, world: World):
        row = world.rows["kept"]
        PaymentRefund.objects.filter(registration=row).delete()
        TransactionAdjustment.objects.create(
            source_kind="class", source_pk=row.pk, override_percents={"instructor": "50", "guild": "10", "pl": "40"}
        )
        page = Page(client, row)
        assert page.amount("kept") == "Kept by Alexandria Reyes, covered by Past Lives −$20.00"
        assert page.amount("keeps") == "Past Lives keeps $16.80"

    def it_covers_a_share_sent_before_the_payment_was_left_out(client: Client, world: World):
        row = world.rows["marked"]
        TransactionAdjustment.objects.create(source_kind="class", source_pk=row.pk, is_omitted=True)
        page = Page(client, row)
        assert page.amount("kept").endswith("−$70.00")
        assert page.amount("keeps") == "Past Lives keeps $26.80"

    def it_covers_a_piece_refunded_after_its_artist_was_paid(client: Client, world: World):
        sale = world.rows["piece_refunded"]
        Payout.objects.create(
            sale=sale,
            payee=world.artist,
            amount_cents=2151,
            due_at=NOW,
            status=Payout.Status.SENT,
            sent_at=NOW - timedelta(days=1),
        )
        page = Page(client, sale)
        assert page.amount("kept") == "Kept by Mika Thornbury after the refund, covered by Past Lives −$21.51"
        assert page.amount("keeps") == "Past Lives keeps −$22.91"  # and no percent, which it is not

    def it_says_a_piece_s_percent_only_when_that_is_what_past_lives_keeps(client: Client, world: World):
        assert page_says(client, world.rows["piece"], "Past Lives keeps $5.09")  # it covers $0.29 of the fee
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=world.rows["piece"].stripe_payment_intent_id).update(
            fee_cents=111, net_cents=2689
        )
        assert page_says(client, world.rows["piece"], "Past Lives keeps 20% of what is left after the card fee $5.38")

    def it_counts_a_share_paid_to_an_orientor_since_corrected_once(client: Client, world: World):
        booking = world.rows["orientation"]
        Payout.objects.create(
            orientation_booking=booking,
            payee=world.by_hand,
            amount_cents=5250,
            due_at=NOW,
            status=Payout.Status.SENT,
            sent_at=NOW,
        )
        assert "kept" not in [amount.key for amount in Page(client, booking).page.amounts]

    def it_changes_no_total_of_the_month(world: World):
        result = build_reconciliation(window=world.window, now=NOW)
        assert all(line.paid_out == {} for line in [*result.lines, *result.due_earlier_lines])


def _owed_row(row: Any, member: Member, cents: int, *, days_ago: float = 4) -> Payout:
    """A share's row as the send job made it when it fell due, before anything changed it."""
    payout = Payout.objects.create(
        registration=row,
        payee=member,
        amount_cents=cents,
        due_at=NOW - timedelta(days=days_ago),
        status=Payout.Status.OWED_MANUALLY,
        owed_reason=Payout.OwedReason.NOT_CONNECTED,
    )
    Payout.objects.filter(pk=payout.pk).update(created_at=NOW - timedelta(days=days_ago))
    return payout


def _split(row: Any, instructor: int, *, at: datetime = NOW) -> None:
    """Adjust Split, saved at ``at``."""
    TransactionAdjustment.objects.update_or_create(
        source_kind="class",
        source_pk=row.pk,
        defaults={"override_percents": {"instructor": str(instructor), "guild": "10", "pl": str(90 - instructor)}},
    )
    TransactionAdjustment.objects.filter(source_pk=row.pk).update(created_at=at, updated_at=at)


def _mark(row: Any, member: Member, *, days_ago: float = 0, kind: str = "class", **fields: Any) -> Payout:
    mark_paid_by_hand([(kind, row.pk, member.pk)], by=None, now=NOW - timedelta(days=days_ago), **fields)
    return Payout.objects.get(payee=member, **{"registration" if kind == "class" else "tour_credit": row})


def describe_what_was_handed_over():
    """A mark keeps what Owed now asked at that moment; the page reads it and works nothing out."""

    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def _keys(page: Page) -> list[str]:
        return [amount.key for amount in page.page.amounts]

    def it_keeps_what_a_changed_split_asked(client: Client, world: World):
        row = world.rows["owed"]
        _owed_row(row, world.by_hand, 7000)
        _split(row, 50)
        assert _mark(row, world.by_hand).amount_cents == 5000
        page = Page(client, row)
        assert "Dec 20 $50.00 to Casey Montgomery-Lundqvist was marked paid by hand" in page.log
        assert "kept" not in _keys(page)
        assert "0 was paid" not in page.payouts[0]

    def it_keeps_it_through_a_refund_before_and_a_new_split_after(client: Client, world: World):
        row = world.rows["owed"]
        _owed_row(row, world.by_hand, 7000)
        PaymentRefundFactory(
            registration=row, amount_cents=2500, status="succeeded", settled_at=NOW - timedelta(days=2)
        )
        assert _mark(row, world.by_hand, days_ago=1).amount_cents == 5250
        _split(row, 50)
        page = Page(client, row)
        assert "Dec 19 $52.50 to Casey Montgomery-Lundqvist was marked paid by hand" in page.log
        assert "$52.50 was paid" in page.payouts[0]
        assert page.amount("kept").endswith("−$15.00")  # half of $75.00 is $37.50 now

    def it_keeps_each_of_two_instructors_own(client: Client, world: World):
        row = world.rows["split"]
        _owed_row(row, world.by_hand, 8400)
        _owed_row(row, world.automatic, 8400)
        _split(row, 50)
        assert _mark(row, world.by_hand).amount_cents == 6000
        assert Payout.objects.get(registration=row, payee=world.automatic).amount_cents == 8400  # not marked
        assert _mark(row, world.automatic).amount_cents == 6000
        assert "kept" not in _keys(Page(client, row))

    @pytest.mark.parametrize("paid_as", ["cash", "credit"])
    def it_keeps_a_tour_credit_s_fixed_amount(client: Client, world: World, paid_as: str):
        credit = world.rows["own_credit"]
        assert _mark(credit, world.guide, kind="tour_credit", paid_as=paid_as).amount_cents == 5000
        how = "by hand" if paid_as == "cash" else "by credit"
        assert f"Dec 20 $50.00 to Robin Vale was marked paid {how}" in Page(client, credit).log

    def it_asks_again_after_an_undo(client: Client, world: World):
        row = world.rows["owed"]
        _owed_row(row, world.by_hand, 7000)
        _split(row, 50)
        _mark(row, world.by_hand)
        undo_paid_by_hand("class", row.pk, world.by_hand.pk)
        _split(row, 60)
        page = Page(client, row)
        assert page.payouts[0].startswith("$60.00")
        assert not any("was marked" in line for line in page.log)
        assert _mark(row, world.by_hand).amount_cents == 6000
        assert "kept" not in _keys(Page(client, row))

    def it_can_still_send_a_credit_through_stripe_after_an_undo(world: World):
        credit = world.rows["own_credit"]
        PayoutAccount.objects.create(
            member=world.guide, stripe_account_id="acct_g", livemode=False, status="active", active_since=NOW
        )
        _mark(credit, world.guide, kind="tour_credit")
        undo_paid_by_hand("tour_credit", credit.pk, world.guide.pk)
        send_credits_through_stripe([credit.pk], payee_pk=world.guide.pk, by=None, now=NOW)
        payout = Payout.objects.get(tour_credit=credit)
        assert (payout.status, payout.amount_cents) == (Payout.Status.PENDING, 5000)

    @pytest.mark.parametrize("snapshot_first", [True, False])
    def it_keeps_it_whichever_side_of_a_snapshot_it_is_paid(client: Client, world: World, snapshot_first: bool):
        row, days = world.rows["owed"], (NOW - timedelta(days=15), NOW - timedelta(days=1))
        _owed_row(row, world.by_hand, 7000)
        _split(row, 50, at=NOW - timedelta(days=3))
        period = {"period_start": days[0].date(), "period_end": days[1].date(), "title": "", "actor": None}
        if snapshot_first:
            ReconciliationSnapshot.take(**period)
        assert _mark(row, world.by_hand).amount_cents == 5000
        if not snapshot_first:
            ReconciliationSnapshot.take(**period)
        assert Payout.objects.get(registration=row).amount_cents == 5000
        assert "Dec 20 $50.00 to Casey Montgomery-Lundqvist was marked paid by hand" in Page(client, row).log

    def it_moves_no_total_of_any_month(world: World):
        """Reconciliation, its CSV and a snapshot read the same after a mark whether or not its row keeps the amount."""
        row = world.rows["owed"]
        payout = _owed_row(row, world.by_hand, 7000)
        _split(row, 50)

        def reads() -> tuple[Any, ...]:
            result = build_reconciliation(window=world.window, now=NOW)
            totals = (
                result.grand_total_cents,
                result.pl_total_cents,
                result.producers_total_cents,
                result.owed_now_total_cents + result.paid_by_hand_total_cents,
            )
            return totals, reconciliation_csv_text(result), result.to_snapshot_dict()

        before = reads()
        _mark(row, world.by_hand)
        after = reads()
        assert after[0] == before[0]  # the share moved from Owed now to Paid by hand, and nothing else did
        Payout.objects.filter(pk=payout.pk).update(amount_cents=7000)  # as a mark left it before
        assert reads() == after


def describe_a_share_sent_in_parts():
    """$60 by card and $40 by gift credit: a $70 share is a $42 card part and a $28 credit part."""

    @pytest.fixture
    def failed(client: Client, world: World, holder: User) -> Payout:
        client.force_login(holder)
        payout = Payout.objects.create(
            registration=world.rows["credit"],
            payee=world.automatic,
            amount_cents=7000,
            due_at=NOW - timedelta(days=1),
            status=Payout.Status.FAILED,
            attempted_at=NOW - timedelta(hours=12),
            failure_reason="No room.",
        )
        Payout.objects.filter(pk=payout.pk).update(created_at=NOW - timedelta(days=1))
        Credit.objects.filter(registration=world.rows["credit"]).update(created_at=NOW - timedelta(days=4))
        return payout

    def _refund(world: World) -> None:
        row = world.rows["credit"]
        PaymentRefundFactory(
            registration=row, amount_cents=10000, credit_cents=4000, status="succeeded", settled_at=NOW
        )
        Credit.objects.create(
            unit="dollars",
            amount=4000,
            kind="restored",
            member=row.member,
            certificate=world.rows["certificate"],
            registration=row,
        )

    def it_counts_the_credit_part_that_landed(client: Client, world: World, failed: Payout):
        failed.credit_transfers.create(
            certificate=world.rows["certificate"], amount_cents=2800, stripe_transfer_id="tr_part"
        )
        page = Page(client, world.rows["credit"])
        assert "$28.00 of it was sent" in page.payouts[0]
        assert "kept" not in [amount.key for amount in page.page.amounts]
        _refund(world)
        page = Page(client, world.rows["credit"])
        assert page.amount("kept") == "Kept by Alexandria Reyes after the refund, covered by Past Lives −$28.00"
        assert page.amount("keeps") == "Past Lives keeps −$31.20"

    def it_gives_no_figure_for_a_card_part_whose_amount_is_not_on_record(client: Client, world: World, failed: Payout):
        Payout.objects.filter(pk=failed.pk).update(stripe_transfer_id="tr_card")
        _refund(world)
        page = Page(client, world.rows["credit"])
        assert "Part of it was sent" in page.payouts[0]
        assert "https://dashboard.stripe.com/connect/transfers/tr_card" in page.html
        assert "kept" not in [amount.key for amount in page.page.amounts]


def describe_what_the_status_lets_it_say():
    """No event claims something took place for a booking that was cancelled, declined, missed or never confirmed."""

    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def _day(log: list[str]) -> list[str]:
        return [line for line in log if re.search(r"class|signup|orientation|reservation", line, re.I)]

    @pytest.mark.parametrize(
        ("status", "says", "after"),
        [
            ("confirmed", ["Dec 15 The orientation was booked for this day"], "the orientation"),
            (
                "requested",
                ["Dec 15 The orientation was asked for this day, and nobody confirmed it"],
                "the day it was set for",
            ),
            (
                "no_show",
                ["Dec 15 The orientation was booked for this day, and the member did not come"],
                "the day it was set for",
            ),
            ("declined", ["Dec 13 The orientation was declined"], "the day it was set for"),
            ("cancelled", ["Dec 14 The orientation was cancelled"], "the day it was set for"),
        ],
    )
    def it_speaks_of_an_orientation(client: Client, world: World, status: str, says: list[str], after: str):
        booking = world.rows["orientation"]
        type(booking).objects.filter(pk=booking.pk).update(
            status=status, declined_at=NOW - timedelta(days=7), cancelled_at=NOW - timedelta(days=6)
        )
        log = Page(client, booking).log
        due = f"Dec 17 The share fell due, 2 days after {after}"
        assert due in log
        assert [line for line in _day(log) if line != due] == says
        assert not any("was held" in line for line in log)

    @pytest.mark.parametrize(
        ("status", "says"),
        [
            ("confirmed", "Dec 23 The orientation is booked for this day"),
            ("requested", "Dec 23 The orientation is asked for this day, and nobody has confirmed it"),
        ],
    )
    def it_speaks_of_an_orientation_to_come(client: Client, world: World, status: str, says: str):
        booking = world.rows["orientation"]
        type(booking).objects.filter(pk=booking.pk).update(status=status)
        type(booking.slot).objects.filter(pk=booking.slot_id).update(starts_at=NOW + timedelta(days=3))
        assert says in Page(client, booking).log

    def it_says_a_cancel_has_no_date_when_none_was_stored(client: Client, world: World):
        booking = world.rows["orientation"]
        type(booking).objects.filter(pk=booking.pk).update(status="cancelled")
        assert "No date The orientation was cancelled" in Page(client, booking).log

    @pytest.mark.parametrize(
        ("fields", "says", "due", "next_"),
        [
            ({"status": "confirmed"}, ["Dec 16 The reservation started"], "the reservation", "Pay it by hand"),
            (
                {"status": "pending_approval"},
                ["Dec 16 The reservation was asked for this day, and nobody approved it"],
                "",
                "The share waits until the reservation is approved",
            ),
            (
                {"status": "declined"},
                ["Dec 14 The reservation was declined"],
                "the day it was set for",
                "Pay it by hand",
            ),
            (
                {"status": "cancelled"},
                ["Dec 14 The reservation was cancelled"],
                "the day it was set for",
                "Pay it by hand",
            ),
            (
                {"status": "cancelled", "payment_kept": True},
                ["Dec 14 The reservation was cancelled, and its payment was kept", "Dec 16 The reservation started"],
                "the reservation",
                "Pay it by hand",
            ),
        ],
    )
    def it_speaks_of_a_reservation(
        client: Client, world: World, fields: dict[str, Any], says: list[str], due: str, next_: str
    ):
        row = world.rows["reservation"]
        type(row).objects.filter(pk=row.pk).update(cancelled_at=NOW - timedelta(days=6), **fields)
        page = Page(client, row)
        events = [line for line in page.log if "fell due" not in line and not line.startswith("Next")]
        assert _day(events) == says
        fell = [line for line in page.log if "fell due" in line]
        assert fell == ([f"Dec 18 The share fell due, 2 days after {due}"] if due else [])
        assert [line for line in page.log if line.startswith(f"Next {next_}")]

    @pytest.mark.parametrize("status", ["declined", "cancelled", "pending_approval"])
    def it_never_says_stripe_will_send_a_share_the_job_will_not(client: Client, world: World, status: str):
        row = world.rows["reservation"]
        manager = row.equipment.payee
        PayoutAccount.objects.create(
            member=manager,
            stripe_account_id="acct_m",
            livemode=False,
            status="active",
            active_since=NOW - timedelta(60),
        )
        assert "Next Stripe sends it within 15 minutes" in Page(client, row).log
        type(row).objects.filter(pk=row.pk).update(status=status)
        page = Page(client, row)
        assert not any("Stripe sends it" in line or "fell due" in line for line in page.log)
        assert ("Waiting for approval" if status == "pending_approval" else "Nothing due") in page.payouts[0]

    @pytest.mark.parametrize(
        ("status", "says"),
        [
            ("confirmed", "Next The portal tries Stripe again every day. Do not pay it by hand"),
            ("declined", "Next Stripe sends nothing more for a reservation that did not go ahead"),
            ("cancelled", "Next Stripe sends nothing more for a reservation that did not go ahead"),
        ],
    )
    def it_says_what_becomes_of_a_transfer_that_failed(client: Client, world: World, status: str, says: str):
        row = world.rows["reservation"]
        type(row).objects.filter(pk=row.pk).update(status=status)
        Payout.objects.create(
            reservation=row, payee=row.equipment.payee, amount_cents=2100, due_at=NOW, status=Payout.Status.FAILED
        )
        assert [line for line in Page(client, row).log if line.startswith("Next")] == [says]

    @pytest.mark.parametrize(
        ("offering", "signup", "says", "after"),
        [
            ("published", "confirmed", ["Dec 14 The class met"], "the class"),
            ("archived", "confirmed", ["Dec 14 The class met"], "the class"),
            ("draft", "confirmed", [], "the day the class was set for"),
            ("cancelled", "confirmed", ["Dec 13 The class was cancelled"], "the day the class was set for"),
            ("published", "cancelled", ["Dec 12 The signup was cancelled"], "the day the class was set for"),
            ("published", "refunded", ["Dec 12 The signup was cancelled"], "the day the class was set for"),
            ("published", "pending", [], "the day the class was set for"),
            ("published", "waitlisted", [], "the day the class was set for"),
        ],
    )
    def it_speaks_of_a_class(client: Client, world: World, offering: str, signup: str, says: list[str], after: str):
        row = world.rows["owed"]
        type(row).objects.filter(pk=row.pk).update(status=signup, cancelled_at=NOW - timedelta(days=8))
        type(row.class_offering).objects.filter(pk=row.class_offering_id).update(
            status=offering, cancelled_at=NOW - timedelta(days=7)
        )
        log = Page(client, row).log
        due = f"Dec 16 The share fell due, 2 days after {after}"
        assert due in log
        assert [line for line in _day(log) if line != due] == says

    def it_says_nothing_of_a_refunded_signup_with_no_cancel_on_record(client: Client, world: World):
        row = world.rows["refunded"]
        type(row).objects.filter(pk=row.pk).update(status="refunded")
        assert _day(Page(client, row).log) == []

    def it_says_a_class_of_several_days_started(client: Client, world: World):
        row = world.rows["owed"]
        row.class_offering.sessions.create(starts_at=NOW, ends_at=NOW + timedelta(hours=1))
        assert "Dec 14 The class started" in Page(client, row).log

    def it_says_nothing_is_due_or_next_for_a_share_with_nothing_in_it(client: Client, world: World):
        row = world.rows["owed"]
        PaymentRefundFactory(registration=row, amount_cents=10000, status="succeeded", settled_at=NOW)
        page = Page(client, row)
        assert "Nothing due" in page.payouts[0]
        assert not any("due" in line or line.startswith("Next") for line in page.log)


def describe_a_gift_certificate_s_balance():
    @pytest.fixture
    def certificate(client: Client, world: World, holder: User) -> GiftCertificate:
        client.force_login(holder)
        found = world.rows["certificate"]
        Credit.objects.filter(certificate=found).delete()
        found.credits.create(unit="dollars", amount=5000, kind=Credit.Kind.BOUGHT)
        return found

    def it_is_nothing_once_the_certificate_is_frozen(client: Client, certificate: GiftCertificate, world: World):
        assert Page(client, certificate).amount("unspent") == "Still to spend $50.00"
        certificate.freeze(None)
        certificate.credits.create(
            unit="dollars",
            amount=4000,
            kind=Credit.Kind.RESTORED,
            member=world.guide,
            registration=world.rows["credit"],
        )
        assert Page(client, certificate).amount("unspent") == "Still to spend $0.00"

    def it_is_less_what_a_partial_refund_could_not_freeze(client: Client, certificate: GiftCertificate, world: World):
        """Spent in full, refunded $30 in Stripe with nothing left to freeze, then given back $40: $10 may be spent."""
        spent = {"unit": "dollars", "registration": world.rows["credit"]}
        certificate.credits.create(amount=-5000, kind=Credit.Kind.SPENT, **spent)
        certificate.freeze(3000)
        certificate.credits.create(amount=4000, kind=Credit.Kind.RESTORED, **spent)
        certificate.refresh_from_db()
        assert Page(client, certificate).amount("unspent") == "Still to spend $10.00"
        assert Credit.objects.code_balance(certificate) == 1000


def describe_the_smaller_words():
    @pytest.fixture(autouse=True)
    def _signed_in(client: Client, holder: User) -> None:
        client.force_login(holder)

    def it_says_stripe_did_not_take_a_payment_made_elsewhere(client: Client, world: World):
        row = world.rows["cash"]
        type(row).objects.filter(pk=row.pk).update(source=RegistrationSource.EVENTBRITE, hand_paid_cents=0)
        said = "Stripe did not take this payment, so there is no Stripe fee"
        assert said in Page(client, row).amount("fee")
        old = world.rows["old_site"]
        type(old).objects.filter(pk=old.pk).update(stripe_payment_id="")
        assert said in Page(client, old).amount("fee")

    @pytest.mark.parametrize("key", ["omitted", "old_site"])
    def it_never_says_a_fee_came_out_of_a_part_that_is_not_split(client: Client, world: World, key: str):
        assert "out of its" not in Page(client, world.rows[key]).text

    def it_says_which_charge_each_bank_line_is_of(client: Client, world: World):
        row = world.rows["balance"]
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=row.balance_payment_id).update(
            stripe_payout_id="po_two", available_on=NOW - timedelta(days=2)
        )
        page = Page(client, row)
        assert "from the first payment after Stripe's fee" in page.record("bank")
        assert "$67.67 from the balance in po_two" in page.record("bank")
        assert "Dec 18 Stripe had $67.67 from the balance ready for Past Lives' bank" in page.log

    def it_says_credit_was_all_given_back(client: Client, world: World):
        row, certificate = world.rows["credit"], world.rows["certificate"]
        Credit.objects.create(
            unit="dollars", amount=4000, kind="restored", member=row.member, certificate=certificate, registration=row
        )
        assert Page(client, row).record("credit") == f"Credit used All given back to gift certificate #{certificate.pk}"
        Credit.objects.filter(registration=row).update(certificate=None)
        assert Page(client, row).record("credit") == "Credit used All given back"

    def it_blames_the_payee_only_when_it_was_their_setup(client: Client, world: World):
        row = world.rows["given_up"]
        Payout.objects.filter(registration=row).update(owed_reason=Payout.OwedReason.NOT_CONNECTED)
        assert "Automatic payouts were off when this fell due" in Page(client, row).payouts[0]
        assert "They had not set up payouts when this was paid for" in Page(client, world.rows["marked"]).payouts[0]

    def it_says_an_adjusted_split_could_not_be_used(client: Client, world: World):
        TransactionAdjustment.objects.filter(source_pk=world.rows["adjusted"].pk).update(
            override_percents={"instructor": "90", "guild": "90", "pl": "90"}
        )
        note = Page(client, world.rows["adjusted"]).record("note")
        assert note == "Note The adjusted split on file does not add up, so the standard one is used"


def describe_the_actions():
    def it_offers_what_the_rows_offer_and_nothing_that_will_not_work(client: Client, world: World, holder: User):
        client.force_login(holder)

        def items(key: str) -> list[str]:
            html_ = Page(client, world.rows[key]).html.split("<script>", 1)[0]
            return [_words(item) for item in re.findall(r'role="menuitem"[^>]*>(.*?)</(?:a|button)>', html_, re.S)]

        assert items("owed") == ["Paid by Hand", "Adjust Split", "Refund"]
        assert items("split") == ["Casey Montgomery-Lundqvist Paid by Hand", "Adjust Split", "Refund"]
        assert items("marked") == ["Undo Paid by Hand", "Adjust Split", "Refund"]
        assert items("refunded") == ["Adjust Split"]
        assert items("omitted") == ["Undo Omit", "Refund"]
        assert items("old_site") == ["Refund"]
        assert items("own_credit") == ["Paid by Hand", "Paid by Credit"]
        assert items("credited") == ["Undo Paid by Credit"]
        assert items("tab") == ["Omit", "Open Tab", "Open in Stripe"]
        assert items("failed_tab") == ["Open Tab"]
        assert items("certificate") == ["Resend Email", "Refund in Stripe"]
        assert items("late_fee") == ["Refund"]
        assert items("piece_refunded") == items("own_account") == []
        assert "Actions ▾" not in Page(client, world.rows["piece_refunded"]).text

    def it_retries_a_refund_that_failed(client: Client, world: World, holder: User):
        client.force_login(holder)
        PaymentRefundFactory(registration=world.rows["owed"], amount_cents=1000, status="failed")
        page = Page(client, world.rows["owed"])
        assert "Retry Refund" in page.text
        assert "Refund failed" in page.text

    def it_refreshes_in_place_after_a_share_is_marked_paid(client: Client, world: World, holder: User):
        client.force_login(holder)
        row = world.rows["owed"]
        response = client.post(
            reverse("billing_reconciliation_mark_paid", args=["class", row.pk]),
            {"payee": world.by_hand.pk, "cents": 7000},
        )
        assert "reconciliation-changed" in response["HX-Trigger"]
        page = Page(client, row)
        assert f'hx-get="{_url(row, "billing_transaction_pane")}"' in page.html
        assert "refund-done from:body, reconciliation-changed from:body" in page.html
        pane = Page(client, row, "billing_transaction_pane")
        assert "<html" not in pane.raw
        assert "Paid by hand Dec 20" in pane.text
        assert "Undo Paid by Hand" in pane.text

    def it_offers_the_tab_window_only_where_a_tab_can_open(client: Client, world: World, holder: User):
        client.force_login(holder)
        assert 'id="tab-detail-modal"' in Page(client, world.rows["tab"]).raw
        assert 'id="tab-detail-modal"' not in Page(client, world.rows["owed"]).raw


def describe_the_way_in_and_back():
    @pytest.mark.parametrize("tab", ["transactions", "payments"])
    def it_opens_from_every_item_name_and_first_in_every_menu(
        client: Client, world: World, holder: User, tab: str, monkeypatch: Any
    ):
        monkeypatch.setattr("billing.dashboard.PER_PAGE", 200)
        client.force_login(holder)
        content = client.get("/billing/admin/dashboard/", {"tab": tab, **world.params}).content.decode()
        rows = re.findall(r'<tr[^>]*data-(?:transaction|payment)="([\w]+):(\d+)"[^>]*>(.*?)</tr>', content, re.S)
        assert len(rows) > 20
        for kind, pk, row in rows:
            url = reverse("billing_transaction", args=[kind, pk])
            assert re.search(rf'<a href="{url}" class="pl-tx-item', row), (kind, pk)
            first = re.search(r'role="menu".*?<(?:a|button)([^>]*)>(.*?)</', row, re.S)
            assert first is not None
            assert "data-view-details" in first[1]
            assert url in first[1]
            assert client.get(url).status_code == 200, (kind, pk)

    def it_goes_up_to_the_tab_and_month_that_list_it(client: Client, world: World, holder: User):
        client.force_login(holder)
        for key, tab, month in (
            ("owed", "transactions", "2026-12"),
            ("earlier", "transactions", "2026-11"),
            ("late_fee", "payments", "2026-12"),
        ):
            response = client.get(_url(world.rows[key]))
            back = re.search(r'<a href="([^"]*)" class="pl-back"', response.content.decode())
            assert back is not None
            assert html.unescape(back[1]) == f"/billing/admin/dashboard/?tab={tab}&month={month}"

    def it_prints_the_same_facts_with_no_buttons(client: Client, world: World, holder: User):
        client.force_login(holder)
        for key in ("taken_back", "tab", "late_fee", "own_credit"):
            page, sheet = Page(client, world.rows[key]), Page(client, world.rows[key], "billing_transaction_print")
            assert "data-transaction-print-page" in sheet.raw
            assert "<button" not in sheet.raw
            assert "<a " not in sheet.raw
            assert "window.print()" in sheet.raw
            assert sheet.amounts == page.amounts
            assert sheet.log == page.log
            assert sheet.records == page.records
            for person in page.page.people:
                assert person.badge.label in sheet.text


def _entry(world: World, item: str) -> TabEntry:
    return TabEntry.objects.get(tab_charge=world.rows["tab"], description=item)


def describe_someone_who_sees_only_their_own():
    #: What a scoped viewer must never read on any of the three responses.
    treasurer = ("pi_ledger", "tr_ledger", "po_ledger", "re_ledger", "dashboard.stripe.com", "keeper@example.com")

    def it_shows_a_lead_what_was_paid_and_their_guild_s_share_alone(client: Client, world: World):
        _lead(client, world)
        for key, share in (
            ("owed", "$10.00"),
            ("taken_back", "$18.00"),
            ("kept", "$5.00"),
            ("given_up", "$10.00"),
            ("failing", "$10.00"),
            ("adjusted", "$30.00"),
            ("balance", "$12.00"),
            ("seat_one", "$10.00"),
            ("credit", "$10.00"),
        ):
            row = world.rows[key]
            page = Page(client, row)
            assert [a.key for a in page.page.amounts][-2:] == ["share", "yours"], key
            assert page.amount("yours").endswith(share), key
            assert page.payouts == [], key
            whole = _everything(client, row)
            for secret in (
                *treasurer,
                world.by_hand.finance_name,
                world.automatic.finance_name,
                "Past Lives keeps",
                "Actions for",
                "Stripe said",
                "Reason:",
                "Agreed with the instructor",
                "gift certificate #",
            ):
                assert secret not in whole, (key, secret)

    def it_hides_every_other_share_s_amount_from_a_lead(client: Client, world: World):
        _lead(client, world)
        whole = _everything(client, world.rows["taken_back"])
        for amount in ("$84.00", "$63.00", "$36.00", "$21.00", "$7.26", "$28.74", "$232.74"):
            assert amount not in whole
        assert "$240.00" in whole
        assert "−$60.00" in whole

    def it_shows_an_instructor_their_own_share_and_payout_and_not_the_other_s(client: Client, world: World):
        _login(client, world.automatic)
        page = Page(client, world.rows["taken_back"])
        assert page.amount("yours") == "Your share $63.00"
        assert len(page.payouts) == 1
        assert "$84.00 was sent" in page.payouts[0]
        assert "Dec 17 $21.00 was taken back from Alexandria Reyes" in page.log
        whole = _everything(client, world.rows["taken_back"])
        for secret in (*treasurer, world.by_hand.finance_name, "Paid by hand", "$18.00", "$36.00", "$7.26"):
            assert secret not in whole, secret

    def it_gives_a_co_instructor_nothing_to_work_out_the_others_from(client: Client, world: World):
        _login(client, world.automatic)
        for key in ("taken_back", "split"):
            page = Page(client, world.rows[key])
            assert "Alexandria Reyes, instructor Your part of the instructors' share" in page.amount("share")
            whole = page.html + Page(client, world.rows[key], "billing_transaction_print").html
            for told in ("%", "even part", "both", "The shares", world.by_hand.finance_name):
                assert told not in _words(whole), (key, told)

    def it_never_tells_a_scoped_viewer_what_past_lives_covered(client: Client, world: World):
        for viewer in (world.automatic, _lead(client, world)):
            _login(client, viewer)
            assert "covered by" not in _everything(client, world.rows["kept"])

    def it_tells_a_payee_their_share_is_on_its_way_and_not_why_it_failed(client: Client, world: World):
        _login(client, world.automatic)
        for key in ("failing", "unconfirmed"):
            whole = _everything(client, world.rows[key])
            assert "On its way through Stripe" in whole, key
            for secret in ("Insufficient funds", "retrying", "unreachable", "refused", "by hand"):
                assert secret not in whole, (key, secret)

    def it_tells_an_instructor_who_is_paid_none_of_it_so(client: Client, world: World):
        world.rows["marked"].class_offering.set_instructors([world.by_hand, world.automatic])
        _login(client, world.automatic)
        assert Page(client, world.rows["marked"]).amount("yours") == "Your share None of this payment is yours $0.00"

    def it_shows_a_lead_their_guild_s_purchase_and_never_the_tab_charge(client: Client, world: World):
        _lead(client, world)
        assert client.get(_url(world.rows["tab"])).status_code == 404
        entry = _entry(world, "Welding Rod Bundle")
        page = Page(client, entry)
        assert page.amounts == [
            "Priya Raman paid on their tab $20.00",
            f"{world.metal.name} 100% of $20.00 $20.00",
            "Your share $20.00",
        ]
        whole = _everything(client, entry)
        for secret in (*treasurer, "$80.00", "Walnut Offcuts", "Shop Apron", "Grinding Disc"):
            assert secret not in whole, secret
        assert client.get(_url(_entry(world, "Walnut Offcuts"))).status_code == 404
        assert world.wood.name not in page.text
        failed = Page(client, world.rows["failed_purchase"])
        assert failed.amounts[-1] == "Collected The card did not go through $0.00"

    def it_opens_every_row_of_a_scoped_viewer_s_tabs(client: Client, world: World, monkeypatch: Any):
        monkeypatch.setattr("billing.dashboard.PER_PAGE", 200)
        for who in (_lead(client, world), world.by_hand, world.guide):
            _login(client, who)
            for tab in ("transactions", "payments"):
                response = client.get("/billing/admin/dashboard/", {"tab": tab, **world.params})
                if response.status_code == 403:
                    assert (who, tab) == (world.guide, "payments")
                    continue
                urls = re.findall(r'<a href="([^"]+)" class="pl-tx-item', response.content.decode())
                assert urls, (who, tab)
                for url in urls:
                    assert client.get(url).status_code == 200, (who, url)

    def it_keeps_who_is_paid_a_cubby_s_share_and_how_from_a_lead(client: Client, world: World):
        world.wood.guild_lead = MemberFactory(full_legal_name="Nell Birch", preferred_name="")
        world.wood.save(update_fields=["guild_lead"])
        _login(client, world.wood.guild_lead)
        page = Page(client, world.rows["cubby"])
        assert f"{world.wood.name} 85% of $20.00 $17.00" in page.amounts
        assert "Jordan Pike" not in _everything(client, world.rows["cubby"])
        assert page.payouts == []

    def it_says_there_is_no_share_of_a_late_fee_or_of_a_guild_s_own_rent(client: Client, world: World):
        _lead(client, world)
        booking = world.rows["orientation"]
        fee = LateCancellationFeeFactory(
            orientation_booking=booking, status="paid", paid_at=NOW, stripe_payment_id="pi_ledger_late"
        )
        page = Page(client, fee)
        assert "A late fee is not split, so there is no share of it. Past Lives keeps it." in page.text
        assert [amount.key for amount in page.page.amounts] == ["paid"]
        assert "pi_ledger_late" not in _everything(client, fee)
        assert "Past Lives holds none of it" in Page(client, world.rows["own_account"]).text

    def it_says_a_payment_left_out_or_from_the_old_site_has_no_share(client: Client, world: World):
        _lead(client, world)
        assert page_says(client, world.rows["omitted"], "It is left out of Reports, so no share is worked out")
        assert page_says(client, world.rows["old_site"], "The old class site took it, so no share is worked out")

    def it_opens_a_guide_their_own_credit_and_no_one_else_s(client: Client, world: World):
        _login(client, world.guide)
        page = Page(client, world.rows["own_credit"])
        assert page.amounts[0] == "Robin Vale, tour credit A fixed $50.00 for each new member $50.00"
        assert "Next An admin chooses how it is paid" in page.log
        assert page.record("member") == "New member Nico D."
        whole = _everything(client, world.rows["own_credit"])
        assert "Nico Dale" not in whole  # the row names a new member by first name and initial
        assert "Actions for" not in whole
        assert client.get(_url(world.rows["folded_credit"])).status_code == 404
        assert client.get(_url(world.rows["owed"])).status_code == 404
        credited = Page(client, world.rows["credited"])
        assert "no money left Past Lives" in credited.text
        assert "keeper@example.com" not in credited.raw.split("data-transaction-page", 1)[1]


def page_says(client: Client, row: Any, words: str) -> bool:
    return words in Page(client, row).text


def describe_an_admin_without_financials():
    def it_shows_the_row_and_no_amount_anywhere(client: Client, world: World):
        _admin(client)
        for key, row in world.rows.items():
            kind = _kind(row)
            if kind in ("tour_credit", PURCHASE):
                assert client.get(_url(row)).status_code == 404, key
                continue
            page = Page(client, row)
            assert page.amounts == [], key
            assert page.payouts == [], key
            assert "Amounts are hidden. They need the Financials permission." in page.text
            for name in _ADDRESSES:
                found = Page(client, row, name)
                assert not re.search(r"\$\s*\d|\d+(?:\.\d+)?%", found.text), (key, name)
                assert not re.search(r"--pl-grow", found.html), (key, name)

    def it_names_nobody_paid_and_no_stripe_record_the_row_does_not(client: Client, world: World):
        _admin(client)
        for key in ("taken_back", "failing", "orientation", "reservation", "cubby", "piece", "seat_one"):
            whole = _everything(client, world.rows[key])
            secrets = ("pi_ledger", "tr_ledger", "po_ledger", "re_ledger", "pi_rent", "dashboard.stripe.com")
            people = (world.by_hand, world.automatic, world.orientor, world.artist)
            for secret in (*secrets, *(person.finance_name for person in people), "Morgan Diaz", "Jordan Pike"):
                assert secret not in whole, (key, secret)
            assert "Actions for" not in whole or "data-payments-refund" in whole, key
        page = Page(client, world.rows["taken_back"])
        assert page.log == ["Dec 11 Rosa Bright paid", "Dec 14 The class met", "Dec 17 A refund was made"]
        assert "data-recon-" not in page.html

    def it_keeps_the_stripe_link_a_tab_row_already_has(client: Client, world: World):
        _admin(client)
        page = Page(client, world.rows["tab"])
        assert f"payments/{world.rows['tab'].stripe_payment_intent_id}" in page.html
        assert page.record("stripe") == "Stripe payment Open in Stripe"
        assert "What Was Bought" not in page.text
        type(world.rows["tab"]).objects.update(stripe_receipt_url="https://pay.stripe.com/receipts/abc")
        assert "pay.stripe.com" not in _everything(client, world.rows["tab"])  # its page prints the amount

    def it_reads_the_same_to_a_billing_administrator(client: Client, world: World):
        member = _login(client, MemberFactory(full_legal_name="Billie Dunn", preferred_name=""))
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
        page = Page(client, world.rows["owed"])
        assert "Amounts are hidden" in page.text
        assert "Ana Marsh" in page.text
        assert client.get(_url(world.rows["own_credit"])).status_code == 404

    def it_shows_the_amounts_of_their_own_guild_s_payments_and_their_share(client: Client, world: World):
        user = _admin(client)
        world.metal.guild_lead = user.member  # type: ignore[attr-defined]
        world.metal.save(update_fields=["guild_lead"])
        page = Page(client, world.rows["owed"])
        assert page.amount("paid") == "Ana Marsh paid by card $100.00"
        assert page.amount("yours") == "Your share $10.00"
        assert "Casey" not in _everything(client, world.rows["owed"])
        assert "Amounts are hidden" in Page(client, world.rows["ahead"]).text  # Woodworkers
        assert "Amounts are hidden" in Page(client, world.rows["tab"]).text  # part of it is
        assert Page(client, _entry(world, "Grinding Disc")).amount("yours") == "Your share $10.00"
        TabEntry.objects.filter(tab_charge=world.rows["tab"]).exclude(splits__guild=world.metal).delete()
        assert Page(client, world.rows["tab"]).amount("yours") == "Your share $30.00"


def describe_an_address_that_opens_nothing():
    @pytest.mark.parametrize("name", _ADDRESSES)
    def it_answers_404_alike_for_a_missing_one_and_one_out_of_scope(client: Client, world: World, name: str):
        _lead(client, world)
        for kind, pk in (
            ("class", 999999),
            ("class", world.rows["ahead"].pk),
            ("orientation", 999999),
            ("piece", world.rows["piece"].pk),
            ("certificate", world.rows["certificate"].pk),
            ("tour_credit", world.rows["own_credit"].pk),
            ("late_fee", world.rows["late_fee"].pk),
            ("purchase", 999999),
            ("nonsense", 1),
        ):
            assert client.get(reverse(name, args=[kind, pk])).status_code == 404, (kind, pk)

    def it_answers_404_to_a_plain_member_and_asks_a_visitor_to_sign_in(client: Client, world: World):
        assert client.get(_url(world.rows["owed"])).status_code == 302
        _login(client, MemberFactory())
        for name in _ADDRESSES:
            for key in ("owed", "tab", "piece", "own_credit", "late_fee"):
                assert client.get(_url(world.rows[key], name)).status_code == 404

    def it_answers_404_for_money_that_never_moved(client: Client, world: World, holder: User):
        client.force_login(holder)
        row = world.rows["owed"]
        type(row).objects.filter(pk=row.pk).update(confirmed_at=None)
        assert client.get(_url(row)).status_code == 404
        fee = LateCancellationFeeFactory(status="unpaid")
        assert client.get(_url(fee)).status_code == 404

    def it_takes_a_holder_from_a_purchase_to_the_charge_that_carried_it(client: Client, world: World, holder: User):
        client.force_login(holder)
        entry = _entry(world, "Grinding Disc")
        assert client.get(_url(entry)).url == _url(world.rows["tab"])  # type: ignore[attr-defined]
        TabEntry.objects.filter(pk=entry.pk).update(tab_charge=None)
        assert client.get(_url(entry)).status_code == 404
        assert client.get(_url(entry, "billing_transaction_print")).status_code == 404


def describe_the_queries():
    def _count(client: Client, row: Any) -> int:
        client.get(_url(row))  # settings and content types cached
        with CaptureQueriesContext(connection) as queries:
            assert client.get(_url(row)).status_code == 200
        return len(queries)

    def it_reads_no_more_for_more_refunds_payees_or_transfers(client: Client, world: World, holder: User):
        client.force_login(holder)
        row = world.rows["taken_back"]
        before = _count(client, row)
        third, fourth = (MemberFactory(full_legal_name=name, preferred_name="") for name in ("Tam Reed", "Una Voss"))
        for member in (third, fourth):
            payout = Payout.objects.create(
                registration=row, payee=member, amount_cents=100, due_at=NOW, status=Payout.Status.SENT, sent_at=NOW
            )
            payout.credit_transfers.create(payment_intent_id="pi_b", amount_cents=1, stripe_transfer_id="tr_b")
            for _ in range(3):
                refund = PaymentRefundFactory(
                    registration=row, amount_cents=100, status="succeeded", initiated_by=holder
                )
                payout.reversals.create(refund=refund, amount_cents=1, stripe_transfer_reversal_id="trr")
        assert _count(client, row) == before

    def it_reads_no_more_for_more_credit_or_more_purchases(client: Client, world: World, holder: User):
        client.force_login(holder)
        certificate, charge = world.rows["certificate"], world.rows["tab"]
        before = _count(client, certificate), _count(client, charge)
        for cents in (-100, -200, -300):
            Credit.objects.create(
                unit=Credit.Unit.DOLLARS,
                amount=cents,
                kind=Credit.Kind.SPENT,
                member=world.guide,
                certificate=certificate,
                registration=world.rows["owed"],
            )
            entry = TabEntryFactory(tab=charge.tab, tab_charge=charge, amount=Decimal("5.00"), description="Gloves")
            TabEntrySplitFactory(
                entry=entry, recipient_type="guild", guild=world.wood, percent=Decimal("100"), amount=Decimal("5.00")
            )
        assert (_count(client, certificate), _count(client, charge)) == before

    def it_reads_no_more_for_a_longer_month(client: Client, world: World, holder: User):
        client.force_login(holder)
        before = _count(client, world.rows["owed"])
        builder = _Builder(NOW, "y")
        for number in range(3):
            builder.signup(f"More {number}", world.metal, [world.by_hand], paid=9, held=6)
        assert _count(client, world.rows["owed"]) == before


def describe_the_focus():
    def it_sends_the_keyboard_back_to_actions_after_the_pane_is_swapped(client: Client, world: World, holder: User):
        client.force_login(holder)
        assert "@htmx:after-swap.self=" in Page(client, world.rows["owed"]).html  # driven in the e2e


def describe_a_fine():
    """A paid $148.00 fine for Woodworkers (#1676): Parker's $40 of parts, Wendy's $70 of labor, the rest shared."""

    @pytest.fixture(autouse=True)
    def _stripe() -> Iterator[FakeStripe]:
        fake = FakeStripe()
        with fake.patched():
            yield fake

    def _names(world: World) -> tuple[str, str]:
        fine = world.rows["fine"]
        return fine.parts_payee.finance_name, fine.labor_payee.finance_name

    def _officer(client: Client, world: World, role: str = "treasurer", **fields: Any) -> Member:
        officer = MemberFactory(full_legal_name="Orla Finch", preferred_name="")
        GuildStaffMembershipFactory(guild=world.wood, member=officer, role=role, **fields)
        return _login(client, officer)

    def _change(world: World, amount: int | None) -> Fine:
        executor = _executor()
        decision = "void" if amount is None else "reduce"
        money = None if amount is None else Decimal(amount)
        return fines.decide(world.rows["fine"], by=executor, decision=decision, note="Shared blame", amount=money)

    def _items(page: Page) -> list[str]:
        head = page.html.split("<script>", 1)[0]
        return [_words(item) for item in re.findall(r'role="menuitem"[^>]*>(.*?)</(?:a|button)>', head, re.S)]

    def it_says_who_gets_labor_parts_and_the_rest(client: Client, world: World, holder: User):
        client.force_login(holder)
        fine = world.rows["fine"]
        page = Page(client, fine)
        parts, labor = _names(world)
        assert page.page.title == fine.item_label
        assert page.page.number == f"Fine #{fine.pk}"
        assert page.amount("paid") == "Quinn Ellery paid by card $148.00"
        shares = [amount for amount in page.page.amounts if amount.key == "share"]
        stored: dict[str, Decimal] = {}
        for split in fine.splits.all():
            name = "Past Lives" if split.recipient_type == "admin" else split.recipient_name
            stored[name] = stored.get(name, Decimal(0)) + split.amount
        assert {share.label: share.value for share in shares} == {k: f"${v:,.2f}" for k, v in stored.items()}
        notes = {share.label: share.note for share in shares}
        assert notes[parts] == "Parts at cost. 27% of $148.00"
        assert notes[labor].startswith("Labor. ")
        assert notes[world.wood.name].startswith("Guild share of parts, Guild share of labor. ")
        assert page.amount("fee").endswith("−$4.59")
        assert "Past Lives pays Stripe's card fee out of its own part." in page.text

    def _connect(member: Member) -> None:
        PayoutAccount.objects.create(
            member=member,
            stripe_account_id=f"acct_{member.pk}",
            livemode=False,
            status=PayoutAccount.Status.ACTIVE,
            active_since=NOW - timedelta(days=60),
        )

    def _send(fine: Fine) -> None:
        """Stripe sends the labor, $70.00, the day it fell due."""
        Payout.objects.create(
            fine=fine,
            payee=fine.labor_payee,
            amount_cents=7000,
            due_at=NOW - timedelta(days=3),
            status=Payout.Status.SENT,
            stripe_transfer_id="tr_labor",
            sent_at=NOW - timedelta(days=3),
        )

    def _pay_by_hand(fine: Fine) -> None:
        """An admin marks the parts, $40.00, paid by hand. Stripe has the labor by then."""
        Payout.objects.create(fine=fine, payee=fine.parts_payee, amount_cents=4000, due_at=NOW, status="owed_manually")
        mark_paid_by_hand([("fine", fine.pk, fine.parts_payee_id)], by=None)

    @pytest.mark.parametrize(
        ("days", "connected", "says", "next_"),
        [
            (5, False, "By hand Dec 17 Owed now, fell due Dec 17", "Pay it by hand, then mark it here"),
            (1, False, "By hand Dec 21 Not yet due, falls due Dec 21", "Pay it by hand once it falls due"),
            (
                1,
                True,
                "Automatic, through Stripe Dec 21 Not yet due, Stripe sends it Dec 21",
                "Stripe sends it by itself",
            ),
        ],
        ids=["owed", "not due", "stripe not due"],
    )
    def it_says_how_and_when_each_payee_is_paid(
        client: Client, world: World, holder: User, days: int, connected: bool, says: str, next_: str
    ):
        client.force_login(holder)
        fine = world.rows["fine"]
        Fine.objects.filter(pk=fine.pk).update(paid_at=NOW - timedelta(days=days))
        BillingSettings.objects.update(fine_payouts_since=None)
        if connected:
            _connect(fine.parts_payee)
            _connect(fine.labor_payee)
        page = Page(client, fine)
        parts, labor = _names(world)
        assert page.payouts == [f"{parts} $40.00 {says}", f"{labor} $70.00 {says}"]
        assert page.log[-2:] == [f"Next {parts}: {next_}", f"Next {labor}: {next_}"]
        assert any("due, 2 days after the payment" in line for line in page.log)

    def it_says_who_was_paid_and_leaves_nothing_to_do(client: Client, world: World, holder: User):
        client.force_login(holder)
        fine = world.rows["fine"]
        _send(fine)
        _pay_by_hand(fine)
        page = Page(client, fine)
        parts, labor = page.payouts
        assert "$40.00 By hand" in parts and "Paid by hand Dec 20" in parts
        assert "$70.00 Automatic, through Stripe" in labor and "Sent through Stripe Dec 17" in labor
        assert "tr_labor" in labor and "kept" not in page.text
        assert not any(line.startswith("Next") for line in page.log)
        assert _items(page) == [f"Undo {_names(world)[0]} Paid by Hand"]

    @pytest.mark.parametrize(
        ("left", "covered", "past_lives"),
        [
            (74, (2000, 3500), "11.2% of $74.00. Less $55.00 it covered, already paid out −$46.70"),
            (
                None,
                (4000, 7000),
                "Nothing is left to share after the refund. Less $110.00 it covered, already paid out",
            ),
        ],
        ids=["reduced", "voided"],
    )
    def it_says_they_keep_it_and_past_lives_covered_it(
        client: Client, world: World, holder: User, left: int | None, covered: tuple[int, int], past_lives: str
    ):
        client.force_login(holder)
        fine = world.rows["fine"]
        _send(fine)
        _pay_by_hand(fine)
        page = Page(client, _change(world, left))
        parts, labor = _names(world)
        assert f"{parts} Parts at cost. Already paid and kept $40.00" in page.text
        assert f"{labor} Labor. Already paid and kept $70.00" in page.text
        assert past_lives in page.text
        for row, cents in zip(page.payouts, covered, strict=True):
            assert f"Already paid and kept. Past Lives covered ${cents / 100:.2f} of it" in row
        assert "Payee kept share" in page.text and "share already sent was kept" not in page.text
        line = transaction_line("fine", fine.pk, now=NOW)
        assert line is not None and sum(line.shares.values()) == line.net_cents
        assert "Kept by" not in page.text  # it is in their share already, so it is never taken off twice

    def it_never_says_a_share_was_kept_when_nobody_was_paid(client: Client, world: World, holder: User):
        client.force_login(holder)
        page = Page(client, _change(world, 74))
        assert "kept" not in page.text and "covered" not in page.text

    def it_tells_its_story_from_stored_times(client: Client, world: World, holder: User):
        client.force_login(holder)
        assert Page(client, world.rows["fine"]).log == [
            "Dec 12 The notice went out",
            "Dec 15 The invoice went out",
            "Dec 15 Quinn Ellery paid $148.00 by card",
            "Dec 17 The shares fell due, 2 days after the payment",
            *(f"Next {name}: Pay it by hand, then mark it here" for name in _names(world)),
        ]
        fine = _change(world, 74)
        page = Page(client, fine)
        assert f"Dec 20 The fine was reduced by {fine.decided_by.finance_name}" in page.log
        assert any("A refund of $74.00 went back to the card" in line for line in page.log)
        assert page.amount("refunded") == "Refunded −$74.00"
        Fine.objects.filter(pk=fine.pk).update(contested_at=NOW - timedelta(days=7))
        assert "Dec 13 The member contested it" in Page(client, fine).log

    def it_holds_what_goes_back_apart_from_what_past_lives_keeps(
        client: Client, world: World, holder: User, _stripe: FakeStripe
    ):
        client.force_login(holder)
        before = Page(client, world.rows["fine"]).amount("keeps")
        _stripe.refusing = True
        fine = _change(world, None)
        page = Page(client, fine)
        assert page.amount("held") == (
            "Goes back to Quinn Ellery Past Lives holds it until its refund goes through −$148.00"
        )
        assert page.amount("keeps") == "Past Lives keeps −$4.59"
        assert before != page.amount("keeps")
        assert "Nothing of the fine stands" in page.text
        assert "Nothing of the fine stands, and $148.00 held for Quinn Ellery" in page.text
        assert all("Nothing to pay" in row for row in page.payouts)

    @pytest.mark.parametrize(
        ("left", "note"), [(74, "14.5% of $74.00"), (None, "Nothing of the fine stands")], ids=["reduced", "voided"]
    )
    def it_reads_an_officers_part_of_what_stands_while_a_refund_is_refused(
        client: Client, world: World, _stripe: FakeStripe, left: int | None, note: str
    ):
        _stripe.refusing = True
        fine = _change(world, left)
        _officer(client, world)
        page = Page(client, fine)
        (share,) = [amount for amount in page.page.amounts if amount.key == "share"]
        assert share.label == world.wood.name
        assert share.note.endswith(note)
        assert "held for" not in _everything(client, fine)

    def it_offers_only_what_its_row_does(client: Client, world: World, holder: User, _stripe: FakeStripe):
        client.force_login(holder)
        assert _items(Page(client, world.rows["fine"])) == [f"{name} Paid by Hand" for name in _names(world)]
        _stripe.refusing = True
        fine = _change(world, None)
        page = Page(client, fine)
        assert _items(page) == ["Retry Refund"]
        retry = reverse("billing_payment_refund_retry", args=[PaymentRefund.objects.get(fine=fine).pk])
        assert f'hx-post="{retry}"' in page.html
        _stripe.refusing = False
        response = client.post(retry)
        assert "refund-done" in response["HX-Trigger"]
        after = Page(client, fine, "billing_transaction_pane")
        assert _items(after) == []
        assert "held" not in [amount.key for amount in after.page.amounts]

    def it_links_the_fine_to_someone_who_may_open_it_and_to_no_one_else(client: Client, world: World, holder: User):
        client.force_login(holder)
        fine = _change(world, 74)
        link = reverse("hub_fine", args=[fine.pk])
        assert f'href="{link}"' in Page(client, fine).html
        assert client.get(link).status_code == 200
        # A treasurer who is no admin and no officer sees the money, and nothing the fine's own page would tell them.
        treasurer = MemberFactory(full_legal_name="Tru Penny", preferred_name="")
        _login(client, treasurer)
        give_financials(treasurer.user)
        assert client.get(link).status_code == 404
        page = Page(client, fine)
        assert page.amount("paid") == "Quinn Ellery paid by card $148.00"
        whole = _everything(client, fine)
        decider = fine.decided_by.finance_name
        for told in (link, "notice went out", "invoice went out", "was reduced", "Shared blame", decider):
            assert told not in whole, told

    @pytest.mark.parametrize("theirs", [True, False])
    def it_links_it_for_a_holder_of_financials_who_is_an_officer_of_that_guild(
        client: Client, world: World, theirs: bool
    ):
        """No admin: what opens the fine is their guild, whatever Financials shows them."""
        fine = world.rows["fine"]
        treasurer = MemberFactory(full_legal_name="Tru Penny", preferred_name="")
        GuildStaffMembershipFactory(guild=world.wood if theirs else world.metal, member=treasurer, role="treasurer")
        _login(client, treasurer)
        give_financials(treasurer.user)
        link = reverse("hub_fine", args=[fine.pk])
        assert client.get(link).status_code == (200 if theirs else 404)
        assert (f'href="{link}"' in Page(client, fine).html) is theirs

    def it_shows_an_officer_who_did_the_labor_their_own_part_alone(client: Client, world: World):
        fine = world.rows["fine"]
        _send(fine)
        _change(world, 74)
        GuildStaffMembershipFactory(guild=world.wood, member=fine.labor_payee, role="treasurer")
        _login(client, fine.labor_payee)
        page = Page(client, fine)
        [mine] = page.payouts
        assert "$70.00" in mine and "Past Lives covered $35.00 of it" in mine and "tr_labor" not in mine
        assert _names(world)[0] not in _everything(client, fine) and _items(page) == []

    def it_opens_to_an_officer_with_their_guild_s_share_alone(client: Client, world: World):
        _officer(client, world)
        fine = world.rows["fine"]
        page = Page(client, fine)
        assert [amount.key for amount in page.page.amounts] == ["paid", "share", "yours"]
        assert page.amount("share").startswith(world.wood.name)
        assert reverse("hub_fine", args=[fine.pk]) in page.html
        assert page.payouts == [] and _items(page) == []
        whole = _everything(client, fine)
        for secret in (*_names(world), "pi_ledger", "dashboard.stripe.com", "$4.59", "$40.00", "$70.00"):
            assert secret not in whole, secret

    def it_hides_every_amount_from_an_admin_without_financials(client: Client, world: World):
        _admin(client)
        fine = _change(world, 74)
        page = Page(client, fine)
        assert "Amounts are hidden" in page.text
        assert reverse("hub_fine", args=[fine.pk]) in page.html
        whole = _everything(client, fine)
        for secret in (*_names(world), "$148.00", "$74.00", "$4.59", "pi_ledger", "Shared blame"):
            assert secret not in whole, secret

    def it_keeps_the_fine_s_own_story_from_a_billing_administrator_who_cannot_open_it(client: Client, world: World):
        fine = _change(world, 74)
        member = _login(client, MemberFactory(full_legal_name="Billie Dunn", preferred_name=""))
        member.admin_capabilities.create(capability=AdminCapability.Capability.BILLING_APPROVER)
        page = Page(client, fine)
        assert page.log == ["Dec 15 Quinn Ellery paid", "Dec 20 A refund was made"]
        assert reverse("hub_fine", args=[fine.pk]) not in _everything(client, fine)

    def it_is_a_404_to_everyone_else(client: Client, world: World):
        """The payees, paid or not, the member fined, another guild's lead, an Orientor and a custom title of the same
        guild."""
        fine = world.rows["fine"]
        _send(fine)
        others = [fine.labor_payee, fine.parts_payee, fine.member, world.by_hand, world.guide]
        for role, fields in (("orienter", {}), ("", {"custom_title": "Blade Changer"})):
            member = MemberFactory()
            GuildStaffMembershipFactory(guild=world.wood, member=member, role=role, **fields)
            others.append(member)
        for member in others:
            _login(client, member)
            for name in _ADDRESSES:
                assert client.get(_url(fine, name)).status_code == 404, (member, name)
        _lead(client, world)  # Metalworkers'
        assert client.get(_url(fine)).status_code == 404

    def it_is_named_on_no_other_page_of_someone_who_cannot_see_it(client: Client, world: World):
        """A guild's Orientor opens its class payments; none of them, nor the tabs, says a fine exists."""
        orientor = MemberFactory()
        GuildStaffMembershipFactory(guild=world.wood, member=orientor, role="orientator")
        _login(client, orientor)
        assert "fine" not in Page(client, world.rows["ahead"]).text.lower()
        for tab in ("payments", "transactions"):
            body = client.get("/billing/admin/dashboard/", {"tab": tab, **world.params}).content.decode()
            assert "/transactions/fine/" not in body
            assert f"{world.rows['fine'].item_label}" not in html.unescape(body)

    def it_is_found_by_a_paid_fine_alone(client: Client, world: World, holder: User):
        client.force_login(holder)
        assert client.get(reverse("billing_transaction", args=["fine", FineFactory().pk])).status_code == 404
        assert transaction_line("fine", FineFactory().pk) is None

    def it_reads_no_more_for_more_refunds(client: Client, world: World, holder: User):
        client.force_login(holder)
        fine = _change(world, 100)

        def count() -> int:
            client.get(_url(fine))
            with CaptureQueriesContext(connection) as queries:
                assert client.get(_url(fine)).status_code == 200
            return len(queries)

        before = count()
        for amount in (90, 80, 70):
            fines.decide(fine, by=fine.decided_by, decision="reduce", note="Again", amount=Decimal(amount))
        assert PaymentRefund.objects.filter(fine=fine).count() == 4
        assert count() == before
