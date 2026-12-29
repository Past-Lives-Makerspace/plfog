"""BDD specs for the fines policy (#1676, part 1): each tier's math, sending, the 48 hours, approvals and decisions."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext

from billing import fines
from billing.models import Fine, FineSplit
from core.models import EventDelivery, Notification, TransactionalEmailLog
from membership.models import GuildStaffMembership, Member
from membership.services.account_deletion import delete_own_account
from tests.billing.factories import FineFactory
from tests.membership.factories import (
    GuildFactory,
    LeadershipListingFactory,
    LeadershipRoleFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 28, 20, 0, tzinfo=dt_timezone.utc)
_numbers = count()
D = Decimal


def _person(name: str, *, admin: bool = False) -> Member:
    MembershipPlanFactory()
    username = f"{name.lower().replace(' ', '')}{next(_numbers)}"
    member = User.objects.create_user(username=username, email=f"{username}@example.com").member
    member.full_legal_name = name
    member.status = Member.Status.ACTIVE
    member.fog_role = Member.FogRole.ADMIN if admin else Member.FogRole.MEMBER
    member.save()
    return member


def _executor(name: str = "Casey Decider", **listing: Any) -> Member:
    member = _person(name)
    LeadershipRoleFactory(listing=LeadershipListingFactory(member=member, **listing), title="Guild Executor")
    return member


def _draft(*, amount: str | None = "20", **fields: Any) -> Fine:
    """A saved draft with its split, by default a $20 Tier 1 fine written by an officer."""
    values: dict[str, Any] = {"tier": Fine.Tier.NUISANCE, "incident_date": date(2026, 12, 27), **fields}
    for role in ("member", "issued_by"):
        values.setdefault(role, _person(role.replace("_", " ").title()))
    fine = FineFactory.build(**{"guild": None, **values, "source_of_authority": values["issued_by"]})
    if "guild" not in fields:
        fine.guild = GuildFactory()
    if fine.guild is not None:  # whoever writes one is an officer of that guild
        GuildStaffMembership.objects.get_or_create(guild=fine.guild, member=fine.issued_by, role="treasurer")
    return fines.save_draft(fine, nuisance_amount=None if fine.tier != 1 or amount is None else D(amount))


def _labor(hours: str = "2", **fields: Any) -> Fine:
    fields.setdefault("labor_payee", _person("Pat Fixer"))
    return _draft(tier=Fine.Tier.LABOR, labor_hours=D(hours), **fields)


def _sent(at: datetime = NOW, **fields: Any) -> Fine:
    with patch("django.utils.timezone.now", return_value=at):
        return fines.submit(_draft(**fields))


def _rows(fine: Fine) -> list[tuple[str, str, Decimal]]:
    return [(split.recipient_type, split.reason, split.amount) for split in fine.splits.all()]


def _split(**inputs: Any) -> list[tuple[str, Decimal]]:
    return [(line.recipient_type.value, line.amount) for line in fines.split_fine(**{"has_guild": True, **inputs})]


def describe_split_fine():
    def describe_tier_1():
        @pytest.mark.parametrize("amount", range(5, 51, 5))
        def it_splits_every_step_80_20(amount):
            guild, admin = D(amount) * D("0.8"), D(amount) * D("0.2")
            assert _split(tier=1, nuisance_amount=D(amount)) == [("guild", guild), ("admin", admin)]

        def it_is_all_admin_with_no_guild_space_involved():
            assert _split(tier=1, nuisance_amount=D(35), has_guild=False) == [("admin", D(35))]

        @pytest.mark.parametrize("amount", ["0", "-5", "4", "7.50", "51", "55"])
        def it_refuses_anything_else(amount):
            with pytest.raises(fines.FineError, match=r"\$5 to \$50, in \$5 steps"):
                _split(tier=1, nuisance_amount=D(amount))

        def it_is_nothing_before_an_amount_is_picked():
            assert _split(tier=1) == []

    def describe_tier_2():
        def it_is_50_an_hour_split_35_and_7_50_each():
            assert _split(tier=2, labor_hours=D(1)) == [
                ("member", D("35.00")),
                ("guild", D("7.50")),
                ("admin", D("7.50")),
            ]

        def it_gives_admin_the_odd_half_cent():
            assert _split(tier=2, labor_hours=D("0.25")) == [
                ("member", D("8.75")),
                ("guild", D("1.88")),
                ("admin", D("1.87")),
            ]

        def it_sums_to_50_an_hour_for_any_hundredth_of_an_hour():
            for hundredths in range(1, 801):
                hours = D(hundredths) / 100
                lines = fines.split_fine(tier=2, has_guild=True, labor_hours=hours)
                assert fines.total(lines) == hours * 50

        @pytest.mark.parametrize("hours", ["0", "-1"])
        def it_refuses_hours_that_are_not_positive(hours):
            with pytest.raises(fines.FineError, match="Hours of labor"):
                _split(tier=2, labor_hours=D(hours))

        def it_needs_a_guild():
            with pytest.raises(fines.FineError, match="no guild space"):
                _split(tier=2, labor_hours=D(1), has_guild=False)

    def describe_tier_3():
        def it_pays_parts_at_cost_splits_the_20_percent_and_adds_labor():
            assert _split(tier=3, parts_cost=D(100), labor_hours=D(2)) == [
                ("member", D("100.00")),
                ("guild", D("16.00")),
                ("admin", D("4.00")),
                ("member", D("70.00")),
                ("guild", D("15.00")),
                ("admin", D("15.00")),
            ]

        def it_needs_no_labor():
            assert _split(tier=3, parts_cost=D(100)) == [
                ("member", D("100.00")),
                ("guild", D("16.00")),
                ("admin", D("4.00")),
            ]

        def it_sums_to_the_cent_for_any_cost():
            for cents in range(1, 1200):
                cost = D(cents) / 100
                lines = fines.split_fine(tier=3, has_guild=True, parts_cost=cost)
                assert fines.total(lines) == cost + (cost * D("0.2")).quantize(D("0.01"), "ROUND_HALF_UP")

        def it_counts_only_the_labor_while_the_parts_are_unknown():
            assert sum(amount for _to, amount in _split(tier=3, labor_hours=D(1))) == 50

        @pytest.mark.parametrize("cost", ["0", "-3"])
        def it_refuses_a_cost_that_is_not_positive(cost):
            with pytest.raises(fines.FineError, match="Parts cost"):
                _split(tier=3, parts_cost=D(cost))

    def describe_tier_4():
        def it_pays_a_sawstop_out_to_parts_and_the_replacer():
            lines = fines.split_fine(tier=4, has_guild=True, named_fine="sawstop")
            assert [(line.label, line.reason.value, line.amount) for line in lines] == [
                ("Cartridge", "parts", D(130)),
                ("Blade", "parts", D(45)),
                ("Replacement", "labor", D(25)),
            ]
            assert fines.total(lines) == fines.NAMED_FINES["sawstop"].price == 200

        def it_needs_a_guild_for_a_sawstop():
            with pytest.raises(fines.FineError, match="no guild space"):
                _split(tier=4, named_fine="sawstop", has_guild=False)

        def it_puts_a_dumpster_on_the_default_split():
            assert _split(tier=4, named_fine="dumpster") == [("guild", D(80)), ("admin", D(20))]
            assert _split(tier=4, named_fine="dumpster", has_guild=False) == [("admin", D(100))]

    def it_fails_loudly_on_a_tier_that_does_not_exist():
        with pytest.raises(ValueError, match="Unknown fine tier 9"):
            _split(tier=9)


def describe_reduced_amounts():
    def it_keeps_each_share_and_always_sums():
        assert fines.reduced_amounts([D(100), D(16), D(4)], D(60)) == [D(50), D(8), D(2)]
        for cents in range(1, 12000, 7):
            target = D(cents) / 100
            assert sum(fines.reduced_amounts([D(100), D(16), D("4.01")], target)) == target

    def it_gives_a_leftover_cent_to_the_line_that_lost_most():
        assert fines.reduced_amounts([D(80), D(20)], D("33.33")) == [D("26.66"), D("6.67")]


def describe_save_draft():
    def it_writes_the_amount_and_who_each_line_pays():
        worker, buyer, guild = _person("Work Er"), _person("Buy Er"), GuildFactory()
        fine = _draft(
            tier=Fine.Tier.DAMAGE,
            guild=guild,
            parts_cost=D(100),
            parts_payee=buyer,
            labor_hours=D(1),
            labor_payee=worker,
        )
        assert (fine.status, fine.amount, fine.sent_at) == ("draft", D("170.00"), None)
        assert [split.recipient_name for split in fine.splits.all()] == [
            "Buy Er",
            guild.name,
            "Admin",
            "Work Er",
            guild.name,
            "Admin",
        ]
        assert not mail.outbox

    def it_replaces_the_split_and_the_approval_on_an_edit():
        fine = _draft()
        Fine.objects.filter(pk=fine.pk).update(status="approved", approved_by=_person("Ad Min", admin=True))
        fine.refresh_from_db()
        fines.save_draft(fine, nuisance_amount=D(50))
        fine.refresh_from_db()
        assert (fine.status, fine.approved_by, fine.amount) == ("draft", None, D(50))
        assert _rows(fine) == [("guild", "share", D(40)), ("admin", "share", D(10))]

    def it_refuses_a_fine_already_sent():
        fine = _draft()
        fines.submit(fine)
        with pytest.raises(fines.FineError, match="already sent"):
            fines.save_draft(fine, nuisance_amount=D(5))  # the caller's copy still says draft
        assert Fine.objects.get(pk=fine.pk).amount == 20

    def it_refuses_one_deleted_meanwhile():
        fine = _draft()
        Fine.objects.filter(pk=fine.pk).delete()
        with pytest.raises(fines.FineError, match="was deleted"):
            fines.save_draft(fine, nuisance_amount=D(5))


def describe_delete_unsent():
    def it_deletes_a_draft_and_keeps_a_sent_fine():
        fine, sent = _draft(), _sent()
        fines.delete_unsent(fine)
        with pytest.raises(fines.FineError, match="can't be deleted"):
            fines.delete_unsent(sent)
        assert list(Fine.objects.all()) == [sent]


def describe_submit():
    def it_emails_the_notice_and_starts_the_48_hours_at_the_send():
        fine = _sent(description="Cut a nail.\nWith the good blade.")
        assert (fine.status, fine.sent_at) == ("sent", NOW)
        assert fine.contest_deadline == NOW + timedelta(hours=48)
        assert fine.original_amount == fine.amount == 20
        [email] = mail.outbox
        assert email.to == [fine.member.user.email]
        assert email.subject == "You've been fined $20.00"
        html = email.alternatives[0][0]
        for body in (email.body, html):
            assert "Tier 1: Nuisance" in body and "$20.00" in body and "48 hours" in body
            assert "Wednesday, December 30 at 12:00 PM" in body
            assert fines.fine_url(fine) in body and "With the good blade." in body
        assert "Contest This Fine" in html
        assert TransactionalEmailLog.objects.get().trigger_kind == "billing.fine_notice"
        assert not Notification.objects.exists()

    def it_escapes_what_the_officer_wrote():
        _sent(description="<script>x</script>")
        assert "<script>x" not in mail.outbox[0].alternatives[0][0]

    def it_says_how_the_amount_was_reached():
        payee = _person("Pat Payee")
        fine = _draft(
            tier=Fine.Tier.DAMAGE,
            parts_cost=D(40),
            parts_payee=payee,
            labor_hours=D("1.5"),
            labor_payee=payee,
        )
        fines.submit(fine)
        assert "$40.00 in parts plus 20%, and 1.5 hours of labor at $50 an hour" in mail.outbox[0].body

    def it_goes_out_once_when_sent_twice():
        fine = _draft()
        fines.submit(fine)
        with pytest.raises(fines.FineError, match="already sent"):
            fines.submit(fine)
        assert len(mail.outbox) == 1

    def it_stays_unsent_when_the_email_fails_and_can_be_sent_again():
        fine = _draft()
        with (
            patch("core.email.send_mail", side_effect=OSError("down")),
            patch("core.email.EmailMultiAlternatives.send", side_effect=OSError("down")),
        ):
            with pytest.raises(fines.FineError, match="does not stand yet"):
                fines.submit(fine)
        fine.refresh_from_db()
        assert (fine.status, fine.sent_at, fine.contest_deadline, fine.original_amount) == ("draft", None, None, None)
        assert TransactionalEmailLog.objects.get().status == "failed"
        assert not EventDelivery.objects.exists()
        assert fines.submit(fine).status == "sent"

    def it_refuses_a_member_no_email_can_reach():
        fine = _draft()
        User.objects.filter(pk=fine.member.user_id).update(email="")
        with pytest.raises(fines.FineError, match="can't use the portal or has no email"):
            fines.submit(fine)
        Member.objects.filter(pk=fine.member_id).update(user=None)
        with pytest.raises(fines.FineError, match="can't use the portal or has no email"):
            fines.submit(fine)
        assert Fine.objects.get().sent_at is None

    def it_refuses_a_deleted_member_and_an_inactive_account():
        gone, locked_out = _draft(), _draft()
        delete_own_account(gone.member)
        User.objects.filter(pk=locked_out.member.user_id).update(is_active=False)
        for fine in (gone, locked_out):
            with pytest.raises(fines.FineError, match="can't use the portal or has no email"):
                fines.submit(Fine.objects.get(pk=fine.pk))
        assert set(Fine.objects.values_list("status", "sent_at")) == {("draft", None)}
        assert not mail.outbox

    def it_reads_the_source_of_authority_again():
        fine, authority = _draft(), _person("Auth Ority")
        fine.source_of_authority = authority
        fine.save()
        with pytest.raises(fines.FineError, match="no longer an officer of .* Change the source of authority"):
            fines.submit(fine)
        admins = [_person("Ad Min", admin=True) for _ in range(2)]
        unguilded = _draft(guild=None, issued_by=admins[0])
        unguilded.source_of_authority = admins[1]
        unguilded.save()
        Member.objects.filter(pk=admins[1].pk).update(fog_role=Member.FogRole.MEMBER)
        with pytest.raises(fines.FineError, match="no longer an admin. Change the source of authority"):
            fines.submit(Fine.objects.get(pk=unguilded.pk))
        assert not mail.outbox

    @pytest.mark.parametrize(
        ("field", "words"),
        [("labor_payee", "Change who did the work"), ("parts_payee", "Change who paid for the parts")],
    )
    def it_reads_the_payees_again(field, words):
        payees = {name: _person(name) for name in ("labor_payee", "parts_payee")}
        fine = _draft(tier=4, named_fine="sawstop", **payees)
        Member.objects.filter(pk=payees[field].pk).update(status=Member.Status.FORMER)
        with pytest.raises(fines.FineError, match=f"no longer an active member. {words}"):
            fines.submit(Fine.objects.get(pk=fine.pk))
        assert Fine.objects.get().sent_at is None

    def it_refuses_a_row_saved_since_the_caller_read_it():
        fine = _draft()
        stale = Fine.objects.get(pk=fine.pk)
        fines.save_draft(fine, nuisance_amount=D(50))
        with pytest.raises(fines.FineError, match="changed before it could be sent"):
            fines.submit(stale)
        assert not mail.outbox

    @pytest.mark.parametrize(
        ("fields", "words"),
        [
            ({"amount": None}, "add the amount"),
            ({"tier": 2}, "add the hours of labor and who did the work"),
            ({"tier": 3}, "add what the parts cost and who paid for the parts"),
            ({"tier": 3, "labor_hours": D(1), "parts_cost": D(5)}, "add who did the work and who paid"),
            ({"tier": 4, "named_fine": "sawstop"}, "add who did the work and who paid"),
        ],
    )
    def it_waits_for_what_a_draft_left_out(fields, words):
        fine = _draft(**fields)
        with pytest.raises(fines.FineError, match=words):
            fines.submit(fine)
        assert not mail.outbox

    @pytest.mark.postgres_only
    def it_locks_the_row_it_sends():
        fine = _draft()
        with CaptureQueriesContext(
            connection,
        ) as queries:
            fines.submit(fine)
        assert any("FOR NO KEY UPDATE" in q["sql"] and "billing_fine" in q["sql"] for q in queries)


def describe_the_database():
    def it_refuses_a_standing_fine_with_no_send_time():
        with pytest.raises(IntegrityError), transaction.atomic():
            Fine.objects.filter(pk=_draft().pk).update(status="sent")

    def it_refuses_a_cancelled_fine_nobody_signed():
        fine = fines.submit(_draft())
        with pytest.raises(IntegrityError), transaction.atomic():
            Fine.objects.filter(pk=fine.pk).update(status="cancelled")

    def it_refuses_a_second_fine_from_the_same_form():
        fine = _draft()
        with pytest.raises(IntegrityError), transaction.atomic():
            FineFactory(form_key=fine.form_key)


def describe_approval():
    def it_is_not_needed_at_exactly_200():
        assert fines.submit(_labor("4")).status == "sent"

    def it_is_needed_over_200():
        admin = _person("Ad Min", admin=True)
        fine = fines.submit(_labor("4.01"))
        assert (fine.status, fine.sent_at) == ("awaiting_approval", None)
        [email] = mail.outbox
        assert email.to == [admin.user.email]
        assert "It is over $200." in email.body and fines.fine_url(fine) in email.body
        with pytest.raises(fines.FineError, match="waiting for an admin"):
            fines.submit(fine)

    def it_counts_every_fine_for_the_same_incident_and_says_why():
        first = _labor("3")
        fines.submit(first)
        same = {"member": first.member, "guild": first.guild}
        second = _labor("1.01", **same)
        [reason] = fines.approval_reasons(second)
        assert "come to $200.50 together" in reason and "split into several fines" in reason
        assert fines.submit(second).status == "awaiting_approval"

    def it_leaves_out_other_days_guilds_members_and_voided_fines():
        first = _labor("4")
        for fields in (
            {"member": first.member, "guild": first.guild, "incident_date": date(2026, 12, 26)},
            {"member": first.member},
            {"guild": first.guild},
        ):
            assert fines.approval_reasons(_labor("1", **fields)) == []
        _executor()
        fines.submit(first)
        fines.contest(first, text="No.")
        fines.decide(first, by=fines.executors().get(), decision="void", note="Wrong person.")
        assert fines.approval_reasons(_labor("1", member=first.member, guild=first.guild)) == []

    def it_groups_fines_with_no_guild_together():
        first = _draft(tier=4, named_fine="dumpster", guild=None)
        assert fines.incident_total(_draft(member=first.member, guild=None)) == 120

    def it_is_needed_for_your_own_labor_at_any_amount():
        officer = _person("Of Ficer")
        fine = _labor("0.1", issued_by=officer, labor_payee=officer)
        assert fines.approval_reasons(fine) == ["It pays the officer who wrote it for their own labor."]
        sawstop = _draft(
            tier=4, named_fine="sawstop", issued_by=officer, labor_payee=officer, parts_payee=_person("Buy Er")
        )
        assert fines.submit(sawstop).status == "awaiting_approval"

    def it_sends_the_notice_once_another_admin_approves():
        admin = _person("Ad Min", admin=True)
        waiting = fines.submit(_labor("5"))
        sent = fines.approve(waiting, by=admin, seen=fines.version(waiting))
        assert (sent.status, sent.approved_by) == ("sent", admin)
        assert mail.outbox[-1].to == [sent.member.user.email]
        with pytest.raises(fines.FineError, match="not waiting"):
            fines.approve(sent, by=admin, seen=fines.version(sent))

    def it_is_never_the_writers_the_paid_workers_or_the_fined_members_to_give():
        writer, worker, fined = (_person(name, admin=True) for name in ("Wri Ter", "Work Er", "Fi Ned"))
        fine = fines.submit(_labor("5", issued_by=writer, labor_payee=worker, member=fined))
        for barred in (writer, worker, fined, _person("Plain Member")):
            with pytest.raises(fines.FineError, match="Another admin"):
                fines.approve(fine, by=barred, seen=fines.version(fine))
        assert not mail.outbox  # no admin is left to ask, and none of these is asked

    def it_refuses_an_approval_of_an_older_version():
        admin = _person("Ad Min", admin=True)
        fine = fines.submit(_labor("5"))
        seen = fines.version(fine)
        fine.labor_hours = D(50)
        fines.submit(fines.save_draft(fine))
        with pytest.raises(fines.FineError, match="changed since you opened it"):
            fines.approve(fine, by=admin, seen=seen)

    def it_sends_nothing_an_admin_never_saw_when_an_edit_lands_right_after_the_approval():
        admin = _person("Ad Min", admin=True)
        fine = fines.submit(_labor("5"))
        real_submit = fines.submit

        def _edited_first(approved: Fine) -> Fine:
            edited = Fine.objects.get(pk=fine.pk)
            edited.description, edited.labor_hours = "Words nobody approved.", D(1)
            fines.save_draft(edited)
            return real_submit(approved)

        mail.outbox.clear()
        with patch("billing.fines.submit", side_effect=_edited_first):
            with pytest.raises(fines.FineError, match="changed before it could be sent"):
                fines.approve(fine, by=admin, seen=fines.version(fine))
        fine.refresh_from_db()
        assert (fine.status, fine.approved_by, fine.sent_at) == ("draft", None, None)
        assert not mail.outbox

    def it_is_not_given_to_a_fine_that_cannot_reach_its_member():
        admin = _person("Ad Min", admin=True)
        fine = fines.submit(_labor("5"))
        delete_own_account(fine.member)
        fine = Fine.objects.get()
        with pytest.raises(fines.FineError, match="can't use the portal or has no email"):
            fines.approve(fine, by=admin, seen=fines.version(fine))
        fine.refresh_from_db()
        assert (fine.status, fine.approved_by, fine.sent_at) == ("awaiting_approval", None, None)

    def it_says_whether_anybody_was_asked():
        assert fines.submit(_labor("5")).told is False
        _person("Ad Min", admin=True)
        assert fines.submit(_labor("5")).told is True

    def it_keeps_the_approval_when_the_notice_fails():
        admin = _person("Ad Min", admin=True)
        fine = fines.submit(_labor("5"))
        with patch("billing.fines._send_notice", return_value=False), pytest.raises(fines.FineError):
            fines.approve(fine, by=admin, seen=fines.version(fine))
        fine.refresh_from_db()
        assert (fine.status, fine.approved_by, fine.sent_at) == ("approved", admin, None)
        assert fines.submit(fine).status == "sent"


def describe_contest():
    @pytest.mark.parametrize(
        ("after", "is_open"),
        [
            (timedelta(0), True),
            (timedelta(hours=48) - timedelta(microseconds=1), True),
            (timedelta(hours=48), False),
            (timedelta(hours=49), False),
        ],
    )
    def it_is_open_until_just_before_48_hours(after, is_open):
        fine = _sent()
        assert fine.contest_open(NOW + after) is is_open
        with patch("django.utils.timezone.now", return_value=NOW + after):
            if is_open:
                assert fines.contest(fine, text="Not me.").contested_at == NOW + after
            else:
                with pytest.raises(fines.FineError, match="48 hours to contest this fine are over"):
                    fines.contest(fine, text="Not me.")
        fine.refresh_from_db()
        assert fine.status == ("contested" if is_open else "sent")

    def it_reads_the_clock_after_the_lock():
        fine = _sent()
        clock = [NOW]

        def _slow_lock(row: Fine) -> Fine:
            clock[0] = fine.contest_deadline  # the wait for the row ran past the deadline
            return Fine.objects.get(pk=row.pk)

        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock[0]),
            patch("billing.fines._locked", side_effect=_slow_lock),
            pytest.raises(fines.FineError, match="are over"),
        ):
            fines.contest(fine, text="Late.")

    def it_emails_the_guild_executor():
        _person("Ad Min", admin=True)
        executor, fine = _executor(), fines.submit(_draft())
        mail.outbox.clear()
        contested = fines.contest(fine, text="I was away.")
        assert (contested.status, contested.contest_text) == ("contested", "I was away.")
        [email] = mail.outbox
        assert email.to == [executor.user.email]
        assert "I was away." in email.body
        with pytest.raises(fines.FineError, match="already contested"):
            fines.contest(fine, text="Again.")

    def it_stands_even_when_the_email_to_the_decider_breaks():
        fine = fines.submit(_draft())
        with patch("core.events.emit.emit", side_effect=RuntimeError("boom")):
            assert fines.contest(fine, text="No.").status == "contested"

    def it_is_not_open_on_a_draft():
        fine = _draft()
        assert fine.contest_open() is False
        with pytest.raises(fines.FineError):
            fines.contest(fine, text="Early.")


def describe_cancel():
    def it_takes_a_sent_fine_back_and_tells_the_member():
        writer = _person("Wri Ter")
        fine = _sent(issued_by=writer)
        mail.outbox.clear()
        with patch("django.utils.timezone.now", return_value=NOW + timedelta(hours=1)):
            done = fines.cancel(fine, by=writer)
        done.refresh_from_db()
        assert (done.status, done.cancelled_by, done.cancelled_at) == ("cancelled", writer, NOW + timedelta(hours=1))
        assert (done.outcome_label, done.decision, done.decided_by, done.amount) == ("Cancelled", "", None, 20)
        [email] = mail.outbox
        assert (email.to, email.subject) == ([fine.member.user.email], "Your fine was cancelled")
        assert "Your $20.00 fine was cancelled. You owe nothing." in email.body

    @pytest.mark.parametrize(
        ("after", "is_open"),
        [(timedelta(hours=48) - timedelta(microseconds=1), True), (timedelta(hours=48), False)],
    )
    def it_ends_with_the_48_hours(after, is_open):
        fine = _sent()
        with patch("django.utils.timezone.now", return_value=NOW + after):
            if is_open:
                assert fines.cancel(fine, by=fine.issued_by).is_cancelled
            else:
                with pytest.raises(fines.FineError, match="only be cancelled in the 48 hours"):
                    fines.cancel(fine, by=fine.issued_by)
        assert Fine.objects.get().status == ("cancelled" if is_open else "sent")

    def it_reads_the_clock_after_the_lock():
        fine = _sent()
        clock = [NOW]

        def _slow_lock(row: Fine) -> Fine:
            clock[0] = fine.contest_deadline
            return Fine.objects.get(pk=row.pk)

        with (
            patch("django.utils.timezone.now", side_effect=lambda: clock[0]),
            patch("billing.fines._locked", side_effect=_slow_lock),
            pytest.raises(fines.FineError, match="only be cancelled in the 48 hours"),
        ):
            fines.cancel(fine, by=fine.issued_by)

    def it_leaves_a_contested_decided_or_unsent_fine_alone():
        executor = _executor()
        fine = _draft()
        with pytest.raises(fines.FineError, match="only be cancelled in the 48 hours"):
            fines.cancel(fine, by=fine.issued_by)
        fines.submit(fine)
        fines.contest(fine, text="Not me.")
        with pytest.raises(fines.FineError, match="waits for a decision"):
            fines.cancel(fine, by=fine.issued_by)
        fines.decide(fine, by=executor, decision="uphold", note="Yes.")
        with pytest.raises(fines.FineError, match="only be cancelled in the 48 hours"):
            fines.cancel(fine, by=fine.issued_by)
        assert Fine.objects.get().decision == "uphold"

    def it_is_final():
        fine = fines.submit(_draft())
        fines.cancel(fine, by=fine.issued_by)
        with pytest.raises(fines.FineError, match="already cancelled"):
            fines.cancel(fine, by=fine.issued_by)
        with pytest.raises(fines.FineError, match="was cancelled. You owe nothing"):
            fines.contest(fine, text="Not me.")

    def it_stands_when_the_member_cannot_be_emailed():
        fine = fines.submit(_draft())
        User.objects.filter(pk=fine.member.user_id).update(email="")
        done = fines.cancel(fine, by=fine.issued_by)
        assert (done.told, Fine.objects.get().status) == (False, "cancelled")

    def it_no_longer_counts_toward_its_incident():
        first = _labor("4")
        fines.submit(first)
        second = _labor("1", member=first.member, guild=first.guild)
        assert fines.incident_total(second) == 250
        fines.cancel(first, by=first.issued_by)
        assert fines.incident_total(second) == 50
        assert fines.submit(second).status == "sent"
        assert list(Fine.objects.not_void()) == [second]


def describe_deciders():
    def it_is_whoever_the_leadership_listing_shows_as_guild_executor():
        _person("Ad Min", admin=True)
        executor = _executor()
        _executor("Un Listed", is_listed=False)
        former = _executor("For Mer")
        Member.objects.filter(pk=former.pk).update(status=Member.Status.FORMER)
        assert list(fines.deciders(_draft())) == [executor]

    def it_is_the_admins_when_nobody_holds_the_title_or_its_holder_is_fined():
        admin = _person("Ad Min", admin=True)
        assert list(fines.deciders(_draft())) == [admin]
        assert list(fines.deciders(_draft(member=_executor()))) == [admin]
        other = _person("Other Admin", admin=True)
        Member.objects.filter(pk=fines.executors().get().pk).update(status=Member.Status.FORMER)
        assert list(fines.deciders(_draft(member=admin))) == [other]


def describe_decide():
    def _contested(**fields: Any) -> Fine:
        fine = (
            _draft(**fields)
            if fields.get("tier", 1) != 2
            else _labor(**{k: v for k, v in fields.items() if k != "tier"})
        )
        fines.submit(fine)
        contested = fines.contest(fine, text="Not me.")
        mail.outbox.clear()
        return contested

    def it_upholds():
        executor, fine = _executor(), _contested()
        done = fines.decide(fine, by=executor, decision="uphold", note="The camera shows it.")
        assert (done.status, done.decision, done.decided_by, done.amount) == ("decided", "uphold", executor, 20)
        assert done.decided_at is not None and done.outcome_label == "Upheld"
        email = mail.outbox[0]
        assert email.to == [fine.member.user.email]
        assert "Your fine stands. You owe $20.00." in email.body and "The camera shows it." in email.body

    def it_reduces_the_amount_and_every_line_in_proportion():
        executor, fine = _executor(), _contested(tier=2, hours="2")
        done = fines.decide(fine, by=executor, decision="reduce", note="Half.", amount=D(50))
        assert (done.amount, done.original_amount, done.is_reduced) == (D(50), D(100), True)
        assert _rows(done) == [("member", "labor", D(35)), ("guild", "share", D("7.50")), ("admin", "share", D("7.50"))]
        assert "reduced from $100.00 to $50.00" in mail.outbox[0].body

    def it_voids_and_keeps_the_record():
        executor, fine = _executor(), _contested()
        done = fines.decide(fine, by=executor, decision="void", note="Wrong person.")
        assert (done.is_void, done.amount, done.splits.count()) == (True, 20, 2)
        assert "You owe nothing." in mail.outbox[0].body
        assert not Fine.objects.not_void().exists()

    @pytest.mark.parametrize("amount", [None, "0", "-5", "20", "25", "7", "10.005"])
    def it_refuses_what_is_no_reduction_of_a_tier_1_fine(amount):
        executor, fine = _executor(), _contested()
        with pytest.raises(fines.FineError):
            fines.decide(
                fine, by=executor, decision="reduce", note="Less.", amount=None if amount is None else D(amount)
            )
        fine.refresh_from_db()
        assert (fine.status, fine.amount) == ("contested", 20)

    def it_is_decided_once_and_only_by_a_decider():
        admin, executor, fine = _person("Ad Min", admin=True), _executor(), _contested()
        with pytest.raises(fines.FineError, match="can't decide"):
            fines.decide(fine, by=admin, decision="void", note="Mine now.")
        fines.decide(fine, by=executor, decision="void", note="Yes.")
        with pytest.raises(fines.FineError, match="not waiting for a decision"):
            fines.decide(fine, by=executor, decision="uphold", note="Again.")


def describe_recent_fines():
    def it_lists_the_last_6_months_of_sent_fines_newest_first():
        member = _person("Re Peat")
        # Six months before December 28, 12:00 PM Pacific.
        edge = datetime(2026, 6, 28, 20, 0, tzinfo=dt_timezone.utc)
        inside, newer = _sent(edge, member=member), _sent(edge + timedelta(days=9), member=member)
        _sent(edge - timedelta(seconds=1), member=member)
        _draft(member=member)
        _sent()
        assert list(fines.recent_fines(member, now=NOW)) == [newer, inside]


def describe_the_rows():
    def it_reads_in_plain_words():
        fine = _draft(tier=4, named_fine="dumpster", guild=None)
        assert str(fine) == "Draft fine, $100.00: Member"
        assert (fine.tier_label, fine.guild_label) == ("Tier 4: Dumpster misuse", "No guild space involved")
        assert (fine.original_amount_display, fine.is_void) == ("", False)
        assert str(fine.splits.get()) == "Admin share: Admin $100.00"
        assert FineSplit(recipient_type="member", label="Labor").recipient_name == "Not named yet"
        assert fines.basis(fine) == "A set price for this fine"
        assert fines.basis(_draft()) == ""
        assert fines.basis(_draft(tier=3, labor_hours=D(1))) == (
            "Parts (cost not known yet) plus 20%, and 1 hour of labor at $50 an hour"
        )
