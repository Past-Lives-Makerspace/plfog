"""#1897 part 1: the Payments Dashboard's money tabs, their search, and numbers that open the rows they count.

One seeded makerspace (``ledger_world``) holds every kind of reconciliation line and every reason one is listed without
being counted. The specs walk it as each kind of viewer.
"""

from __future__ import annotations

import csv
import html
import io
import re
from datetime import UTC, date, datetime, timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from billing.dashboard import DashboardPeriod, reconciliation_tiles
from billing.ledger_search import LedgerSearch
from billing.models import BillingSettings, Fine, FineSplit, Payout, ReconciliationSnapshot, TransactionAdjustment
from billing.payouts import mark_paid_by_hand
from billing.reconciliation import RecipientKey, RecipientKind, build_reconciliation, parse_recipient
from billing.scope import PaymentsScope
from billing.spec.financials import give_financials
from billing.transactions_panel import PAYOUTS, SOURCES, Filters, TransactionRow, build_transactions
from classes.models import Registration
from membership.models import Guild, Member
from sell.models import Piece
from tests.billing.ledger_world import World, build_world
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 18, 0, tzinfo=UTC)
_DASHBOARD = "/billing/admin/dashboard/"


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture
def world() -> World:
    return build_world(NOW)


def _login(client: Client, member: Member) -> None:
    """Sign ``member`` in, giving them an account when they have none."""
    if member.user is None:
        username = f"viewer{member.pk}"
        user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
        Member.objects.filter(user=user).delete()
        Member.objects.filter(pk=member.pk).update(user=user, status=Member.Status.ACTIVE)
        member.refresh_from_db()
    assert member.user is not None
    client.force_login(member.user)


@pytest.fixture
def holder(client: Client, world: World) -> User:
    user = give_financials(
        User.objects.create_superuser(username="keeper", password="pass", email="keeper@example.com")
    )
    client.force_login(user)
    return user


def _get(client: Client, tab: str, world: World, **query: Any) -> Any:
    response = client.get(_DASHBOARD, {"tab": tab, **world.params, **query})
    assert response.status_code == 200, (tab, query)
    return response


def _body(client: Client, tab: str, world: World, **query: Any) -> str:
    """The tab itself, without the site's chrome."""
    text: str = _get(client, tab, world, **query).content.decode()
    return text.split('class="pl-dashboard"', 1)[1].split('id="tab-detail-modal"', 1)[0]


def _keys(response: Any) -> list[tuple[str, int]]:
    return [(row.line.source_kind, row.line.source_pk) for row in response.context["transactions"].rows]


def _drawn(client: Client, url: str) -> list[str]:
    """Every row the link draws, walking its pages."""
    rows: list[str] = []
    page = 1
    while True:
        response = client.get(f"{url}&page={page}")
        assert response.status_code == 200, url
        assert response.context["active_tab"] == "transactions"
        rows += re.findall(r'data-transaction="([^"]+)"', response.content.decode())
        if not response.context["transactions_page"].has_next():
            return rows
        page += 1


_COUNT = re.compile(r'<a href="([^"]+)" class="pl-tx-count"[^>]*>(\d+)</a>')


def _counts(page: str) -> list[tuple[str, int]]:
    """Every count drawn as a link, as (its url, the number on it)."""
    return [(html.unescape(url), int(number)) for url, number in _COUNT.findall(page)]


def _csv(client: Client, name: str, world: World, **query: Any) -> list[list[str]]:
    response = client.get(reverse(name), {**world.params, **query})
    assert response.status_code == 200
    return list(csv.reader(io.StringIO(b"".join(response.streaming_content).decode())))  # type: ignore[attr-defined]


def _instructor_of(world: World) -> Member:
    return world.automatic


def _lead_of(world: World) -> Member:
    lead: Member = MemberFactory(full_legal_name="Wood Lead", preferred_name="")
    Guild.objects.filter(pk=world.wood.pk).update(guild_lead=lead)
    return lead


def _metal_lead_of(world: World) -> Member:
    """Leads the guild whose tab charge holds two of its purchases, one charge and two rows for them."""
    lead: Member = MemberFactory(full_legal_name="Metal Lead", preferred_name="")
    Guild.objects.filter(pk=world.metal.pk).update(guild_lead=lead)
    return lead


def _guide_of(world: World) -> Member:
    return world.guide


def _wood_staff_of(world: World, **standing: str) -> Member:
    staff: Member = MemberFactory(full_legal_name="Wood Staff", preferred_name="")
    GuildStaffMembershipFactory(guild=world.wood, member=staff, **standing)
    return staff


def _orientor_of(world: World) -> Member:
    """Staffs the guild a fine was written for, and may not see it (#1676)."""
    return _wood_staff_of(world, role="orienter")


SCOPED = {
    "instructor": _instructor_of,
    "wood lead": _lead_of,
    "metal lead": _metal_lead_of,
    "wood orientor": _orientor_of,
    "guide": _guide_of,
}


def describe_the_number_and_the_rows_it_opens():
    def it_seeds_every_source_and_every_kind_of_recipient(world: World):
        result = build_reconciliation(window=world.window)
        assert {line.source_kind for line in result.lines} == set(SOURCES)
        assert all(result.groups[kind] for kind in RecipientKind)
        assert {line.source_kind for line in result.due_earlier_lines} == {"class", "tour_credit"}

    def it_opens_exactly_the_rows_counted_for_every_row_of_every_table(client: Client, world: World, holder: User):
        response = _get(client, "reconciliation", world)
        tables = response.context["reconciliation_tables"]
        counted = [row.transaction_count for _kind, _heading, rows in tables for row in rows]
        links = _counts(response.content.decode())
        assert [number for _url, number in links] == [count for count in counted if count]
        assert len(links) == 11
        amounts = [row.total_cents for _kind, _heading, rows in tables for row in rows if row.transaction_count]
        for (url, number), amount in zip(links, amounts, strict=True):
            assert len(_drawn(client, url)) == number, url
            assert client.get(url).context["transactions"].total_cents == amount, url

    def it_counts_the_fee_a_refunded_piece_leaves_past_lives_short(world: World):
        result = build_reconciliation(window=world.window)
        [past_lives] = result.groups[RecipientKind.PL]
        line = next(
            line
            for line in result.lines
            if line.source_pk == world.rows["piece_refunded"].pk and line.source_kind == "piece"
        )
        assert line.shares[("pl", None)] == -140
        assert line.counts_for(("pl", None))
        assert not line.counts_for(("artist", world.artist.pk))  # nothing left for them: a zero share is not counted
        lines = [ln for ln in result.lines if ln.counts_for(("pl", None))]
        assert past_lives.transaction_count == len(lines)
        assert past_lives.total_cents == sum(ln.shares[("pl", None)] for ln in lines)
        frozen = next(group for group in result.to_snapshot_dict()["groups"] if group["kind"] == "pl")
        assert frozen["rows"][0]["transaction_count"] == len(lines)

    def it_opens_exactly_the_rows_counted_for_each_source_too(client: Client, world: World, holder: User):
        """Narrowing a recipient to each source in turn loses and repeats nothing."""
        response = _get(client, "reconciliation", world)
        for url, number in _counts(response.content.decode()):
            by_source = [_drawn(client, f"{url}&source={source}") for source in SOURCES]
            assert sum(len(rows) for rows in by_source) == number, url

    def it_opens_the_credits_a_member_s_number_counts_the_ones_due_from_before_included(
        client: Client, world: World, holder: User
    ):
        response = _get(client, "credits", world)
        rows = response.context["reconciliation"].tour_credit_rows
        links = _counts(response.content.decode())
        assert sorted(number for _url, number in links) == sorted(row.count for row in rows) == [1, 2]
        for url, number in links:
            drawn = _drawn(client, url)
            assert len(drawn) == number
            assert all(key.startswith("tour_credit:") for key in drawn)

    @pytest.mark.parametrize("viewer", sorted(SCOPED))
    def it_holds_for_every_scoped_viewer(client: Client, world: World, viewer: str):
        _login(client, SCOPED[viewer](world))
        for tab in ("reconciliation", "credits"):
            if client.get(_DASHBOARD, {"tab": tab}).status_code == 403:
                assert viewer != "guide" and tab == "credits"
                continue
            for url, number in _counts(_get(client, tab, world).content.decode()):
                assert len(_drawn(client, url)) == number, (viewer, url)
            if tab == "reconciliation":
                response = _get(client, tab, world)
                rows = [
                    r for _k, _h, rows in response.context["reconciliation_tables"] for r in rows if r.transaction_count
                ]
                for (url, _number), row in zip(_counts(response.content.decode()), rows, strict=True):
                    assert client.get(url).context["transactions"].total_cents == row.total_cents, (viewer, row.label)

    def it_counts_a_lead_s_purchases_and_not_the_charge_that_carried_them(client: Client, world: World):
        _login(client, _metal_lead_of(world))
        response = _get(client, "transactions", world, recipient=f"guild:{world.metal.pk}", source="tab")
        assert len(response.context["transactions"].rows) == 2  # two Metal purchases on one tab charge

    def it_draws_a_zero_as_a_plain_number(client: Client, holder: User, world: World):
        """An instructor paid nothing in these dates, whose share paid earlier fell due in them."""
        day = NOW - timedelta(days=11)  # the day the Knife Making share fell due, before anything else of theirs
        window = {"start": day.date().isoformat(), "end": day.date().isoformat()}
        page = client.get(_DASHBOARD, {"tab": "reconciliation", **window}).content.decode()
        row = page.split(f'data-recon-row="instructor:{world.by_hand.pk}"')[1].split("</tr>")[0]
        assert "<span data-recon-count>0</span>" in row
        assert "pl-tx-count" not in row
        assert "data-recon-view-transactions" not in row
        assert "data-recon-mark-all" in row  # what it owes can still be paid

    def it_says_what_the_number_leaves_out_and_shows_it_on_request(client: Client, world: World, holder: User):
        key = f"instructor:{world.by_hand.pk}"
        counted = _get(client, "transactions", world, recipient=key)
        everything = _get(client, "transactions", world, recipient=key, show="all")
        left_out = {("class", world.rows[name].pk) for name in ("earlier", "omitted", "refunded", "old_site")}
        assert set(_keys(everything)) - set(_keys(counted)) == left_out
        assert counted.context["transactions"].left_out == 4
        assert "4 more are not counted here" in counted.content.decode()
        assert "data-transactions-everything" in everything.content.decode()
        # The omitted and old site lines carry a share and add nothing to the total.
        assert everything.context["transactions"].total_cents == counted.context["transactions"].total_cents + 7000


def describe_the_payout_filter():
    _COLUMNS = {
        "owed": "owed_now_cents",
        "due": "not_due_cents",
        "sent": "stripe_cents",
        "retrying": "retrying_cents",
        "hand": "paid_by_hand_cents",
    }

    def it_totals_the_column_it_is_named_for_on_every_producer_row(world: World):
        result = build_reconciliation(window=world.window)
        scope = PaymentsScope(everything=True)
        checked = set()
        for kind in RecipientKind:
            if not kind.is_producer or kind is RecipientKind.TOUR_CREDIT:
                continue
            for row in result.groups[kind]:
                for payout, column in _COLUMNS.items():
                    filters = Filters.from_params({"recipient": row.param, "payout": payout})
                    ledger = build_transactions(result, filters, scope=scope)
                    assert ledger.total_cents == getattr(row, column), (row.label, payout)
                    if ledger.rows:
                        checked.add(payout)
        assert checked == set(_COLUMNS)

    def it_lists_only_lines_with_a_share_in_that_state(world: World):
        result = build_reconciliation(window=world.window)
        ledger = build_transactions(
            result, Filters.from_params({"payout": "hand"}), scope=PaymentsScope(everything=True)
        )
        assert [row.line.source_pk for row in ledger.rows] == [world.rows["marked"].pk]
        sent = build_transactions(result, Filters.from_params({"payout": "sent"}), scope=PaymentsScope(everything=True))
        assert not any(row.earlier for row in sent.rows)

    def it_offers_no_payout_state_for_a_guild_and_never_shows_another_s(client: Client, world: World, holder: User):
        body = _body(client, "transactions", world, recipient=f"guild:{world.metal.pk}", payout="owed")
        assert 'id="transactions-payout"' not in body
        assert "data-line-payout-state" not in body
        rows = len(re.findall(r'data-transaction="', body))
        assert rows == body.count("data-transaction-payout-words>Guild share<") > 0

    def it_names_what_past_lives_keeps(client: Client, world: World, holder: User):
        body = _body(client, "transactions", world, recipient="pl")
        assert "for Past Lives</strong>" in body
        assert "data-transaction-payout-words>Stays with Past Lives<" in body


def describe_what_a_row_says():
    def _row(client: Client, world: World, name: str, **query: Any) -> str:
        source = {"tab": "tab", "own_credit": "tour_credit", "piece_refunded": "piece"}.get(name, "class")
        body = _body(client, "transactions", world, **query)
        return body.split(f'data-transaction="{source}:{world.rows[name].pk}"')[1].split("</tr>")[0]

    def it_keeps_everything_transaction_detail_showed(client: Client, world: World, holder: User):
        assert "$100.00 refunded" in _row(client, world, "refunded")
        assert "$0.00 net" in _row(client, world, "refunded")
        assert "Nothing to pay" in _row(client, world, "refunded")
        assert "$25.00 refunded" in _row(client, world, "part_refunded")
        assert "$75.00 net" in _row(client, world, "part_refunded")
        assert "Stripe fee $3.20" in _row(client, world, "owed")
        assert "Stripe fee not read yet" in _row(client, world, "automatic")
        credit = _row(client, world, "credit")
        assert "$60.00 card" in credit and "$40.00 credit" in credit and "Stripe fee $3.20 on the card part" in credit
        cash = _row(client, world, "cash")
        assert "all by hand" in cash and "No card charge" in cash
        assert "data-recon-adjusted" in _row(client, world, "adjusted")
        omitted = _row(client, world, "omitted")
        assert "data-recon-omitted-line" in omitted and "Not counted" in omitted
        assert "Drupal / pre-CMS" in _row(client, world, "old_site")
        assert "guild unset -&gt; Past Lives" in _row(client, world, "no_guild")
        assert "Paid earlier, fell due in these dates" in _row(client, world, "earlier")
        assert "Card fee $1.11" in _row(client, world, "piece_refunded")
        assert "−$1.40 net" in _row(client, world, "piece_refunded")
        assert "No payment" in _row(client, world, "own_credit")

    def it_gives_a_class_two_instructors_split_a_payout_each(client: Client, world: World, holder: User):
        row = _row(client, world, "split")
        assert row.count("data-line-payout-state=") == 2
        assert f"{world.by_hand.finance_name}</span>" in row and f"{world.automatic.finance_name}</span>" in row
        mine = _row(client, world, "split", recipient=f"instructor:{world.automatic.pk}")
        assert mine.count("data-line-payout-state=") == 1
        assert "$84.00" in mine

    def it_names_the_guilds_a_tab_charge_goes_to(client: Client, world: World, holder: User):
        row = _row(client, world, "tab")
        assert world.metal.name in row and world.wood.name in row
        assert "Guild share" in row

    def it_lists_the_newest_first_a_page_at_a_time(client: Client, world: World, holder: User, monkeypatch: Any):
        monkeypatch.setattr("billing.dashboard.PER_PAGE", 10)
        first = _get(client, "transactions", world, payout="owed")
        days = [row.line.date for row in first.context["transactions"].rows]
        assert days == sorted(days, reverse=True)
        everyone = _get(client, "transactions", world)
        assert "Page 1 of 3" in everyone.content.decode()
        assert f"tab=transactions&amp;start={world.params['start']}" in everyone.content.decode()
        assert everyone.content.decode().count("data-transaction=") == 10


def describe_the_row_menus():
    def _menu(client: Client, world: World, name: str, source: str = "class") -> str:
        body = _body(client, "transactions", world)
        return body.split(f'data-transaction="{source}:{world.rows[name].pk}"')[1].split("</tr>")[0]

    def it_offers_only_what_will_work_on_a_transaction(client: Client, world: World, holder: User):
        owed = _menu(client, world, "owed")
        assert "data-recon-mark-paid" in owed and "data-recon-adjust " not in owed
        assert ">Adjust Split</button>" in owed
        ahead = _menu(client, world, "ahead")
        assert "data-recon-mark-paid" not in ahead and ">Adjust Split</button>" in ahead
        assert "data-recon-mark-paid" not in _menu(client, world, "failing")
        marked = _menu(client, world, "marked")
        assert "data-recon-undo-paid" in marked and "data-recon-mark-paid" not in marked
        omitted = _menu(client, world, "omitted")
        assert "data-recon-undo-omit" in omitted and ">Adjust Split</button>" not in omitted
        # Its own page is all there is to open (#1897 part 2): no money action.
        assert re.findall(r'role="menuitem"[^>]*>([^<]+)</', _menu(client, world, "old_site")) == ["View Details"]
        assert ">Omit</button>" in _menu(client, world, "tab", "tab")
        for name, source, items in (
            ("piece_refunded", "piece", ["View Details"]),
            # Its labor and parts are owed by hand, and it is never adjusted.
            ("fine", "fine", ["Parker Lane Paid by Hand", "Wes Holm Paid by Hand", "View Details"]),
        ):
            only = re.findall(r'role="menuitem"[^>]*>([^<]+)</', _menu(client, world, name, source))
            assert sorted(only) == sorted(items), name
        credit = _menu(client, world, "own_credit", "tour_credit")
        assert ">Paid by Credit</button>" in credit and ">Adjust Split</button>" not in credit
        assert "data-tour-credit-send" not in credit  # Stripe cannot pay this earner

    def it_refuses_to_adjust_an_old_class_site_signup(client: Client, world: World, holder: User):
        pk = world.rows["old_site"].pk
        assert client.get(reverse("billing_reconciliation_adjust_form", args=["class", pk])).status_code == 404
        assert (
            client.post(reverse("billing_reconciliation_adjust", args=["class", pk]), {"is_omitted": "on"}).status_code
            == 404
        )
        assert not TransactionAdjustment.objects.filter(source_kind="class", source_pk=pk).exists()

    def it_posts_each_item_to_the_endpoint_it_always_had(client: Client, world: World, holder: User):
        pk = world.rows["owed"].pk
        body = _body(client, "transactions", world)
        for name in ("billing_reconciliation_mark_paid", "billing_reconciliation_adjust_form"):
            assert reverse(name, args=["class", pk]) in body
        assert reverse("billing_reconciliation_undo_paid", args=["class", world.rows["marked"].pk]) in body
        assert reverse("billing_reconciliation_clear", args=["class", world.rows["omitted"].pk]) in body

    def it_moves_a_payment_s_refund_into_its_menu(client: Client, world: World, holder: User):
        body = _body(client, "payments", world)

        def row(source: str, name: str) -> str:
            return body.split(f'data-payment="{source}:{world.rows[name].pk}"')[1].split("</tr>")[0]

        form = reverse("classes:admin_registration_refund_form", args=[world.rows["owed"].pk])
        assert form in row("class", "owed") and ">Refund</button>" in row("class", "owed")
        assert ">Refund</button>" not in row("class", "refunded")  # nothing left to send back
        assert ">Refund</button>" not in row("cubby", "cubby")
        assert "data-payments-open-tab" in row("tab", "tab") and ">Open in Stripe</a>" in row("tab", "tab")
        assert ">Refund in Stripe</a>" in row("certificate", "certificate")
        assert "All sales are final" in row("piece", "piece")
        # A fine's money goes back only by changing the fine (#1676).
        for source in ("piece", "fine"):
            assert re.findall(r'role="menuitem"[^>]*>([^<]+)</', row(source, source)) == ["View Details"], source

    def it_gives_a_scoped_viewer_no_money_action_on_any_tab(client: Client, world: World):
        lead = _lead_of(world)
        _login(client, lead)
        for tab in ("payments", "transactions", "reconciliation"):
            body = _body(client, tab, world)
            for marker in ("open-confirm", "hx-post", "refund/form", "adjust/", "snapshots/"):
                assert marker not in body, (tab, marker)


def describe_where_each_section_lives():
    _SECTIONS = {
        "data-payments-filters": "payments",
        "data-transactions-filters": "transactions",
        "data-recon-group": "reconciliation",
        "data-payouts-attention": "reconciliation",
        "data-recon-tab-payouts": "reconciliation",
        "data-recon-pre-cms-subtotal": "reconciliation",
        "data-tour-credits": "credits",
        "data-recon-gift": "credits",
        "data-snapshots": "snapshots",
        "data-take-snapshot": "snapshots",
    }

    def it_draws_each_on_its_own_tab_and_no_other(client: Client, world: World, holder: User):
        bodies = {tab: _body(client, tab, world) for tab in set(_SECTIONS.values())}
        for marker, home in _SECTIONS.items():
            assert [tab for tab, body in bodies.items() if marker in body] == [home], marker

    def it_leaves_guild_payout_out_when_no_tab_paid_anyone(client: Client, holder: User, world: World):
        page = client.get(_DASHBOARD, {"tab": "reconciliation", "start": "2026-01-01", "end": "2026-01-31"})
        assert "data-recon-tab-payouts" not in page.content.decode()
        assert "No payments to reconcile in this window." in page.content.decode()

    def it_tells_someone_with_payments_and_no_share_that_they_have_none(client: Client, world: World):
        """A second instructor added after the payout was recorded sees the payment, and owns none of it."""
        late: Member = MemberFactory(full_legal_name="Late Joiner", preferred_name="")
        offering = world.rows["marked"].class_offering
        offering.set_instructors([world.by_hand, late])
        _login(client, late)
        response = _get(client, "reconciliation", world)
        assert len(response.context["reconciliation"].lines) == 1
        body = response.content.decode()
        assert "You have no share of the payments in these dates." in body
        assert "No payments for your guilds or classes" not in body
        [link] = re.findall(r'<a href="([^"]+)">See Them on Transactions</a>', body)
        assert _drawn(client, html.unescape(link)) == [f"class:{world.rows['marked'].pk}"]
        empty = client.get(_DASHBOARD, {"tab": "reconciliation", "month": "2026-03"}).content.decode()
        assert "No payments for your guilds or classes in these dates." in empty

    def it_never_says_no_payments_above_the_old_class_site_s_card(client: Client, world: World, holder: User):
        old = world.rows["old_site"]
        Registration.objects.filter(pk=old.pk).update(confirmed_at=datetime(2026, 2, 10, 20, tzinfo=UTC))
        page = client.get(_DASHBOARD, {"tab": "reconciliation", "month": "2026-02"}).content.decode()
        assert "data-recon-pre-cms-subtotal" in page and "$100.00" in page
        assert "No payments to reconcile" not in page and "data-recon-empty" not in page

    def it_points_a_member_with_credits_alone_to_the_credits_tab(client: Client, world: World):
        _login(client, world.guide)
        assert 'data-recon-empty="credits"' in _body(client, "reconciliation", world)

    def it_still_opens_an_old_reconciliation_link_and_its_retired_address(client: Client, world: World, holder: User):
        old = client.get("/billing/admin/reports/", {"start": "2026-11-01", "show": "reconciliation.mark-paid"})
        assert old.status_code == 301
        assert parse_qs(urlsplit(old["Location"]).query) == {
            "tab": ["reconciliation"],
            "start": ["2026-11-01"],
            "end": ["2026-12-20"],
            "show": ["reconciliation.mark-paid"],
        }
        assert client.get(old["Location"]).context["active_tab"] == "reconciliation"

    def it_sends_the_digest_s_credit_link_to_the_credits_tab(client: Client, world: World, holder: User):
        credit = world.rows["own_credit"]
        response = client.get(reverse("billing_reconciliation_tour_credit", args=[credit.pk]), follow=True)
        assert response.redirect_chain[0][0].endswith(f"#tour-credit-{credit.pk}")
        assert response.context["active_tab"] == "credits"
        assert f'id="tour-credit-{credit.pk}"' in response.content.decode()


def describe_who_may_open_what():
    _URLS = {
        "transactions": ("billing_admin_transactions_table", "billing_admin_transactions_csv"),
        "reconciliation": ("billing_admin_reconciliation_table", "billing_admin_reconciliation_csv"),
        "credits": ("billing_admin_credits_table",),
        "snapshots": (),
    }

    def _opens(client: Client) -> set[str]:
        """The tabs that open; each one's refresh and export must answer as the tab does."""
        found = set()
        for tab, names in _URLS.items():
            status = client.get(_DASHBOARD, {"tab": tab}).status_code
            assert {client.get(reverse(name)).status_code for name in names} <= {status}, tab
            if status == 200:
                found.add(tab)
        return found

    def it_opens_them_all_to_a_holder_of_financials(client: Client, world: World, holder: User):
        assert _opens(client) == {"transactions", "reconciliation", "credits", "snapshots"}

    def it_opens_transactions_and_reports_to_a_guild_lead_and_an_instructor(client: Client, world: World):
        for member in (_lead_of(world), world.automatic):
            _login(client, member)
            assert _opens(client) == {"transactions", "reconciliation"}

    def it_opens_credits_to_someone_who_earned_one(client: Client, world: World):
        _login(client, world.guide)
        assert _opens(client) == {"transactions", "reconciliation", "credits"}
        body = _body(client, "credits", world)
        assert "Robin Vale" in body
        assert world.orientor.finance_name not in body
        assert "data-recon-gift" not in body

    def it_gives_an_admin_without_financials_their_own_share_and_no_snapshots(client: Client, world: World):
        client.force_login(User.objects.create_superuser(username="noshare", password="pass", email="n@example.com"))
        assert _opens(client) == {"transactions", "reconciliation"}
        assert _keys(_get(client, "transactions", world)) == []

    def it_refuses_a_plain_member(client: Client, world: World):
        _login(client, MemberFactory())
        assert _opens(client) == set()

    def it_leaves_credits_out_for_a_holder_until_there_is_one(client: Client):
        BillingSettings.load()
        user = give_financials(User.objects.create_superuser(username="fresh", password="pass", email="f@example.com"))
        client.force_login(user)
        response = client.get(_DASHBOARD, {"tab": "credits"})
        assert response.status_code == 200
        assert response.context["active_tab"] != "credits"
        assert "credits" not in dict(response.context["dashboard_tabs"])

    def it_shows_a_scoped_viewer_only_their_lines_and_their_share(client: Client, world: World):
        lead = _lead_of(world)
        _login(client, lead)
        response = _get(client, "transactions", world)
        reports = _get(client, "reconciliation", world).context["reconciliation"]
        assert len(_keys(response)) == len(reports.lines) + len(reports.due_earlier_lines)
        rows = {
            row.line.source_pk: row for row in response.context["transactions"].rows if row.line.source_kind == "class"
        }
        assert rows[world.rows["ahead"].pk].share_cents == 1000
        body = _body(client, "transactions", world)
        for word in ("Stripe fee", "data-line-payout-state", world.by_hand.finance_name, "Intro to Blacksmithing"):
            assert word not in body, word

    def it_tells_a_scoped_viewer_nothing_about_another_recipient(client: Client, world: World):
        _login(client, _lead_of(world))
        for key in (f"instructor:{world.by_hand.pk}", f"guild:{world.metal.pk}", "pl", "instructor:999999"):
            response = _get(client, "transactions", world, recipient=key)
            ledger = response.context["transactions"]
            assert (ledger.rows, ledger.left_out, ledger.recipient_label) == ([], 0, "This recipient"), key
        # A co-worker's name, or their share of a class the lead does see, finds nothing.
        assert _keys(_get(client, "transactions", world, search="Montgomery")) == []
        assert _keys(_get(client, "transactions", world, search="52.50")) == []
        assert _csv(client, "billing_admin_transactions_csv", world, search="Montgomery")[1:] == []


def describe_search():
    def it_finds_a_transaction_by_payer_item_recipient_amount_and_number(client: Client, world: World, holder: User):
        def found(search: str) -> set[int]:
            return {pk for kind, pk in _keys(_get(client, "transactions", world, search=search)) if kind == "class"}

        damascus = world.rows["split"].pk
        assert found("ana marsh") == {world.rows["owed"].pk, damascus}
        assert found("damascus") == {damascus}
        assert damascus in found("alexandria") and world.rows["ahead"].pk not in found("alexandria")
        assert found("$240.00") == found("240") - {240} == {damascus}
        assert found(f"#{damascus}") == found(f"Class #{damascus}") == {damascus}
        assert found("84") >= {damascus}  # each instructor's share
        assert found("nothing like this") == set()

    @pytest.mark.parametrize(
        ("tab", "name"),
        [("transactions", "billing_admin_transactions_csv"), ("payments", "billing_admin_payments_csv")],
    )
    def it_carries_the_search_filters_and_dates_into_the_csv(
        client: Client, world: World, holder: User, tab: str, name: str
    ):
        response = _get(client, tab, world, search="wood", source="class")
        body = response.content.decode()
        bar = response.context[f"{tab}_bar"]
        query = parse_qs(bar["query"])
        assert query == {
            "start": [world.params["start"]],
            "end": [world.params["end"]],
            "search": ["wood"],
            "source": ["class"],
        }
        assert html.escape(f"{reverse(name)}?{bar['query']}") in body
        listed = response.context["transactions" if tab == "transactions" else "ledger"].rows
        exported = _csv(client, name, world, search="wood", source="class")
        assert len(exported) - 1 == len(listed)

    def it_exports_every_page_of_transactions_with_the_share_chosen(client: Client, world: World, holder: User):
        key = f"instructor:{world.by_hand.pk}"
        rows = _csv(client, "billing_admin_transactions_csv", world, recipient=key, show="all")
        header, lines = rows[0], [dict(zip(rows[0], row, strict=True)) for row in rows[1:]]
        assert "Share" in header
        by_item = {line["Item"]: line for line in lines}
        assert by_item["Damascus Steel Weekend Intensive"]["Share"] == "84.00"
        assert by_item["Knife Making"]["Marks"] == "Paid earlier, fell due in these dates"
        assert by_item["Staff Practice Night"]["Marks"] == "Omitted"
        assert by_item["Cutting Boards"]["Payout"].endswith("Not yet due, falls due 2026-12-28")
        everyone = _csv(client, "billing_admin_transactions_csv", world)
        assert len(everyone) - 1 == len(_keys(_get(client, "transactions", world)))
        assert "Share" not in everyone[0]
        assert next(row for row in everyone if row[4] == "Welding Basics")[everyone[0].index("Stripe fee")] == ""

    def it_exports_a_scoped_viewer_s_share_and_none_of_the_treasurer_s_columns(client: Client, world: World):
        _login(client, _lead_of(world))
        header = _csv(client, "billing_admin_transactions_csv", world)[0]
        assert header[-2:] == ["Your Share", "Marks"]
        assert not {"Stripe fee", "Goes to", "Payout", "Note"} & set(header)

    def it_finds_a_payment_by_payer_item_amount_and_number(client: Client, world: World, holder: User):
        def found(search: str) -> set[tuple[str, int]]:
            rows = _get(client, "payments", world, search=search).context["ledger"].rows
            return {(row.source_kind, row.source_pk) for row in rows}

        reservation = ("reservation", world.rows["reservation"].pk)
        assert found("omar") == {reservation}
        assert found("belt sander") == {reservation}
        assert found("30.00") == {reservation}
        assert reservation in found(f"Reservation #{reservation[1]}")
        body = _body(client, "payments", world, search="zzz")
        assert "Nothing matches." in body and "Clear Filters" in body

    def it_narrows_reconciliation_and_its_csv_by_guild_or_person(client: Client, world: World, holder: User):
        response = _get(client, "reconciliation", world, search="blacksmithing")
        names = [row.label for _kind, _heading, rows in response.context["reconciliation_tables"] for row in rows]
        assert names == [world.metal.name]
        everything = _get(client, "reconciliation", world)
        assert response.context["reconciliation_tiles"] == everything.context["reconciliation_tiles"]
        exported = _csv(client, "billing_admin_reconciliation_csv", world, search="blacksmithing")
        assert [row[1] for row in exported[1:]] == [world.metal.name]
        nobody = _body(client, "reconciliation", world, search="zzz")
        assert "No guild or person matches" in nobody and "data-recon-search-clear" in nobody

    def it_never_lets_a_hidden_amount_be_found(client: Client, world: World):
        """#1892: an admin without Financials learns nothing by asking for an amount, but on their own guild's rows."""
        user = User.objects.create_superuser(username="nosy", password="pass", email="nosy@example.com")
        client.force_login(user)
        for amount in ("100.00", "$240.00", "240", "77.77"):
            for source in ({}, {"source": "class"}):
                response = _get(client, "payments", world, search=amount, **source)
                rows = response.context["ledger"].rows
                assert {row.source_pk for row in rows} <= {240}, amount  # only ever as a number
                assert _csv(client, "billing_admin_payments_csv", world, search="240.00")[1:] == []
        assert [row.item for row in _get(client, "payments", world, search="damascus").context["ledger"].rows] == [
            "Damascus Steel Weekend Intensive"
        ]
        Guild.objects.filter(pk=world.wood.pk).update(guild_lead=user.member)  # type: ignore[attr-defined]
        own = _get(client, "payments", world, search="100.00").context["ledger"].rows
        assert {row.item for row in own} == {
            "Cutting Boards",
            "Dovetail Joints",
            "Spoon Carving",
            "Bowl Turning",
            "Tool Sharpening",
        }

    def it_keeps_the_filters_when_the_tab_refreshes(client: Client, world: World, holder: User):
        key = f"instructor:{world.by_hand.pk}"
        body = _body(client, "transactions", world, recipient=key, search="class", source="class")
        [refresh] = re.findall(r'hx-get="([^"]*transactions/table/[^"]*)"', body)
        url = html.unescape(refresh)
        assert client.get(url).context["transactions"].filters == Filters.from_params(
            {"recipient": key, "search": "class", "source": "class"}
        )
        assert parse_qs(urlsplit(url).query)["start"] == [world.params["start"]]

    def it_finds_the_refunded_and_net_amounts_a_row_shows(client: Client, world: World, holder: User):
        part = world.rows["part_refunded"].pk
        for typed in ("25.00", "$75.00"):
            assert ("class", part) in _keys(_get(client, "transactions", world, search=typed)), typed
        assert ("piece", world.rows["piece_refunded"].pk) in _keys(_get(client, "transactions", world, search="-1.40"))
        rows = _get(client, "payments", world, search="25").context["ledger"].rows
        assert ("class", part) in {(row.source_kind, row.source_pk) for row in rows}

    def it_never_finds_a_refund_whose_amount_is_hidden(client: Client, world: World):
        client.force_login(User.objects.create_superuser(username="peek", password="pass", email="peek@example.com"))
        assert _csv(client, "billing_admin_payments_csv", world, search="25.00")[1:] == []

    def it_finds_a_name_without_its_accents(client: Client, world: World, holder: User):
        Registration.objects.filter(pk=world.rows["ahead"].pk).update(first_name="José", last_name="Muñoz")
        Guild.objects.filter(pk=world.wood.pk).update(name="Café Woodworkers")
        for tab in ("transactions", "payments"):
            context = _get(client, tab, world, search="jose munoz").context
            assert len(context["transactions" if tab == "transactions" else "ledger"].rows) == 1, tab
        found = _get(client, "reconciliation", world, search="cafe").context
        assert [row.label for _k, _h, rows in found["reconciliation_tables"] for row in rows] == ["Café Woodworkers"]
        assert [row.recipient_label for row in found["reconciliation_payout_summary"]] == ["Café Woodworkers"]
        assert len(_csv(client, "billing_admin_reconciliation_csv", world, search="cafe")) == 2

    def it_prints_the_whole_period_whatever_was_searched(client: Client, world: World, holder: User):
        page = _get(client, "reconciliation", world, search="wood").content.decode()
        [link] = re.findall(r'href="([^"]*/reconciliation/print/[^"]*)"', page)
        assert parse_qs(urlsplit(html.unescape(link)).query) == {key: [day] for key, day in world.params.items()}
        [export] = re.findall(r'href="([^"]*/reconciliation/export/csv/[^"]*)"', page)
        assert parse_qs(urlsplit(html.unescape(export)).query)["search"] == ["wood"]

    @pytest.mark.parametrize(
        ("typed", "finds"),
        [
            ("", True),
            ("  spoon   CARVING ", True),
            ("85", True),
            ("$1,085.00", False),
            ("85.0", True),
            ("85.01", False),
            ("412", True),
            ("#412", True),
            ("class#412", True),
            ("cubby #412", False),
            ("class 412", True),
            ("Class  412", True),
            ("cubby 412", False),
            ("s 412", False),
            ("aná", True),
            ("-85", True),
            ("0", False),
            ("#41", False),
            ("²", False),
        ],
    )
    def it_reads_words_numbers_and_money(typed: str, finds: bool):
        search = LedgerSearch(typed)
        assert (
            search.matches(texts=["Ana", "Spoon Carving"], source_label="Class", number=412, amounts=[8500, None])
            is finds
        )


def describe_the_tiles():
    def it_takes_stripe_s_fees_off_past_lives_part_and_says_what_is_not_read(world: World):
        result = build_reconciliation(window=world.window)
        tiles = {tile.key: tile for tile in reconciliation_tiles(result)}
        counted = [line for line in result.lines if not line.omitted and not line.pre_cms]
        fees = sum(line.stripe_fee_cents or 0 for line in counted if line.source_kind != "piece")
        assert result.audit_report().past_lives_keeps_cents == result.pl_total_cents - fees
        assert f"less ${fees / 100:.2f} Stripe fees" in tiles["keeps"].note
        assert tiles["keeps"].note.endswith("3 fees not read yet")  # Welding Basics, the tab charge and the cubby
        assert tiles["collected"].note == f"{len([ln for ln in counted if ln.source_kind != 'tour_credit'])} payments"
        assert tiles["owed"].note == "$100.00 of it is on the Credits tab"

    def it_counts_an_estimated_piece_fee_as_not_read(world: World):
        from billing.models import StripeFeeRecord

        before = build_reconciliation(window=world.window).audit_report()
        StripeFeeRecord.objects.filter(stripe_payment_intent_id=world.rows["piece"].stripe_payment_intent_id).delete()
        after = build_reconciliation(window=world.window).audit_report()
        assert after.fee_unread_count == before.fee_unread_count + 1
        assert after.fee_from_past_lives_cents == before.fee_from_past_lives_cents

    def it_keeps_a_scoped_viewer_s_three(client: Client, world: World):
        _login(client, _lead_of(world))
        labels = [tile.label for tile in _get(client, "reconciliation", world).context["reconciliation_tiles"]]
        assert labels == ["Collected (Net)", "Your Share", "Payments"]

    def it_names_the_voting_funds_beside_what_goes_out(world: World):
        result = build_reconciliation(window=world.window)
        result.groups[RecipientKind.GUILD][0].voting_cents = 42000
        tiles = {tile.key: tile for tile in reconciliation_tiles(result)}
        assert tiles["disbursed"].note == "Voting funds add $420.00"


def describe_snapshots():
    _TAKE = "/billing/admin/reconciliation/snapshots/take/"

    def _taken(client: Client, **posted: str) -> tuple[date, date, str]:
        response = client.post(_TAKE, posted)
        assert (response.status_code, response["HX-Redirect"]) == (204, f"{_DASHBOARD}?tab=snapshots")
        snapshot = ReconciliationSnapshot.objects.latest("pk")
        return snapshot.period_start, snapshot.period_end, snapshot.title

    def _refused(client: Client, **posted: str) -> str:
        """The form as it comes back into the modal, with what was typed; nothing taken."""
        response = client.post(_TAKE, posted)
        assert response.status_code == 200
        assert "HX-Redirect" not in response
        assert not ReconciliationSnapshot.objects.exists()
        return html.unescape(response.content.decode())

    def it_opens_on_last_month_and_offers_the_months_that_are_over(client: Client, world: World, holder: User):
        assert reverse("billing_reconciliation_snapshot_form") in _body(client, "snapshots", world)
        response = client.get(reverse("billing_reconciliation_snapshot_form"))
        assert '<form method="post"' in response.content.decode()  # never a GET, which would show the token
        form = response.context["snapshot_form"]
        assert "data-snapshot-error" not in response.content.decode()
        months = [value for value, _label in form.fields["month"].choices]
        assert (months[0], len(months), form.month_value, form.is_range) == ("2026-11", 24, "2026-11", False)

    def it_takes_a_month(client: Client, world: World, holder: User):
        assert _taken(client, month="2026-11", title="Nov") == (date(2026, 11, 1), date(2026, 11, 30), "Nov")
        body = _get(client, "snapshots", world).content.decode()
        assert "Snapshot taken for November 2026." in body
        assert "Nov 1 to Nov 30, 2026" in body
        snapshot = ReconciliationSnapshot.objects.get()
        assert reverse("billing_reconciliation_snapshot_detail", args=[snapshot.pk]) in body
        assert f"recon-snap-delete-{snapshot.pk}" in body

    def it_takes_any_dates_that_are_over(client: Client, holder: User):
        assert _taken(client, start="2026-11-20", end="2026-12-19") == (date(2026, 11, 20), date(2026, 12, 19), "")
        page = client.get(_DASHBOARD, {"tab": "snapshots"}).content.decode()
        assert "Snapshot taken for November 20 to December 19, 2026." in page
        assert "Actions for Nov 20 to Dec 19, 2026" in page

    def it_takes_dates_already_frozen_or_overlapping_them_again(client: Client, holder: User):
        for posted in ({"month": "2026-11"}, {"month": "2026-11"}, {"start": "2026-11-20", "end": "2026-12-05"}):
            _taken(client, **posted)
        assert ReconciliationSnapshot.objects.count() == 3

    def it_refuses_dates_that_are_not_over_and_keeps_what_was_typed(client: Client, holder: User):
        form = _refused(client, start="2026-12-01", end="2026-12-20", title="December so far")
        assert "These dates end December 20, so the snapshot can be taken from December 21, 2026." in form
        assert 'name="start" value="2026-12-01"' in form and 'name="end" value="2026-12-20"' in form
        assert 'value="December so far"' in form
        assert "mode: 'dates'" in form

    @pytest.mark.parametrize(
        ("posted", "says"),
        [
            ({"start": "2026-11-10", "end": "2026-11-01"}, "From must be on or before To."),
            ({"start": "2026-11-10", "end": ""}, "Pick both a From and a To date."),
            ({"start": "", "end": ""}, "Pick both a From and a To date."),
            ({"start": "0205-11-10", "end": "2026-11-20"}, "Pick dates from 2000 to 2099."),
            ({"start": "nope", "end": "2026-11-20"}, "Enter a valid date."),
        ],
    )
    def it_refuses_dates_that_make_no_range(client: Client, holder: User, posted: dict[str, str], says: str):
        form = _refused(client, **posted, title="Kept")
        assert says in form
        assert f'name="start" value="{posted["start"]}"' in form
        assert "mode: 'dates'" in form and 'value="Kept"' in form

    @pytest.mark.parametrize(
        ("month", "says"),
        [
            ("2026-12", "Pick a month that is over."),
            ("nope", "Pick a month that is over."),
            ("", "Pick a month, or a From and a To date."),
        ],
    )
    def it_refuses_a_month_that_is_not_over_or_not_one(client: Client, holder: User, month: str, says: str):
        form = _refused(client, month=month, title="Kept")
        assert says in form
        assert "mode: 'month'" in form and 'value="Kept"' in form


def describe_another_person_s_payout():
    """How someone is paid is the treasurer's to read: no filter, line or export lets a scoped viewer work it out."""

    def _co_instructor(world: World) -> Member:
        return world.automatic  # splits a class with the instructor paid by hand

    def _admin(world: World) -> Member:
        user = User.objects.create_superuser(username="plainadmin", password="pass", email="plainadmin@example.com")
        member = Member.objects.get(user=user)
        Guild.objects.filter(pk=world.metal.pk).update(guild_lead=member)
        return member

    _VIEWERS = {"guild lead": _metal_lead_of, "instructor": _co_instructor, "admin": _admin}

    def _seen(client: Client, world: World, **query: Any) -> tuple[Any, ...]:
        """Everything Transactions and Reports give this viewer: the pages, the refresh and the CSVs."""
        dates = {**world.params, **query}
        table = client.get(reverse("billing_admin_transactions_table"), dates).content.decode()
        return (
            _body(client, "transactions", world, **query),
            table,
            _csv(client, "billing_admin_transactions_csv", world, **query),
            _body(client, "reconciliation", world),
            _csv(client, "billing_admin_reconciliation_csv", world),
        )

    @pytest.mark.parametrize("viewer", sorted(_VIEWERS))
    def it_reads_the_same_whatever_payout_is_asked_for(client: Client, world: World, viewer: str):
        member = _VIEWERS[viewer](world)
        _login(client, member)
        own = [f"instructor:{member.pk}"] if viewer == "instructor" else [f"guild:{world.metal.pk}"]
        for recipient in ("", *own, f"instructor:{world.by_hand.pk}"):
            plain = _seen(client, world, recipient=recipient)
            assert plain[2][1:] or recipient == f"instructor:{world.by_hand.pk}"
            for payout in PAYOUTS:
                assert _seen(client, world, recipient=recipient, payout=payout) == plain, (recipient, payout)
            assert "payout=" not in plain[0] + plain[1]

    @pytest.mark.parametrize("viewer", sorted(_VIEWERS))
    def it_does_not_change_when_someone_else_is_paid(client: Client, world: World, viewer: str):
        _login(client, _VIEWERS[viewer](world))
        payee = world.by_hand.pk
        queries: list[dict[str, str]] = [
            {},
            {"payout": "owed"},
            {"search": "damascus"},
            {"search": world.by_hand.finance_name},
        ]
        before = [_seen(client, world, **query) for query in queries]
        for name in ("owed", "split", "earlier"):
            mark_paid_by_hand([("class", world.rows[name].pk, payee)], by=None, now=NOW)
        assert [_seen(client, world, **query) for query in queries] == before
        # Paid through Stripe instead, a share paid earlier no longer falls due by hand in these dates at all.
        Payout.objects.filter(payee=payee).update(
            status=Payout.Status.SENT, paid_by_hand_at=None, sent_at=NOW, stripe_transfer_id="tr_moved"
        )
        assert [_seen(client, world, **query) for query in queries] == before

    def it_takes_other_people_s_payouts_and_notes_off_the_lines_themselves(world: World):
        lead = _metal_lead_of(world)
        scope = PaymentsScope(everything=False, guild_ids=frozenset({world.metal.pk}), member_id=lead.pk)
        result = scope.scope_reconciliation(build_reconciliation(window=world.window))
        classes = [line for line in result.lines if line.source_kind == "class"]
        assert classes and all((line.payouts, line.note, line.payee_kept_share) == ({}, "", False) for line in classes)
        assert result.due_earlier_lines == []
        mine = PaymentsScope(everything=False, instructor_id=world.automatic.pk, member_id=world.automatic.pk)
        split = next(
            row
            for row in build_transactions(
                mine.scope_reconciliation(build_reconciliation(window=world.window)), Filters(), scope=mine
            ).rows
            if row.line.source_pk == world.rows["split"].pk
        )
        assert [part.payee_pk for part in split.payout_parts] == [world.automatic.pk]

    def it_keeps_them_off_a_row_even_when_its_line_still_holds_them(world: World):
        result = build_reconciliation(window=world.window)
        line = next(
            line for line in result.lines if line.source_pk == world.rows["split"].pk and len(line.payouts) == 2
        )
        mine: RecipientKey = ("instructor", world.automatic.pk)
        row = TransactionRow(line=line, earlier=False, key=None, visible=frozenset({mine}))
        assert [part.payee_pk for part in row.payout_parts] == [world.automatic.pk]
        nobody = TransactionRow(line=line, earlier=False, key=None, visible=frozenset())
        assert (nobody.payout_parts, nobody.names_payees) == ([], False)

    def it_still_shows_someone_their_own_share_that_fell_due_from_before(client: Client, world: World):
        _login(client, world.by_hand)
        assert ("class", world.rows["earlier"].pk) in _keys(_get(client, "transactions", world))


def describe_a_fine_the_viewer_may_not_see():
    """#1676: an Orientor, staff with a custom title or a payee gets the same pages whether the fine exists or not."""

    def _custom_title(world: World) -> Member:
        return _wood_staff_of(world, role="", custom_title="Dust Wizard")

    def _payee_who_leads(world: World) -> Member:
        Guild.objects.filter(pk=world.metal.pk).update(guild_lead=world.worker)
        return world.worker

    def _payee_who_orients(world: World) -> Member:
        GuildStaffMembershipFactory(guild=world.wood, member=world.worker, role="orienter")
        return world.worker

    _VIEWERS = {
        "orientor": _orientor_of,
        "custom title": _custom_title,
        "payee leading elsewhere": _payee_who_leads,
        "payee orienting there": _payee_who_orients,
    }

    def _everything(client: Client, world: World) -> list[Any]:
        """Every tab, refresh, search, filter, count and export this viewer can ask for."""
        fine = world.rows["fine"]
        asked: list[dict[str, str]] = [
            {},
            {"source": "fine"},
            {"search": "Quinn"},
            {"search": f"Fine #{fine.pk}"},
            {"search": "$148.00"},
            {"recipient": f"guild:{world.wood.pk}"},
            {"recipient": f"guild:{world.wood.pk}", "source": "fine", "show": "all"},
            {"recipient": f"fine_payee:{world.worker.pk}", "show": "all"},
        ]
        seen: list[Any] = [_body(client, "reconciliation", world)]
        for query in asked:
            seen += [_body(client, tab, world, **query) for tab in ("payments", "transactions")]
            seen += [
                client.get(reverse(name), {**world.params, **query}).content.decode()
                for name in (
                    "billing_admin_payments_table",
                    "billing_admin_transactions_table",
                    "billing_admin_reconciliation_table",
                )
            ]
            seen += [
                _csv(client, name, world, **query)
                for name in (
                    "billing_admin_payments_csv",
                    "billing_admin_transactions_csv",
                    "billing_admin_reconciliation_csv",
                )
            ]
        return seen

    @pytest.mark.parametrize("viewer", sorted(_VIEWERS))
    def it_reads_the_same_as_if_it_were_never_written(client: Client, world: World, viewer: str):
        _login(client, _VIEWERS[viewer](world))
        with_it = _everything(client, world)
        assert 'data-payments-source="late_fee"' in with_it[1] and 'data-transactions-source="tab"' in with_it[2]
        if viewer != "payee leading elsewhere":  # who may fine for Metal, so gets the filter with nothing in it
            assert 'data-payments-source="fine"' not in with_it[1]
            assert 'data-transactions-source="fine"' not in with_it[2]
        FineSplit.objects.all().delete()
        Fine.objects.all().delete()
        assert _everything(client, world) == with_it


def describe_a_name_a_spreadsheet_would_run():
    _FORMULA = '=HYPERLINK("https://example.com","Click")'

    @pytest.fixture
    def typed(world: World) -> World:
        """The payer of a class paid partly with credit, a piece's title and an instructor, each typed as a formula."""
        for name in ("owed", "old_site"):
            Registration.objects.filter(pk=world.rows[name].pk).update(first_name=_FORMULA, last_name="")
        Member.objects.filter(pk=world.rows["credit"].member_id).update(full_legal_name=_FORMULA, preferred_name="")
        Member.objects.filter(pk=world.guide.pk).update(full_legal_name="@guide", preferred_name="")
        Member.objects.filter(pk=world.by_hand.pk).update(full_legal_name="+instructor", preferred_name="")
        Guild.objects.filter(pk=world.metal.pk).update(name="-Metal")
        Piece.objects.filter(sales=world.rows["piece_refunded"]).update(title="\tTeapot")
        return world

    def _safe(rows: list[list[str]]) -> list[str]:
        """Every cell that would run, but for a plain number."""
        money = re.compile(r"-?\d+\.\d\d")
        return [cell for row in rows for cell in row if cell[:1] in "=+-@\t\r" and cell and not money.fullmatch(cell)]

    @pytest.mark.parametrize(
        "name",
        ["billing_admin_transactions_csv", "billing_admin_payments_csv", "billing_admin_reconciliation_csv"],
    )
    def it_opens_as_text_in_every_export(client: Client, typed: World, holder: User, name: str):
        rows = _csv(client, name, typed)
        assert f"'{_FORMULA}" in {cell for row in rows for cell in row}
        assert _safe(rows) == []

    def it_leaves_a_negative_amount_a_number(client: Client, typed: World, holder: User):
        rows = _csv(client, "billing_admin_transactions_csv", typed)
        refunded = next(row for row in rows if row[1:3] == ["Piece", str(typed.rows["piece_refunded"].pk)])
        assert refunded[rows[0].index("Net")] == "-1.40"
        assert refunded[4] == "'\tTeapot"
        spent = next(
            row for row in _csv(client, "billing_admin_reconciliation_csv", typed) if row[1:2] == ["Spent on payments"]
        )
        assert spent[3] == "-40.00"

    def it_covers_what_a_scoped_viewer_exports_and_the_emailed_report(client: Client, typed: World):
        from billing.reconciliation import reconciliation_csv_text

        emailed = list(csv.reader(io.StringIO(reconciliation_csv_text(build_reconciliation(window=typed.window)))))
        assert f"'{_FORMULA}" in {cell for row in emailed for cell in row} and _safe(emailed) == []
        assert {"'@guide", "'+instructor", "'-Metal"} <= {cell for row in emailed for cell in row}
        _login(client, _metal_lead_of(typed))
        for name in (
            "billing_admin_transactions_csv",
            "billing_admin_reconciliation_csv",
            "billing_admin_payments_csv",
        ):
            rows = _csv(client, name, typed)
            assert f"'{_FORMULA}" in {cell for row in rows for cell in row} and _safe(rows) == [], name


def describe_the_dates():
    def _read(**params: str) -> tuple[str, str, bool, str]:
        period = DashboardPeriod.from_params(params)
        return (period.params["start"], period.params["end"], period.form.is_range, period.form.month_value)

    def it_opens_on_this_month_up_to_today():
        assert _read() == ("2026-12-01", "2026-12-20", False, "2026-12")

    def it_reads_a_month_and_its_first_and_last_day_as_the_same_thing():
        november = ("2026-11-01", "2026-11-30", False, "2026-11")
        assert _read(month="2026-11") == november
        assert _read(start="2026-11-01", end="2026-11-30") == november
        assert _read(start="2026-12-01", end="2026-12-20")[2:] == (False, "2026-12")

    def it_keeps_any_other_dates_as_a_range():
        assert _read(start="2026-11-03", end="2026-12-04")[:3] == ("2026-11-03", "2026-12-04", True)
        assert _read(start="2020-01-01", end="2020-01-31")[2] is True  # older than the picker goes

    def it_fills_in_the_one_that_is_missing():
        assert _read(start="2026-10-05")[:2] == ("2026-10-05", "2026-12-20")
        assert _read(end="2026-12-10")[:2] == ("2026-12-01", "2026-12-10")

    @pytest.mark.parametrize(
        "dates",
        [{"end": "9999-12-31"}, {"start": "0001-01-01"}, {"start": "0001-01-01", "end": "9999-12-31"}],
    )
    def it_survives_a_year_no_report_takes(client: Client, holder: User, world: World, dates: dict[str, str]):
        for tab in ("payments", "transactions", "reconciliation", "credits"):
            page = client.get(_DASHBOARD, {"tab": tab, **dates})
            assert page.status_code == 200, tab
            assert "Pick dates from 2000 to 2099." in page.content.decode()
        for name in (
            "billing_admin_payments_table",
            "billing_admin_transactions_table",
            "billing_admin_reconciliation_table",
            "billing_admin_credits_table",
            "billing_admin_reconciliation_print",
        ):
            assert client.get(reverse(name), dates).status_code == 200, name
        for name in (
            "billing_admin_payments_csv",
            "billing_admin_transactions_csv",
            "billing_admin_reconciliation_csv",
        ):
            response = client.get(reverse(name), dates)
            assert response.status_code == 200 and b"".join(response.streaming_content), name  # type: ignore[attr-defined]
        assert client.get("/billing/admin/reports/", {"start": "0001-01-01"})["Location"].count("start=2026-12-01") == 1

    def it_shows_only_the_bar_and_what_is_wrong_for_dates_that_cannot_be(client: Client, holder: User, world: World):
        for tab in ("payments", "transactions", "reconciliation", "credits"):
            page = client.get(_DASHBOARD, {"tab": tab, "start": "2026-12-10", "end": "2026-12-01"}).content.decode()
            assert "From must be on or before To." in page
            assert "data-pane-refresh" not in page, tab

    def it_keeps_a_recipient_s_name_in_a_month_they_have_nothing_in(client: Client, holder: User, world: World):
        for key, name in (
            (f"instructor:{world.by_hand.pk}", world.by_hand.finance_name),
            (f"guild:{world.metal.pk}", world.metal.name),
            ("pl", "Past Lives"),
            ("guild:999999", "This recipient"),
            ("instructor:999999", "This recipient"),
        ):
            page = client.get(_DASHBOARD, {"tab": "transactions", "month": "2026-05", "recipient": key})
            assert page.context["transactions"].recipient_label == name
            assert f"selected>{name}</option>" in page.content.decode()
            assert "No transactions in these dates." in page.content.decode()


def describe_the_address_bar():
    def it_reads_what_it_does_not_know_as_nothing_chosen():
        filters = Filters.from_params({"source": "nope", "payout": "nope", "recipient": "nope:3", "show": "all"})
        assert (filters, filters.params) == (Filters(), {})
        assert [parse_recipient(raw) for raw in ("pl", "pl:3", "guild:", "guild:x", "guild:7", "")] == [
            ("pl", None),
            None,
            None,
            None,
            ("guild", 7),
            None,
        ]
        assert set(PAYOUTS) == {"owed", "due", "sent", "retrying", "hand", "credit", "later"}

    def it_changes_one_filter_and_keeps_the_rest(world: World):
        filters = Filters.from_params({"recipient": "pl", "search": "moon mug"})
        ledger = build_transactions(
            build_reconciliation(window=world.window),
            filters,
            scope=PaymentsScope(everything=True),
            params=world.params,
        )
        kept = {"tab": ["transactions"], "start": [world.params["start"]], "end": [world.params["end"]]}
        assert parse_qs(ledger.chips[1][2]) == {
            **kept,
            "recipient": ["pl"],
            "search": ["moon mug"],
            "source": ["class"],
        }
        assert parse_qs(ledger.without_recipient) == {**kept, "search": ["moon mug"]}
        assert parse_qs(ledger.cleared) == kept


def describe_the_queries():
    @pytest.mark.parametrize(
        ("viewer", "tab"),
        [
            *(("holder", tab) for tab in ("payments", "transactions", "reconciliation", "credits")),
            *(("wood lead", tab) for tab in ("payments", "transactions", "reconciliation")),
        ],
    )
    def it_reads_the_same_number_however_many_rows(
        client: Client, world: World, tab: str, viewer: str, monkeypatch: Any
    ):
        monkeypatch.setattr("billing.dashboard.PER_PAGE", 200)  # every row of both worlds is drawn
        if viewer == "holder":
            user = User.objects.create_superuser(username="count", password="pass", email="count@example.com")
            client.force_login(give_financials(user))
        else:
            _login(client, _lead_of(world))
        TransactionAdjustment.objects.get_or_create(source_kind="tab", source_pk=0, defaults={"is_omitted": True})
        _get(client, tab, world)
        with CaptureQueriesContext(connection) as one:
            before = _get(client, tab, world)
        second = build_world(NOW, again="2")
        if viewer != "holder":
            Guild.objects.filter(pk=second.wood.pk).update(guild_lead=Guild.objects.get(pk=world.wood.pk).guild_lead)
        for number in range(3):
            GuildFactory(name=f"Quiet Guild {number}")
        with CaptureQueriesContext(connection) as two:
            after = _get(client, tab, world)
        assert len(after.content) > len(before.content)
        assert len(two) <= len(one), "\n".join(query["sql"][:200] for query in two.captured_queries)
