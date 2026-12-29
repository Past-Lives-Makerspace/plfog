"""Starting, editing, cancelling and restarting a membership (#1894), and the hourly run that acts on the dates."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from importlib import import_module
from unittest.mock import patch

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone

from core.models import SiteActivity, TransactionalEmailLog
from membership import memberships
from membership.memberships import AlreadyOnFileError, EditClashError, EditValues, MembershipError, Terms
from membership.models import DiscordRemoval, Member, MembershipPlan
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

User = get_user_model()
Kind = SiteActivity.Kind


@pytest.fixture()
def admin():
    return User.objects.create_user(username="ada-admin", email="ada@example.com")


@pytest.fixture()
def plan():
    return MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))


def _today() -> date:
    return timezone.localdate()


def _later(days: int = 10) -> date:
    return _today() + timedelta(days=days)


def _rows(member: Member) -> list[SiteActivity]:
    kinds = [kind for kind in Kind.values if kind.startswith("membership_")]
    return list(SiteActivity.objects.filter(target_id=member.pk, kind__in=kinds).order_by("pk"))


def _add(admin, plan, *, starts_on: date | None = None, email: str = "robin@example.com", own=None) -> Member:
    return memberships.add(
        name="Robin Example", email=email, terms=Terms(plan, own), starts_on=starts_on or _today(), by=admin
    )


def describe_add():
    def it_makes_an_active_member_with_a_login_at_once(admin, plan):
        member = _add(admin, plan)
        member.refresh_from_db()
        assert (member.status, member.join_date, member.plan) == (Member.Status.ACTIVE, _today(), plan)
        assert member.full_legal_name == "Robin Example"
        assert member.user is not None
        assert member.became_member_at is not None

    def it_writes_one_row_naming_who_did_it(admin, plan):
        [row] = _rows(_add(admin, plan))
        assert (row.kind, row.actor) == (Kind.MEMBERSHIP_ADDED, admin)
        assert row.line.headline == "Added Robin Example's membership"

    def it_keeps_a_later_start_off_the_members_site_until_the_day(admin, plan):
        member = _add(admin, plan, starts_on=_later())
        assert member.status == Member.Status.GUEST
        assert member.is_locked_out
        assert member.membership_starts_on == _later()
        assert list(Member.objects.upcoming_members()) == [member]
        assert _rows(member)[0].line.note.startswith("Starts ")

    def it_keeps_a_comped_price_with_no_plan(admin):
        member = _add(admin, None, own=Decimal(0))
        assert member.plan is None
        assert member.price_label == "Comped"

    def it_refuses_an_email_on_file_and_makes_nobody(admin, plan):
        known = MemberFactory(_pre_signup_email="robin@example.com")
        with pytest.raises(AlreadyOnFileError) as refused:
            _add(admin, plan, email="ROBIN@example.com")
        assert refused.value.member == known
        assert not Member.objects.filter(full_legal_name="Robin Example").exists()

    def it_refuses_a_login_with_no_member(admin, plan):
        Member.objects.filter(user=admin).delete()
        with pytest.raises(MembershipError, match="no member record"):
            _add(admin, plan, email="ada@example.com")

    def it_sends_no_email(admin, plan, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=True):
            _add(admin, plan)
        assert not TransactionalEmailLog.objects.exists()


def describe_start():
    def it_starts_a_guest_who_has_an_account(admin, plan):
        from core.services.guest_account import member_for_email

        MembershipPlan.objects.no_plan()
        guest, _ = member_for_email("gail@example.com", name="Gail Guest")
        user = guest.user
        started = memberships.start(guest, starts_on=_today(), terms=Terms(plan, None), by=admin)
        assert (started.status, started.user) == (Member.Status.ACTIVE, user)
        assert _rows(started)[0].kind == Kind.MEMBERSHIP_ADDED

    def it_restarts_a_former_member_with_a_new_start_date(admin, plan):
        former = MemberFactory(
            status=Member.Status.FORMER, join_date=date(2024, 1, 1), cancellation_date=date(2025, 1, 1)
        )
        back = memberships.start(former, starts_on=_today(), terms=Terms(plan, None), by=admin)
        assert (back.status, back.join_date, back.cancellation_date) == (Member.Status.ACTIVE, _today(), None)
        assert back.user is not None
        assert _rows(back)[0].kind == Kind.MEMBERSHIP_RESTARTED

    def it_keeps_the_terms_on_file_when_given_none(admin, plan):
        former = MemberFactory(status=Member.Status.FORMER, membership_plan=plan, own_monthly_price=Decimal(90))
        back = memberships.start(former, starts_on=_today(), by=admin)
        assert (back.plan, back.own_monthly_price) == (plan, Decimal(90))

    def it_never_lets_an_invited_person_sign_in_early(admin, plan):
        invited = MemberFactory(status=Member.Status.INVITED, _pre_signup_email="ivy@example.com")
        memberships.start(invited, starts_on=_later(), terms=Terms(plan, None), by=admin)
        User.objects.create_user(username="ivy", email="ivy@example.com")  # Their first sign in links them.
        invited.refresh_from_db()
        assert invited.user is not None
        assert invited.status == Member.Status.GUEST

    @pytest.mark.parametrize(
        ("status", "words"), [(Member.Status.ACTIVE, "already a member"), (Member.Status.SUSPENDED, "suspended")]
    )
    def it_refuses_someone_who_has_a_membership(admin, plan, status, words):
        member = MemberFactory(status=status)
        with pytest.raises(MembershipError, match=words):
            memberships.start(member, starts_on=_today(), terms=Terms(plan, None), by=admin)
        assert not _rows(member)

    def it_refuses_a_deleted_account(admin, plan):
        gone = MemberFactory(status=Member.Status.FORMER, deleted_at=timezone.now())
        with pytest.raises(MembershipError, match="deleted their account"):
            memberships.start(gone, starts_on=_today(), terms=Terms(plan, None), by=admin)

    def it_starts_once_when_pressed_twice(admin, plan):
        former = MemberFactory(status=Member.Status.FORMER)
        memberships.start(former, starts_on=_today(), terms=Terms(plan, None), by=admin)
        with pytest.raises(MembershipError):
            memberships.start(former, starts_on=_today(), terms=Terms(plan, None), by=admin)
        assert len(_rows(former)) == 1


def describe_edit():
    def _edit(member, admin, **changes):
        values = {
            "terms": Terms(member.plan, member.own_monthly_price),
            "starts_on": member.join_date,
            "note": member.notes,
        }
        return memberships.edit(member, **{**values, **changes}, by=admin)

    def it_changes_the_terms_date_and_note(admin, plan):
        member = MemberFactory()
        _edit(member, admin, terms=Terms(plan, Decimal(100)), starts_on=date(2025, 5, 5), note="Pays by check")
        member.refresh_from_db()
        assert (member.plan, member.price_label) == (plan, "$100")
        assert (member.join_date, member.notes) == (date(2025, 5, 5), "Pays by check")
        [row] = _rows(member)
        assert (row.kind, row.actor) == (Kind.MEMBERSHIP_EDITED, admin)
        assert row.line.note == "Changed: plan, price, start date, note."

    def it_takes_someone_off_their_plan(admin, plan):
        member = MemberFactory(membership_plan=plan)
        assert _edit(member, admin, terms=Terms(None, None)).plan is None

    def it_writes_nothing_when_nothing_changed(admin):
        no_plan = MembershipPlanFactory(name="Old Default", is_placeholder=True)
        member = MemberFactory(membership_plan=no_plan)
        _edit(member, admin)
        member.refresh_from_db()
        assert member.membership_plan == no_plan
        assert not _rows(member)

    def it_refuses_a_later_start_once_started(admin):
        with pytest.raises(MembershipError, match="already started"):
            _edit(MemberFactory(), admin, starts_on=_later())

    def it_refuses_someone_with_no_membership(admin):
        with pytest.raises(MembershipError, match="no membership to edit"):
            _edit(MemberFactory(status=Member.Status.FORMER), admin)

    def it_moves_a_start_still_to_come(admin, plan):
        member = _add(admin, plan, starts_on=_later())
        moved = _edit(member, admin, starts_on=_later(20))
        assert (moved.membership_starts_on, moved.status) == (_later(20), Member.Status.GUEST)

    def it_starts_now_when_a_later_start_is_moved_to_today(admin, plan):
        member = _add(admin, plan, starts_on=_later())
        moved = _edit(member, admin, starts_on=_today())
        assert (moved.status, moved.join_date, moved.membership_starts_on) == (Member.Status.ACTIVE, _today(), None)

    def it_needs_a_day_for_a_start_still_to_come(admin, plan):
        member = _add(admin, plan, starts_on=_later())
        with pytest.raises(MembershipError, match="Pick the day"):
            _edit(member, admin, starts_on=None)


def describe_edit_from_a_window_left_open():
    def _opened(member: Member) -> EditValues:
        return EditValues.of(Member.objects.get(pk=member.pk))

    def _save(member, admin, opened: EditValues, **typed) -> Member:
        values = {**{name: getattr(opened, name) for name in ("plan", "own_price", "starts_on", "note")}, **typed}
        terms = Terms(values["plan"], values["own_price"])
        return memberships.edit(
            member, terms=terms, starts_on=values["starts_on"], note=values["note"], by=admin, opened=opened
        )

    def it_never_puts_back_what_another_admin_changed(admin, plan):
        member = MemberFactory()
        opened = _opened(member)
        _save(member, admin, opened, plan=plan, own_price=Decimal(80))
        after = _save(member, admin, opened, note="Pays by check")
        assert (after.plan, after.own_monthly_price, after.notes) == (plan, Decimal(80), "Pays by check")
        assert _rows(member)[-1].line.note == "Changed: note."

    def it_refuses_the_same_field_changed_to_something_else(admin, plan):
        member = MemberFactory()
        opened = _opened(member)
        _save(member, admin, opened, plan=plan)
        with pytest.raises(EditClashError) as refused:
            _save(member, admin, opened, plan=None, note="Mine")
        assert (refused.value.clashes, refused.value.changed) == ({"plan"}, {"plan", "note"})
        member.refresh_from_db()
        assert (member.plan, member.notes) == (plan, "")

    def it_accepts_the_same_change_made_twice(admin, plan):
        member = MemberFactory()
        opened = _opened(member)
        _save(member, admin, opened, plan=plan)
        assert _save(member, admin, opened, plan=plan).plan == plan
        assert len(_rows(member)) == 1

    def it_saves_a_note_for_someone_airtable_starts_later(admin):
        member = MemberFactory(join_date=_later())
        assert _save(member, admin, _opened(member), note="x").notes == "x"


def describe_cancel():
    def it_ends_at_once_today_with_everything_that_follows(admin):
        member = MemberFactory(discord_user_id="555")
        ended = memberships.cancel(member, last_day=_today(), reason="Moving away", by=admin)
        assert (ended.status, ended.cancellation_date) == (Member.Status.FORMER, _today())
        assert (ended.leaving_reason, ended.membership_ends_on) == ("Moving away", None)
        assert DiscordRemoval.objects.filter(member=member).exists()
        [row] = _rows(member)
        assert (row.kind, row.actor) == (Kind.MEMBERSHIP_CANCELLED, admin)

    def it_keeps_them_active_through_a_later_last_day(admin):
        member = memberships.cancel(MemberFactory(), last_day=_later(), reason="", by=admin)
        assert (member.status, member.membership_ends_on) == (Member.Status.ACTIVE, _later())

    def it_ends_a_suspended_membership(admin):
        member = MemberFactory(status=Member.Status.SUSPENDED)
        assert memberships.cancel(member, last_day=_today(), reason="", by=admin).status == Member.Status.FORMER

    def it_refuses_someone_already_gone(admin):
        with pytest.raises(MembershipError, match="no membership to cancel"):
            memberships.cancel(MemberFactory(status=Member.Status.FORMER), last_day=_today(), reason="", by=admin)

    def it_forgets_the_last_day_when_someone_else_ends_it_first(admin):
        member = memberships.cancel(MemberFactory(), last_day=_later(), reason="", by=admin)
        member.status = Member.Status.FORMER
        member.save(update_fields=["status"])
        member.refresh_from_db()
        assert member.membership_ends_on is None


def describe_undo_cancel():
    @pytest.mark.parametrize("before", ["", "Too far away, in 2023"])
    def it_clears_the_last_day_and_puts_back_the_reason_from_before(admin, before):
        member = memberships.cancel(MemberFactory(leaving_reason=before), last_day=_later(), reason="Moving", by=admin)
        again = memberships.cancel(member, last_day=_later(20), reason="Moving soon", by=admin)
        kept = memberships.undo_cancel(again, by=admin)
        assert (kept.membership_ends_on, kept.cancellation_date, kept.leaving_reason) == (None, None, before)
        assert kept.membership_undo == {}
        assert kept.status == Member.Status.ACTIVE
        assert _rows(kept)[-1].kind == Kind.MEMBERSHIP_CANCEL_UNDONE

    def it_leaves_a_reason_edited_in_airtable_since(admin):
        member = memberships.cancel(MemberFactory(), last_day=_later(), reason="Moving", by=admin)
        Member.objects.filter(pk=member.pk).update(leaving_reason="Found a studio")
        assert memberships.undo_cancel(member, by=admin).leaving_reason == "Found a studio"

    def it_refuses_when_nothing_is_waiting(admin):
        with pytest.raises(MembershipError, match="no cancellation to undo"):
            memberships.undo_cancel(MemberFactory(cancellation_date=date(2025, 1, 1)), by=admin)


def describe_remove_start():
    def it_leaves_the_guest_they_were_with_no_terms(admin, plan):
        member = memberships.remove_start(_add(admin, plan, starts_on=_later(), own=Decimal(5)), by=admin)
        assert (member.status, member.membership_starts_on) == (Member.Status.GUEST, None)
        assert (member.plan, member.own_monthly_price) == (None, None)
        assert _rows(member)[-1].kind == Kind.MEMBERSHIP_START_REMOVED

    def it_puts_back_the_terms_a_former_member_had(admin, plan):
        old = MembershipPlanFactory(name="Old")
        former = MemberFactory(status=Member.Status.FORMER, membership_plan=old, own_monthly_price=Decimal("75.50"))
        waiting = memberships.start(former, starts_on=_later(), terms=Terms(plan, None), by=admin)
        waiting = memberships.start(waiting, starts_on=_later(20), terms=Terms(None, Decimal(1)), by=admin)
        back = memberships.remove_start(waiting, by=admin)
        assert (back.plan, back.own_monthly_price, back.membership_undo) == (old, Decimal("75.50"), {})

    @pytest.mark.parametrize("days", [0, 5])
    def it_goes_with_a_cancellation_of_someone_suspended_while_waiting(admin, plan, days):
        waiting = _add(admin, plan, starts_on=_later(), own=Decimal(5))
        waiting.status = Member.Status.SUSPENDED
        waiting.save()
        ended = memberships.cancel(waiting, last_day=_later(days), reason="Moving", by=admin)
        assert (ended.membership_starts_on, ended.plan, ended.own_monthly_price) == (None, None, None)
        with pytest.raises(MembershipError, match="not waiting to start"):
            memberships.remove_start(ended, by=admin)
        if days:
            assert memberships.undo_cancel(ended, by=admin).leaving_reason == ""

    def it_leaves_no_plan_when_the_old_one_is_gone(admin, plan):
        old = MembershipPlanFactory(name="Old")
        former = MemberFactory(status=Member.Status.FORMER, membership_plan=old)
        waiting = memberships.start(former, starts_on=_later(), terms=Terms(plan, None), by=admin)
        old.delete()
        assert memberships.remove_start(waiting, by=admin).plan is None

    def it_refuses_someone_not_waiting(admin):
        with pytest.raises(MembershipError, match="not waiting to start"):
            memberships.remove_start(MemberFactory(), by=admin)


def describe_run_due():
    def _pacific(day: int, hour: int, minute: int = 0) -> datetime:
        """A moment on that day of March 2027, Pacific standard time (UTC minus 8), as the server's UTC clock reads."""
        return datetime(2027, 3, day, hour, minute, tzinfo=UTC) + timedelta(hours=8)

    def _run_at(moment: datetime) -> memberships.DueRun:
        with patch("django.utils.timezone.now", return_value=moment):
            return memberships.run_due()

    def it_ends_a_membership_only_once_the_last_day_is_over_in_pacific_time():
        member = MemberFactory(membership_ends_on=date(2027, 3, 5))
        assert _run_at(_pacific(5, 23, 59)).ended == 0  # Already March 6 in UTC.
        member.refresh_from_db()
        assert member.status == Member.Status.ACTIVE
        assert _run_at(_pacific(6, 0, 1)).ended == 1
        member.refresh_from_db()
        assert (member.status, member.cancellation_date) == (Member.Status.FORMER, date(2027, 3, 5))
        assert member.membership_ends_on is None

    def it_starts_a_membership_only_once_its_day_has_come_in_pacific_time(plan):
        member = MemberFactory(status=Member.Status.GUEST, membership_starts_on=date(2027, 3, 6), membership_plan=plan)
        assert _run_at(_pacific(5, 23, 59)).started == 0
        assert _run_at(_pacific(6, 0, 1)).started == 1
        member.refresh_from_db()
        assert (member.status, member.join_date) == (Member.Status.ACTIVE, date(2027, 3, 6))
        assert member.user is not None

    def it_never_ends_an_active_member_for_airtables_old_cancellation_date():
        member = MemberFactory(cancellation_date=date(2024, 6, 1))
        assert memberships.run_due().ended == 0
        member.refresh_from_db()
        assert member.status == Member.Status.ACTIVE

    def it_writes_rows_that_name_nobody_and_does_nothing_twice(plan):
        starting = MemberFactory(status=Member.Status.GUEST, membership_starts_on=_today(), membership_plan=plan)
        ending = MemberFactory(membership_ends_on=_today() - timedelta(days=1))
        memberships.run_due()
        again = memberships.run_due()
        assert (again.started, again.ended) == (0, 0)
        [started], [ended] = _rows(starting), _rows(ending)
        assert (started.kind, started.actor, started.is_automatic) == (Kind.MEMBERSHIP_STARTED, None, True)
        assert (ended.kind, ended.actor, ended.is_automatic) == (Kind.MEMBERSHIP_ENDED, None, True)

    def it_does_not_start_someone_suspended_while_waiting():
        member = MemberFactory(status=Member.Status.SUSPENDED)
        Member.objects.filter(pk=member.pk).update(membership_starts_on=_today())  # Behind Member.save's back.
        assert memberships.run_due().started == 0
        member.refresh_from_db()
        assert (member.status, member.membership_starts_on) == (Member.Status.SUSPENDED, None)

    def it_drops_a_start_when_they_become_active_another_way():
        member = MemberFactory(status=Member.Status.GUEST, membership_starts_on=_later())
        member.status = Member.Status.ACTIVE
        member.save()
        member.refresh_from_db()
        assert member.membership_starts_on is None

    def it_skips_someone_another_run_already_handled():
        waiting = MemberFactory(status=Member.Status.GUEST, membership_starts_on=_later())
        staying = MemberFactory(membership_ends_on=_today())
        assert memberships._start_if_due(waiting, _today()) is False
        assert memberships._end_if_due(staying, _today()) is False

    def it_carries_on_past_one_failure_and_still_reports_it(plan):
        first = MemberFactory(status=Member.Status.GUEST, membership_starts_on=_today(), full_legal_name="A")
        second = MemberFactory(status=Member.Status.GUEST, membership_starts_on=_today(), full_legal_name="B")
        real_start = memberships.start

        def _fail_first(member, **kwargs):
            if member.pk == first.pk:
                raise RuntimeError("boom")
            return real_start(member, **kwargs)

        with patch("membership.memberships.start", side_effect=_fail_first), pytest.raises(RuntimeError, match="boom"):
            memberships.run_due()
        second.refresh_from_db()
        assert second.status == Member.Status.ACTIVE

    def it_runs_as_a_command(capsys):
        MemberFactory(membership_ends_on=_today() - timedelta(days=1))
        call_command("run_membership_dates")
        assert "Started 0, ended 1" in capsys.readouterr().out


def describe_when_they_left():
    def it_is_stamped_as_they_become_former_and_cleared_as_they_come_back():
        member = MemberFactory()
        before = timezone.now()
        member.status = Member.Status.FORMER
        member.save(update_fields=["status"])
        member.refresh_from_db()
        assert before <= member.left_at <= timezone.now()
        stamp = member.left_at
        member.save()  # Nothing moved.
        member.status = Member.Status.SUSPENDED
        member.save()
        member.refresh_from_db()
        assert member.left_at == stamp
        member.status = Member.Status.ACTIVE
        member.save(update_fields=["status"])
        member.refresh_from_db()
        assert member.left_at is None

    def it_is_left_alone_by_a_save_that_does_not_write_the_status():
        member = MemberFactory()
        member.status = Member.Status.FORMER
        member.save(update_fields=["phone"])
        member.refresh_from_db()
        assert member.left_at is None

    def it_stands_on_a_row_loaded_without_its_status():
        stamp = timezone.now() - timedelta(days=9)
        pk = MemberFactory(status=Member.Status.FORMER, left_at=stamp).pk
        Member.objects.defer("status").get(pk=pk).save()
        assert Member.objects.get(pk=pk).left_at == stamp

    def it_is_the_release_itself_for_those_already_gone():
        """The migration's stamp, run on the rows it covers. Delete this once 0340 has run in production."""
        migration = import_module("membership.migrations.0340_manage_memberships")
        gone, here, guest = (MemberFactory(status=status) for status in ("former", "active", "guest"))
        Member.objects.update(left_at=None)
        migration.stamp_those_already_gone(apps, None)
        stamped = Member.objects.exclude(left_at=None)
        assert set(stamped) == {gone}
        assert not {here, guest} & set(stamped)
        migration.clear_the_stamps(apps, None)
        assert not stamped.all().exists()


def describe_what_a_member_pays():
    def it_never_prices_someone_with_no_plan_and_no_price_of_their_own():
        member = MemberFactory(membership_plan=MembershipPlanFactory(monthly_price=130, is_placeholder=True))
        assert (member.plan, member.price_label) == (None, "No price")
        assert member.terms_label == "No plan, no price"

    def it_shows_a_plan_nobody_has_priced_as_no_price():
        plan = MembershipPlanFactory(name="Other", monthly_price=None)
        assert MemberFactory(membership_plan=plan).price_label == "No price"
        assert plan.choice_label == "Other, no price"

    def it_shows_cents_only_when_there_are_any(plan):
        member = MemberFactory(membership_plan=plan)
        assert member.terms_label == "Standard, $130 a month"
        member.own_monthly_price = Decimal("99.50")
        assert member.price_label == "$99.50"


def describe_plans():
    def it_offers_placeholders_only_until_a_real_plan_exists():
        MembershipPlan.objects.all().update(is_placeholder=True)
        placeholder = MembershipPlanFactory(is_placeholder=True)
        assert placeholder in MembershipPlan.objects.offered()
        real = MembershipPlanFactory()
        assert list(MembershipPlan.objects.offered()) == [real]

    def it_starts_people_nobody_chose_a_plan_for_on_a_placeholder():
        real = MembershipPlanFactory()
        assert MembershipPlan.objects.exclude(is_placeholder=True).starting() == real
        no_plan = MembershipPlan.objects.no_plan()
        assert MembershipPlan.objects.starting() == no_plan
        assert MembershipPlan.objects.no_plan() == no_plan

    def it_makes_a_placeholder_when_there_is_none():
        MembershipPlan.objects.filter(is_placeholder=True).delete()
        made = MembershipPlan.objects.no_plan()
        assert (made.name, made.is_placeholder, made.monthly_price) == ("No Plan", True, None)
