"""#986: the Reconciliation print page is an audit report, and a snapshot freezes the transactions and votes behind it."""

from __future__ import annotations

import html
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from billing.models import (
    BillingSettings,
    Credit,
    GiftCertificate,
    ReconciliationSnapshot,
    StripeFeeRecord,
    TransactionAdjustment,
)
from billing.payments_panel import PanelWindow
from billing.payouts import LineState
from billing.reconciliation import (
    _AUDIT_STATUS,
    AuditLine,
    AuditShare,
    AuditStatus,
    RecipientKind,
    ReconciliationResult,
    VotingDetail,
    build_reconciliation,
    gift_credit_summary,
    resolve_voting,
    result_from_snapshot,
    snapshot_audit_result,
)
from billing.spec.financials import give_financials
from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from membership.models import Member
from tests.membership.factories import GuildFactory, MemberFactory, VotePreferenceFactory

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 10, 20, 18, 0, tzinfo=UTC)
OCTOBER = PanelWindow(start=date(2026, 10, 1), end=date(2026, 10, 31))
SEPTEMBER = PanelWindow(start=date(2026, 9, 1), end=date(2026, 9, 30))
PRINT = "/billing/admin/reconciliation/print/"
OCTOBER_PRINT = f"{PRINT}?start=2026-10-01&end=2026-10-31"


@pytest.fixture(autouse=True)
def _frozen_now():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture(autouse=True)
def _split() -> None:
    """70/10/20 for classes; payouts stay off, so every instructor share is paid by hand."""
    bs = BillingSettings.load()
    bs.class_instructor_percent = Decimal("70")
    bs.class_guild_percent = Decimal("10")
    bs.class_pl_percent = Decimal("20")
    bs.save()


def _registration(
    instructor: Member | None,
    *,
    guild: Any,
    paid_at: datetime,
    class_at: datetime,
    amount: int = 10000,
    payment_id: str = "",
    title: str | None = None,
) -> Registration:
    named = {} if title is None else {"title": title}
    offering = ClassOfferingFactory(instructor=instructor, category=CategoryFactory(guild=guild), **named)
    ClassSessionFactory(class_offering=offering, starts_at=class_at)
    reg = RegistrationFactory(class_offering=offering, amount_paid_cents=amount, stripe_payment_id=payment_id)
    Registration.objects.filter(pk=reg.pk).update(confirmed_at=paid_at)
    reg.refresh_from_db()
    return reg


def _recorded_fee(payment_id: str, fee: int, amount: int = 10000) -> None:
    StripeFeeRecord.objects.create(
        stripe_payment_intent_id=payment_id,
        status=StripeFeeRecord.Status.RECORDED,
        account=StripeFeeRecord.Account.ACTIVE,
        stripe_balance_transaction_id=f"txn_{payment_id}",
        amount_cents=amount,
        fee_cents=fee,
        net_cents=amount - fee,
        available_on=NOW - timedelta(days=2),
    )


def _vote(*guilds: Any) -> None:
    VotePreferenceFactory(member=MemberFactory(), guild_1st=guilds[0], guild_2nd=guilds[1], guild_3rd=guilds[2])


def _login_admin(client: Client) -> None:
    give_financials(
        User.objects.create_superuser(username="auditadmin", password="pass", email="auditadmin@example.com")
    )
    client.login(username="auditadmin", password="pass")


def _line(result: ReconciliationResult, reg: Registration) -> AuditLine:
    return next(line for line in result.audit_lines if (line.source_kind, line.source_pk) == ("class", reg.pk))


def _share(line: AuditLine, kind: str) -> AuditShare:
    return next(share for share in line.shares if share.key[0] == kind)


def _section(result: ReconciliationResult, kind: RecipientKind, recipient_id: int | None) -> Any:
    sections = next(sections for part, _heading, sections in result.audit_report().parts if part is kind)
    return next(section for section in sections if section.alloc.recipient_id == recipient_id)


@pytest.fixture
def october() -> dict[str, Any]:
    """October: one share owed now, one not yet due, one paid in September that fell due in October."""
    wood = GuildFactory(name="Wood")
    instructor = MemberFactory(full_legal_name="Ada Lane", preferred_name="")
    owed = _registration(
        instructor,
        guild=wood,
        paid_at=datetime(2026, 10, 3, 18, tzinfo=UTC),
        class_at=datetime(2026, 10, 5, 18, tzinfo=UTC),
        payment_id="pi_owed",
    )
    not_due = _registration(
        instructor,
        guild=wood,
        paid_at=datetime(2026, 10, 10, 18, tzinfo=UTC),
        class_at=datetime(2026, 11, 5, 18, tzinfo=UTC),
        payment_id="pi_not_due",
        amount=5000,
    )
    earlier = _registration(
        instructor,
        guild=wood,
        paid_at=datetime(2026, 9, 20, 18, tzinfo=UTC),
        class_at=datetime(2026, 10, 6, 18, tzinfo=UTC),
        payment_id="pi_earlier",
    )
    _recorded_fee("pi_owed", 320)
    return {"wood": wood, "instructor": instructor, "owed": owed, "not_due": not_due, "earlier": earlier}


def describe_audit_status():
    def it_places_every_payout_state_in_a_column():
        assert set(_AUDIT_STATUS) == set(LineState.values)

    def it_gives_each_column_its_lines_badge_tone():
        assert AuditStatus.OWED_NOW.tone == "ok"
        assert AuditStatus.NOT_DUE.tone == "warn"
        assert AuditStatus.FAILED.tone == "fail"
        assert AuditStatus.SENT.tone == "muted"
        assert [status.tone for status in AuditStatus] == [
            "ok",
            "warn",
            "warn",
            "fail",
            "muted",
            "muted",
            "muted",
            "muted",
        ]


def describe_audit_lines():
    def it_carries_each_share_with_its_stripe_payment_and_badge(october):
        result = build_reconciliation(window=OCTOBER)
        line = _line(result, october["owed"])
        assert line.payment_ids == ["pi_owed"]
        assert (line.gross_cents, line.net_cents, line.stripe_fee_cents) == (10000, 10000, 320)
        instructor = _share(line, "instructor")
        assert (instructor.cents, instructor.status) == (7000, AuditStatus.OWED_NOW)
        assert instructor.badge.tone == "ok"
        assert instructor.badge.label.startswith("Owed now")
        assert _share(line, "guild").status is None
        assert _share(line, "guild").badge is None

    def it_keeps_an_unread_fee_unknown(october):
        line = _line(build_reconciliation(window=OCTOBER), october["not_due"])
        assert line.stripe_fee_cents is None
        assert _share(line, "instructor").status == AuditStatus.NOT_DUE

    def it_keeps_only_the_owed_share_of_a_line_paid_earlier(october):
        line = _line(build_reconciliation(window=OCTOBER), october["earlier"])
        assert line.earlier is True
        assert line.counts is False
        assert [(share.key[0], share.status) for share in line.shares] == [("instructor", AuditStatus.OWED_NOW)]

    def it_round_trips_through_snapshot_json(october):
        lines = build_reconciliation(window=OCTOBER).audit_lines
        assert [AuditLine.from_dict(line.to_dict()) for line in lines] == lines


# A vote names its guild by foreign key, so the ORM cannot build a vanished guild; the vote list is faked instead.
_GONE_VOTES = [{"guild_1st_name": "Wood", "guild_2nd_name": "Gone", "guild_3rd_name": "", "is_paying": True}]


def _three_way_vote() -> tuple[Any, Any, Any]:
    """Three voters whose shares of the $1,000 floor round to $433.33, $333.33 and $233.33: a cent short."""
    wood, ceramics, metal = GuildFactory(name="Wood"), GuildFactory(name="Ceramics"), GuildFactory(name="Metal")
    for picks in [(wood, ceramics, metal), (ceramics, wood, metal), (wood, metal, ceramics)]:
        _vote(*picks)
    return wood, ceramics, metal


def describe_voting_rounding():
    def it_adds_up_the_funding_and_says_how_far_it_is_from_the_pool():
        _three_way_vote()
        detail = build_reconciliation(window=OCTOBER).voting_detail
        assert (detail.pool_cents, detail.funding_cents, detail.rounding_cents) == (100000, 99999, 1)
        assert detail.rounding_words == "$0.01 less than the pool"

    def it_says_more_when_rounding_adds_a_cent():
        detail = VotingDetail(100, 100, 100, 1, 3, 3, [_guild(1, 34), _guild(2, 34), _guild(3, 34)])
        assert detail.rounding_words == "$0.02 more than the pool"

    def it_says_equal_when_the_funding_meets_the_pool():
        assert VotingDetail(100, 100, 100, 1, 1, 1, [_guild(1, 100)]).rounding_words == "equal to the pool"

    def it_explains_the_cent_in_the_voting_section_and_the_tie_out(client: Client):
        _three_way_vote()
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert "data-audit-voting-funding>$999.99</td>" in body
        assert "together they come to $0.01 less than the pool" in body
        assert "funding adds up to $999.99, $0.01 less than the pool $1,000.00: each guild" in body
        assert 'class="check--warn" data-audit-check="voting"' in body

    def it_ticks_a_vote_whose_funding_meets_the_pool(client: Client):
        _vote(GuildFactory(name="Wood"), GuildFactory(name="Metal"), GuildFactory(name="Clay"))
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert 'class="check--ok" data-audit-check="voting"' in body
        assert "data-audit-voting-rounding" not in body

    def it_names_a_guild_that_no_longer_exists_in_the_section_and_the_tie_out(client: Client):
        GuildFactory(name="Wood")
        _login_admin(client)
        with patch("membership.vote_analyzer.serialize_live_votes", return_value=_GONE_VOTES):
            body = client.get(OCTOBER_PRINT).content.decode()
        assert 'Gone <span class="flag" data-audit-voting-gone-guild>no longer a guild</span>' in body
        assert "Gone: named by votes but no longer a guild, so its funding is paid to no guild." in body
        assert "; Gone $375.00 is no longer a guild, so paid to no guild" in body


def _guild(guild_id: int, cents: int) -> Any:
    from billing.reconciliation import VotingGuild

    return VotingGuild(guild_id, f"Guild {guild_id}", 1, 0, 0, 5, 33.3, cents)


def describe_voting_detail():
    def it_projects_the_pool_and_every_guilds_votes():
        wood, metal, clay = GuildFactory(name="Wood"), GuildFactory(name="Metal"), GuildFactory(name="Clay")
        _vote(wood, metal, clay)
        detail = build_reconciliation(window=OCTOBER).voting_detail
        assert (detail.pool_cents, detail.paying_voters, detail.votes_cast, detail.total_points) == (100000, 1, 1, 10)
        assert detail.minimum_cents > detail.contributed_cents
        rows = {
            guild.name: (guild.votes_1st, guild.votes_2nd, guild.votes_3rd, guild.points, guild.cents)
            for guild in detail.guilds
        }
        assert rows["Wood"] == (1, 0, 0, 5, 50000)
        assert rows["Clay"] == (0, 0, 1, 2, 20000)
        assert detail.cents_by_guild[wood.pk] == 50000

    def it_has_none_when_nobody_voted():
        assert build_reconciliation(window=OCTOBER).voting_detail is None

    def it_keeps_a_guild_that_no_longer_exists_by_name_with_no_id():
        wood = GuildFactory(name="Wood")
        with patch("membership.vote_analyzer.serialize_live_votes", return_value=_GONE_VOTES):
            detail = build_reconciliation(window=OCTOBER).voting_detail
        assert [(guild.name, guild.guild_id) for guild in detail.guilds] == [("Wood", wood.pk), ("Gone", None)]
        assert [guild.name for guild in detail.gone_guilds] == ["Gone"]
        assert detail.cents_by_guild == {wood.pk: 62500}
        assert VotingDetail.from_dict(detail.to_dict()) == detail

    def it_freezes_the_vote_with_a_snapshot_and_reads_it_back():
        wood, metal, clay = GuildFactory(name="Wood"), GuildFactory(name="Metal"), GuildFactory(name="Clay")
        _vote(wood, metal, clay)
        snapshot = ReconciliationSnapshot.take(period_start=SEPTEMBER.start, period_end=SEPTEMBER.end)
        _vote(clay, metal, wood)  # the vote moves on after the month closed

        frozen = result_from_snapshot(snapshot).voting_detail
        assert frozen == VotingDetail.from_dict(snapshot.results["voting"])
        assert frozen.votes_cast == 1
        cents, projected, _on, detail = resolve_voting(SEPTEMBER)
        assert projected is False
        assert detail == frozen
        assert cents[wood.pk] == 50000

    def it_has_no_detail_for_a_snapshot_taken_before_986():
        wood, metal, clay = GuildFactory(name="Wood"), GuildFactory(name="Metal"), GuildFactory(name="Clay")
        _vote(wood, metal, clay)
        snapshot = ReconciliationSnapshot.take(period_start=SEPTEMBER.start, period_end=SEPTEMBER.end)
        _strip_to_totals(snapshot)

        cents, projected, _on, detail = resolve_voting(SEPTEMBER)
        assert (cents[wood.pk], projected, detail) == (50000, False, None)
        assert result_from_snapshot(ReconciliationSnapshot.objects.get(pk=snapshot.pk)).voting_detail is None


def describe_audit_report():
    def it_sums_the_summary_from_the_lines_and_never_reads_an_unknown_fee_as_zero(october):
        _registration(
            None,
            guild=october["wood"],
            paid_at=datetime(2026, 10, 12, 18, tzinfo=UTC),
            class_at=datetime(2026, 10, 14, 18, tzinfo=UTC),
            amount=2000,
        )
        result = build_reconciliation(window=OCTOBER)
        audit = result.audit_report()
        assert (audit.gross_cents, audit.refunded_cents, audit.net_cents) == (17000, 0, 17000)
        assert audit.fee_cents == 320
        assert audit.deposited_cents == 9680
        assert audit.fee_unknown_count == 1  # pi_not_due
        assert audit.no_stripe_count == 1  # the class with no Stripe charge
        assert audit.off_stripe_cents == 0
        assert result.producer_shares_total_cents == 10500  # the guilds are not producers
        assert audit.split_cents == result.grand_total_cents == 17000
        assert audit.lines_tie and audit.split_ties and audit.ties

    def it_counts_what_was_paid_by_hand_apart_from_stripe(october):
        Registration.objects.filter(pk=october["owed"].pk).update(hand_paid_cents=4000)
        assert build_reconciliation(window=OCTOBER).audit_report().off_stripe_cents == 4000

    def it_lists_every_transaction_under_each_recipient_with_status_subtotals(october):
        result = build_reconciliation(window=OCTOBER)
        instructor = _section(result, RecipientKind.INSTRUCTOR, october["instructor"].pk)
        assert [entry.line.source_pk for entry in instructor.entries] == [
            october["earlier"].pk,
            october["owed"].pk,
            october["not_due"].pk,
        ]
        assert instructor.lines_cents == instructor.alloc.total_cents == 10500
        assert instructor.status_subtotals == [(AuditStatus.OWED_NOW, 14000), (AuditStatus.NOT_DUE, 3500)]
        guild = _section(result, RecipientKind.GUILD, october["wood"].pk)
        assert guild.lines_cents == 1500
        assert guild.status_subtotals == []
        assert _section(result, RecipientKind.PL, None).lines_cents == 3000
        assert [kind for kind, _heading, _sections in result.audit_report().parts] == [
            RecipientKind.GUILD,
            RecipientKind.INSTRUCTOR,
            RecipientKind.PL,
        ]

    def it_gives_a_voting_only_guild_a_section_with_no_transactions():
        metal, clay, wood = GuildFactory(name="Metal"), GuildFactory(name="Clay"), GuildFactory(name="Wood")
        _vote(metal, clay, wood)
        result = build_reconciliation(window=OCTOBER)
        section = _section(result, RecipientKind.GUILD, metal.pk)
        assert section.entries == []
        assert section.ties
        assert [alloc.label for alloc in result.audit_report().voting_rows] == ["Metal", "Clay", "Wood"]

    def it_flags_omitted_adjusted_and_unassigned_lines_with_their_notes(october):
        TransactionAdjustment.objects.create(
            source_kind="class", source_pk=october["owed"].pk, is_omitted=True, reason="Comped"
        )
        TransactionAdjustment.objects.create(
            source_kind="class",
            source_pk=october["not_due"].pk,
            override_percents={"instructor": "50", "guild": "30", "pl": "20"},
            reason="Shared kiln",
        )
        unassigned = _registration(
            None,
            guild=october["wood"],
            paid_at=datetime(2026, 10, 12, 18, tzinfo=UTC),
            class_at=datetime(2026, 10, 14, 18, tzinfo=UTC),
            amount=2000,
        )
        TransactionAdjustment.objects.create(
            source_kind="class",
            source_pk=october["earlier"].pk,
            override_percents={"instructor": "60", "guild": "20", "pl": "20"},
            reason="Paid in September, re-split",
        )
        result = build_reconciliation(window=OCTOBER)
        audit = result.audit_report()
        flagged = {
            line.source_pk: (line.omitted, line.overridden, line.unassigned, line.reason, line.note)
            for line in audit.flagged_lines
        }
        assert flagged == {
            october["owed"].pk: (True, False, False, "Comped", ""),
            october["not_due"].pk: (False, True, False, "Shared kiln", ""),
            unassigned.pk: (False, False, True, "", "instructor unset -> Past Lives"),
        }
        # A re-split line paid earlier carries its reason too, but is no flag of these dates.
        assert _line(result, october["earlier"]).reason == "Paid in September, re-split"
        assert all(
            entry.line.source_pk != october["owed"].pk
            for _k, _h, sections in audit.parts
            for s in sections
            for entry in s.entries
        )
        assert audit.ties


def _strip_to_totals(snapshot: ReconciliationSnapshot) -> None:
    """Make ``snapshot`` look like one of the five taken before #986: totals only."""
    results = dict(snapshot.results)
    del results["audit_lines"], results["voting"]
    ReconciliationSnapshot.objects.filter(pk=snapshot.pk).update(results=results)


@pytest.fixture
def september_snapshot() -> dict[str, Any]:
    wood = GuildFactory(name="Wood")
    instructor = MemberFactory(full_legal_name="Ada Lane", preferred_name="")
    reg = _registration(
        instructor,
        guild=wood,
        paid_at=datetime(2026, 9, 3, 18, tzinfo=UTC),
        class_at=datetime(2026, 9, 5, 18, tzinfo=UTC),
        payment_id="pi_sept",
    )
    snapshot = ReconciliationSnapshot.take(period_start=SEPTEMBER.start, period_end=SEPTEMBER.end)
    return {"wood": wood, "instructor": instructor, "reg": reg, "snapshot": snapshot}


def _pay_in_september_after_the_snapshot(world: dict[str, Any]) -> Member:
    """Money that moves after September was frozen: another class for its instructor, and a new instructor."""
    _registration(
        world["instructor"],
        guild=world["wood"],
        paid_at=datetime(2026, 9, 10, 18, tzinfo=UTC),
        class_at=datetime(2026, 9, 12, 18, tzinfo=UTC),
        title="Spoons",
    )
    newcomer = MemberFactory(full_legal_name="Bo Reyes", preferred_name="")
    _registration(
        newcomer,
        guild=world["wood"],
        paid_at=datetime(2026, 9, 11, 18, tzinfo=UTC),
        class_at=datetime(2026, 9, 13, 18, tzinfo=UTC),
        title="Stools",
    )
    return newcomer


def describe_snapshot_audit_result():
    def it_prints_a_new_snapshot_from_the_lines_it_froze(september_snapshot):
        _pay_in_september_after_the_snapshot(september_snapshot)

        result = snapshot_audit_result(september_snapshot["snapshot"])

        assert result.audit_lines_live is False
        assert [line.source_pk for line in result.audit_lines] == [september_snapshot["reg"].pk]
        assert result.audit_report().ties

    def it_reads_an_old_snapshots_lines_live_under_its_frozen_totals(september_snapshot):
        _strip_to_totals(september_snapshot["snapshot"])
        snapshot = ReconciliationSnapshot.objects.get(pk=september_snapshot["snapshot"].pk)

        result = snapshot_audit_result(snapshot)

        assert result.audit_lines_live is True
        assert [line.source_pk for line in result.audit_lines] == [september_snapshot["reg"].pk]
        assert result.audit_report().ties

    def it_names_every_recipient_whose_live_lines_no_longer_add_up(september_snapshot):
        _strip_to_totals(september_snapshot["snapshot"])
        _pay_in_september_after_the_snapshot(september_snapshot)
        snapshot = ReconciliationSnapshot.objects.get(pk=september_snapshot["snapshot"].pk)

        audit = snapshot_audit_result(snapshot).audit_report()

        drifted = {
            (section.alloc.kind, section.alloc.label): (section.lines_cents, section.alloc.total_cents)
            for section in audit.drifted
        }
        assert drifted == {
            (RecipientKind.INSTRUCTOR, "Ada Lane"): (14000, 7000),
            (RecipientKind.GUILD, "Wood"): (3000, 1000),
            (RecipientKind.PL, "Past Lives"): (6000, 2000),
        }
        assert audit.unplaced == [("Bo Reyes", 7000)]
        assert audit.lines_tie is False
        assert audit.ties is False


def describe_print_page():
    def it_prints_the_audit_report_for_an_admin(client: Client, october):
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        for marker in (
            "data-audit-summary",
            "data-audit-voting",
            'data-audit-part="guild"',
            'data-audit-part="instructor"',
            'data-audit-part="pl"',
            'data-audit-ties="yes"',
            "pi_owed",
            'data-audit-badge="owed_now"',
            'data-audit-badge="not_due"',
            "badge--ok",
            "badge--warn",
            "print-color-adjust: exact",
            "data-audit-fees-unknown",
            'data-audit-status-subtotal="owed_now"',
        ):
            assert marker in body, marker
        assert "data-audit-totals" in body  # the totals tables follow the tie-out
        assert "No guild votes behind these dates." in body

    def it_prints_the_projected_vote(client: Client):
        wood, metal, clay = GuildFactory(name="Wood"), GuildFactory(name="Metal"), GuildFactory(name="Clay")
        _vote(wood, metal, clay)
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert "data-audit-voting-projected" in body
        assert "raised to the $1,000.00 floor" in body

    def it_prints_a_snapshot_from_its_frozen_data(client: Client, september_snapshot):
        _vote(september_snapshot["wood"], GuildFactory(name="Metal"), GuildFactory(name="Clay"))
        _pay_in_september_after_the_snapshot(september_snapshot)
        _login_admin(client)
        body = client.get(f"{PRINT}?snapshot={september_snapshot['snapshot'].pk}").content.decode()
        assert "Its totals and transactions are as frozen that day." in body
        assert "data-audit-voting-frozen" in body
        assert "No guild votes behind these dates." in body  # nobody had voted when it was frozen
        assert "pi_sept" in body
        assert "Spoons" not in body
        assert 'data-audit-ties="yes"' in body

    def it_prints_an_old_snapshot_with_live_lines_and_the_drift(client: Client):
        wood, metal, clay = GuildFactory(name="Wood"), GuildFactory(name="Metal"), GuildFactory(name="Clay")
        _vote(wood, metal, clay)
        instructor = MemberFactory(full_legal_name="Ada Lane", preferred_name="")
        _registration(
            instructor,
            guild=wood,
            paid_at=datetime(2026, 9, 3, 18, tzinfo=UTC),
            class_at=datetime(2026, 9, 5, 18, tzinfo=UTC),
        )
        snapshot = ReconciliationSnapshot.take(period_start=SEPTEMBER.start, period_end=SEPTEMBER.end)
        _strip_to_totals(snapshot)
        _pay_in_september_after_the_snapshot({"wood": wood, "instructor": instructor})
        _login_admin(client)

        body = client.get(f"{PRINT}?snapshot={snapshot.pk}").content.decode()

        assert "the transactions under them are read today" in body
        assert "data-audit-voting-not-frozen" in body
        assert 'data-audit-ties="no"' in body
        assert f'data-audit-drift="instructor-{instructor.pk}"' in body
        assert "Changed since the snapshot" in body
        assert "Bo Reyes" in body

    def it_404s_a_snapshot_that_is_not_there(client: Client):
        _login_admin(client)
        assert client.get(f"{PRINT}?snapshot=999").status_code == 404
        assert client.get(f"{PRINT}?snapshot=abc").status_code == 404

    def it_links_the_snapshot_page_to_its_print(client: Client, september_snapshot):
        _login_admin(client)
        pk = september_snapshot["snapshot"].pk
        body = client.get(f"/billing/admin/reconciliation/snapshots/{pk}/").content.decode()
        assert f'{PRINT}?snapshot={pk}" target="_blank" data-pl-new-window' in body


def describe_a_scoped_viewer():
    @pytest.fixture
    def teacher(client: Client) -> Member:
        user = User.objects.create_user(username="auditteach", password="pass", email="auditteach@example.com")
        Member.objects.filter(user=user).update(
            instructor_slug="auditteach", instructor_oriented_at=timezone.now(), status=Member.Status.ACTIVE
        )
        _registration(
            user.member,
            guild=GuildFactory(name="Wood"),
            paid_at=datetime(2026, 10, 3, 18, tzinfo=UTC),
            class_at=datetime(2026, 10, 5, 18, tzinfo=UTC),
        )
        client.login(username="auditteach", password="pass")
        return user.member

    def it_keeps_their_own_report_without_the_audit(client: Client, teacher):
        response = client.get(OCTOBER_PRINT)
        assert response.status_code == 200
        body = response.content.decode()
        assert "Your Report" in body
        assert "data-audit-summary" not in body
        assert response.context["audit"] is None

    def it_refuses_a_snapshot(client: Client, teacher):
        snapshot = ReconciliationSnapshot.objects.create(
            period_start=SEPTEMBER.start, period_end=SEPTEMBER.end, results={}, grand_total_cents=0
        )
        assert client.get(f"{PRINT}?snapshot={snapshot.pk}").status_code == 403


def _piece_sale(*, pi: str, price_cents: int = 2800) -> Any:
    """A piece sold in October for ``price_cents`` by one artist, as checkout records it."""
    from sell.models import Sale
    from tests.sell.factories import PieceFactory

    piece = PieceFactory(created_by=MemberFactory(full_legal_name="Ida Potter", preferred_name=""), title="Lantern")
    sale = Sale.record(piece, payment_intent=pi, session_id=f"cs_{pi}", amount_cents=price_cents)
    Sale.objects.filter(pk=sale.pk).update(sold_at=datetime(2026, 10, 15, 18, tzinfo=UTC))
    return sale


def describe_piece_sale_card_fees():
    def it_shows_the_fee_taken_out_of_the_net_as_an_estimate_until_stripe_is_read(client: Client):
        sale = _piece_sale(pi="pi_piece_unread")
        result = build_reconciliation(window=OCTOBER)
        audit = result.audit_report()
        line = next(line for line in audit.lines if line.source_kind == "piece")
        assert line.source_pk == sale.pk
        assert (line.gross_cents, line.fee_taken_cents, line.fee_estimated) == (2800, 111, True)
        assert (audit.fee_taken_cents, audit.fee_estimated_cents, audit.fee_estimated_count) == (111, 111, 1)
        assert audit.fee_cents == 111  # the estimate stands in for the unread fee, so it is in the figure
        assert audit.fee_unknown_count == 0
        assert audit.deposited_unknown_count == 1
        assert audit.gross_cents - audit.refunded_cents - audit.fee_taken_cents == audit.net_cents
        assert audit.lines_tie
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert "data-audit-fee-taken>&minus;$1.11</td>" in body
        assert "$1.11 estimated, Stripe not read yet" in body
        assert "less card fees taken out of piece sales $1.11 ($1.11 of it estimated) is $26.89, equal to" in body
        assert "$1.11 of it the fixed card fee on 1 piece sale Stripe has not reported yet" in body
        assert 'class="check--warn" data-audit-check="fees"' in body

    def it_uses_stripes_own_fee_once_read(client: Client):
        _piece_sale(pi="pi_piece_read")
        _recorded_fee("pi_piece_read", 120, amount=2800)
        audit = build_reconciliation(window=OCTOBER).audit_report()
        assert (audit.fee_taken_cents, audit.fee_estimated_cents, audit.fee_cents) == (120, 0, 120)
        assert audit.deposited_unknown_count == 0
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert "data-audit-fees-estimated" not in body
        assert 'class="check--ok" data-audit-check="fees"' in body


def _strip_status_figures(snapshot: ReconciliationSnapshot) -> None:
    """Make ``snapshot`` look like July or August 2026: rows with totals and voting only, no status figures."""
    results = dict(snapshot.results)
    keep = {"label", "recipient_id", "total_cents", "transaction_count", "voting_cents"}
    results["groups"] = [
        {"kind": group["kind"], "rows": [{k: v for k, v in row.items() if k in keep} for row in group["rows"]]}
        for group in results["groups"]
    ]
    ReconciliationSnapshot.objects.filter(pk=snapshot.pk).update(results=results)


def describe_status_figures_on_old_snapshots():
    def it_reads_a_share_paid_after_the_month_as_it_stood_when_the_month_ended(september_snapshot):
        from billing.payouts import mark_paid_by_hand

        _strip_to_totals(september_snapshot["snapshot"])
        instructor = september_snapshot["instructor"]
        mark_paid_by_hand([("class", september_snapshot["reg"].pk, instructor.pk)], by=None)
        snapshot = ReconciliationSnapshot.objects.get(pk=september_snapshot["snapshot"].pk)

        audit = snapshot_audit_result(snapshot).audit_report()

        assert audit.status_drifted == []
        assert audit.ties is True
        [entry] = _section(snapshot_audit_result(snapshot), RecipientKind.INSTRUCTOR, instructor.pk).entries
        assert entry.share.status == AuditStatus.OWED_NOW

    def it_warns_of_status_that_really_disagrees_without_failing_the_tie_out(client: Client, september_snapshot):
        snapshot = september_snapshot["snapshot"]
        _strip_to_totals(snapshot)
        results = ReconciliationSnapshot.objects.get(pk=snapshot.pk).results
        for group in results["groups"]:
            for row in group["rows"]:
                if group["kind"] == "instructor":
                    row["owed_now_cents"], row["not_due_cents"] = 5000, 2000
        ReconciliationSnapshot.objects.filter(pk=snapshot.pk).update(results=results)
        instructor = september_snapshot["instructor"]

        audit = snapshot_audit_result(ReconciliationSnapshot.objects.get(pk=snapshot.pk)).audit_report()

        [section] = audit.status_drifted
        assert section.status_drift == [(AuditStatus.OWED_NOW, 5000, 7000), (AuditStatus.NOT_DUE, 2000, 0)]
        assert audit.ties is True  # drift moves money between columns, never a total
        _login_admin(client)
        body = client.get(f"{PRINT}?snapshot={snapshot.pk}").content.decode()
        assert f'class="check--warn" data-audit-status-drift="instructor-{instructor.pk}"' in body
        assert "Owed now frozen $50.00, read today $70.00; Not yet due frozen $20.00, read today $0.00" in body
        assert 'data-audit-ties="yes"' in body
        assert "Every total adds up from its transactions." in body

    def it_settles_a_september_signup_paid_by_hand_in_october_without_drift(client: Client):
        """Reviewer, #1729: a September signup, its share due Oct 5, paid by hand Oct 10."""
        from billing.payouts import mark_paid_by_hand

        wood = GuildFactory(name="Wood")
        instructor = MemberFactory(full_legal_name="Ada Lane", preferred_name="")
        reg = _registration(
            instructor,
            guild=wood,
            paid_at=datetime(2026, 9, 20, 18, tzinfo=UTC),
            class_at=datetime(2026, 10, 3, 18, tzinfo=UTC),
        )
        with patch("django.utils.timezone.now", return_value=datetime(2026, 10, 1, 18, tzinfo=UTC)):
            snapshot = ReconciliationSnapshot.take(period_start=SEPTEMBER.start, period_end=SEPTEMBER.end)
        frozen = next(
            row for group in snapshot.results["groups"] if group["kind"] == "instructor" for row in group["rows"]
        )
        assert (frozen["owed_now_cents"], frozen["not_due_cents"]) == (0, 7000)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 10, 10, 18, tzinfo=UTC)):
            assert mark_paid_by_hand([("class", reg.pk, instructor.pk)], by=None) == 1
        _strip_to_totals(snapshot)
        snapshot = ReconciliationSnapshot.objects.get(pk=snapshot.pk)

        september = snapshot_audit_result(snapshot)
        audit = september.audit_report()

        assert audit.status_drifted == []
        assert audit.ties is True
        sept_section = _section(september, RecipientKind.INSTRUCTOR, instructor.pk)
        assert sept_section.status_subtotals == [(AuditStatus.NOT_DUE, 7000)]
        october = _section(build_reconciliation(window=OCTOBER), RecipientKind.INSTRUCTOR, instructor.pk)
        assert october.status_subtotals == [(AuditStatus.PAID_BY_HAND, 7000)]  # Paid by hand in October only
        _login_admin(client)
        body = client.get(f"{PRINT}?snapshot={snapshot.pk}").content.decode()
        assert 'data-audit-ties="yes"' in body
        assert "data-audit-status-drift" not in body
        assert 'data-audit-status-subtotal="paid_by_hand"' not in body

    def it_leaves_a_snapshot_whose_status_still_holds_unflagged(september_snapshot):
        _strip_to_totals(september_snapshot["snapshot"])
        snapshot = ReconciliationSnapshot.objects.get(pk=september_snapshot["snapshot"].pk)
        audit = snapshot_audit_result(snapshot).audit_report()
        assert audit.status_drifted == []
        assert audit.ties

    def it_checks_no_status_on_a_snapshot_with_frozen_lines(september_snapshot):
        from billing.payouts import mark_paid_by_hand

        instructor = september_snapshot["instructor"]
        mark_paid_by_hand([("class", september_snapshot["reg"].pk, instructor.pk)], by=None)
        audit = snapshot_audit_result(september_snapshot["snapshot"]).audit_report()
        assert audit.status_drifted == []

    def it_says_a_month_that_froze_no_status_figures_shows_badges_as_read_today(client: Client, september_snapshot):
        _strip_to_totals(september_snapshot["snapshot"])
        _strip_status_figures(september_snapshot["snapshot"])
        snapshot = ReconciliationSnapshot.objects.get(pk=september_snapshot["snapshot"].pk)

        audit = snapshot_audit_result(snapshot).audit_report()

        assert audit.status_unfrozen is True
        assert audit.status_drifted == []
        _login_admin(client)
        body = client.get(f"{PRINT}?snapshot={snapshot.pk}").content.decode()
        assert "This month froze no status figures, so the badges are as read today." in body
        assert "data-audit-status-unfrozen" in body

    def it_says_nothing_of_status_on_a_live_month(october):
        assert build_reconciliation(window=OCTOBER).audit_report().status_unfrozen is False


def describe_payment_ids():
    def it_never_wraps_an_id(client: Client, october):
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert "font-size: 0.68rem; white-space: nowrap; }" in body
        assert "word-break: break-all" not in body


def describe_as_of_window_end():
    def _paid(**dates: Any) -> Any:
        from billing.payouts import LinePayout

        return LinePayout(state=LineState.PAID_BY_HAND, **dates)

    def it_keeps_a_share_paid_before_the_window_ended():
        from billing.reconciliation import _as_of_window_end

        payout = _paid(
            due_at=datetime(2026, 9, 7, tzinfo=UTC),
            owed_at=datetime(2026, 9, 7, tzinfo=UTC),
            paid_by_hand_at=datetime(2026, 9, 20, tzinfo=UTC),
        )
        assert _as_of_window_end(payout, SEPTEMBER) is payout

    def it_keeps_a_share_not_paid_by_hand():
        from billing.payouts import LinePayout
        from billing.reconciliation import _as_of_window_end

        payout = LinePayout(state=LineState.OWED, owed_at=datetime(2026, 9, 7, tzinfo=UTC))
        assert _as_of_window_end(payout, SEPTEMBER) is payout

    def it_reads_a_share_owed_after_the_window_as_owed_in_other_dates():
        from billing.reconciliation import _as_of_window_end

        payout = _paid(
            due_at=datetime(2026, 9, 7, tzinfo=UTC),
            owed_at=datetime(2026, 10, 2, tzinfo=UTC),
            paid_by_hand_at=datetime(2026, 10, 9, tzinfo=UTC),
        )
        read = _as_of_window_end(payout, SEPTEMBER)
        assert (read.state, read.paid_by_hand_at) == (LineState.DUE_LATER, None)

    def it_reads_a_credit_paid_by_credit_after_the_window_as_owed_in_it():
        from billing.payouts import LinePayout
        from billing.reconciliation import _as_of_window_end

        payout = LinePayout(
            state=LineState.PAID_BY_CREDIT,
            due_at=datetime(2026, 9, 7, tzinfo=UTC),
            owed_at=datetime(2026, 9, 7, tzinfo=UTC),
            paid_by_hand_at=datetime(2026, 10, 9, tzinfo=UTC),
        )
        read = _as_of_window_end(payout, SEPTEMBER)
        assert (read.state, read.paid_by_hand_at) == (LineState.OWED, None)


def describe_piece_sale_fee_from_a_pending_record():
    def it_labels_a_fee_no_recorded_record_backs_as_estimated(client: Client):
        _piece_sale(pi="pi_piece_pending")
        StripeFeeRecord.objects.create(
            stripe_payment_intent_id="pi_piece_pending",
            status=StripeFeeRecord.Status.PENDING,
            account=StripeFeeRecord.Account.ACTIVE,
            amount_cents=2800,
            fee_cents=95,
        )
        audit = build_reconciliation(window=OCTOBER).audit_report()
        line = next(line for line in audit.lines if line.source_kind == "piece")
        assert (line.stripe_fee_cents, line.fee_taken_cents, line.fee_estimated) == (None, 95, True)
        assert (audit.fee_cents, audit.fee_estimated_cents, audit.fee_unknown_count) == (95, 95, 0)
        _login_admin(client)
        body = client.get(OCTOBER_PRINT).content.decode()
        assert "$0.95 estimated, Stripe not read yet" in body


def describe_a_fee_that_will_never_be_read():
    def _lost(payment_id: str) -> None:
        StripeFeeRecord.objects.create(stripe_payment_intent_id=payment_id, status=StripeFeeRecord.Status.NOT_FOUND)

    @pytest.fixture
    def _charges() -> None:
        """One class charge and one piece sale still to be read, and one of each on neither Stripe account."""
        when = datetime(2026, 10, 10, 18, tzinfo=UTC)
        for payment_id in ("pi_waits", "pi_lost"):
            registration = _registration(
                MemberFactory(), guild=GuildFactory(), paid_at=when, class_at=when, payment_id=payment_id
            )
            Registration.objects.filter(pk=registration.pk).update(credit_cents=1000)
        for payment_id in ("pi_piece_waits", "pi_piece_lost"):
            _piece_sale(pi=payment_id)

    def _body(client: Client, url: str = OCTOBER_PRINT) -> str:
        return html.unescape(client.get(url).content.decode())

    def it_is_counted_apart_from_one_still_to_be_read(client: Client, _charges: None):
        _login_admin(client)
        before = _body(client)
        assert "$2.22 estimated, Stripe not read yet" in before
        assert "2 not read yet, not in this figure" in before
        assert "4 charges not read yet, not in it" in before
        assert "2 piece sales Stripe has not reported yet; 2 charges not read from Stripe yet, so not in it" in before
        assert before.count('<span class="muted">Not read yet</span>') == 2
        _lost("pi_lost"), _lost("pi_piece_lost")
        after = _body(client)
        assert "$2.22 estimated, 1 fee not read yet and 1 not known" in after
        assert "1 not read yet and 1 not known, not in this figure" in after
        assert "2 charges not read yet and 2 not known, not in it" in after
        assert "on 2 piece sales (1 fee not read yet and 1 not known)" in after
        assert "; 2 charges with no fee read (1 not read yet and 1 not known), so not in it" in after
        assert after.count('<span class="muted">Not read yet</span>') == 1
        assert after.count('<span class="muted">Not known</span>') == 1

    def it_keeps_a_frozen_month_s_words(client: Client, _charges: None):
        """A snapshot froze which fees were missing and not why."""
        _lost("pi_lost"), _lost("pi_piece_lost")
        with patch("django.utils.timezone.now", return_value=datetime(2026, 11, 2, 18, tzinfo=UTC)):
            snapshot = ReconciliationSnapshot.take(period_start=OCTOBER.start, period_end=OCTOBER.end)
        _login_admin(client)
        body = _body(client, f"{PRINT}?snapshot={snapshot.pk}")
        assert "$2.22 estimated, Stripe not read yet" in body
        assert "2 not read yet, not in this figure" in body
        assert "not known" not in body

    def it_is_said_of_a_gift_certificate_too(client: Client):
        certificate = GiftCertificate.objects.create(
            amount_cents=5000,
            recipient_name="Sam Okafor",
            recipient_email="sam@example.com",
            from_name="Jordan",
            buyer_name="Jordan Lee",
            buyer_email="jordan@example.com",
            code="PL-AUDT-0001",
            stripe_payment_id="pi_gift",
            issued_at=datetime(2026, 10, 10, 18, tzinfo=UTC),
        )
        Credit.objects.create(unit=Credit.Unit.DOLLARS, amount=5000, certificate=certificate, kind=Credit.Kind.BOUGHT)
        _login_admin(client)
        credits = "/billing/admin/dashboard/?tab=credits&start=2026-10-01&end=2026-10-31"
        for url in (OCTOBER_PRINT, credits):
            assert "Stripe's fee not read yet" in _body(client, url)
        frozen = gift_credit_summary(OCTOBER).to_dict()
        _lost(certificate.stripe_payment_id)
        for url in (OCTOBER_PRINT, credits):
            assert "Stripe's fee not known" in _body(client, url)
            assert "read for all of them yet" not in _body(client, url)
        assert gift_credit_summary(OCTOBER).to_dict() == frozen  # a snapshot freezes what it did
