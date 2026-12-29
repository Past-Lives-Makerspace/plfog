"""#1897 part 3: a statement per guild and person, which explains every figure on their Reconciliation row.

The seeded makerspace (``ledger_world``) holds every kind of source, recipient and payout state; the specs open the
statement of every row, as each kind of viewer, and add it up again.
"""

from __future__ import annotations

import html
import re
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
from billing.dashboard import reconciliation_tiles
from billing.models import (
    BillingSettings,
    Payout,
    PayoutAccount,
    ReconciliationSnapshot,
    StripeFeeRecord,
    TransactionAdjustment,
)
from billing.payouts import mark_paid_by_hand
from billing.reconciliation import (
    ReconciliationResult,
    RecipientAllocation,
    RecipientKind,
    build_reconciliation,
    reconciliation_csv_text,
)
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from billing.transactions_panel import Filters, build_transactions
from classes.templatetags.classes_tags import signed_dollars as dollars
from membership.models import Equipment, Guild, Member, OrientationBooking
from tests.billing.factories import PaymentRefundFactory
from tests.billing.fines_spec import _executor
from tests.billing.ledger_world import World, _Builder, add_settled_states, build_world, person
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
_ADDRESSES = ("billing_statement", "billing_statement_pane", "billing_statement_print")
_DASHBOARD = "/billing/admin/dashboard/"
#: Each state's row on a statement and the Reconciliation column it must equal; the rest have no column.
_COLUMNS = {
    "sent": "stripe_cents",
    "owed": "owed_now_cents",
    "due": "not_due_cents",
    "retrying": "retrying_cents",
    "hand": "paid_by_hand_cents",
}


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture
def month(db: Any) -> World:
    return build_world(NOW)


@pytest.fixture
def holder(client: Client, month: World) -> User:
    user = give_financials(
        User.objects.create_superuser(username="keeper", password="pass", email="keeper@example.com")
    )
    client.force_login(user)
    return user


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


def _lead(client: Client, guild: Any) -> Member:
    guild.guild_lead = MemberFactory(full_legal_name="Lee Dunmore", preferred_name="")
    guild.save(update_fields=["guild_lead"])
    return _login(client, guild.guild_lead)


def _orientor_of_wood(client: Client, world: World) -> Member:
    """Staff of Wood who may see its payments and not its fines (#1676)."""
    member = person("Orla Finch")
    GuildStaffMembershipFactory(guild=world.wood, member=member, role="orienter")
    return _login(client, member)


def _words(markup: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", markup))).strip()


def _pence(value: str) -> int:
    """The cents ``value`` ("−$1,234.50") says."""
    sign = -1 if value.startswith("−") else 1
    return sign * round(float(value.lstrip("−").lstrip("$").replace(",", "")) * 100)


class Page:
    """One statement as its viewer reads it."""

    def __init__(self, client: Client, recipient: str, params: dict[str, Any], name: str = "billing_statement") -> None:
        response = client.get(reverse(name, args=[recipient]), params)
        assert response.status_code == 200, (recipient, name, response.status_code)
        self.statement = response.context["statement"]
        self.raw = response.content.decode()
        self.html = self.raw.split("data-statement=", 1)[-1].split('id="modal-txn-adjust"', 1)[0]
        self.text = _words(self.html)

    @staticmethod
    def _amounts(card: Any) -> dict[str, int]:
        return {amount.key: _pence(amount.value) for amount in card.amounts if amount.key != "source"}

    @property
    def adds_up(self) -> dict[str, int]:
        return self._amounts(self.statement.adds_up)

    @property
    def sources(self) -> list[str]:
        """Each line of How It Adds Up as it reads: what, why, how much."""
        return [
            " | ".join(filter(None, [amount.label, amount.note, amount.value]))
            for amount in self.statement.adds_up.amounts
            if amount.key == "source"
        ]

    @property
    def where(self) -> dict[str, int]:
        return self._amounts(self.statement.where)

    def note(self, key: str) -> str:
        return next(amount.note for amount in self.statement.where.amounts if amount.key == key)

    @property
    def rows(self) -> list[str]:
        return re.findall(r'data-statement-row="([^"]+)"', self.html)

    def items(self) -> list[str]:
        """What the statement's own Actions offer."""
        menu = self.html.split('class="pl-tx-top__actions"', 1)[1].split("</header>", 1)[0].split("<script>", 1)[0]
        return [_words(item) for item in re.findall(r'role="menuitem"[^>]*>(.*?)</(?:a|button)>', menu, re.S)]


def _result(world: World) -> ReconciliationResult:
    return build_reconciliation(window=world.window)


def _holds(page: Page, alloc: RecipientAllocation) -> None:
    """Every figure of ``alloc``'s row is on its statement, and each card's lines add up to the row's Amount."""
    who = (alloc.kind.value, alloc.label)
    assert page.statement.alloc.total_cents == alloc.total_cents, who
    assert page.adds_up["total"] == alloc.total_cents, who
    assert sum(_pence(source.rsplit(" | ", 1)[1]) for source in page.sources) == alloc.total_cents, who
    counted = [row.row for row in page.statement.rows if not row.row.earlier and row.row.line.counts_for(row.row.key)]
    assert len(counted) == alloc.transaction_count, who
    assert sum(row.share_cents for row in counted) == alloc.total_cents, who
    if alloc.kind is RecipientKind.GUILD:
        assert page.adds_up["voting"] == alloc.voting_cents, who
        assert page.adds_up["combined"] == alloc.combined_cents, who
    if not alloc.kind.is_producer:
        return
    where = page.where
    where |= {"retrying": where.pop("on_its_way")} if "on_its_way" in where else {}
    for state, column in _COLUMNS.items():
        assert where.get(state, 0) == getattr(alloc, column), (*who, state)
    assert where.pop("total") == alloc.total_cents, who
    assert sum(where.values()) == alloc.total_cents, who  # the states, less the shares from before these dates


def describe_every_row_of_every_table():
    def it_explains_every_figure_to_the_cent(client: Client, world: World):
        result = _result(world)
        seen = set()
        for kind, rows in result.groups.items():
            for alloc in rows:
                page = Page(client, alloc.param, world.params)
                _holds(page, alloc)
                assert alloc.label in page.text
                seen.add(kind)
        assert seen == set(RecipientKind)

    def it_opens_from_every_name_with_the_figures_of_its_row(client: Client, world: World):
        table = client.get(_DASHBOARD, {"tab": "reconciliation", **world.params})
        links = re.findall(
            r'<a href="([^"]+)" class="pl-tx-open"[^>]*data-recipient-statement>', table.content.decode()
        )
        rows = [row for _kind, _heading, rows in table.context["reconciliation_tables"] for row in rows]
        assert len(links) == len(rows) > 8
        for link, row in zip(links, rows, strict=True):
            statement = client.get(html.unescape(link)).context["statement"]
            assert (statement.name, statement.alloc) == (row.label, row)

    def it_links_each_state_to_exactly_the_transactions_it_counts(client: Client, world: World, monkeypatch: Any):
        monkeypatch.setattr("billing.dashboard.PER_PAGE", 200)
        checked = set()
        for member, kind in (
            (world.by_hand, "instructor"),
            (world.automatic, "instructor"),
            (world.orientor, "orientator"),
            (world.guide, "tour_credit"),
        ):
            page = Page(client, f"{kind}:{member.pk}", world.params)
            for amount in page.statement.where.amounts:
                if amount.slot is None:
                    continue
                ledger = client.get(amount.url).context["transactions"]
                assert (len(ledger.rows), ledger.total_cents) == (
                    int(amount.note.split(" ", 1)[0]),
                    _pence(amount.value),
                ), (member, amount.key)
                checked.add(amount.key)
        assert checked == {*_COLUMNS, "credit"}

    def it_lists_every_transaction_the_print_sheet_too(client: Client, world: World, monkeypatch: Any):
        monkeypatch.setattr("billing.dashboard.PER_PAGE", 5)
        key = f"instructor:{world.by_hand.pk}"
        page = Page(client, key, world.params)
        drawn = [row for number in (1, 2, 3) for row in Page(client, key, {**world.params, "page": number}).rows]
        assert len(page.rows) == 5
        assert len(drawn) == len(set(drawn)) == len(page.statement.rows) > 10
        assert Page(client, key, world.params, "billing_statement_print").rows == drawn
        assert "Next" in page.text


def describe_how_it_adds_up():
    def it_reads_an_orientor_s_row_as_the_owner_asked(client: Client, month: World, holder: User):
        month.rows["second"] = _Builder(NOW, "z").tour_credit(month.orientor, "Quinn Ash", recorded=5)
        page = Page(client, f"orientator:{month.orientor.pk}", month.params)
        assert page.statement.adds_up.title == "How $152.50 Adds Up"
        assert page.sources == [
            "70% of 1 orientation payment | People paid $75.00 | $52.50",
            "2 tour credits at $50.00 each | Paid by Past Lives, not out of anyone's payment | $100.00",
        ]
        assert "Orientation, Metalworkers and Blacksmithing Guild Orientation #" in page.text
        assert "Orientor. December 5 to December 20, 2026. Paid by hand" in page.text
        assert "Total for these dates $152.50" in page.text
        assert "Stripe fees taken from Samuel Ortiz-Vandermeer $0.00" in page.text
        sheet = Page(client, f"orientator:{month.orientor.pk}", month.params, "billing_statement_print")
        assert "Stripe fees taken from Samuel Ortiz-Vandermeer $0.00" in sheet.text

    def it_groups_by_source_and_percent_and_names_an_adjusted_payment(client: Client, world: World):
        sources = Page(client, f"instructor:{world.by_hand.pk}", world.params).sources
        assert "50% of 1 class payment | People paid $100.00. Adjusted by hand: Forge Safety | $50.00" in sources
        assert any(source.startswith("An even part of the instructors' 70% of 2 class payments") for source in sources)
        [plain] = [source for source in sources if source.startswith("70% of")]
        assert "$25.00 refunded" in plain

    def it_says_whose_part_past_lives_took_and_that_a_tab_has_many_splits(client: Client, world: World):
        sources = Page(client, "pl", world.params).sources
        assert any(
            source.startswith("30% of 1 class payment") and "the 10% for a guild, because none is set" in source
            for source in sources
        )
        assert any(source.startswith("Past Lives' part of 2 piece sales") for source in sources)
        assert "Share of 1 tab payment | People paid $80.00. Each item on a tab has its own split | $20.00" in sources

    def it_says_a_shared_piece_is_split_between_its_artists(client: Client, world: World):
        sale = world.rows["piece"]
        sale.artist_shares.update(share_percent=60)
        sale.artist_shares.create(member=world.guide, share_percent=40)
        [source] = Page(client, f"artist:{world.guide.pk}", world.params).sources[:1]
        assert source.startswith("A part of the artists' ")
        assert "The card fee came off first" in source

    @pytest.mark.parametrize("frozen", [False, True])
    def it_adds_a_guild_s_voting_funds_on_their_own_line(client: Client, world: World, frozen: bool):
        with patch(
            "billing.reconciliation.resolve_voting",
            return_value=({world.metal.pk: 42000}, not frozen, NOW.date() if frozen else None, None),
        ):
            page = Page(client, f"guild:{world.metal.pk}", world.params)
            [alloc] = [a for a in _result(world).groups[RecipientKind.GUILD] if a.recipient_id == world.metal.pk]
            _holds(page, alloc)
        assert page.adds_up["voting"] == 42000
        why = "As frozen in the snapshot taken December 20, 2026" if frozen else "Projected from the votes"
        assert why in page.text
        assert page.statement.adds_up.title == f"How {dollars(alloc.combined_cents)} Adds Up"
        assert page.statement.where.title == "How It Is Paid"
        assert "keeps no record of one being paid" in page.text


def describe_where_it_is_now():
    def it_takes_the_shares_from_before_these_dates_off_again(client: Client, month: World, holder: User):
        page = Page(client, f"instructor:{month.by_hand.pk}", month.params)
        assert page.where["earlier"] == -7000
        assert page.note("earlier") == "1 transaction, counted above and not in the total"
        assert f"class:{month.rows['earlier'].pk}" in page.rows
        assert "Paid earlier, fell due in these dates" in page.text
        assert page.note("due").endswith(", next Dec 28")

    def it_warns_never_to_pay_a_retrying_share_by_hand(client: Client, world: World):
        page = Page(client, f"instructor:{world.automatic.pk}", world.params)
        assert page.note("retrying") == "1 transaction. Do not pay it by hand"

    def it_says_a_share_fell_due_after_these_dates_and_was_paid_since(client: Client, month: World, holder: User):
        """A class paid for in these dates whose share falls due after them is in no column of the row."""
        window = {"start": "2026-12-05", "end": "2026-12-13"}
        key = f"instructor:{month.by_hand.pk}"
        assert Page(client, f"orientator:{month.orientor.pk}", window).note("later") == "1 transaction"
        before = Page(client, key, window)
        assert before.note("later").endswith(", $70.00 of it paid since")  # Dovetail Joints
        mark_paid_by_hand([("class", month.rows["owed"].pk, month.by_hand.pk)], by=None, now=NOW)
        after = Page(client, key, window)
        assert after.where == before.where
        assert after.note("later").endswith(", $140.00 of it paid since")
        ledger = client.get(
            next(amount.url for amount in after.statement.where.amounts if amount.key == "later")
        ).context["transactions"]
        assert ledger.total_cents == after.where["later"]
        assert sum(after.where.values()) == 2 * after.where["total"]

    def _later(client: Client, world: World, member: Member) -> Page:
        page = Page(client, f"instructor:{member.pk}", world.params)
        label = next(amount.label for amount in page.statement.where.amounts if amount.key == "later")
        assert label == "Owed after these dates"
        assert "Due after these dates" not in page.text
        select = client.get(_DASHBOARD, {"tab": "transactions", **world.params}).content.decode()
        assert '<option value="later">Owed after these dates</option>' in select
        return page

    def it_says_owed_after_of_a_share_a_snapshot_of_longer_dates_counted(client: Client, month: World, holder: User):
        """Intro to Blacksmithing fell due Dec 16, inside these dates, and a snapshot to Dec 25 owes it from then."""
        due = NOW - timedelta(days=4)
        snapshot = ReconciliationSnapshot.objects.create(
            title="Long", period_start=NOW.date() - timedelta(days=40), period_end=NOW.date() + timedelta(days=5)
        )
        Payout.objects.create(
            registration=month.rows["owed"],
            payee=month.by_hand,
            amount_cents=7000,
            due_at=due,
            status=Payout.Status.OWED_MANUALLY,
            owed_reason=Payout.OwedReason.NOT_CONNECTED,
            counted_owed_in=snapshot,
        )
        assert month.window.start_dt <= due < month.window.end_dt
        assert _later(client, month, month.by_hand).where["later"] == 7000

    def it_says_owed_after_of_a_share_stripe_gave_up_on_later(client: Client, month: World, holder: User):
        """TIG Welding fell due Dec 16, inside these dates, and is owed by hand only from the day Stripe gave up."""
        window = {"start": "2026-12-05", "end": "2026-12-17"}
        payout = Payout.objects.get(registration=month.rows["failing"])
        Payout.objects.filter(pk=payout.pk).update(
            status=Payout.Status.OWED_MANUALLY,
            owed_reason=Payout.OwedReason.TRANSFER_FAILED,
            owed_since=NOW - timedelta(days=1),
        )
        assert payout.due_at.date().isoformat() < window["end"]
        page = Page(client, f"instructor:{month.automatic.pk}", window)
        assert "Owed after these dates" in page.text
        row = page.html.split(f'data-statement-row="class:{month.rows["failing"].pk}"', 1)[1].split("</tr>", 1)[0]
        assert "Owed from Dec 19, after these dates" in _words(row)

    def it_shows_a_credit_marked_paid_by_credit(client: Client, world: World):
        assert Page(client, f"tour_credit:{world.guide.pk}", world.params).where["credit"] == 5000


def describe_who_pays_stripe():
    def it_totals_the_fees_read_and_counts_the_ones_that_are_not(client: Client, month: World, holder: User):
        page = Page(client, f"instructor:{month.automatic.pk}", month.params)
        assert "Alexandria Reyes's share is worked out before the fee." in page.text
        counted = [row.row.line for row in page.statement.rows if not row.row.earlier]
        read = sum(line.stripe_fee_cents or 0 for line in counted)
        assert (
            f"The card fees read on these payments came to {dollars(read)}. That leaves out 1 fee not read yet."
            in page.text
        )
        assert "That bill covers everyone together" in page.text

    def it_says_what_a_piece_s_fee_cost_its_artist(client: Client, month: World, holder: User):
        page = Page(client, f"artist:{month.artist.pk}", month.params)
        sale = month.rows["piece"]
        [(_artist, share)] = sale.split().artists
        [(_artist, whole)] = sale.split(fee_cents=0).artists
        assert whole > share
        assert f"It took {dollars(whole - share)} out of Mika Thornbury's part." in page.text
        assert "worked out before the fee" not in page.text
        assert page.adds_up["fees"] == whole - share
        assert "Their part of the card fee on piece sales, already off the amounts above" in page.text
        assert f"{dollars(whole - share)} out of the artists' parts." in Page(client, "pl", month.params).text

    def it_says_there_is_no_fee_when_nobody_paid(client: Client, world: World):
        page = Page(client, f"tour_credit:{world.guide.pk}", world.params)
        assert "Nobody made a payment for this, so there is no Stripe card fee." in page.text

    def it_says_each_row_s_fee(client: Client, world: World):
        rows = {row.row.line.source_pk: row.fee for row in Page(client, "pl", world.params).statement.rows}
        assert rows[world.rows["owed"].pk] == "$3.20"
        assert rows[world.rows["automatic"].pk] == "Not read yet"
        assert rows[world.rows["cash"].pk] == "None"

    def it_says_who_paid_each_fee_on_its_row(client: Client, month: World, holder: User):
        page = Page(client, "pl", month.params)
        assert "Stripe fee, paid by" not in page.html
        fees = {
            row: _words(cell)
            for row, cell in re.findall(
                r'data-statement-row="([^"]+)".*?data-label="Stripe fee">(.*?)</td>', page.html, re.S
            )
        }
        assert fees[f"class:{month.rows['owed'].pk}"] == "$3.20 Paid by Past Lives"
        assert fees[f"piece:{month.rows['piece'].pk}"] == "$1.40 Off before the split"
        assert fees[f"class:{month.rows['cash'].pk}"] == "None"

    def it_says_which_fees_will_never_be_read(client: Client, month: World, holder: User):
        """A payment on neither Stripe account, or from before fees were read, has no fee to wait for."""
        lost = month.rows["automatic"]
        StripeFeeRecord.objects.create(
            stripe_payment_intent_id=lost.stripe_payment_id, status=StripeFeeRecord.Status.NOT_FOUND
        )
        page = Page(client, "pl", month.params)
        rows = {row.row.line.source_pk: row.fee for row in page.statement.rows if row.row.line.source_kind == "class"}
        assert rows[lost.pk] == "Not known"
        gaps = "2 fees not read yet and 1 not known"
        assert f"That leaves out {gaps}." in page.text
        assert page.note("fee").endswith(gaps)
        assert reconciliation_tiles(_result(month))[2].note.endswith(gaps)
        ledger = client.get(_DASHBOARD, {"tab": "transactions", "search": "welding basics", **month.params})
        assert "Stripe fee not known" in ledger.content.decode()
        with patch("billing.stripe_fees.FEE_READING_STARTS", NOW + timedelta(days=1)):
            old = Page(client, "pl", month.params)
            assert {row.fee for row in old.statement.rows} >= {"Not known", "Not recorded"}
            assert "Not read yet" not in old.text
            assert old.note("fee").endswith("3 fees not known")
            tab = reverse("billing_transaction", args=["tab", month.rows["tab"].pk])
            assert "Not recorded" in client.get(tab).content.decode()


def describe_a_person_with_more_than_one_role():
    def it_links_their_other_statement_for_the_same_dates(client: Client, world: World):
        _Builder(NOW, "z").orientation(world.metal, world.by_hand, paid=8, held=4)
        teaching = Page(client, f"instructor:{world.by_hand.pk}", world.params)
        [other] = teaching.statement.others
        assert other.text == "Orientor, $52.50"
        back = client.get(other.url).context["statement"]
        assert back.role == "Orientor"
        assert back.dates == teaching.statement.dates
        assert back.others[0].text == f"Instructor, {dollars(teaching.statement.alloc.total_cents)}"

    def it_opens_the_row_that_holds_a_member_s_credits(client: Client, world: World):
        held = Page(client, f"tour_credit:{world.orientor.pk}", world.params)
        assert held.statement.role == "Orientor"
        assert held.statement.alloc.total_cents == 10250
        before = {"start": "2026-11-01", "end": "2026-11-30"}
        alone = Page(client, f"tour_credit:{world.orientor.pk}", before)
        assert (alone.statement.role, alone.statement.is_empty) == ("Tour and referral credits", True)


def describe_past_lives():
    def it_says_what_it_keeps_a_line_at_a_time(client: Client, world: World):
        page = Page(client, "pl", world.params)
        where = page.where
        keeps = where.pop("keeps")
        assert sum(where.values()) == keeps
        tile = next(tile for tile in reconciliation_tiles(_result(world)) if tile.key == "keeps")
        assert tile.value == dollars(keeps)
        assert where["kept"] == -3500
        assert page.note("fee") == "$2.80 more came off piece sales before the split. 4 fees not read yet"
        assert "Kept after refunds, covered by Past Lives Copper Bowls −$35.00" in page.text
        assert "Tour and referral credits came to $200.00 in these dates." in page.text

    def it_leaves_the_kept_line_out_when_nothing_was_kept(client: Client, month: World, holder: User):
        page = Page(client, "pl", month.params)
        assert "kept" not in page.where
        assert "less $0.00" not in reconciliation_tiles(_result(month))[2].note

    def it_says_nothing_of_credits_when_there_were_none(client: Client, month: World, holder: User):
        type(month.rows["own_credit"]).objects.all().delete()
        assert "Tour and referral credits came to" not in Page(client, "pl", month.params).text


def _refund_waits(world: World, amount: int | None, *, status: str = "pending") -> int:
    """Wood's paid $148.00 fine cut to ``amount`` dollars, or voided, its refund not through yet unless ``status`` says
    so: the cents that go back."""
    slow = {"id": "re_slow", "status": status, "amount": 14800 - 100 * (amount or 0)}
    with patch("billing.stripe_utils.create_refund", return_value=slow):
        fines.decide(
            world.rows["fine"],
            by=_executor(),
            decision="void" if amount is None else "reduce",
            note="Shared.",
            amount=None if amount is None else Decimal(amount),
        )
    return 14800 - 100 * (amount or 0)


def describe_a_fine():
    """A fine (#1676) is split by its own lines: a guild's, Past Lives', and what is owed for labor and parts."""

    def it_reads_like_a_tab_on_a_guild_s_statement(client: Client, month: World, holder: User):
        key = f"guild:{month.wood.pk}"
        share = next(line for line in _result(month).lines if line.source_kind == "fine").shares["guild", month.wood.pk]
        assert 0 < share < 14800
        says = f"Share of 1 fine | People paid $148.00. Each fine has its own split | {dollars(share)}"
        assert says in Page(client, key, month.params).sources
        _lead(client, month.wood)
        assert says in Page(client, key, month.params).sources

    def it_pays_labor_like_any_other_share(client: Client, month: World, holder: User):
        page = Page(client, f"fine_payee:{month.worker.pk}", month.params)
        assert page.statement.role == "Labor and parts on fines"
        assert page.statement.setup == "Paid by hand"
        assert page.sources == ["Share of 1 fine | People paid $148.00. Each fine has its own split | $70.00"]
        assert page.where == {"owed": 7000, "total": 7000}
        assert [row.badge.label for row in page.statement.rows if row.badge] == ["Owed now, fell due Dec 17"]
        assert page.items() == ["View Transactions", "All Paid by Hand"]
        assert "Wes Holm's share is worked out before the fee. The card fees read on these payments" in page.text
        assert "sending automatic payouts" in page.text

    def it_names_the_amount_wherever_labor_is_paid_by_hand(client: Client, month: World, holder: User):
        """Reconciliation, Transactions, the fine's page and the statement: one confirm, which posts what it named."""
        fine, key = month.rows["fine"], f"fine_payee:{month.worker.pk}"
        one = reverse("billing_reconciliation_mark_paid", args=["fine", fine.pk])
        whole = reverse("billing_reconciliation_mark_row_paid", args=["fine_payee", month.worker.pk])
        reconciliation, transactions, own, statement = (
            html.unescape(client.get(url, params).content.decode()).replace("\\u0027", "'")
            for url, params in (
                (_DASHBOARD, {"tab": "reconciliation", **month.params}),
                (_DASHBOARD, {"tab": "transactions", "source": "fine", **month.params}),
                (reverse("billing_transaction", args=["fine", fine.pk]), {}),
                (reverse("billing_statement", args=[key]), month.params),
            )
        )
        for page in (transactions, own, statement):
            assert "Mark Wes Holm's $70.00 paid by hand?" in _words(page).replace("Holm 's", "Holm's")
            [posted] = re.findall(rf"{one}'[^}}]*payee: '{month.worker.pk}'[^}}]*}}", page)
            assert "cents: '7000'" in posted
        for page in (reconciliation, statement):
            [posted] = re.findall(rf"{whole}'.*?fine:{fine.pk}'", page)
            assert "cents: '7000'" in posted
        _refund_waits(month, 74)
        changed = "The amount changed since the page loaded, so nothing was marked."
        for post in ({"payee": month.worker.pk}, {"payee": month.worker.pk, "cents": 7000}):
            assert changed in client.post(one, post)["HX-Trigger"]
        for post in ({}, {"cents": 7000}):
            assert changed in client.post(whole, {**month.params, "lines": f"fine:{fine.pk}", **post})["HX-Trigger"]
        assert not Payout.objects.filter(fine=fine, paid_by_hand_at__isnull=False).exists()
        client.post(one, {"payee": month.worker.pk, "cents": 3500})
        assert Payout.objects.get(fine=fine, paid_by_hand_at__isnull=False).amount_cents == 3500

    @pytest.mark.parametrize("status", ["succeeded", "pending"])
    def it_says_what_past_lives_covered_once_labor_was_paid(client: Client, month: World, holder: User, status: str):
        """The labor paid stays theirs, so Past Lives' share is less for it: said once beside each, and off nothing twice."""
        fine = month.rows["fine"]
        assert "covered" not in "".join(Page(client, "pl", month.params).sources)
        mark_paid_by_hand([("fine", fine.pk, month.worker.pk)], by=holder, now=NOW)
        _refund_waits(month, 74, status=status)
        payee = Page(client, f"fine_payee:{month.worker.pk}", month.params)
        ours = Page(client, "pl", month.params)
        for page, kind, pk in ((payee, RecipientKind.FINE_PAYEE, month.worker.pk), (ours, RecipientKind.PL, None)):
            [row] = [row for row in _result(month).groups[kind] if row.recipient_id == pk]
            _holds(page, row)
        [theirs] = payee.sources
        assert theirs.endswith("Past Lives covered $35.00 of it, already paid and kept | $70.00")
        assert payee.where == {"hand": 7000, "total": 7000}
        [source] = [source for source in ours.sources if "fine" in source]
        assert "Less $35.00 it covered, already paid out" in source
        assert ours.note("part") == "Less $35.00 it covered on fines, already paid out"
        assert "kept" not in ours.where
        assert ours.where.get("held", 0) == (-7400 if status == "pending" else 0)
        # Neither a guild's page nor its lead's says what somebody else was paid.
        key = f"guild:{month.wood.pk}"
        assert "covered" not in "".join(Page(client, key, month.params).sources)
        _lead(client, month.wood)
        assert "covered" not in Page(client, key, month.params).text
        [line] = [line for line in _scoped_result(client, month).lines if line.source_kind == "fine"]
        assert (line.covered, line.payouts, line.note, line.payee_kept_share) == ({}, {}, "", False)

    def it_is_linked_from_the_person_s_other_role(client: Client, month: World, holder: User):
        _Builder(NOW, "z").signup("Turning", month.wood, [month.worker], paid=8, held=4)
        [other] = Page(client, f"instructor:{month.worker.pk}", month.params).statement.others
        assert other.text == "Labor and parts on fines, $70.00"
        assert client.get(other.url).context["statement"].others[0].text == "Instructor, $70.00"

    def it_opens_for_someone_who_is_owed_nothing_on_one(client: Client, month: World, holder: User):
        page = Page(client, f"fine_payee:{month.guide.pk}", month.params)
        assert page.statement.is_empty
        assert "Labor and parts on fines. December 5 to December 20, 2026. Paid by hand" in page.text

    @pytest.mark.parametrize("amount", [74, None])
    def it_says_what_past_lives_holds_for_a_refund(client: Client, month: World, holder: User, amount: int | None):
        before = Page(client, "pl", month.params)
        assert "held" not in before.where
        assert not any("held" in source for source in before.sources)
        waits = _refund_waits(month, amount)
        page = Page(client, "pl", month.params)
        _holds(page, _result(month).groups[RecipientKind.PL][0])
        assert any(f"Each fine has its own split. {dollars(waits)} of it is held until" in one for one in page.sources)
        assert page.where["held"] == -waits
        assert page.note("held").startswith("Fine, Tier 3")
        keeps = page.where.pop("keeps")
        assert sum(value for key, value in page.where.items() if key != "keeps") == keeps
        guild = Page(client, f"guild:{month.wood.pk}", month.params)
        assert "held" not in guild.text

    def it_tells_nobody_who_may_not_see_it_that_there_is_one(client: Client, month: World, holder: User):
        key = f"guild:{month.wood.pk}"
        whole = Page(client, key, month.params)
        [fined] = [row for row in whole.statement.rows if row.row.line.source_kind == "fine"]
        _orientor_of_wood(client, month)
        for name in _ADDRESSES:
            page = Page(client, key, month.params, name)
            assert page.statement.alloc.total_cents == whole.statement.alloc.total_cents - fined.row.share_cents
            assert len(page.statement.rows) == len(whole.statement.rows) - 1
            assert page.statement.left_out == whole.statement.left_out
            assert "data-statement-covers" not in page.raw
            assert not re.search(r"\bfines?\b", page.text, re.I), name
        [row] = _scoped_result(client, month).groups[RecipientKind.GUILD]
        _holds(page, row)

    def it_gives_the_person_owed_what_reports_gives_them(client: Client, month: World):
        """Nothing with no other scope; with one, a page that reads the same whether or not they are owed for a fine."""
        _login(client, month.worker)
        for name in _ADDRESSES:
            own = reverse(name, args=[f"fine_payee:{month.worker.pk}"])
            assert client.get(own, month.params).status_code == 404

        def reads(member: Member) -> str:
            _login(client, member)
            page = Page(client, f"fine_payee:{member.pk}", month.params)
            assert page.statement.is_empty
            assert page.statement.alloc.total_cents == 0
            [covers] = re.findall(r"data-statement-covers>(.*?)</p>", page.html, re.S)
            assert (
                "This covers what Reports shows you. It leaves out labor and parts on a fine you may not open."
                in _words(covers)
            )
            return page.text.split("Show This covers", 1)[1].replace(member.finance_name, "NAME")

        _Builder(NOW, "z").signup("Turning", month.wood, [month.worker], paid=8, held=4)
        assert reads(month.worker) == reads(month.by_hand)
        _login(client, month.worker)
        teaching = Page(client, f"instructor:{month.worker.pk}", month.params)
        assert teaching.statement.others == []
        assert not re.search(r"\bfines?\b", teaching.text, re.I)
        # Their labor is on the Payouts tab, which both pages lead to, with nothing said of the fine.
        for page in (teaching, Page(client, f"fine_payee:{month.worker.pk}", month.params)):
            [link] = re.findall(r'<a href="([^"]*)" class="pl-tx-open">Open Payouts</a>', page.html)
            assert "$70.00" in client.get(html.unescape(link)).content.decode()

    def it_gives_a_lead_their_own_labor_on_a_fine_they_may_open(client: Client, month: World):
        Guild.objects.filter(pk=month.wood.pk).update(guild_lead=month.worker)
        _login(client, month.worker)
        [row] = _scoped_result(client, month).groups[RecipientKind.FINE_PAYEE]
        page = Page(client, row.param, month.params)
        _holds(page, row)
        assert (page.statement.alloc.total_cents, page.where["owed"]) == (7000, 7000)
        assert "It leaves out labor and parts on a fine you may not open." in page.text
        assert "Parker Lane" not in _whole(client, row.param, month)
        assert page.items() == ["View Transactions"]
        # Another guild's fine is not theirs to open, and their labor on it is not on this page.
        type(month.rows["fine"]).objects.filter(pk=month.rows["fine"].pk).update(guild=month.metal)
        hidden = Page(client, row.param, month.params)
        assert (hidden.statement.is_empty, hidden.statement.left_out, hidden.rows) == (True, 0, [])


def describe_the_month_s_past_lives_keeps():
    """The tile left out money a payee kept above their share; a transaction's page took it off."""

    def _keeps(world: World) -> int:
        return _result(world).audit_report().past_lives_keeps_cents

    def _page_keeps(client: Client, world: World) -> int:
        """What the pages of the month's payments say Past Lives keeps, added up."""
        total = 0
        for line in _result(world).lines:
            if line.omitted or line.pre_cms or line.source_kind == "tour_credit":
                continue
            url = reverse("billing_transaction", args=[line.source_kind, line.source_pk])
            [keeps] = [amount for amount in client.get(url).context["page"].amounts if amount.key == "keeps"]
            total += _pence(keeps.value)
        return total

    def it_is_the_sum_of_the_transactions_own_pages(client: Client, world: World):
        assert _result(world).paid_over_cents == 3500
        assert _keeps(world) == _page_keeps(client, world)

    def it_still_is_once_a_refund_cost_a_piece_sale_more(client: Client, world: World):
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=world.rows["piece"].stripe_payment_intent_id).update(
            refund_fee_cents=25
        )
        assert _keeps(world) == _page_keeps(client, world)

    @pytest.mark.parametrize("status", ["succeeded", "pending"])
    def it_still_is_once_it_covered_labor_paid_on_a_fine(client: Client, world: World, holder: User, status: str):
        """What it covered is out of its share already, so it comes off neither figure again."""
        mark_paid_by_hand([("fine", world.rows["fine"].pk, world.worker.pk)], by=holder, now=NOW)
        _refund_waits(world, 74, status=status)
        assert _keeps(world) == _page_keeps(client, world)
        where = Page(client, "pl", world.params).where
        assert where.pop("keeps") == sum(where.values()) == _keeps(world)

    @pytest.mark.parametrize("amount", [74, None])
    def it_still_is_while_a_fine_s_refund_has_not_gone_through(client: Client, world: World, amount: int | None):
        def others() -> tuple[Any, ...]:
            result = _result(world)
            return [tile.value for tile in reconciliation_tiles(result) if tile.key != "keeps"], (
                reconciliation_csv_text(result),
                result.to_snapshot_dict(),
            )

        assert "held for refunds" not in reconciliation_tiles(_result(world))[2].note
        waits = _refund_waits(world, amount)
        assert _keeps(world) == _page_keeps(client, world)
        tile = reconciliation_tiles(_result(world))[2]
        assert f", less $35.00 kept after refunds, less {dollars(waits)} held for refunds" in tile.note
        read, keeps = others(), _keeps(world)
        with patch.object(ReconciliationResult, "held_cents", 0):
            assert others() == read  # no other figure, snapshot or CSV reads it
            assert _keeps(world) == keeps + waits

    def it_says_why_in_the_note(world: World):
        note = reconciliation_tiles(_result(world))[2].note
        assert " Stripe fees, less $35.00 kept after refunds" in note
        TransactionAdjustment.objects.create(
            source_kind="class",
            source_pk=world.rows["marked"].pk,
            override_percents={"instructor": "50", "guild": "30", "pl": "20"},
        )
        assert "kept above their shares" in reconciliation_tiles(_result(world))[2].note

    def it_changes_no_other_total_no_snapshot_and_no_csv(world: World):
        def reads() -> tuple[Any, ...]:
            result = _result(world)
            tiles = [(tile.key, tile.value) for tile in reconciliation_tiles(result) if tile.key != "keeps"]
            return tiles, reconciliation_csv_text(result), result.to_snapshot_dict()

        before, kept = reads(), _keeps(world)
        with patch("billing.payouts.paid_out", return_value={}):
            assert reads() == before
            assert _keeps(world) == kept + 3500

    def it_reads_it_in_a_fixed_number_of_queries(world: World):
        def count() -> int:
            result = _result(world)
            with CaptureQueriesContext(connection) as queries:
                assert result.paid_over_cents
            return len(queries)

        before = count()
        builder = _Builder(NOW, "y")
        for number in range(3):
            row = builder.signup(f"More {number}", world.metal, [world.automatic], paid=9, held=6)
            Payout.objects.create(
                registration=row,
                payee=world.automatic,
                amount_cents=9000,
                due_at=NOW,
                status=Payout.Status.SENT,
                sent_at=NOW,
            )
        assert count() == before == 2


def describe_paying_by_hand():
    def _url(world: World) -> str:
        return reverse("billing_reconciliation_mark_paid", args=["class", world.rows["owed"].pk])

    def _refund(world: World) -> None:
        PaymentRefundFactory(registration=world.rows["owed"], amount_cents=5000, status="succeeded")

    def it_names_the_person_and_the_amount_in_every_confirm(client: Client, month: World, holder: User):
        statement = Page(client, f"instructor:{month.by_hand.pk}", month.params).html
        page = client.get(reverse("billing_transaction", args=["class", month.rows["owed"].pk])).content.decode()
        for markup in (statement, page):
            confirms = [_words(found) for found in re.findall(r"<p[^>]*data-share-confirm>(.*?)</p>", markup, re.S)]
            assert any(
                words.startswith("Mark Casey Montgomery-Lundqvist 's $70.00 paid by hand?") for words in confirms
            )
        guide = Page(client, f"tour_credit:{month.guide.pk}", month.params).html
        named = [_words(found) for found in re.findall(r"<p[^>]*data-share-confirm>(.*?)</p>", guide, re.S)]
        assert any(words.startswith("Mark Robin Vale 's $50.00 paid by credit?") for words in named)

    def it_marks_the_share_it_named(client: Client, month: World, holder: User):
        response = client.post(_url(month), {"payee": month.by_hand.pk, "cents": 7000})
        assert "Marked paid by hand." in response["HX-Trigger"]
        assert Payout.objects.get(registration=month.rows["owed"]).amount_cents == 7000

    def it_refuses_a_share_that_changed_since_the_page_loaded(client: Client, month: World, holder: User):
        _refund(month)
        response = client.post(_url(month), {"payee": month.by_hand.pk, "cents": 7000})
        assert "The amount changed since the page loaded, so nothing was marked." in response["HX-Trigger"]
        assert "reconciliation-changed" in response["HX-Trigger"]
        assert not Payout.objects.filter(registration=month.rows["owed"]).exists()

    def it_refuses_a_whole_row_whose_total_changed(client: Client, month: World, holder: User):
        [row] = [r for r in _result(month).groups[RecipientKind.INSTRUCTOR] if r.recipient_id == month.by_hand.pk]
        url = reverse("billing_reconciliation_mark_row_paid", args=["instructor", month.by_hand.pk])
        post = {**month.params, "lines": row.owed_keys_param, "cents": row.owed_now_cents}
        _refund(month)
        assert "The amount changed" in client.post(url, post)["HX-Trigger"]
        assert not Payout.objects.filter(registration=month.rows["owed"]).exists()

    def it_answers_a_post_with_no_such_amount_with_a_toast_and_marks_nothing(
        client: Client, month: World, holder: User
    ):
        """A page open since before the confirm posted its amount: htmx drops a 400, and the click would look dead."""
        [row] = [r for r in _result(month).groups[RecipientKind.INSTRUCTOR] if r.recipient_id == month.by_hand.pk]
        whole = reverse("billing_reconciliation_mark_row_paid", args=["instructor", month.by_hand.pk])
        marked = Payout.objects.filter(paid_by_hand_at__isnull=False).count()
        for cents in ({}, {"cents": "x"}, {"cents": "-1"}, {"cents": "7" * 5000}):
            for url, post in (
                (_url(month), {"payee": month.by_hand.pk}),
                (whole, {**month.params, "lines": row.owed_keys_param}),
            ):
                response = client.post(url, {**post, **cents})
                assert response.status_code == 204
                assert "The amount changed since the page loaded, so nothing was marked." in response["HX-Trigger"]
                assert "reconciliation-changed" in response["HX-Trigger"]
        assert Payout.objects.filter(paid_by_hand_at__isnull=False).count() == marked

    def it_answers_a_payee_longer_than_any_id_as_no_payee(client: Client, month: World, holder: User):
        assert client.post(_url(month), {"payee": "7" * 5000, "cents": 7000}).status_code == 400


def describe_the_actions():
    def it_offers_what_the_row_and_its_credits_offer(client: Client, month: World, holder: User):
        def items(recipient: str) -> list[str]:
            return Page(client, recipient, month.params).items()

        credits = ["Paid by Hand", "Paid by Credit"]
        assert items("pl") == items(f"guild:{month.metal.pk}") == ["View Transactions"]
        assert items(f"instructor:{month.by_hand.pk}") == ["View Transactions", "All Paid by Hand"]
        both = ["View Transactions", "All Paid by Hand", *(f"Credits: {item}" for item in credits)]
        assert items(f"orientator:{month.orientor.pk}") == both
        assert items(f"tour_credit:{month.guide.pk}") == ["View Transactions", *credits]
        PayoutAccount.objects.create(
            member=month.guide, stripe_account_id="acct_g", livemode=False, status="active", active_since=NOW
        )
        assert items(f"tour_credit:{month.guide.pk}") == ["View Transactions", "Send through Stripe", *credits]

    def it_draws_each_row_s_own_menu(client: Client, month: World, holder: User):
        page = Page(client, f"instructor:{month.by_hand.pk}", month.params)
        row = page.html.split(f'data-statement-row="class:{month.rows["marked"].pk}"', 1)[1].split("</tr>", 1)[0]
        items = [_words(item) for item in re.findall(r'role="menuitem"[^>]*>(.*?)</(?:a|button)>', row, re.S)]
        assert items == ["View Details", "Undo Paid by Hand", "Adjust Split"]

    def it_moves_the_figures_once_the_row_is_marked(client: Client, month: World, holder: User):
        key = f"orientator:{month.orientor.pk}"
        page = Page(client, key, month.params)
        assert f'hx-get="{reverse("billing_statement_pane", args=[key])}?start=' in page.html
        assert 'hx-trigger="reconciliation-changed from:body"' in page.html
        alloc = page.statement.alloc
        response = client.post(
            reverse("billing_reconciliation_mark_row_paid", args=["orientator", month.orientor.pk]),
            {**month.params, "lines": alloc.owed_keys_param, "cents": alloc.owed_now_cents},
        )
        assert "reconciliation-changed" in response["HX-Trigger"]
        pane = Page(client, key, month.params, "billing_statement_pane")
        assert "<html" not in pane.raw
        assert (pane.where["hand"], "owed" in pane.where) == (alloc.owed_now_cents, False)

    def it_is_first_in_every_row_s_menu(client: Client, month: World, holder: User):
        for tab in ("reconciliation", "credits"):
            content = client.get(_DASHBOARD, {"tab": tab, **month.params}).content.decode()
            menus = re.findall(r'role="menu"[^>]*>\s*(?:<!--.*?-->)?\s*<(?:a|button)([^>]*)>', content)
            assert menus
            assert all("data-open-statement" in first for first in menus), tab


def describe_the_way_in_and_back():
    def it_opens_for_a_member_with_no_name_on_file(client: Client, month: World, holder: User):
        Member.objects.filter(pk=month.guide.pk).update(full_legal_name="", preferred_name="")
        key = f"tour_credit:{month.guide.pk}"
        assert "Stripe fees taken from No name on file $0.00" in Page(client, key, month.params).text
        bar = client.get(_DASHBOARD, {"tab": "transactions", "recipient": key, **month.params}).content.decode()
        assert "data-open-statement" in bar

    def it_opens_from_credits_and_from_the_transactions_bar(client: Client, month: World, holder: User):
        credits = client.get(_DASHBOARD, {"tab": "credits", **month.params}).content.decode()
        for member, role in ((month.guide, "Tour and referral credits"), (month.orientor, "Orientor")):
            [link] = re.findall(
                rf'<a href="(/billing/admin/statements/tour_credit:{member.pk}/[^"]*)" class="pl-tx-open"', credits
            )
            assert client.get(html.unescape(link)).context["statement"].role == role
        key = f"guild:{month.wood.pk}"
        bar = client.get(_DASHBOARD, {"tab": "transactions", "recipient": key, **month.params}).content.decode()
        bar = bar.split("data-transactions-summary", 1)[1].split("</div>", 1)[0]
        [link] = re.findall(r'<a href="([^"]*)" data-open-statement>Open Statement</a>', bar)
        statement = client.get(html.unescape(link)).context["statement"]
        assert (statement.name, statement.dates) == (month.wood.name, "December 5 to December 20, 2026")
        nobody = client.get(_DASHBOARD, {"tab": "transactions", "recipient": "guild:999999"}).content.decode()
        assert "data-open-statement" not in nobody

    def it_reads_a_recipient_longer_than_any_id_as_none_chosen(client: Client, month: World, holder: User):
        response = client.get(_DASHBOARD, {"tab": "transactions", "recipient": f"guild:{'9' * 5000}", **month.params})
        assert response.status_code == 200
        assert response.context["transactions"].filters.recipient is None

    def it_opens_from_the_people_on_a_transaction_s_page(client: Client, month: World, holder: User):
        page = client.get(reverse("billing_transaction", args=["class", month.rows["split"].pk]))
        links = re.findall(r'<a href="(/billing/admin/statements/[^"]*)">([^<]*)</a>', page.content.decode())
        both = {f"instructor:{month.by_hand.pk}", f"instructor:{month.automatic.pk}"}
        assert {link.split("/")[4] for link, _words_ in links} == {*both, f"guild:{month.metal.pk}", "pl"}
        assert len(links) == 6  # each instructor in the money and in the payouts
        assert all(link.endswith("?month=2026-12") and client.get(link).status_code == 200 for link, _words_ in links)
        sheet = client.get(reverse("billing_transaction_print", args=["class", month.rows["split"].pk]))
        assert "/statements/" not in sheet.content.decode()

    def it_goes_up_to_the_tab_that_lists_the_row(client: Client, month: World, holder: User):
        for recipient, tab in (("pl", "reconciliation"), (f"tour_credit:{month.guide.pk}", "credits")):
            response = client.get(reverse("billing_statement", args=[recipient]), month.params)
            back = re.search(r'<a href="([^"]*)" class="pl-back"', response.content.decode())
            assert back is not None
            assert html.unescape(back[1]) == f"{_DASHBOARD}?tab={tab}&start=2026-12-05&end=2026-12-20"

    def it_keeps_the_period_bar_s_dates(client: Client, month: World, holder: User):
        page = Page(client, "pl", {"month": "2026-11"})
        assert "November 1 to November 30, 2026" in page.text
        assert 'href="?month=2026-12"' in page.html
        assert "Download CSV" not in page.text


def describe_someone_with_nothing_in_these_dates():
    def it_opens_and_says_so(client: Client, month: World, holder: User):
        page = Page(client, f"manager:{month.automatic.pk}", month.params)
        assert page.statement.is_empty
        assert "There is nothing for Alexandria Reyes in these dates." in page.text
        assert (
            "Equipment manager. December 5 to December 20, 2026. Automatic payouts on since Oct 11, 2026" in page.text
        )
        assert page.statement.others[0].text.startswith("Instructor, $")
        assert "Actions ▾" not in page.text
        sheet = Page(client, f"guild:{month.metal.pk}", {"month": "2026-02"}, "billing_statement_print")
        assert "There is nothing for" in sheet.text

    def it_still_shows_a_guild_its_voting_funds(client: Client, month: World, holder: User):
        with patch("billing.reconciliation.resolve_voting", return_value=({month.metal.pk: 100}, True, None, None)):
            page = Page(client, f"guild:{month.metal.pk}", {"month": "2026-02"})
        assert not page.statement.is_empty
        assert page.adds_up == {"total": 0, "voting": 100, "combined": 100, "fees": 0}
        assert page.rows == []

    def it_says_where_their_only_payment_went_when_it_was_refunded(client: Client, month: World, holder: User):
        """Nothing counts, so they have no row, and the payment is still theirs to find."""
        teacher = person("Tilly Shaw")
        refunded = _Builder(NOW, "z").signup("Chip Carving", month.wood, [teacher], paid=6, held=5)
        PaymentRefundFactory(registration=refunded, amount_cents=10000, status="succeeded")
        key = f"instructor:{teacher.pk}"
        for viewer in (holder, None):
            if viewer is None:
                _login(client, teacher)
            page = Page(client, key, month.params)
            assert page.statement.is_empty
            why = "omitted, refunded in full, paid on the old class site or with no share for them."
            assert f"1 transaction is not counted: {why} Show It on Transactions" in page.text
            ledger = client.get(page.statement.left_out_url).context["transactions"]
            assert [row.line.source_pk for row in ledger.rows] == [refunded.pk]
            assert ledger.total_cents == 0

    def it_says_so_of_a_guild_with_voting_funds_alone(client: Client, month: World, holder: User):
        glass = GuildFactory(name="Glass Guild")
        refunded = _Builder(NOW, "z").signup("Fusing", glass, [month.by_hand], paid=6, held=5)
        PaymentRefundFactory(registration=refunded, amount_cents=10000, status="succeeded")
        with patch("billing.reconciliation.resolve_voting", return_value=({glass.pk: 100}, True, None, None)):
            page = Page(client, f"guild:{glass.pk}", month.params)
        assert (page.statement.is_empty, page.rows, page.statement.left_out) == (False, [], 1)
        assert "1 transaction is not counted" in page.text

    def it_says_what_is_left_out_of_the_count(client: Client, month: World, holder: User):
        page = Page(client, f"instructor:{month.by_hand.pk}", month.params)
        why = "omitted, refunded in full, paid on the old class site or with no share for them."
        assert f"3 more are not counted: {why}" in page.text
        ledger = client.get(page.statement.left_out_url).context["transactions"]
        assert len(ledger.rows) == len(page.statement.rows) + 3
        TransactionAdjustment.objects.filter(source_pk=month.rows["adjusted"].pk).update(
            override_percents={"instructor": "0", "guild": "80", "pl": "20"}
        )
        assert Page(client, f"instructor:{month.by_hand.pk}", month.params).statement.left_out == 4


def describe_the_print_sheet():
    def it_holds_the_same_facts_with_no_buttons_or_links(client: Client, world: World):
        for alloc in [row for rows in _result(world).groups.values() for row in rows]:
            page = Page(client, alloc.param, world.params)
            sheet = Page(client, alloc.param, world.params, "billing_statement_print")
            assert "data-statement-print-page" in sheet.raw
            assert "<button" not in sheet.raw and "<a " not in sheet.raw
            assert "window.print()" in sheet.raw
            assert (sheet.adds_up, sheet.where) == (page.adds_up, page.where)
            for amount in [*page.statement.adds_up.amounts, *page.statement.where.amounts]:
                assert _words(html.escape(amount.label)) in sheet.text, amount
                assert amount.value in sheet.text, amount
            assert len(sheet.rows) == len(page.statement.rows)


def _scoped_result(client: Client, world: World) -> ReconciliationResult:
    """The Reports of whoever is signed in."""
    response = client.get("/billing/admin/reconciliation/table/", world.params)
    result: ReconciliationResult = response.context["reconciliation"]
    return result


def _whole(client: Client, recipient: str, world: World) -> str:
    """All three responses, whole: the page, its refresh and its print sheet."""
    return "".join(Page(client, recipient, world.params, name).raw for name in _ADDRESSES)


def describe_someone_who_sees_only_their_own():
    #: What nobody without Financials may read on any of the three responses.
    treasurer = (
        "pi_ledger",
        "tr_ledger",
        "po_ledger",
        "re_ledger",
        "keeper@example.com",
        "Past Lives keeps",
        'data-label="Stripe fee"',
        ">Stripe fee<",
        "Paid by Past Lives</span>",
        "card fees read",
        "Do not pay",
        "retrying",
        "data-recon-mark",
        "Insufficient funds",
        "guild unset",
        "payout=",
    )

    def _viewers(client: Client, world: World) -> dict[str, tuple[Member, set[str]]]:
        """Each kind of viewer and the statements that are theirs."""
        lead = _lead(client, world.metal)
        both = _lead(client, world.wood)  # leads one guild and teaches in the other
        world.rows["adjusted"].class_offering.set_instructors([world.by_hand, both])
        return {
            "lead": (lead, {f"guild:{world.metal.pk}"}),
            "lead who teaches": (both, {f"guild:{world.wood.pk}", f"instructor:{both.pk}"}),
            "instructor": (world.automatic, {f"instructor:{world.automatic.pk}"}),
            "guide": (world.guide, {f"tour_credit:{world.guide.pk}"}),
            "orientor": (world.orientor, {f"orientator:{world.orientor.pk}"}),
            "staff who may not see a fine": (_orientor_of_wood(client, world), {f"guild:{world.wood.pk}"}),
        }

    def it_equals_their_reports_row_and_tells_them_nothing_of_anyone_else(client: Client, world: World):
        viewers = _viewers(client, world)
        shown_a_fine = set()
        everyone = [
            *Member.objects.filter(
                pk__in={
                    row.recipient_id for kind, rows in _result(world).groups.items() if kind.is_producer for row in rows
                }
            )
        ]
        for who, (viewer, statements) in viewers.items():
            _login(client, viewer)
            result = _scoped_result(client, world)
            rows = {row.param: row for rows in result.groups.values() for row in rows if row.opens}
            assert set(rows) == statements, who
            for recipient, row in rows.items():
                page = Page(client, recipient, world.params)
                _holds(page, row)
                shown_a_fine |= {who for shown in page.statement.rows if shown.row.line.source_kind == "fine"}
                whole = _whole(client, recipient, world)
                for secret in treasurer:
                    assert secret not in whole, (who, recipient, secret)
                for other in everyone:
                    if other.pk != viewer.pk:
                        assert other.finance_name not in _words(whole), (who, recipient, other)
        assert shown_a_fine == {"lead who teaches"}  # the one who may fine for Wood

    def it_hides_another_instructor_s_part_and_state(client: Client, world: World):
        _login(client, world.automatic)
        page = Page(client, f"instructor:{world.automatic.pk}", world.params)
        assert any(source.startswith("Your part of the instructors' share of 2") for source in page.sources)
        assert "On its way through Stripe" in page.text
        assert page.where["on_its_way"] == 7000
        whole = _whole(client, f"instructor:{world.automatic.pk}", world)
        assert "70%" in whole  # of the classes they teach alone
        assert "even part" not in whole
        assert "Past Lives pays any Stripe card fee. It never comes out of your share." in whole
        assert page.items() == ["View Transactions"]
        assert all(amount.url == "" for amount in page.statement.where.amounts)

    def it_lists_a_lead_s_tab_purchases_and_no_payout(client: Client, world: World):
        _lead(client, world.metal)
        page = Page(client, f"guild:{world.metal.pk}", world.params)
        [tab] = [source for source in page.sources if "on a tab" in source]
        assert tab == "Share of 2 tab purchases | People paid $30.00. Each item on a tab has its own split | $30.00"
        assert "$80.00" not in page.text
        assert all(row.badge is None for row in page.statement.rows)

    def it_never_links_a_name_that_would_not_open(client: Client, world: World):
        """A cubby's payee is on the Reports of the guild's lead, but the statement is that person's own."""
        _lead(client, world.wood)
        table = client.get(_DASHBOARD, {"tab": "reconciliation", **world.params}).content.decode()
        assert "Jordan Pike" in table
        links = {html.unescape(link) for link in re.findall(r'"(/billing/admin/statements/[^"]*)"', table)}
        assert links and all(client.get(link).status_code == 200 for link in links)
        [payee] = _result(world).groups[RecipientKind.CUBBY_PAYEE]
        assert not any(payee.param in link for link in links)
        assert client.get(reverse("billing_statement", args=[payee.param])).status_code == 404
        bar = client.get(_DASHBOARD, {"tab": "transactions", "recipient": payee.param, **world.params})
        assert "data-open-statement" not in bar.content.decode()
        for page in ("cubby", "orientation"):
            kind = {"cubby": "cubby", "orientation": "orientation"}[page]
            response = client.get(reverse("billing_transaction", args=[kind, world.rows[page].pk]))
            for link in re.findall(r'"(/billing/admin/statements/[^"]*)"', response.content.decode()):
                assert client.get(html.unescape(link)).status_code == 200, link

    def it_opens_a_cubby_payee_their_own(client: Client, world: World):
        payee = Member.objects.get(full_legal_name="Jordan Pike")
        world.wood.guild_lead = payee
        world.wood.save(update_fields=["guild_lead"])
        _login(client, payee)
        [row] = _scoped_result(client, world).groups[RecipientKind.CUBBY_PAYEE]
        _holds(Page(client, row.param, world.params), row)

    @pytest.mark.parametrize("name", _ADDRESSES)
    def it_says_what_reports_leaves_out_of_their_own(client: Client, world: World, name: str):
        """An artist's sales, and what an Orientor earned for a guild they do not run, are owed to them all the same."""

        def says(viewer: Member, kind: str) -> str:
            _login(client, viewer)
            response = client.get(reverse(name, args=[f"{kind}:{viewer.pk}"]), world.params)
            found = re.search(r"data-statement-covers>(.*?)</p>", response.content.decode(), re.S)
            return _words(found[1]) if found else ""

        BillingSettings.objects.update(piece_sales_enabled=True)
        every = "The Payouts tab in Settings lists your payouts from the last 60 days, in every role."
        linked = "" if name == "billing_statement_print" else " Open Payouts"
        start = "This covers what Reports shows you."
        orientor = says(world.orientor, "orientator")
        gone = "It leaves out orientations you gave for a guild you do not lead or staff, or for no guild."
        assert orientor == f"{start} {gone} {every}{linked}"
        assert says(world.automatic, "instructor").startswith(
            f"{start} It leaves out payments for a class you no longer teach. {every}"
        )
        assert "tour and referral credits alone" in says(world.guide, "tour_credit")
        sell = "Sell Your Work lists each sale with your share."
        shop = "" if name == "billing_statement_print" else " Open Sell Your Work"
        # Nothing of theirs is listed, and it is said all the same: whether there is any is not told.
        nothing = says(world.automatic, "artist")
        assert nothing == f"{start} It leaves out every piece sale. {sell} {every}{shop}{linked}"
        assert "$" not in nothing
        BillingSettings.objects.update(connect_enabled=False)
        assert says(world.orientor, "orientator") == f"{start} {gone}"
        BillingSettings.objects.update(piece_sales_enabled=False)
        assert says(world.automatic, "artist") == f"{start} It leaves out every piece sale."

    @pytest.mark.parametrize("kind", ["orientator", "manager"])
    def it_leaves_out_what_belongs_to_no_guild_even_for_who_leads_them_all(client: Client, world: World, kind: str):
        """Equipment and orientations can be nobody's; the note says so, since no guild they lead brings them in."""
        payee = {"orientator": world.orientor, "manager": Member.objects.get(full_legal_name="Morgan Diaz")}[kind]
        Guild.objects.update(guild_lead=payee)
        _login(client, payee)
        mine = {"orientator": 10250, "manager": 2100}[kind]
        key = f"{kind}:{payee.pk}"
        assert Page(client, key, world.params).statement.alloc.total_cents == mine
        OrientationBooking.objects.update(guild=None)
        Equipment.objects.update(guild=None)
        page = Page(client, key, world.params)
        assert page.statement.alloc.total_cents < mine
        says = {"orientator": "or for no guild.", "manager": "or of equipment with no guild."}[kind]
        assert f"a guild you do not lead or staff, {says}" in page.text

    def it_lists_no_share_reports_leaves_out(world: World):
        """A lead who no longer teaches: the classes they taught are their guild's, and Reports has no row for their pay."""
        scope = PaymentsScope(everything=False, guild_ids=frozenset({world.wood.pk}), member_id=world.by_hand.pk)
        key = ("instructor", world.by_hand.pk)
        assert scope.opens_statement(key)
        result = scope.scope_reconciliation(_result(world))
        assert any(key in line.shares for line in result.lines)
        ledger = build_transactions(result, Filters(recipient=key, everything=True), scope=scope)
        assert (ledger.rows, ledger.left_out) == ([], 0)

    def it_takes_why_a_fee_is_unread_off_their_lines(client: Client, world: World):
        """What Stripe kept, and why it is not known, is the treasurer's."""
        _login(client, world.automatic)
        lines = {(line.source_kind, line.source_pk): line for line in _scoped_result(client, world).lines}
        whole = next(ln for ln in _result(world).lines if ln.source_pk == world.rows["automatic"].pk)
        assert whole.unread_fee is not None
        assert lines["class", world.rows["automatic"].pk].unread_fee is None
        assert all(line.unread_fee is None for line in lines.values())

    def it_shows_there_what_it_says_is_there(client: Client, world: World):
        """The orientation Reports leaves out of their row is on the Payouts tab, and the sale is on Sell Your Work."""
        BillingSettings.objects.update(piece_sales_enabled=True)
        _login(client, world.orientor)
        page = Page(client, f"orientator:{world.orientor.pk}", world.params)
        assert page.statement.alloc.total_cents == 5000  # the credit alone
        links = re.findall(r'<a href="([^"]*)" class="pl-tx-open">Open Payouts</a>', page.html)
        assert "$52.50" in client.get(html.unescape(links[0])).content.decode()
        type(world.rows["own_credit"]).objects.filter(pk=world.rows["own_credit"].pk).update(earner=world.artist)
        _login(client, world.artist)
        page = Page(client, f"artist:{world.artist.pk}", world.params)
        links = re.findall(r'<a href="([^"]*)" class="pl-tx-open">Open Sell Your Work</a>', page.html)
        assert "Your share: $21.51" in client.get(html.unescape(links[0])).content.decode()

    def it_tells_neither_a_lead_nor_a_holder_of_financials_that(client: Client, world: World):
        assert "data-statement-covers" not in Page(client, f"artist:{world.artist.pk}", world.params).raw
        _lead(client, world.metal)
        assert "data-statement-covers" not in Page(client, f"guild:{world.metal.pk}", world.params).raw

    def it_builds_no_audit_report_for_them(client: Client, world: World):
        _login(client, world.automatic)
        with patch("billing.reconciliation.ReconciliationResult.audit_report", side_effect=AssertionError):
            Page(client, f"instructor:{world.automatic.pk}", world.params)

    def it_says_reports_holds_nothing_when_it_does(client: Client, world: World):
        _login(client, world.automatic)
        page = Page(client, f"manager:{world.automatic.pk}", world.params)
        assert "Reports holds nothing for Alexandria Reyes in these dates." in page.text

    def it_gives_an_admin_without_financials_their_own_and_no_more(client: Client, world: World):
        user = User.objects.create_superuser(username="desk", password="pass", email="desk@example.com")
        client.force_login(user)
        world.metal.guild_lead = user.member  # type: ignore[attr-defined]
        world.metal.save(update_fields=["guild_lead"])
        assert Page(client, f"guild:{world.metal.pk}", world.params).items() == ["View Transactions"]
        for recipient in ("pl", f"guild:{world.wood.pk}", f"instructor:{world.by_hand.pk}"):
            assert client.get(reverse("billing_statement", args=[recipient])).status_code == 404


def describe_an_address_that_opens_nothing():
    @pytest.mark.parametrize("name", _ADDRESSES)
    def it_answers_404_alike_for_a_missing_one_and_someone_else_s(client: Client, world: World, name: str):
        def refused(recipient: str) -> None:
            response = client.get(reverse(name, args=[recipient]), world.params)
            assert response.status_code == 404, recipient

        for recipient in (
            f"instructor:{'9' * 5000}",
            f"guild:{'9' * 19}",
            "instructor:999999",
            "nonsense",
            "nobody:1",
            "pl:1",
            "instructor:",
        ):
            refused(recipient)
        others = ["pl", f"guild:{world.wood.pk}", f"instructor:{world.by_hand.pk}", f"tour_credit:{world.guide.pk}"]
        _lead(client, world.metal)
        for recipient in ("guild:999999", *others):
            refused(recipient)
        _login(client, person("Plain Member"))
        for recipient in (*others, f"instructor:{Member.objects.get(full_legal_name='Plain Member').pk}"):
            refused(recipient)
        client.logout()
        assert client.get(reverse(name, args=["pl"])).status_code == 302


def describe_the_queries():
    def _count(client: Client, recipient: str, world: World) -> int:
        with CaptureQueriesContext(connection) as queries:
            Page(client, recipient, world.params)
        return len(queries)

    def it_reads_no_more_for_a_longer_month(client: Client, world: World):
        recipients = [
            "pl",
            f"guild:{world.metal.pk}",
            f"instructor:{world.by_hand.pk}",
            f"tour_credit:{world.guide.pk}",
        ]
        for recipient in recipients:
            _count(client, recipient, world)  # settings and content types cached
        before = [_count(client, recipient, world) for recipient in recipients]
        builder = _Builder(NOW, "y")
        for number in range(3):
            builder.signup(f"More {number}", world.metal, [world.by_hand, world.automatic], paid=9, held=6)
            builder.sale(world.artist, f"Mug {number}", sold=6)
            builder.tour_credit(world.guide, f"Sage Holm {number}", recorded=5)
        assert [_count(client, recipient, world) for recipient in recipients] == before


def describe_a_frozen_month():
    def it_reads_the_voting_funds_the_snapshot_froze(client: Client, month: World, holder: User):
        with patch("billing.reconciliation._project_voting") as project:
            project.return_value.cents_by_guild = {month.metal.pk: 4200}
            project.return_value.to_dict.return_value = None
            window = {"period_start": datetime(2026, 11, 1).date(), "period_end": datetime(2026, 11, 30).date()}
            ReconciliationSnapshot.take(**window)
        page = Page(client, f"guild:{month.metal.pk}", {"month": "2026-11"})
        assert page.adds_up["voting"] == 4200
        assert "As frozen in the snapshot taken December 20, 2026" in page.text
