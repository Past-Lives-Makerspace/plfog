"""What Manage Memberships sends Airtable (#1894), and how the nightly pull stays out of its way."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from requests import HTTPError, Response

from airtable_sync import membership_push
from airtable_sync.config import MEMBERS_TABLE_ID, PLANS_TABLE_ID
from airtable_sync.management.commands.airtable_pull import Command
from airtable_sync.membership_push import PlanInUseError
from membership import memberships
from membership.memberships import Terms
from membership.models import Member, MembershipPlan
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

User = get_user_model()


@pytest.fixture()
def admin():
    return User.objects.create_user(username="ada-admin", email="ada@example.com")


@pytest.fixture()
def plan():
    return MembershipPlanFactory(name="Standard", monthly_price=Decimal(130), airtable_record_id="recPLAN1")


@pytest.fixture()
def airtable(settings):
    """The Members and PLANS tables, mocked at ``get_table``, with the sync on."""
    settings.AIRTABLE_SYNC_ENABLED = True
    tables = {MEMBERS_TABLE_ID: MagicMock(), PLANS_TABLE_ID: MagicMock()}
    for name, table in zip(("members", "plans"), tables.values(), strict=True):
        table.all.return_value = []
        table.create.return_value = {"id": f"recNEW{name}"}
    with (
        patch("airtable_sync.membership_push.get_table", side_effect=lambda table_id, **_: tables[table_id]),
        patch(
            "airtable_sync.management.commands.airtable_pull.get_table", side_effect=lambda table_id: tables[table_id]
        ),
        patch("airtable_sync.service.get_table", side_effect=lambda table_id: tables[table_id]),
    ):
        yield MagicMock(members=tables[MEMBERS_TABLE_ID], plans=tables[PLANS_TABLE_ID])


@pytest.fixture()
def alerts():
    with patch("core.tasks.alert_task_failed") as alert:
        yield alert


def _run(capture, action):
    with capture(execute=True):
        return action()


def _pull_member(airtable, record_id: str, **fields) -> None:
    airtable.members.all.return_value = [{"id": record_id, "fields": fields}]
    Command()._pull_members(dry_run=False)


def _record(member: Member, **fields) -> dict:
    base = {"Member Name": member.full_legal_name, "Email": member._pre_signup_email, "Status": "Active"}
    return {**base, "Join Date": "2024-01-01", **fields}


def describe_a_new_member():
    def _add(admin, plan):
        return memberships.add(
            name="Robin Example",
            email="Robin@Example.com",
            terms=Terms(plan, None),
            starts_on=timezone.localdate(),
            by=admin,
        )

    def it_is_created_once_with_what_is_known(admin, plan, airtable, django_capture_on_commit_callbacks):
        member = _run(django_capture_on_commit_callbacks, lambda: _add(admin, plan))
        airtable.members.create.assert_called_once_with(
            {
                "Member Name": "Robin Example",
                "Email": member.primary_email,
                "Status": "Active",
                "Join Date": timezone.localdate().isoformat(),
                "PLAN": ["recPLAN1"],
            }
        )
        member.refresh_from_db()
        assert member.airtable_record_id == "recNEWmembers"
        assert member.airtable_pending == {}
        assert member.airtable_pushed_at is not None
        membership_push.push_membership_to_airtable(member.pk)
        assert airtable.members.create.call_count == 1

    def it_is_linked_when_the_email_is_already_there(admin, plan, airtable, django_capture_on_commit_callbacks):
        airtable.members.all.return_value = [{"id": "recOLD", "fields": {}}]
        member = _run(django_capture_on_commit_callbacks, lambda: _add(admin, plan))
        member.refresh_from_db()
        assert member.airtable_record_id == "recOLD"
        airtable.members.create.assert_not_called()
        formula = str(airtable.members.all.call_args.kwargs["formula"])
        assert "LOWER(TRIM({Email}))" in formula
        assert "'robin@example.com'" in formula
        [(record_id, fields)] = [call.args for call in airtable.members.update.call_args_list]
        assert record_id == "recOLD"
        assert fields == {
            "Status": "Active",
            "Join Date": timezone.localdate().isoformat(),
            "PLAN": ["recPLAN1"],
            "Cancellation Date": None,
        }

    def it_never_takes_a_record_that_is_someone_elses(admin, plan, airtable):
        MemberFactory(airtable_record_id="recOLD")
        airtable.members.all.return_value = [{"id": "recOLD", "fields": {}}]
        member = _add(admin, plan)
        with pytest.raises(ValueError, match="already belongs to another"):
            membership_push.push_membership_to_airtable(member.pk)
        airtable.members.create.assert_not_called()

    def it_stands_alerts_and_is_retried_when_airtable_is_down(
        admin, plan, airtable, alerts, django_capture_on_commit_callbacks
    ):
        airtable.members.create.side_effect = ConnectionError("airtable down")
        member = _run(django_capture_on_commit_callbacks, lambda: _add(admin, plan))
        member.refresh_from_db()
        assert (member.status, member.airtable_record_id) == (Member.Status.ACTIVE, None)
        assert alerts.call_args.kwargs["task_name"] == "push_membership"

        airtable.members.create.side_effect = None
        run = _run(django_capture_on_commit_callbacks, memberships.run_due)
        member.refresh_from_db()
        assert run.unsent == 1
        assert (member.airtable_record_id, member.airtable_pending) == ("recNEWmembers", {})

    def it_waits_for_a_later_start(admin, plan, airtable, django_capture_on_commit_callbacks):
        starts_on = timezone.localdate() + timedelta(days=5)
        member = _run(
            django_capture_on_commit_callbacks,
            lambda: memberships.add(
                name="Lee Later", email="lee@example.com", terms=Terms(plan, None), starts_on=starts_on, by=admin
            ),
        )
        assert "membership_plan" in member.airtable_pending
        assert _run(django_capture_on_commit_callbacks, memberships.run_due).unsent == 0
        assert membership_push.push_membership_to_airtable(member.pk) is False
        airtable.members.create.assert_not_called()

    def it_carries_a_legal_name_beside_a_preferred_one(admin, plan, airtable):
        member = MemberFactory(full_legal_name="Quinn Ashdown", preferred_name="Wren", membership_plan=plan)
        memberships.edit(member, terms=Terms(plan, Decimal(80)), starts_on=member.join_date, note="", by=admin)
        membership_push.push_membership_to_airtable(member.pk)
        sent = airtable.members.create.call_args.args[0]
        assert (sent["Member Name"], sent["Legal name (if different)"]) == ("Wren", "Quinn Ashdown")
        assert sent["Custom Monthly Price"] == 80.0


def describe_a_change_to_someone_in_airtable():
    @pytest.fixture()
    def member(plan):
        return MemberFactory(airtable_record_id="recMEM", membership_plan=plan)

    def _sent(airtable) -> list[dict]:
        return [call.args[1] for call in airtable.members.update.call_args_list]

    def it_sends_only_what_changed(admin, plan, member, airtable, django_capture_on_commit_callbacks):
        def _edit():
            memberships.edit(member, terms=Terms(plan, Decimal(0)), starts_on=member.join_date, note="Friend", by=admin)

        _run(django_capture_on_commit_callbacks, _edit)
        assert _sent(airtable) == [{"Custom Monthly Price": 0.0, "Notes": "Friend"}]

    def it_empties_the_plan_and_price_an_admin_took_off(admin, member, airtable, django_capture_on_commit_callbacks):
        Member.objects.filter(pk=member.pk).update(own_monthly_price=Decimal(50))

        def _edit():
            memberships.edit(member, terms=Terms(None, None), starts_on=member.join_date, note="", by=admin)

        _run(django_capture_on_commit_callbacks, _edit)
        assert _sent(airtable) == [{"PLAN": [], "Custom Monthly Price": None}]

    def it_sends_a_cancellation_and_its_undo(admin, member, airtable, django_capture_on_commit_callbacks):
        last_day = timezone.localdate() + timedelta(days=9)
        _run(
            django_capture_on_commit_callbacks,
            lambda: memberships.cancel(member, last_day=last_day, reason="Moving", by=admin),
        )
        _run(django_capture_on_commit_callbacks, lambda: memberships.undo_cancel(member, by=admin))
        assert _sent(airtable) == [
            {"Cancellation Date": last_day.isoformat(), "Reason for leaving": "Moving"},
            {"Cancellation Date": None, "Reason for leaving": ""},
        ]

    def it_sends_the_status_once_when_it_ends_today(admin, member, airtable, django_capture_on_commit_callbacks):
        today = timezone.localdate()
        _run(
            django_capture_on_commit_callbacks,
            lambda: memberships.cancel(member, last_day=today, reason="", by=admin),
        )
        assert _sent(airtable) == [{"Cancellation Date": today.isoformat(), "Status": "Former"}]

    def it_still_owes_a_field_changed_again_while_it_was_being_sent(admin, plan, member, airtable):
        memberships.edit(member, terms=Terms(plan, Decimal(90)), starts_on=member.join_date, note="", by=admin)

        def _edited_meanwhile(*args):
            memberships.edit(member, terms=Terms(plan, Decimal(95)), starts_on=member.join_date, note="", by=admin)

        airtable.members.update.side_effect = _edited_meanwhile
        membership_push.push_membership_to_airtable(member.pk)
        member.refresh_from_db()
        assert list(member.airtable_pending) == ["own_monthly_price"]
        assert member.own_monthly_price == Decimal(95)

    def it_makes_no_record_for_someone_who_has_left(admin, airtable):
        gone = MemberFactory()
        memberships.cancel(gone, last_day=timezone.localdate(), reason="", by=admin)
        assert membership_push.push_membership_to_airtable(gone.pk) is False
        gone.refresh_from_db()
        assert gone.airtable_pending == {}
        airtable.members.create.assert_not_called()

    def it_leaves_a_guests_status_out():
        guest = MemberFactory.build(status=Member.Status.GUEST)
        from airtable_sync.config import membership_to_airtable

        assert membership_to_airtable(guest, ["status"]) == {}

    def it_uses_a_record_another_task_made_meanwhile(admin, member, plan, airtable):
        fresh = MemberFactory(membership_plan=plan)
        memberships.edit(fresh, terms=Terms(plan, Decimal(70)), starts_on=fresh.join_date, note="", by=admin)
        real = Member.objects.select_related("membership_plan", "user").get(pk=fresh.pk)
        Member.objects.filter(pk=fresh.pk).update(airtable_record_id="recRACE")
        with patch.object(type(Member.objects.all()), "get", side_effect=[real, "recRACE", real.airtable_pending]):
            membership_push.push_membership_to_airtable(fresh.pk)
        airtable.members.create.assert_not_called()
        assert airtable.members.update.call_args.args[0] == "recRACE"

    def it_marks_and_sends_nothing_with_the_sync_off(admin, plan, member, settings, airtable):
        settings.AIRTABLE_SYNC_ENABLED = False
        memberships.edit(member, terms=Terms(plan, Decimal(1)), starts_on=member.join_date, note="", by=admin)
        member.refresh_from_db()
        assert member.airtable_pending == {}
        assert membership_push.enqueue_unsent() == 0
        assert membership_push.push_plan_to_airtable(plan.pk) is False
        membership_push.delete_plan_from_airtable("recPLAN1")
        airtable.plans.delete.assert_not_called()


def describe_the_nightly_pull():
    @pytest.fixture()
    def member(plan):
        return MemberFactory(airtable_record_id="recMEM", membership_plan=plan, _pre_signup_email="mo@example.com")

    def it_reads_plan_price_type_and_reason(member, airtable):
        other = MembershipPlanFactory(name="Studio", airtable_record_id="recPLAN2")
        fields = {"PLAN": ["recPLAN2"], "Custom Monthly Price": 0, "Type": "Work Trade", "Reason for leaving": "x"}
        _pull_member(airtable, "recMEM", **_record(member, **fields))
        before = member.member_type
        member.refresh_from_db()
        assert (member.plan, member.price_label, member.airtable_type) == (other, "Comped", "Work Trade")
        assert (member.leaving_reason, member.member_type) == ("x", before)

    def it_reads_a_missing_plan_and_price_as_none(member, airtable):
        Member.objects.filter(pk=member.pk).update(own_monthly_price=Decimal(40), airtable_type="Work Trade")
        _pull_member(airtable, "recMEM", **_record(member))
        member.refresh_from_db()
        assert (member.plan, member.price_label, member.airtable_type) == (None, "No price", "")

    def it_does_not_undo_a_change_airtable_never_got(
        admin, member, airtable, alerts, django_capture_on_commit_callbacks
    ):
        airtable.members.update.side_effect = ConnectionError("airtable down")
        _run(
            django_capture_on_commit_callbacks,
            lambda: memberships.cancel(member, last_day=timezone.localdate(), reason="Moving", by=admin),
        )
        assert alerts.called
        _pull_member(airtable, "recMEM", **_record(member, PLAN=["recPLAN1"], Phone="555"))
        member.refresh_from_db()
        assert (member.status, member.leaving_reason) == (Member.Status.FORMER, "Moving")
        assert member.phone == "555"  # The rest of the record still comes in.

    def it_skips_a_change_sent_after_it_read_airtable(admin, plan, member, airtable):
        memberships.edit(member, terms=Terms(plan, Decimal(90)), starts_on=member.join_date, note="", by=admin)
        read_at = timezone.now()
        membership_push.push_membership_to_airtable(member.pk)
        Command()._upsert_member(
            Member, "recMEM", {"own_monthly_price": None}, plan, False, {"updated": 0}, read_at=read_at
        )
        member.refresh_from_db()
        assert member.own_monthly_price == Decimal(90)

    def it_lets_a_later_airtable_edit_win_once_the_change_was_sent(admin, plan, member, airtable):
        memberships.edit(member, terms=Terms(plan, Decimal(90)), starts_on=member.join_date, note="", by=admin)
        membership_push.push_membership_to_airtable(member.pk)
        _pull_member(airtable, "recMEM", **_record(member, PLAN=["recPLAN1"], **{"Custom Monthly Price": 75}))
        member.refresh_from_db()
        assert member.own_monthly_price == Decimal(75)

    def it_keeps_an_active_member_with_an_old_cancellation_date(member, airtable):
        _pull_member(airtable, "recMEM", **_record(member, **{"Cancellation Date": "2024-05-05"}))
        memberships.run_due()
        member.refresh_from_db()
        assert (member.status, member.cancellation_date) == (Member.Status.ACTIVE, date(2024, 5, 5))
        assert member.membership_ends_on is None

    def it_never_makes_someone_waiting_to_start_invited(member, airtable):
        waiting = date.today() + timedelta(days=9)
        Member.objects.filter(pk=member.pk).update(status=Member.Status.GUEST, membership_starts_on=waiting)
        _pull_member(airtable, "recMEM", **_record(member, Status="Pending"))
        member.refresh_from_db()
        assert (member.status, member.membership_starts_on) == (Member.Status.GUEST, waiting)

    def it_leaves_someone_with_no_plan_on_the_row_they_have(airtable):
        mine = MembershipPlanFactory(is_placeholder=True)
        member = MemberFactory(airtable_record_id="recMEM", membership_plan=mine)
        _pull_member(airtable, "recMEM", **_record(member))
        member.refresh_from_db()
        assert member.membership_plan == mine

    def it_brings_in_a_new_person_with_their_plan(plan, airtable):
        fields = {"Member Name": "Nia New", "Email": "nia@example.com", "Status": "Active", "PLAN": ["recPLAN1"]}
        _pull_member(airtable, "recNIA", **fields)
        assert Member.objects.get(airtable_record_id="recNIA").price_label == "$130"


def describe_the_plans_pull():
    def _pull(airtable, *records, dry_run=False) -> str:
        airtable.plans.all.return_value = [{"id": record_id, "fields": fields} for record_id, fields in records]
        return Command()._pull_plans(dry_run)

    def it_brings_in_the_table_and_skips_a_blank_row(airtable):
        old = MembershipPlanFactory(name="Standard", monthly_price=Decimal(130), is_placeholder=True)
        priced = {"Plan Name": "Standard", "Monthly Price": 150, "Deposit Required": True, "Deposit Amount": 50}
        counts = _pull(airtable, ("recA", priced), ("recB", {}), ("recC", {"Plan Name": "Other"}))
        assert counts == "created=2, updated=0, deleted=0, skipped=1"
        standard = MembershipPlan.objects.get(airtable_record_id="recA")
        assert (standard.monthly_price, standard.deposit_required) == (Decimal(150), Decimal(50))
        assert MembershipPlan.objects.get(airtable_record_id="recC").monthly_price is None
        assert set(MembershipPlan.objects.offered().values_list("name", flat=True)) == {"Standard", "Other"}
        assert old not in MembershipPlan.objects.offered()

    def it_follows_a_rename_and_a_new_price(plan, airtable):
        _pull(airtable, ("recPLAN1", {"Plan Name": "Classic", "Monthly Price": 140}))
        plan.refresh_from_db()
        assert (plan.name, plan.monthly_price) == ("Classic", Decimal(140))

    def it_takes_everyone_off_a_plan_deleted_there(plan, airtable):
        keep = MembershipPlanFactory(airtable_record_id="recKEEP", name="Keep")
        pending = {"membership_plan": "stamp", "notes": "other"}
        member = MemberFactory(membership_plan=plan, airtable_pending=pending)
        _pull(airtable, ("recKEEP", {"Plan Name": "Keep"}))
        member.refresh_from_db()
        assert (member.plan, member.airtable_pending) == (None, {"notes": "other"})
        assert list(MembershipPlan.objects.real()) == [keep]

    def it_deletes_nothing_when_the_table_comes_back_empty(plan, airtable, caplog):
        _pull(airtable)
        assert MembershipPlan.objects.filter(pk=plan.pk).exists()
        assert "came back empty" in caplog.text

    def it_changes_nothing_on_a_dry_run(plan, airtable):
        _pull(airtable, ("recNEW", {"Plan Name": "New"}), dry_run=True)
        assert list(MembershipPlan.objects.real()) == [plan]

    def it_links_a_plan_added_here_that_airtable_made(airtable):
        mine = MembershipPlanFactory(name="Night Owl", airtable_pending={"name": "a", "monthly_price": "b"})
        _pull(airtable, ("recOWL", {"Plan Name": "Night Owl", "Monthly Price": 1}))
        mine.refresh_from_db()
        assert (mine.airtable_record_id, mine.monthly_price) == ("recOWL", Decimal(150))

    def it_leaves_a_plan_sent_after_it_read_the_table(plan, airtable):
        MembershipPlan.objects.filter(pk=plan.pk).update(airtable_pushed_at=timezone.now() + timedelta(minutes=1))
        _pull(airtable, ("recPLAN1", {"Plan Name": "Stale"}))
        plan.refresh_from_db()
        assert plan.name == "Standard"

    def it_always_runs_before_the_members_pull(airtable):
        order = []
        with (
            patch.object(Command, "_pull_plans", side_effect=lambda _: order.append("plan")),
            patch.object(Command, "_pull_members", side_effect=lambda _: order.append("member")),
        ):
            Command()._pull({"model": "member", "dry_run": False})
        assert order == ["plan", "member"]


def describe_pushing_a_plan():
    def it_creates_a_new_plan_and_sends_a_member_on_it_after(admin, airtable, django_capture_on_commit_callbacks):
        mine = MembershipPlanFactory(name="Night Owl", airtable_pending={"name": "a", "monthly_price": "b"})
        member = MemberFactory(airtable_record_id="recMEM")
        _run(
            django_capture_on_commit_callbacks,
            lambda: memberships.edit(member, terms=Terms(mine, None), starts_on=member.join_date, note="", by=admin),
        )
        airtable.plans.create.assert_called_once_with({"Plan Name": "Night Owl", "Monthly Price": 150.0})
        airtable.members.update.assert_called_once_with("recMEM", {"PLAN": ["recNEWplans"]})

    def it_links_a_plan_of_that_name_instead_of_making_another(airtable):
        airtable.plans.all.return_value = [{"id": "recOWL", "fields": {}}]
        mine = MembershipPlanFactory(name="Night Owl", airtable_pending={"monthly_price": "b"})
        membership_push.push_plan_to_airtable(mine.pk)
        mine.refresh_from_db()
        assert (mine.airtable_record_id, mine.airtable_pending) == ("recOWL", {})
        airtable.plans.update.assert_called_once_with("recOWL", {"Monthly Price": 150.0})

    def it_sends_nothing_twice_and_skips_a_plan_since_deleted(plan, airtable):
        assert membership_push.push_plan_to_airtable(plan.pk) is False
        membership_push.push_plan.enqueue(plan.pk + 999)
        airtable.plans.update.assert_not_called()

    def it_is_retried_by_the_hourly_run(plan, airtable, django_capture_on_commit_callbacks):
        MembershipPlan.objects.filter(pk=plan.pk).update(airtable_pending={"monthly_price": "x"})
        assert _run(django_capture_on_commit_callbacks, memberships.run_due).unsent == 1
        airtable.plans.update.assert_called_once_with("recPLAN1", {"Monthly Price": 130.0})


def describe_deleting_a_plan():
    def it_deletes_the_record_when_nobody_is_on_it(airtable):
        airtable.plans.get.return_value = {"fields": {}}
        membership_push.delete_plan_from_airtable("recPLAN1")
        airtable.plans.delete.assert_called_once_with("recPLAN1")

    def it_refuses_while_someone_in_airtable_is_on_it(airtable):
        airtable.plans.get.return_value = {"fields": {"Members": ["recX", "recY"]}}
        with pytest.raises(PlanInUseError) as refused:
            membership_push.delete_plan_from_airtable("recPLAN1")
        assert refused.value.count == 2
        airtable.plans.delete.assert_not_called()

    @pytest.mark.parametrize(("code", "raises"), [(404, False), (500, True)])
    def it_accepts_a_record_already_gone_and_nothing_else(airtable, code, raises):
        response = Response()
        response.status_code = code
        airtable.plans.get.side_effect = HTTPError(response=response)
        if raises:
            with pytest.raises(HTTPError):
                membership_push.delete_plan_from_airtable("recPLAN1")
        else:
            membership_push.delete_plan_from_airtable("recPLAN1")
