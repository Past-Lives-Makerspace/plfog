"""Ex-member Discord removal (#898): the queue, the warning DM, the kick, and the 15-minute pass.

Discord HTTP is mocked with ``respx``. The pass is driven with an explicit ``now`` so the wait
between the warning and the removal (one weekly pass to the next) is exact.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from django.core.management import CommandError, call_command
from django.utils import timezone

from core.models import AutomationAction, ScheduledJobState, ScheduledTaskRun, SiteConfiguration
from core.scheduled_jobs import JobSwitchedOffError, Trigger, record_run
from membership.discord_removal import RemovalPassError, process_removals, put_on_server
from membership.models import (
    DISCORD_CLEANUP_TEXT,
    DISCORD_REMOVAL_TASK_KEY,
    DiscordRemoval,
    GuildMembership,
    Member,
    RemovalNotOpenError,
)
from tests.membership.factories import GuildFactory, GuildMembershipFactory, MemberFactory, UserFactory

pytestmark = pytest.mark.django_db

PACIFIC = ZoneInfo("America/Los_Angeles")
DM_OPEN = "https://discord.com/api/v10/users/@me/channels"
DM_POST = "https://discord.com/api/v10/channels/dm1/messages"
KICK_RE = r"https://discord\.com/api/v10/guilds/srv1/members/\d+"


@pytest.fixture(autouse=True)
def _discord(settings):
    settings.DISCORD_BOT_TOKEN = "bot-tok"
    config = SiteConfiguration.load()
    config.discord_server_id = "srv1"
    config.save()


def _switch(on: bool) -> None:
    """Turn Remove ex-members from Discord on or off, as an admin does on Automations."""
    ScheduledJobState.objects.set_enabled(DISCORD_REMOVAL_TASK_KEY, on)


def _morning(day: date, hour: int = 10) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=PACIFIC)


def _former(discord_user_id: str = "111", **kwargs: object) -> Member:
    """A linked active member who then turns Former, which queues them."""
    member = MemberFactory(discord_user_id=discord_user_id, discord_handle="maker", **kwargs)
    member.status = Member.Status.FORMER
    member.save()
    return member


def _mock_dm(status: int = 200) -> respx.Route:
    respx.post(DM_OPEN).mock(return_value=httpx.Response(200, json={"id": "dm1"}))
    return respx.post(DM_POST).mock(return_value=httpx.Response(status, json={}))


def describe_queueing_at_save():
    def it_queues_a_linked_member_who_turns_former():
        member = _former(cancellation_date=date(2026, 10, 20))
        removal = DiscordRemoval.objects.get()
        assert removal.member == member
        assert removal.discord_user_id == "111"
        assert removal.discord_username == "maker"
        assert removal.source == DiscordRemoval.Source.FORMER
        assert removal.status == DiscordRemoval.Status.QUEUED
        assert removal.warn_on == date(2026, 10, 21)
        action = AutomationAction.objects.get()
        assert action.task_key == DISCORD_REMOVAL_TASK_KEY
        assert action.kind == AutomationAction.Kind.REMOVAL_QUEUED
        assert action.member == member
        assert "October 21, 2026" in action.detail

    def it_counts_from_today_when_there_is_no_cancellation_date(monkeypatch):
        monkeypatch.setattr("django.utils.timezone.localdate", lambda: date(2026, 10, 23))
        _former(cancellation_date=None)
        assert DiscordRemoval.objects.get().warn_on == date(2026, 10, 24)

    def it_queues_when_the_save_names_status_in_update_fields():
        member = MemberFactory(discord_user_id="111")
        member.status = Member.Status.FORMER
        member.save(update_fields=["status"])
        assert DiscordRemoval.objects.count() == 1

    def it_skips_a_save_whose_update_fields_leave_status_out():
        member = MemberFactory(discord_user_id="111")
        member.status = Member.Status.FORMER
        member.save(update_fields=["phone"])
        assert not DiscordRemoval.objects.exists()

    def it_skips_a_member_without_discord():
        _former(discord_user_id="")
        assert not DiscordRemoval.objects.exists()

    def it_skips_a_member_who_was_already_former():
        member = _former()
        member.phone = "555"
        member.save()
        assert DiscordRemoval.objects.count() == 1

    def it_skips_a_member_created_former():
        MemberFactory(discord_user_id="111", status=Member.Status.FORMER)
        assert not DiscordRemoval.objects.exists()

    def it_skips_suspended():
        member = MemberFactory(discord_user_id="111")
        member.status = Member.Status.SUSPENDED
        member.save()
        assert not DiscordRemoval.objects.exists()

    def it_queues_one_open_row_per_discord_account():
        member = _former()
        member.status = Member.Status.ACTIVE
        member.save()
        member.status = Member.Status.FORMER
        member.save()
        assert DiscordRemoval.objects.count() == 1


def describe_queryset():
    def it_finds_due_warnings_and_kicks():
        due = _former(discord_user_id="1", cancellation_date=date(2026, 10, 1))
        _former(discord_user_id="2", cancellation_date=date(2026, 10, 30))
        today = date(2026, 10, 23)
        assert [r.member for r in DiscordRemoval.objects.due_warnings(today)] == [due]
        now = _morning(today)
        row = DiscordRemoval.objects.get(member=due)
        row.status = DiscordRemoval.Status.WARNED
        row.kick_after = now - timedelta(minutes=1)
        row.save()
        assert list(DiscordRemoval.objects.due_kicks(now)) == [row]
        assert not DiscordRemoval.objects.due_kicks(now - timedelta(hours=1)).exists()
        assert DiscordRemoval.objects.open().count() == 2


def describe_removal():
    def it_names_a_cleanup_row_by_username_then_id():
        row = DiscordRemoval(discord_user_id="9", discord_username="ghost", source=DiscordRemoval.Source.CLEANUP)
        assert row.subject == "ghost"
        row.discord_username = ""
        assert row.subject == "9"
        assert str(row) == "Discord removal 9 (queued)"

    @pytest.mark.parametrize(
        ("status", "label"),
        [
            (Member.Status.ACTIVE, "Active"),
            (Member.Status.SUSPENDED, "Suspended"),
            (Member.Status.INVITED, "Invited"),
            (Member.Status.GUEST, "Guest"),
        ],
    )
    def it_keeps_a_member_who_is_no_longer_former(status: str, label: str):
        # Airtable's Paused maps to Suspended and Pending to Invited: only Former is removable.
        member = _former()
        Member.objects.filter(pk=member.pk).update(status=status)
        assert DiscordRemoval.objects.get().keep_reason() == f"No longer Former: now {label}."

    def it_keeps_an_id_connected_to_another_active_member():
        _former()
        MemberFactory(discord_user_id="111", status=Member.Status.ACTIVE)
        assert DiscordRemoval.objects.get().keep_reason() == "Their Discord is connected to an active member."

    def it_goes_ahead_otherwise():
        _former()
        assert DiscordRemoval.objects.get().keep_reason() == ""

    def it_lets_an_admin_cancel_an_open_row():
        _former()
        admin = UserFactory()
        removal = DiscordRemoval.objects.get()
        removal.cancel(by=admin)
        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.CANCELLED
        assert removal.closed_by == admin
        assert removal.closed_at is not None
        action = AutomationAction.objects.get(kind=AutomationAction.Kind.REMOVAL_CANCELLED)
        assert action.actor == admin
        assert action.run is None

    def it_refuses_to_cancel_a_closed_row():
        _former()
        removal = DiscordRemoval.objects.get()
        removal.close("Kept.")
        with pytest.raises(RemovalNotOpenError, match=r"already ran \(Closed\), so nothing was cancelled"):
            removal.cancel(by=UserFactory())

    def it_cancels_under_a_lock_by_pk():
        _former()
        admin = UserFactory()
        removal = DiscordRemoval.objects.cancel_locked(DiscordRemoval.objects.get().pk, by=admin)
        assert (removal.status, removal.closed_by) == (DiscordRemoval.Status.CANCELLED, admin)

    def it_will_not_cancel_a_removal_the_job_already_ran():
        removal = _warned()
        DiscordRemoval.objects.filter(pk=removal.pk).update(status=DiscordRemoval.Status.KICKED)
        with pytest.raises(RemovalNotOpenError, match=r"already ran \(Removed\)"):
            DiscordRemoval.objects.cancel_locked(removal.pk, by=UserFactory())
        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.KICKED
        assert not AutomationAction.objects.filter(kind=AutomationAction.Kind.REMOVAL_CANCELLED).exists()

    def it_raises_for_an_unknown_pk():
        with pytest.raises(DiscordRemoval.DoesNotExist):
            DiscordRemoval.objects.cancel_locked(999999, by=UserFactory())

    def it_names_the_support_email_in_the_warning():
        _former()
        assert "info@pastlives.space" in DiscordRemoval.objects.get().warning_text()
        assert "within the next week" in DiscordRemoval.objects.get().warning_text()

    def it_falls_back_to_an_admin_without_a_support_email():
        config = SiteConfiguration.load()
        config.org_support_email = ""
        config.save()
        _former()
        assert "contact a Past Lives admin" in DiscordRemoval.objects.get().warning_text()


def describe_send_warning():
    @respx.mock
    def it_says_the_next_day_and_waits_a_day_when_the_job_runs_daily():
        from core.factories import ScheduledJobStateFactory

        ScheduledJobStateFactory(task_key="process_discord_removals", cadence="daily")
        _former()
        post = _mock_dm()
        removal = DiscordRemoval.objects.get()
        now = _morning(date(2026, 10, 23))
        assert removal.send_warning(now) is True
        assert "within the next day" in post.calls.last.request.read().decode()
        assert removal.kick_after == now + timedelta(hours=20)

    @respx.mock
    def it_dms_and_waits_until_the_next_weekly_pass():
        _former()
        post = _mock_dm()
        removal = DiscordRemoval.objects.get()
        now = _morning(date(2026, 10, 23))
        assert removal.send_warning(now) is True
        assert "within the next week" in post.calls.last.request.read().decode()
        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.WARNED
        assert removal.warned_at == now
        assert removal.kick_after == now + timedelta(days=6)
        action = AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_DM)
        assert (action.result, action.detail) == (AutomationAction.Result.OK, "Delivered.")

    @respx.mock
    def it_still_starts_the_wait_when_dms_are_closed():
        _former()
        _mock_dm(status=403)
        removal = DiscordRemoval.objects.get()
        assert removal.send_warning(_morning(date(2026, 10, 23))) is True
        assert removal.status == DiscordRemoval.Status.WARNED
        action = AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_DM)
        assert action.result == AutomationAction.Result.FAILED
        assert action.detail.startswith("DM not delivered:")
        assert "removal still follows" in action.detail

    @respx.mock
    def it_stays_queued_on_a_discord_error():
        _former()
        _mock_dm(status=500)
        removal = DiscordRemoval.objects.get()
        assert removal.send_warning(_morning(date(2026, 10, 23))) is False
        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.QUEUED
        action = AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_DM)
        assert action.result == AutomationAction.Result.FAILED
        assert action.detail.startswith("Will retry:")

    @respx.mock
    def it_closes_instead_of_warning_a_kept_member():
        member = _former()
        Member.objects.filter(pk=member.pk).update(status=Member.Status.ACTIVE)
        removal = DiscordRemoval.objects.get()
        assert removal.send_warning(_morning(date(2026, 10, 23))) is True
        assert removal.status == DiscordRemoval.Status.CLOSED
        assert not respx.calls
        closed = AutomationAction.objects.get(kind=AutomationAction.Kind.REMOVAL_CLOSED)
        assert closed.detail == "No longer Former: now Active."


def _warned() -> DiscordRemoval:
    _former()
    removal = DiscordRemoval.objects.get()
    removal.status = DiscordRemoval.Status.WARNED
    removal.kick_after = _morning(date(2026, 10, 23))
    removal.save()
    return removal


def describe_remove_from_server():
    @respx.mock
    def it_removes_them():
        removal = _warned()
        route = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))
        now = _morning(date(2026, 10, 24))
        assert removal.remove_from_server("srv1", now) is True
        assert route.calls.last.request.url.path.endswith("/members/111")
        assert route.calls.last.request.headers["X-Audit-Log-Reason"] == "Past Lives: Membership ended"
        removal.refresh_from_db()
        assert (removal.status, removal.kicked_at) == (DiscordRemoval.Status.KICKED, now)
        action = AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_KICK)
        assert (action.result, action.detail) == (AutomationAction.Result.OK, "Removed.")

    @respx.mock
    def it_counts_someone_already_gone_as_removed():
        removal = _warned()
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(404))
        assert removal.remove_from_server("srv1", _morning(date(2026, 10, 24))) is True
        assert removal.status == DiscordRemoval.Status.KICKED
        assert AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_KICK).detail == (
            "Already gone from the server."
        )

    @respx.mock
    def it_stops_on_a_refusal():
        removal = _warned()
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(403, text="Missing Permissions"))
        assert removal.remove_from_server("srv1", _morning(date(2026, 10, 24))) is False
        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.KICK_FAILED
        assert AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_KICK).result == "failed"

    @respx.mock
    def it_stays_warned_on_a_discord_error():
        removal = _warned()
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(503))
        assert removal.remove_from_server("srv1", _morning(date(2026, 10, 24))) is False
        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.WARNED
        assert AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_KICK).detail.startswith("Will retry:")

    def it_does_nothing_without_a_bot_token(settings):
        removal = _warned()
        settings.DISCORD_BOT_TOKEN = ""
        assert removal.remove_from_server("srv1", _morning(date(2026, 10, 24))) is True
        assert removal.status == DiscordRemoval.Status.WARNED

    @respx.mock
    def it_closes_instead_of_removing_a_kept_member():
        removal = _warned()
        MemberFactory(discord_user_id="111", status=Member.Status.ACTIVE)
        assert removal.remove_from_server("srv1", _morning(date(2026, 10, 24))) is True
        assert removal.status == DiscordRemoval.Status.CLOSED
        assert not respx.calls

    @respx.mock
    def it_closes_instead_of_removing_a_member_paused_since_the_dm():
        removal = _warned()
        Member.objects.filter(pk=removal.member.pk).update(status=Member.Status.SUSPENDED)
        removal.refresh_from_db()
        assert removal.remove_from_server("srv1", _morning(date(2026, 10, 24))) is True
        assert removal.status == DiscordRemoval.Status.CLOSED
        assert not respx.calls


def describe_process_removals():
    @pytest.fixture(autouse=True)
    def _switched_on():
        _switch(True)

    def it_does_nothing_without_a_bot_token(settings):
        settings.DISCORD_BOT_TOKEN = ""
        _former(cancellation_date=date(2026, 10, 1))
        assert process_removals(_morning(date(2026, 10, 23))).ran is False
        assert DiscordRemoval.objects.get().status == DiscordRemoval.Status.QUEUED

    def it_does_nothing_without_a_server_id():
        config = SiteConfiguration.load()
        config.discord_server_id = ""
        config.save()
        assert process_removals(_morning(date(2026, 10, 23))).ran is False

    @respx.mock
    def it_warns_on_one_weekly_pass_and_removes_on_the_next():
        _former(cancellation_date=date(2026, 10, 22))
        _mock_dm()
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))
        assert process_removals(_morning(date(2026, 10, 22))).handled == 0
        first = _morning(date(2026, 10, 26), hour=6)
        assert process_removals(first).handled == 1
        assert process_removals(first + timedelta(days=5)).handled == 0
        assert not kick.called
        assert process_removals(first + timedelta(days=7)).handled == 1
        assert kick.call_count == 1
        assert DiscordRemoval.objects.get().status == DiscordRemoval.Status.KICKED

    @respx.mock
    def it_sends_the_dm_at_the_early_weekly_run():
        _former(cancellation_date=date(2026, 10, 1))
        post = _mock_dm()
        assert process_removals(_morning(date(2026, 10, 26), hour=5)).handled == 1
        assert post.called

    @respx.mock
    def it_raises_after_the_pass_when_a_step_failed():
        _former(discord_user_id="1", cancellation_date=date(2026, 10, 1))
        _former(discord_user_id="2", cancellation_date=date(2026, 10, 1))
        respx.post(DM_OPEN).mock(side_effect=[httpx.Response(500), httpx.Response(200, json={"id": "dm1"})])
        respx.post(DM_POST).mock(return_value=httpx.Response(200, json={}))
        with pytest.raises(RemovalPassError, match="1 of 2"):
            process_removals(_morning(date(2026, 10, 23)))
        assert DiscordRemoval.objects.filter(status=DiscordRemoval.Status.WARNED).count() == 1

    @respx.mock
    def it_counts_a_failed_kick():
        _warned()
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(403))
        with pytest.raises(RemovalPassError, match="1 of 1"):
            process_removals(_morning(date(2026, 10, 24)))

    @respx.mock
    def it_skips_a_row_another_pass_moved(monkeypatch):
        _former(cancellation_date=date(2026, 10, 1))
        removal = DiscordRemoval.objects.get()
        real = DiscordRemoval.objects.due_warnings

        def _stale(today: date):
            ids = list(real(today).values_list("pk", flat=True))
            DiscordRemoval.objects.filter(pk=removal.pk).update(status=DiscordRemoval.Status.CANCELLED)
            return DiscordRemoval.objects.filter(pk__in=ids)

        monkeypatch.setattr(DiscordRemoval.objects, "due_warnings", _stale)
        assert process_removals(_morning(date(2026, 10, 23))).handled == 0
        assert not respx.calls

    @respx.mock
    def it_skips_a_kick_another_pass_moved(monkeypatch):
        removal = _warned()
        real = DiscordRemoval.objects.due_kicks

        def _stale(now: datetime):
            ids = list(real(now).values_list("pk", flat=True))
            DiscordRemoval.objects.filter(pk=removal.pk).update(status=DiscordRemoval.Status.KICKED)
            return DiscordRemoval.objects.filter(pk__in=ids)

        monkeypatch.setattr(DiscordRemoval.objects, "due_kicks", _stale)
        assert process_removals(_morning(date(2026, 10, 24))).handled == 0
        assert not respx.calls

    @respx.mock
    def it_records_actions_under_the_open_run():
        _former(cancellation_date=date(2026, 10, 1))
        _mock_dm()
        with record_run(DISCORD_REMOVAL_TASK_KEY, trigger=Trigger.SCHEDULED) as run:
            process_removals(_morning(date(2026, 10, 23)))
        assert AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_DM).run == run


def describe_command():
    @pytest.fixture(autouse=True)
    def _switched_on():
        _switch(True)

    def it_says_when_it_is_not_configured(settings, capsys):
        settings.DISCORD_BOT_TOKEN = ""
        call_command("process_discord_removals")
        assert "skipped" in capsys.readouterr().out

    def it_reports_the_steps(capsys):
        call_command("process_discord_removals")
        assert "Handled 0 Discord removal step(s)." in capsys.readouterr().out


JOIN = "https://discord.com/api/v10/guilds/srv1/members/111"
ROLE_RE = r"https://discord\.com/api/v10/guilds/srv1/members/111/roles/.+"


def _kicked(**kwargs: object) -> DiscordRemoval:
    removal = _warned()
    removal.status = DiscordRemoval.Status.KICKED
    removal.kicked_at = _morning(date(2026, 10, 24))
    removal.save()
    for key, value in kwargs.items():
        setattr(removal, key, value)
    removal.save()
    return removal


def _cleanup_row() -> DiscordRemoval:
    """A row from the one-time cleanup list (#898), whose command is gone; its rows stay."""
    return DiscordRemoval.objects.create(
        discord_user_id="222",
        discord_username="ghost",
        source=DiscordRemoval.Source.CLEANUP,
        warn_on=timezone.localdate(),
    )


def describe_cleanup_rows():
    def it_uses_the_tickets_text_and_mentions_felix():
        removal = _cleanup_row()
        assert removal.warning_text() == DISCORD_CLEANUP_TEXT
        assert "<@150063478210691081>" in DISCORD_CLEANUP_TEXT
        assert removal.warning_mentions() == ("150063478210691081",)

    def it_mentions_nobody_in_the_membership_ended_dm():
        _former()
        assert DiscordRemoval.objects.get().warning_mentions() == ()

    @respx.mock
    def it_sends_the_mention_and_waits_three_days():
        post = _mock_dm()
        removal = _cleanup_row()
        now = _morning(date(2026, 10, 23))
        assert removal.send_warning(now) is True
        body = post.calls.last.request.read().decode()
        assert '"allowed_mentions":{"parse":[],"users":["150063478210691081"]}' in body
        assert removal.kick_after == now + timedelta(days=3)


def describe_awaiting_rejoin():
    def it_finds_a_kicked_row_by_member_or_discord_id():
        removal = _kicked()
        other = MemberFactory()
        assert DiscordRemoval.objects.awaiting_rejoin(removal.member, "999") == removal
        assert DiscordRemoval.objects.awaiting_rejoin(other, "111") == removal
        assert DiscordRemoval.objects.awaiting_rejoin(other, "999") is None

    def it_ignores_one_already_undone():
        removal = _kicked(rejoined_at=_morning(date(2026, 10, 25)))
        assert DiscordRemoval.objects.awaiting_rejoin(removal.member, "111") is None


def describe_put_back():
    @respx.mock
    def it_adds_them_and_stamps_it():
        removal = _kicked()
        respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        now = _morning(date(2026, 10, 26))
        assert removal.put_back("srv1", "111", "user-tok", now) is True
        assert removal.rejoined_at == now
        action = AutomationAction.objects.get(kind=AutomationAction.Kind.DISCORD_REJOIN)
        assert (action.result, action.detail) == ("ok", "Put back on the server.")

    @respx.mock
    def it_counts_someone_already_back():
        removal = _kicked()
        respx.put(JOIN).mock(return_value=httpx.Response(204))
        assert removal.put_back("srv1", "111", "t", _morning(date(2026, 10, 26))) is True
        assert AutomationAction.objects.get(kind="discord_rejoin").detail == "Already back on the server."

    @respx.mock
    def it_records_a_refusal():
        removal = _kicked()
        respx.put(JOIN).mock(return_value=httpx.Response(403))
        assert removal.put_back("srv1", "111", "t", _morning(date(2026, 10, 26))) is False
        assert removal.rejoined_at is None
        assert AutomationAction.objects.get(kind="discord_rejoin").detail == "Discord answered refused."

    @respx.mock
    def it_records_an_error_without_raising():
        removal = _kicked()
        respx.put(JOIN).mock(return_value=httpx.Response(500, text="boom"))
        assert removal.put_back("srv1", "111", "t", _morning(date(2026, 10, 26))) is False
        assert "500 boom" in AutomationAction.objects.get(kind="discord_rejoin").detail


def describe_put_on_server():
    def _active_again(removal: DiscordRemoval) -> Member:
        member = removal.member
        Member.objects.filter(pk=member.pk).update(status=Member.Status.ACTIVE)
        member.refresh_from_db()
        return member

    @respx.mock
    def it_puts_an_active_member_back_with_every_guild_role():
        member = _active_again(_kicked())
        app_guild = GuildFactory(discord_role_ids=["r1"])
        discord_guild = GuildFactory(discord_role_ids=["r2"])
        GuildMembershipFactory(member=member, guild=app_guild, source=GuildMembership.Source.APP)
        GuildMembershipFactory(member=member, guild=discord_guild, source=GuildMembership.Source.DISCORD)
        join = respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        roles = respx.put(url__regex=ROLE_RE).mock(return_value=httpx.Response(204))
        assert put_on_server(member, "111", "user-tok") is True
        assert join.called
        assert sorted(call.request.url.path.rsplit("/", 1)[-1] for call in roles.calls) == ["r1", "r2"]

    @respx.mock
    def it_adds_the_account_that_just_connected_when_it_is_a_different_one():
        member = _active_again(_kicked())
        Member.objects.filter(pk=member.pk).update(discord_user_id="555")
        member.refresh_from_db()
        old = respx.put(JOIN).mock(return_value=httpx.Response(403))
        new = respx.put("https://discord.com/api/v10/guilds/srv1/members/555").mock(
            return_value=httpx.Response(201, json={})
        )
        assert put_on_server(member, "555", "new-account-tok") is True
        assert new.called
        assert not old.called
        assert DiscordRemoval.objects.get(member=member).rejoined_at is not None

    @respx.mock
    def it_puts_a_removed_member_back_whatever_their_status():
        removal = _kicked()
        assert removal.member.status == Member.Status.FORMER
        respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        assert put_on_server(removal.member, "111", "t") is True
        removal.refresh_from_db()
        assert removal.rejoined_at is not None

    def it_needs_a_token():
        member = _active_again(_kicked())
        assert put_on_server(member, "111", "") is False

    @respx.mock
    def it_adds_someone_who_was_never_on_the_server():
        join = respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        assert put_on_server(MemberFactory(), "111", "user-tok") is True
        assert join.calls.last.request.read() == b'{"access_token":"user-tok"}'
        assert join.calls.last.request.headers["Authorization"] == "Bot bot-tok"

    @respx.mock
    def it_adds_a_former_member_who_connects():
        member = MemberFactory(status=Member.Status.FORMER)
        join = respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        assert put_on_server(member, "111", "t") is True
        assert join.called

    @respx.mock
    def it_pushes_every_guild_role_including_discord_sourced_ones_on_a_fresh_add():
        # Someone who left the server on their own lost their Discord sourced roles too.
        member = MemberFactory(discord_user_id="111")
        GuildMembershipFactory(
            member=member, guild=GuildFactory(discord_role_ids=["r2"]), source=GuildMembership.Source.DISCORD
        )
        GuildMembershipFactory(
            member=member, guild=GuildFactory(discord_role_ids=["r1"]), source=GuildMembership.Source.APP
        )
        respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        roles = respx.put(url__regex=ROLE_RE).mock(return_value=httpx.Response(204))
        assert put_on_server(member, "111", "t") is True
        assert sorted(call.request.url.path.rsplit("/", 1)[-1] for call in roles.calls) == ["r1", "r2"]

    @respx.mock
    def it_pushes_no_roles_itself_when_they_were_already_there():
        member = MemberFactory(discord_user_id="111")
        GuildMembershipFactory(member=member, guild=GuildFactory(discord_role_ids=["r1"]))
        respx.put(JOIN).mock(return_value=httpx.Response(204))
        roles = respx.put(url__regex=ROLE_RE).mock(return_value=httpx.Response(204))
        assert put_on_server(member, "111", "t") is True
        assert not roles.called

    @respx.mock
    def it_swallows_a_network_error_on_a_first_join():
        respx.put(JOIN).mock(side_effect=httpx.ConnectError("no route"))
        assert put_on_server(MemberFactory(), "111", "t") is False

    @respx.mock
    def it_counts_already_on_the_server_as_success():
        respx.put(JOIN).mock(return_value=httpx.Response(204))
        assert put_on_server(MemberFactory(), "111", "t") is True

    @respx.mock
    def it_returns_false_when_discord_refuses():
        respx.put(JOIN).mock(return_value=httpx.Response(403))
        assert put_on_server(MemberFactory(), "111", "t") is False

    @respx.mock
    def it_swallows_a_discord_error():
        respx.put(JOIN).mock(return_value=httpx.Response(500, text="boom"))
        assert put_on_server(MemberFactory(), "111", "t") is False

    def it_does_nothing_without_a_bot_token(settings):
        member = _active_again(_kicked())
        settings.DISCORD_BOT_TOKEN = ""
        assert put_on_server(member, "111", "t") is False

    def it_does_nothing_without_a_server_id():
        member = _active_again(_kicked())
        config = SiteConfiguration.load()
        config.discord_server_id = ""
        config.save()
        assert put_on_server(member, "111", "t") is False

    @respx.mock
    def it_pushes_no_roles_when_the_re_add_fails():
        member = _active_again(_kicked())
        GuildMembershipFactory(member=member, guild=GuildFactory(discord_role_ids=["r1"]))
        respx.put(JOIN).mock(return_value=httpx.Response(403))
        roles = respx.put(url__regex=ROLE_RE).mock(return_value=httpx.Response(204))
        assert put_on_server(member, "111", "t") is False
        assert not roles.called


def describe_put_on_server_member_role():
    """Feedback request 15: without the Member role a connected member sees only #choose-your-guild."""

    MEMBER_ROLE = "https://discord.com/api/v10/guilds/srv1/members/111/roles/mrole"

    @pytest.fixture(autouse=True)
    def _member_role():
        config = SiteConfiguration.load()
        config.discord_member_role_id = "mrole"
        config.save()

    @pytest.mark.parametrize("answer", [201, 204])
    @respx.mock
    def it_gives_an_active_member_the_member_role(answer):
        respx.put(JOIN).mock(return_value=httpx.Response(answer))
        role = respx.put(MEMBER_ROLE).mock(return_value=httpx.Response(204))
        assert put_on_server(MemberFactory(), "111", "t") is True
        assert role.call_count == 1
        assert role.calls.last.request.headers["Authorization"] == "Bot bot-tok"

    @respx.mock
    def it_gives_the_member_role_to_an_active_member_put_back():
        removal = _kicked()
        Member.objects.filter(pk=removal.member.pk).update(status=Member.Status.ACTIVE)
        removal.member.refresh_from_db()
        respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        role = respx.put(MEMBER_ROLE).mock(return_value=httpx.Response(204))
        assert put_on_server(removal.member, "111", "t") is True
        assert role.called

    @pytest.mark.parametrize(
        "status",
        [Member.Status.INVITED, Member.Status.FORMER, Member.Status.SUSPENDED, Member.Status.GUEST],
    )
    @respx.mock
    def it_gives_no_member_role_to_anyone_not_active(status):
        respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        role = respx.put(MEMBER_ROLE).mock(return_value=httpx.Response(204))
        assert put_on_server(MemberFactory(status=status), "111", "t") is True
        assert not role.called

    @respx.mock
    def it_gives_no_member_role_to_a_removed_member_put_back_who_is_not_active():
        removal = _kicked()
        respx.put(JOIN).mock(return_value=httpx.Response(201, json={}))
        role = respx.put(MEMBER_ROLE).mock(return_value=httpx.Response(204))
        assert put_on_server(removal.member, "111", "t") is True
        assert not role.called

    @respx.mock
    def it_gives_no_role_when_the_role_id_is_blank():
        config = SiteConfiguration.load()
        config.discord_member_role_id = "  "
        config.save()
        respx.put(JOIN).mock(return_value=httpx.Response(204))
        roles = respx.put(url__regex=ROLE_RE).mock(return_value=httpx.Response(204))
        assert put_on_server(MemberFactory(), "111", "t") is True
        assert not roles.called

    @respx.mock
    def it_gives_no_role_when_the_join_fails():
        respx.put(JOIN).mock(return_value=httpx.Response(403))
        role = respx.put(MEMBER_ROLE).mock(return_value=httpx.Response(204))
        assert put_on_server(MemberFactory(), "111", "t") is False
        assert not role.called

    @pytest.mark.parametrize("answer", [403, 500])
    @respx.mock
    def it_still_counts_the_join_when_the_role_call_fails(answer, caplog):
        respx.put(JOIN).mock(return_value=httpx.Response(204))
        respx.put(MEMBER_ROLE).mock(return_value=httpx.Response(answer, text="no"))
        assert put_on_server(MemberFactory(), "111", "t") is True
        assert "Discord Member role for 111 was not given." in caplog.text

    @respx.mock
    def it_still_counts_the_join_on_a_network_error_giving_the_role():
        respx.put(JOIN).mock(return_value=httpx.Response(204))
        respx.put(MEMBER_ROLE).mock(side_effect=httpx.ConnectError("no route"))
        assert put_on_server(MemberFactory(), "111", "t") is True


def describe_needs_discord_rejoin():
    def it_is_true_for_an_active_member_with_a_removal_not_undone():
        removal = _kicked()
        Member.objects.filter(pk=removal.member.pk).update(status=Member.Status.ACTIVE)
        member = Member.objects.get(pk=removal.member.pk)
        assert member.needs_discord_rejoin is True
        step = next(step for step in member.onboarding.steps if step.key == "discord")
        assert (step.label, step.done) == ("Rejoin the Discord", False)
        assert step.hint == "Connect again to get back on the server"

    def it_is_false_while_they_are_still_former():
        assert _kicked().member.needs_discord_rejoin is False

    def it_is_false_without_a_removal():
        member = MemberFactory(discord_user_id="5")
        assert member.needs_discord_rejoin is False
        step = next(step for step in member.onboarding.steps if step.key == "discord")
        assert (step.label, step.done) == ("Connect your Discord", True)

    def it_matches_an_unlinked_member_by_account_only():
        removal = _kicked()
        Member.objects.filter(pk=removal.member.pk).update(status=Member.Status.ACTIVE, discord_user_id="")
        assert Member.objects.get(pk=removal.member.pk).needs_discord_rejoin is True
        assert DiscordRemoval.objects.awaiting_rejoin(MemberFactory(), "") is None


def _suspend(member: Member) -> None:
    member.status = Member.Status.SUSPENDED
    member.save()


def describe_removing_a_suspended_member():
    """#1432: a suspension removes their linked Discord as soon as it commits, with no DM, while the switch is on."""

    @pytest.fixture(autouse=True)
    def _switched_on():
        _switch(True)

    @pytest.mark.parametrize("before", [Member.Status.ACTIVE, Member.Status.INVITED, Member.Status.FORMER])
    @respx.mock
    def it_kicks_them_right_after_commit_with_no_dm(django_capture_on_commit_callbacks, before: str):
        member = MemberFactory(discord_user_id="222", discord_handle="paused", status=before)
        DiscordRemoval.objects.all().delete()
        dm = respx.post(DM_OPEN).mock(return_value=httpx.Response(200, json={"id": "dm1"}))
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        with django_capture_on_commit_callbacks(execute=True):
            _suspend(member)

        assert not dm.called
        assert kick.calls.last.request.url.path.endswith("/members/222")
        assert kick.calls.last.request.headers["X-Audit-Log-Reason"] == "Past Lives: Suspended"
        removal = DiscordRemoval.objects.get(source=DiscordRemoval.Source.SUSPENDED)
        assert (removal.member, removal.discord_user_id, removal.discord_username) == (member, "222", "paused")
        assert removal.status == DiscordRemoval.Status.KICKED
        assert removal.warned_at is None
        kinds = set(AutomationAction.objects.filter(member=member).values_list("kind", flat=True))
        assert {AutomationAction.Kind.REMOVAL_QUEUED, AutomationAction.Kind.DISCORD_KICK} <= kinds

    def it_enqueues_nothing_before_the_save_commits(django_capture_on_commit_callbacks):
        member = MemberFactory(discord_user_id="224")

        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            _suspend(member)

        assert callbacks
        assert not DiscordRemoval.objects.filter(source=DiscordRemoval.Source.SUSPENDED).exists()

    @respx.mock
    def it_does_nothing_without_discord_linked(django_capture_on_commit_callbacks):
        member = MemberFactory(discord_user_id="")
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        with django_capture_on_commit_callbacks(execute=True):
            _suspend(member)

        assert not kick.called
        assert not DiscordRemoval.objects.exists()

    @respx.mock
    def it_does_not_kick_again_on_a_save_that_keeps_them_suspended(django_capture_on_commit_callbacks):
        member = MemberFactory(discord_user_id="225", status=Member.Status.SUSPENDED)
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))
        member = Member.objects.get(pk=member.pk)

        with django_capture_on_commit_callbacks(execute=True):
            member.pronouns = "they/them"
            member.save()

        assert not kick.called

    @respx.mock
    def it_closes_their_open_former_row_and_removes_them_at_once(django_capture_on_commit_callbacks):
        member = _former("226")
        former_row = DiscordRemoval.objects.get()
        dm = respx.post(DM_OPEN).mock(return_value=httpx.Response(200, json={"id": "dm1"}))
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        with django_capture_on_commit_callbacks(execute=True):
            _suspend(member)

        former_row.refresh_from_db()
        assert former_row.status == DiscordRemoval.Status.CLOSED
        assert DiscordRemoval.objects.get(source=DiscordRemoval.Source.SUSPENDED).status == (
            DiscordRemoval.Status.KICKED
        )
        assert not dm.called

    @respx.mock
    @pytest.mark.parametrize(
        "failure",
        [httpx.Response(429, json={"retry_after": 1}), httpx.Response(503), httpx.ConnectError("down")],
        ids=["429", "503", "network"],
    )
    def it_retries_a_temporary_error_and_alerts_the_webmasters(
        django_capture_on_commit_callbacks, failure: object
    ) -> None:
        from unittest.mock import patch

        from membership.discord_removal import SUSPENDED_KICK_RETRY, kick_suspended_member

        member = MemberFactory(discord_user_id="227")
        route = respx.delete(url__regex=KICK_RE)
        if isinstance(failure, Exception):
            route.mock(side_effect=failure)
        else:
            route.mock(return_value=failure)

        with (
            patch("core.tasks.alert_task_failed") as alert,
            patch("core.tasks.enqueue_at_on_commit") as retry,
            django_capture_on_commit_callbacks(execute=True),
        ):
            _suspend(member)

        removal = DiscordRemoval.objects.get()
        assert removal.status == DiscordRemoval.Status.QUEUED
        assert not DiscordRemoval.objects.due_warnings(date(2099, 1, 1)).exists()
        alert.assert_called_once()
        assert alert.call_args.kwargs["task_path"].endswith("kick_suspended_member")
        task, run_after, *args = retry.call_args.args
        assert task is kick_suspended_member
        assert args == [member.pk, removal.pk]
        assert run_after - SUSPENDED_KICK_RETRY <= timezone.now()

        route.mock(return_value=httpx.Response(204), side_effect=None)
        kick_suspended_member.call(member.pk, removal.pk)

        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.KICKED
        assert DiscordRemoval.objects.count() == 1

    @respx.mock
    def it_stops_retrying_a_row_an_admin_cancelled():
        from membership.discord_removal import kick_suspended_member

        member = MemberFactory(discord_user_id="233", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        removal.cancel(by=None)
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        kick_suspended_member.call(member.pk, removal.pk)

        assert not kick.called
        assert DiscordRemoval.objects.get().status == DiscordRemoval.Status.CANCELLED

    @respx.mock
    def it_ends_a_refusal_as_removal_failed_and_alerts_the_webmasters(django_capture_on_commit_callbacks):
        from unittest.mock import patch

        member = MemberFactory(discord_user_id="228")
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(403))

        with (
            patch("core.tasks.alert_task_failed") as alert,
            patch("core.tasks.enqueue_at_on_commit") as retry,
            django_capture_on_commit_callbacks(execute=True),
        ):
            _suspend(member)

        assert DiscordRemoval.objects.get().status == DiscordRemoval.Status.KICK_FAILED
        alert.assert_called_once()
        assert "403" in " ".join(alert.call_args.kwargs["error_lines"])
        retry.assert_not_called()

    @respx.mock
    def it_skips_with_a_blank_bot_token_or_server_id(settings, django_capture_on_commit_callbacks):
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))
        settings.DISCORD_BOT_TOKEN = ""
        with django_capture_on_commit_callbacks(execute=True):
            _suspend(MemberFactory(discord_user_id="229"))
        settings.DISCORD_BOT_TOKEN = "bot-tok"
        config = SiteConfiguration.load()
        config.discord_server_id = ""
        config.save()
        with django_capture_on_commit_callbacks(execute=True):
            _suspend(MemberFactory(discord_user_id="230"))

        assert not kick.called
        assert not DiscordRemoval.objects.exists()

    def it_leaves_alone_a_member_no_longer_suspended_when_it_runs():
        member = MemberFactory(discord_user_id="231")

        assert DiscordRemoval.objects.queue_for_suspended(member) is None
        assert not DiscordRemoval.objects.exists()

    @respx.mock
    def it_keeps_a_suspended_row_only_while_they_stay_suspended():
        member = MemberFactory(discord_user_id="232", status=Member.Status.SUSPENDED)
        row = DiscordRemoval.objects.create(
            member=member, discord_user_id="232", source=DiscordRemoval.Source.SUSPENDED, warn_on=date(2026, 12, 3)
        )
        assert row.keep_reason() == ""
        member.status = Member.Status.ACTIVE
        assert row.keep_reason() == "No longer Suspended: now Active."


def describe_a_suspended_removal_awaiting_a_retry():
    """#1432 review round 2: a Queued Suspended row that a later status change or a long outage meets."""

    @pytest.fixture(autouse=True)
    def _switched_on():
        _switch(True)

    @respx.mock
    def it_still_removes_a_member_who_turned_former_meanwhile_with_no_dm():
        from membership.discord_removal import kick_suspended_member

        member = MemberFactory(discord_user_id="240", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        member.status = Member.Status.FORMER
        member.save()
        assert DiscordRemoval.objects.count() == 1
        dm = respx.post(DM_OPEN).mock(return_value=httpx.Response(200, json={"id": "dm1"}))
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        kick_suspended_member.call(member.pk, removal.pk)

        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.KICKED
        assert kick.called
        assert not dm.called

    @pytest.mark.parametrize("status", [Member.Status.ACTIVE, Member.Status.INVITED, Member.Status.GUEST])
    def it_closes_for_a_member_who_is_back_in_good_standing(status: str):
        member = MemberFactory(discord_user_id="241", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        member.status = status
        assert removal.keep_reason().startswith("No longer Suspended")

    def it_closes_when_an_active_member_now_holds_that_discord_id():
        member = MemberFactory(discord_user_id="242", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        MemberFactory(discord_user_id="242", status=Member.Status.ACTIVE)
        assert removal.keep_reason() == "Their Discord is connected to an active member."

    @respx.mock
    def it_retries_for_24_hours_then_gives_up_alerting_twice(django_capture_on_commit_callbacks):
        from datetime import timedelta as td
        from unittest.mock import patch

        from membership.discord_removal import kick_suspended_member

        member = MemberFactory(discord_user_id="243")
        respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(503))

        with patch("core.tasks.alert_task_failed") as alert, patch("core.tasks.enqueue_at_on_commit") as retry:
            with django_capture_on_commit_callbacks(execute=True):
                _suspend(member)
            removal = DiscordRemoval.objects.get()
            assert (alert.call_count, retry.call_count) == (1, 1)

            for _ in range(3):
                kick_suspended_member.enqueue(member.pk, removal.pk)
            removal.refresh_from_db()
            assert removal.status == DiscordRemoval.Status.QUEUED
            assert (alert.call_count, retry.call_count) == (1, 4)

            DiscordRemoval.objects.filter(pk=removal.pk).update(created_at=timezone.now() - td(hours=24, minutes=1))
            kick_suspended_member.enqueue(member.pk, removal.pk)

            removal.refresh_from_db()
            assert removal.status == DiscordRemoval.Status.KICK_FAILED
            assert (alert.call_count, retry.call_count) == (2, 4)
            assert "24 hours" in " ".join(alert.call_args.kwargs["error_lines"])

            kick_suspended_member.enqueue(member.pk, removal.pk)
            assert (alert.call_count, retry.call_count) == (2, 4)

    @respx.mock
    def it_does_nothing_for_a_retry_whose_row_is_gone():
        from membership.discord_removal import kick_suspended_member

        member = MemberFactory(discord_user_id="244", status=Member.Status.SUSPENDED)
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        kick_suspended_member.call(member.pk, 999_999)

        assert not kick.called
        assert not DiscordRemoval.objects.exists()

    def it_gives_up_quietly_on_a_row_an_admin_cancelled_meanwhile(monkeypatch):
        from datetime import timedelta as td

        from membership.discord_removal import kick_suspended_member
        from membership.models import SuspendedKickRetryError

        member = MemberFactory(discord_user_id="245", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        DiscordRemoval.objects.filter(pk=removal.pk).update(created_at=timezone.now() - td(hours=25))

        def cancelled_while_kicking(self: DiscordRemoval, server_id: str, now: datetime) -> None:
            self.cancel(by=None)
            raise SuspendedKickRetryError("Discord was down.")

        monkeypatch.setattr(DiscordRemoval, "remove_suspended_now", cancelled_while_kicking)

        kick_suspended_member.call(member.pk, removal.pk)

        removal.refresh_from_db()
        assert removal.status == DiscordRemoval.Status.CANCELLED
        assert not AutomationAction.objects.filter(kind=AutomationAction.Kind.DISCORD_KICK).exists()


def describe_suspending_while_removals_are_off():
    """#1943: one switch stops every removal from Discord, suspended members included."""

    @respx.mock
    @pytest.mark.parametrize("flipped", [False, True], ids=["never turned on", "turned off"])
    def it_sends_nothing_opens_no_row_and_alerts_nobody(django_capture_on_commit_callbacks, flipped: bool):
        from unittest.mock import patch

        if flipped:
            _switch(False)
        member = MemberFactory(discord_user_id="250")
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(503))

        with patch("core.tasks.alert_task_failed") as alert, django_capture_on_commit_callbacks(execute=True):
            _suspend(member)

        member.refresh_from_db()
        assert member.status == Member.Status.SUSPENDED
        assert not kick.called
        assert not DiscordRemoval.objects.exists()
        assert not AutomationAction.objects.exists()
        alert.assert_not_called()

    @respx.mock
    def it_removes_nobody_for_it_when_the_switch_is_turned_on_before_the_worker_runs(
        django_capture_on_commit_callbacks,
    ):
        member = MemberFactory(discord_user_id="251")
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            _suspend(member)
        _switch(True)
        for callback in callbacks:
            callback()
        process_removals(_morning(timezone.localdate() + timedelta(days=30)))

        assert not kick.called
        assert not DiscordRemoval.objects.exists()

    @respx.mock
    def it_opens_no_row_when_the_switch_goes_off_before_the_first_try():
        from membership.discord_removal import kick_suspended_member

        member = MemberFactory(discord_user_id="252", status=Member.Status.SUSPENDED)
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        kick_suspended_member.call(member.pk)

        assert not kick.called
        assert not DiscordRemoval.objects.exists()

    @respx.mock
    def it_closes_a_removal_waiting_for_a_retry_for_good():
        from unittest.mock import patch

        from membership.discord_removal import kick_suspended_member

        _switch(True)
        member = MemberFactory(discord_user_id="253", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))
        _switch(False)

        with patch("core.tasks.enqueue_at_on_commit") as retry:
            kick_suspended_member.call(member.pk, removal.pk)
            removal.refresh_from_db()
            assert removal.status == DiscordRemoval.Status.CLOSED
            closed = AutomationAction.objects.get(kind=AutomationAction.Kind.REMOVAL_CLOSED)
            assert closed.detail == "Removals from Discord were turned off before it was tried again."
            _switch(True)
            kick_suspended_member.call(member.pk, removal.pk)

        assert not kick.called
        retry.assert_not_called()
        assert DiscordRemoval.objects.get().status == DiscordRemoval.Status.CLOSED

    def it_leaves_a_row_an_admin_already_cancelled():
        from membership.discord_removal import kick_suspended_member

        member = MemberFactory(discord_user_id="254", status=Member.Status.SUSPENDED)
        removal = DiscordRemoval.objects.queue_for_suspended(member)
        assert removal is not None
        removal.cancel(by=None)

        kick_suspended_member.call(member.pk, removal.pk)

        assert DiscordRemoval.objects.get().status == DiscordRemoval.Status.CANCELLED


def describe_the_weekly_pass_while_it_is_switched_off():
    """#1943: nobody is warned or removed, whoever starts the pass."""

    @pytest.fixture()
    def due():
        """One member due their warning and one due their removal; Discord would accept both."""
        _former(discord_user_id="301", cancellation_date=date(2026, 10, 1))
        queued = DiscordRemoval.objects.get()
        warned = DiscordRemoval.objects.create(
            discord_user_id="302",
            source=DiscordRemoval.Source.CLEANUP,
            warn_on=date(2026, 10, 1),
            status=DiscordRemoval.Status.WARNED,
            kick_after=_morning(date(2026, 10, 2)),
        )
        AutomationAction.objects.all().delete()
        return queued, warned

    @respx.mock
    def it_refuses_by_hand_warning_and_removing_nobody(due):
        dm = _mock_dm()
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))

        with pytest.raises(
            CommandError, match="^Remove ex-members from Discord is switched off, so nothing was done.$"
        ):
            call_command("process_discord_removals")

        assert not dm.called and not kick.called
        queued, warned = due
        queued.refresh_from_db()
        warned.refresh_from_db()
        assert (queued.status, warned.status) == (DiscordRemoval.Status.QUEUED, DiscordRemoval.Status.WARNED)
        assert not AutomationAction.objects.exists()

    def it_leaves_no_run_and_alerts_nobody(due, monkeypatch):
        alerted: list[object] = []
        monkeypatch.setattr("core.scheduled_jobs.alert_webmasters", lambda *args: alerted.append(args))

        with (
            pytest.raises(JobSwitchedOffError),
            record_run(DISCORD_REMOVAL_TASK_KEY, trigger=Trigger.MANUAL),
        ):
            process_removals(_morning(date(2026, 10, 26)))

        assert not ScheduledTaskRun.objects.exists()
        assert alerted == []

    @respx.mock
    def it_warns_and_removes_once_it_is_switched_on(due):
        _mock_dm()
        kick = respx.delete(url__regex=KICK_RE).mock(return_value=httpx.Response(204))
        _switch(True)

        call_command("process_discord_removals")

        queued, warned = due
        queued.refresh_from_db()
        warned.refresh_from_db()
        assert (queued.status, warned.status) == (DiscordRemoval.Status.WARNED, DiscordRemoval.Status.KICKED)
        assert kick.call_count == 1
