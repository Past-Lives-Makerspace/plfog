"""Home's Admin tab (#1360): the tab row, the period, the four tiles, the cards, System Health and the CSV."""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import RegistrationFactory
from core.models import ScheduledJobState, ScheduledTaskRun, SiteActivity, SiteConfiguration, TransactionalEmailLog
from core.scheduled_jobs import SCHEDULED_JOBS
from hub.admin_home import (
    AdminHomeForm,
    DateRange,
    dates_label,
    greeting,
    is_late,
    trim_verb,
    versus_label,
)
from hub.growth import LAUNCH
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership.models import CommunityEvent, Member
from membership.permission_grants import GRANTED, GUILD_LEAD, REMOVED, log_change
from tests.membership.factories import CommunityEventFactory, GuildFactory, MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

HOME = reverse("hub_home")
CSV_URL = reverse("hub_home_admin_csv")
LONG_AGO = timezone.make_aware(datetime.combine(LAUNCH - timedelta(days=30), time(12)))


def _noon(days_ago: int) -> datetime:
    """Noon in Portland ``days_ago`` days before today."""
    return timezone.make_aware(datetime.combine(timezone.localdate() - timedelta(days=days_ago), time(12)))


def _stamp(obj: Any, field: str, when: datetime) -> None:
    type(obj).objects.filter(pk=obj.pk).update(**{field: when})


def _user(username: str, **member_fields: Any) -> User:
    """A User with its auto created Member, both dated long before launch so no tile counts them."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    member = user.member
    for name, value in member_fields.items():
        setattr(member, name, value)
    if member_fields:
        member.save(update_fields=list(member_fields))
    _stamp(member, "created_at", LONG_AGO)
    return user


@pytest.fixture
def admin(client: Client) -> Member:
    user = _user("boss", fog_role=Member.FogRole.ADMIN, preferred_name="Felix")
    user.member.sync_user_permissions()
    client.login(username="boss", password="pass")
    return user.member


@pytest.fixture
def plain(client: Client) -> Member:
    user = _user("plain")
    client.login(username="plain", password="pass")
    return user.member


def _home(client: Client, query: str = "") -> str:
    response = client.get(f"{HOME}{query}")
    assert response.status_code == 200
    return response.content.decode()


def _between(html: str, start: str, end: str) -> str:
    return html.split(start, 1)[1].split(end, 1)[0]


def _tile(html: str, key: str) -> str:
    return _between(html, f'data-tile="{key}"', "</div>")


def _value(html: str, key: str) -> str:
    return _between(html, f'data-total="{key}">', "<")


def _login(user: User, when: datetime) -> None:
    _stamp(SiteActivity.log(SiteActivity.Kind.LOGIN, actor=user), "created_at", when)


def _permission(member: Member, change: str, *, by: User | None, when: datetime, **kwargs: Any) -> None:
    log_change(member, kwargs.pop("grant", "tour_guide"), change, by=by, **kwargs)
    row = SiteActivity.objects.filter(kind__in=["permission_granted", "permission_removed"]).order_by("-pk").first()
    _stamp(row, "created_at", when)


def _every_job_ran(now: datetime | None = None) -> None:
    """An OK run a minute ago for every registry job, so Scheduled jobs and the Airtable pull read OK."""
    now = now or timezone.now()
    for job in SCHEDULED_JOBS:
        ScheduledTaskRun.objects.create(
            task_key=job.key,
            trigger="scheduled",
            status=ScheduledTaskRun.Status.OK,
            started_at=now - timedelta(minutes=2),
            finished_at=now - timedelta(minutes=1),
        )


def _syncs_on(settings: Any) -> None:
    """Both event pushes on: Google needs the server's switch as well as Site Settings'."""
    settings.GOOGLE_CALENDAR_SYNC_ENABLED = True
    config = SiteConfiguration.load()
    config.google_calendar_sync_enabled = config.discord_events_sync_enabled = True
    config.save()


def _health(html: str, key: str) -> tuple[str, str]:
    """A health row's state and its text."""
    row = _between(html, f'data-health="{key}"', "</li>")
    state = _between(row, 'data-health-state="', '"')
    return state, _between(row, 'pl-admin-home__health-text">', "</span>\n").replace(
        '<span class="sr-only">Needs a look: </span>', ""
    )


def describe_the_tab_row():
    def it_opens_an_admins_home_on_the_admin_tab_with_admin_first(client: Client, admin: Member):
        html = _home(client)
        assert "data-admin-home" in html
        row = _between(html, 'class="pl-tabs"', "</nav>")
        assert row.index('data-home-tab="admin"') < row.index('data-home-tab="mine"')
        assert 'aria-current="page" data-home-tab="admin"' in row
        assert 'aria-current="page" data-home-tab="mine"' not in row
        assert "Good morning, Felix" in html or "Good afternoon, Felix" in html or "Good evening, Felix" in html

    def it_puts_the_row_inside_the_section_picker(client: Client, admin: Member):
        html = _home(client)
        picker = _between(html, 'class="pl-tabs"', "data-admin-home")
        assert "pl-tab-picker" in picker and "1 of 3" in picker  # Admin, Guild Officers (#1359), My Home

    def it_shows_an_admin_todays_home_on_my_home(client: Client, admin: Member):
        html = _home(client, "?tab=mine")
        assert "data-admin-home" not in html
        assert "Welcome back, Felix" in html and 'class="pl-quicklinks"' in html
        assert 'aria-current="page" data-home-tab="mine"' in html

    def it_keeps_home_private_and_unstored_on_either_tab(client: Client, admin: Member):
        for query in ("", "?tab=mine"):
            control = client.get(f"{HOME}{query}")["Cache-Control"]
            assert "private" in control and "no-store" in control

    def it_gives_a_plain_member_no_row_and_the_same_home(client: Client, plain: Member):
        html = _home(client)
        assert "data-home-tab" not in html and "data-home-tabs" not in html
        assert 'class="pl-quicklinks"' in html and "data-admin-home" not in html

    def it_answers_a_member_asking_for_the_admin_tab_with_my_home(client: Client, plain: Member):
        with CaptureQueriesContext(connection) as queries:
            html = _home(client, "?tab=admin")
        assert "data-admin-home" not in html and "data-home-tab" not in html
        assert 'class="pl-quicklinks"' in html
        # Nothing the Admin tab reads runs for a member.
        assert not any("django_tasks_database" in query["sql"] for query in queries.captured_queries)

    def it_gives_an_admin_viewing_as_a_member_no_admin_tab(client: Client, admin: Member):
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        for query in ("", "?tab=admin"):
            html = _home(client, query)
            assert "data-admin-home" not in html and "data-home-tab" not in html

    def it_opens_my_home_for_a_tour(client: Client, admin: Member):
        # The member tour's steps are My Home's blocks (core/tours.py's entry URL, Show Me Around).
        html = _home(client, "?tour=member-welcome")
        assert "data-admin-home" not in html and 'aria-current="page" data-home-tab="mine"' in html

    def it_leaves_show_me_around_off_the_admin_tab(client: Client, admin: Member):
        assert "?tour=member-welcome" not in _between(_home(client), "data-home-utility", "data-home-tabs")
        assert 'href="?tour=member-welcome"' in _home(client, "?tab=mine")

    def it_falls_back_to_the_default_tab_for_an_unknown_one(client: Client, admin: Member):
        assert "data-admin-home" in _home(client, "?tab=nonsense")

    def it_shows_an_unlinked_admin_the_admin_tab(client: Client):
        user = User.objects.create_superuser(username="root", email="root@example.com", password="pass")
        Member.objects.filter(user=user).delete()
        client.login(username="root", password="pass")
        html = _home(client)
        assert "data-admin-home" in html
        assert "Welcome to Past Lives Member Portal" in _home(client, "?tab=mine")


def describe_the_period():
    def it_defaults_to_the_last_7_days(client: Client, admin: Member):
        html = _home(client)
        today = timezone.localdate()
        assert 'aria-current="true" data-admin-period-chip="7"' in html
        assert _between(html, "data-admin-period-name>", "<") == "Last 7 Days"
        rng = DateRange(today - timedelta(days=6), today)
        assert f"{dates_label(rng)} · compared with the 7 days before" in html

    @pytest.mark.parametrize(("preset", "days"), [("7", 7), ("30", 30), ("90", 90)])
    def it_counts_new_members_over_each_preset(client: Client, admin: Member, preset: str, days: int):
        inside, outside = MemberFactory(), MemberFactory()
        # A preset never reaches before launch: Last 90 Days starts there until the portal is 90 days old.
        first = min(days - 1, (timezone.localdate() - LAUNCH).days)
        _stamp(inside, "created_at", _noon(first))
        _stamp(outside, "created_at", _noon(first + 2))
        html = _home(client, f"?range={preset}")
        assert f'aria-current="true" data-admin-period-chip="{preset}"' in html
        assert _value(html, "new_members") == "1"

    def it_recomputes_every_tile_and_list_for_a_custom_range(client: Client, admin: Member):
        start = timezone.localdate() - timedelta(days=20)
        member = MemberFactory(preferred_name="Zyrtle")
        _stamp(member, "created_at", _noon(18))
        registration = RegistrationFactory()
        _stamp(registration, "registered_at", _noon(18))
        signer = _user("signer")
        _login(signer, _noon(18))
        _permission(member, GRANTED, by=admin.user, when=_noon(18))
        query = f"?tab=admin&range=custom&date_from={start}&date_to={start + timedelta(days=3)}"
        html = _home(client, query)
        assert _between(html, "data-admin-period-name>", "<") == "Custom Range"
        assert [_value(html, key) for key in ("new_members", "signed_in", "permissions", "class_signups")] == [
            "1",
            "1",
            "1",
            "1",
        ]
        assert "Zyrtle" in _between(html, "data-admin-new-members", "</table>")
        assert "</span>Tour Guide to" in _between(html, "data-admin-permission-lines", "</ul>")
        # The same days, a week later, hold none of it.
        later = f"?tab=admin&range=custom&date_from={start + timedelta(days=7)}&date_to={start + timedelta(days=10)}"
        assert _value(_home(client, later), "new_members") == "0"

    def it_shows_no_change_when_the_days_before_reach_before_launch(client: Client, admin: Member):
        html = _home(client, f"?range=custom&date_from={LAUNCH}&date_to={LAUNCH + timedelta(days=6)}")
        assert "compared with" not in _between(html, "data-admin-period-dates>", "</span>")
        for key in ("new_members", "signed_in", "permissions", "class_signups"):
            assert "Nothing before launch to compare" in _tile(html, key)

    def it_falls_back_to_7_days_when_to_is_before_from(client: Client, admin: Member):
        today = timezone.localdate()
        html = _home(client, f"?range=custom&date_from={today}&date_to={today - timedelta(days=3)}")
        assert _between(html, "data-admin-period-name>", "<") == "Last 7 Days"
        assert "To is before From. Pick a later day." in html

    def it_clamps_a_custom_day_to_launch_and_today():
        today = date(2026, 11, 28)
        form = AdminHomeForm(
            _query({"range": "custom", "date_from": "2026-01-01", "date_to": "2027-01-01"}), today=today
        )
        assert form.is_valid()
        selection = form.selection()
        assert (selection.rng.start, selection.rng.end, selection.name) == (LAUNCH, today, "Custom Range")

    def it_reads_a_bare_custom_range_as_launch_to_today():
        today = date(2026, 11, 28)
        form = AdminHomeForm(_query({"range": "custom"}), today=today)
        form.is_valid()
        assert (form.selection().rng.start, form.selection().rng.end) == (LAUNCH, today)

    def it_takes_dates_without_a_range_as_custom():
        today = date(2026, 11, 28)
        form = AdminHomeForm(_query({"date_from": "2026-11-01"}), today=today)
        form.is_valid()
        assert form.selection().preset == "custom"
        assert form.selection().period_query == {
            "tab": "admin",
            "range": "custom",
            "date_from": "2026-11-01",
            "date_to": "2026-11-28",
        }

    def it_words_the_days_and_what_they_compare_with():
        assert dates_label(DateRange(date(2026, 11, 22), date(2026, 11, 28))) == "Nov 22 to Nov 28, 2026"
        assert dates_label(DateRange(date(2026, 12, 30), date(2027, 1, 2))) == "Dec 30, 2026 to Jan 2, 2027"
        assert dates_label(DateRange(date(2026, 11, 28), date(2026, 11, 28))) == "Nov 28, 2026"
        assert versus_label(DateRange(date(2026, 11, 28), date(2026, 11, 28))) == "the day before"
        assert versus_label(DateRange(date(2026, 11, 22), date(2026, 11, 28))) == "the 7 days before"

    def it_greets_by_the_hour_in_portland():
        def at(hour: int) -> datetime:
            return timezone.make_aware(datetime(2026, 11, 28, hour, 30))

        assert greeting("Felix", at(8)) == "Good morning, Felix"
        assert greeting("Felix", at(13)) == "Good afternoon, Felix"
        assert greeting("Felix", at(20)) == "Good evening, Felix"
        assert greeting("", at(8)) == "Good morning"


def _query(values: dict[str, str]) -> Any:
    from django.http import QueryDict

    query = QueryDict(mutable=True)
    query.update(values)
    return query


def describe_the_tiles():
    def it_counts_a_member_who_signed_in_twice_once(client: Client, admin: Member):
        twice, once = _user("twice"), _user("once")
        _login(twice, _noon(1))
        _login(twice, _noon(2))
        _login(once, _noon(3))
        _login(once, _noon(30))  # outside the 7 days
        assert _value(_home(client), "signed_in") == "2"

    def it_compares_each_tile_with_the_7_days_before(client: Client, admin: Member):
        for days_ago in (1, 2, 3):
            _stamp(MemberFactory(), "created_at", _noon(days_ago))
        _stamp(MemberFactory(), "created_at", _noon(9))
        for days_ago in (1, 9, 10):
            _stamp(RegistrationFactory(), "registered_at", _noon(days_ago))
        _login(_user("now"), _noon(1))
        early = _user("before")
        _login(early, _noon(8))
        target = MemberFactory()
        _permission(target, GRANTED, by=admin.user, when=_noon(1))
        _permission(target, REMOVED, by=admin.user, when=_noon(2))
        _permission(target, GRANTED, by=admin.user, when=_noon(8))
        # Only the members stamped above joined lately; the rest came with the rows' factories.
        Member.objects.filter(created_at__gte=_noon(0) - timedelta(hours=12)).update(created_at=LONG_AGO)
        html = _home(client)
        assert "<strong>▲ 2</strong> vs the 7 days before" in _tile(html, "new_members")
        assert "Same as the 7 days before" in _tile(html, "signed_in")
        assert "<strong>▲ 1</strong> vs the 7 days before" in _tile(html, "permissions")
        assert "1 granted, 1 removed" in _tile(html, "permissions")
        assert "<strong>▼ 1</strong> vs the 7 days before" in _tile(html, "class_signups")

    def it_says_so_when_the_days_before_held_nothing(client: Client, admin: Member):
        _stamp(MemberFactory(), "created_at", _noon(1))
        assert "Nothing in the 7 days before to compare" in _tile(_home(client), "new_members")

    def it_colours_no_direction_good_or_bad(client: Client, admin: Member):
        assert "pl-report-tiles--up-good" not in _home(client)


def describe_the_permission_changes_card():
    @pytest.fixture
    def changes(admin: Member) -> Member:
        mel = MemberFactory(preferred_name="Mel", full_legal_name="Mel Mason")
        guild = GuildFactory(name="Ceramics")
        _permission(mel, GRANTED, by=admin.user, when=_noon(3), grant="billing_approver")
        _permission(mel, REMOVED, by=admin.user, when=_noon(2), grant=GUILD_LEAD, guild=guild)
        _permission(mel, GRANTED, by=mel.user, when=_noon(1), self_serve=True)
        return mel

    def it_lists_the_rows_newest_first_with_who_did_it(client: Client, changes: Member):
        lines = _between(_home(client), "data-admin-permission-lines", "</ul>")
        assert lines.index("made themselves a Tour Guide") < lines.index("as lead of Ceramics")
        assert lines.index("as lead of Ceramics") < lines.index("Billing Administrator to")
        assert "by Felix" in lines
        # The tag says Granted or Removed; the line never says it twice (Felix, #1360).
        assert "Granted</span>Granted" not in lines and "Removed</span>Removed" not in lines
        assert "Removed</span>Removed Mel" not in lines and "</span>Mel Mason as lead of Ceramics" in lines
        # Their own choice names nobody else.
        own = _between(lines, 'data-permission-change="granted">', "</li>")
        assert "made themselves" in own and "by " not in own

    @pytest.mark.parametrize(
        ("chip", "shown", "hidden"), [("granted", "granted", "removed"), ("removed", "removed", "granted")]
    )
    def it_filters_by_the_chip(client: Client, changes: Member, chip: str, shown: str, hidden: str):
        html = _home(client, f"?tab=admin&range=7&perm={chip}")
        assert f'aria-current="true" data-admin-permission-chip="{chip}"' in html
        lines = _between(html, "data-admin-permission-lines", "</ul>")
        assert f'data-permission-change="{shown}"' in lines and f'data-permission-change="{hidden}"' not in lines

    def it_keeps_the_period_on_the_chips(client: Client, changes: Member):
        html = _home(client, "?range=30")
        assert 'href="/home/?tab=admin&amp;range=30&amp;perm=removed#admin-permissions"' in html

    def it_says_when_nothing_changed(client: Client, admin: Member):
        assert "No permission changed in these days." in _home(client)
        assert "No permission was removed in these days." in _home(client, "?perm=removed")
        assert "No permission was granted in these days." in _home(client, "?perm=granted")

    def it_shows_the_newest_ten_and_says_how_many_there_are(client: Client, admin: Member):
        target = MemberFactory()
        for hour in range(12):
            _permission(target, GRANTED, by=admin.user, when=_noon(1) - timedelta(hours=hour))
        html = _home(client)
        assert _between(html, "data-admin-permission-lines", "</ul>").count("<li") == 10
        assert "Showing the newest 10 of 12." in html

    @pytest.mark.parametrize(
        ("headline", "change", "trimmed"),
        [
            ("Granted Tour Guide to Robin", "granted", "Tour Guide to Robin"),
            ("Removed Admin from Taylor", "removed", "Admin from Taylor"),
            ("Made Jay lead of Ceramics", "granted", "Made Jay lead of Ceramics"),
            ("Added Sam to Jewelry staff as Treasurer", "granted", "Added Sam to Jewelry staff as Treasurer"),
            ("Mel made themselves a Tour Guide", "granted", "Mel made themselves a Tour Guide"),
            ("Granted Tour Guide to Robin", "", "Granted Tour Guide to Robin"),
        ],
    )
    def it_drops_only_the_verb_the_tag_says(headline: str, change: str, trimmed: str):
        assert trim_verb(headline, change) == trimmed

    def it_links_the_activity_feed_filtered_to_permissions(client: Client, admin: Member):
        assert f'href="{reverse("manage_activity")}?category=permissions"' in _home(client)


def describe_system_health():
    def it_reads_ok_on_every_row_when_nothing_is_wrong(client: Client, admin: Member, settings: Any):
        _every_job_ran()
        _syncs_on(settings)
        html = _home(client)
        for key in ("tasks", "emails", "jobs", "google", "discord", "airtable"):
            assert _health(html, key)[0] == "ok", key
        assert _health(html, "tasks")[1] == "OK · 0 waiting"
        assert _health(html, "jobs")[1] == "OK · all ran on time"
        assert _health(html, "google")[1] == "OK · on, nothing waiting"
        assert _health(html, "airtable")[1].startswith("OK · ran ")

    def it_counts_failed_and_waiting_tasks(client: Client, admin: Member):
        from django_tasks_db.models import DBTaskResult

        def task(status: str, finished: datetime | None = None) -> None:
            DBTaskResult.objects.create(
                task_path="core.tasks.anything",
                args_kwargs={"args": [], "kwargs": {}},
                backend_name="default",
                status=status,
                finished_at=finished,
            )

        task("FAILED", timezone.now() - timedelta(hours=2))
        task("FAILED", timezone.now() - timedelta(hours=30))  # before the last 24 hours
        task("READY")
        task("READY")
        assert _health(_home(client), "tasks") == ("problem", "1 failed in 24 hours · 2 waiting")

    def it_turns_red_on_check_task_queues_rule(client: Client, admin: Member):
        from django_tasks_db.models import DBTaskResult

        hours_ago = timezone.now() - timedelta(hours=2)
        late = DBTaskResult.objects.create(
            task_path="core.tasks.anything",
            args_kwargs={"args": [], "kwargs": {}},
            backend_name="default",
            status="READY",
        )
        DBTaskResult.objects.filter(pk=late.pk).update(enqueued_at=hours_ago)
        DBTaskResult.objects.create(
            task_path="core.tasks.other",
            args_kwargs={"args": [], "kwargs": {}},
            backend_name="default",
            status="RUNNING",
            started_at=hours_ago,
        )
        assert _health(_home(client), "tasks") == (
            "problem",
            "1 due over an hour ago · 1 running over an hour · 1 waiting",
        )

    def it_counts_failed_sends_in_the_last_24_hours(client: Client, admin: Member):
        def email(status: str, hours_ago: int) -> None:
            log = TransactionalEmailLog.objects.create(
                to_email="x@example.com", subject="Hi", trigger_kind="test", status=status
            )
            _stamp(log, "created_at", timezone.now() - timedelta(hours=hours_ago))

        email(TransactionalEmailLog.Status.FAILED, 1)
        email(TransactionalEmailLog.Status.FAILED, 30)
        email(TransactionalEmailLog.Status.SENT, 1)
        html = _home(client)
        assert _health(html, "emails") == ("problem", "1 failed send in 24 hours")
        assert f'href="{reverse("manage_activity")}?tab=emails&amp;status=failed"' in html

    def it_names_the_late_jobs(client: Client, admin: Member):
        _every_job_ran()
        ScheduledTaskRun.objects.filter(task_key="rollup_page_views").update(status=ScheduledTaskRun.Status.FAILED)
        html = _home(client)
        assert _health(html, "jobs") == ("problem", "1 late: Usage rollup")
        assert f'href="{reverse("hub_admin_automations")}" class="pl-admin-home__health-name">Scheduled jobs' in html

    def it_leaves_out_a_job_that_is_turned_off(client: Client, admin: Member):
        _every_job_ran()
        ScheduledTaskRun.objects.filter(task_key="rollup_page_views").delete()
        ScheduledJobState.objects.set_enabled("rollup_page_views", False)
        assert _health(_home(client), "jobs")[0] == "ok"

    def it_shortens_a_long_list_of_late_jobs(client: Client, admin: Member):
        text = _health(_home(client), "jobs")[1]
        enabled = [job for job in SCHEDULED_JOBS if job.default_enabled]
        assert text.startswith(f"{len(enabled)} late: ") and text.endswith(f" and {len(enabled) - 3} more")

    def it_shows_a_switched_off_sync_as_off(client: Client, admin: Member):
        html = _home(client)
        assert _health(html, "google") == ("off", "Off")
        assert _health(html, "discord") == ("off", "Off")

    def it_counts_events_with_a_sync_error_and_waiting_too_long(client: Client, admin: Member, settings: Any):
        _syncs_on(settings)
        failed, waiting, other = CommunityEventFactory(), CommunityEventFactory(), CommunityEventFactory()
        old = timezone.now() - timedelta(minutes=20)
        CommunityEvent.objects.filter(pk=failed.pk).update(
            sync_state=CommunityEvent.SyncState.FAILED, sync_error="Google said no"
        )
        CommunityEvent.objects.filter(pk=waiting.pk).update(
            sync_state=CommunityEvent.SyncState.PENDING, sync_error="", updated_at=old
        )
        CommunityEvent.objects.filter(pk=other.pk).update(sync_state=CommunityEvent.SyncState.SYNCED, sync_error="")
        CommunityEvent.objects.update(discord_sync_state=CommunityEvent.SyncState.SYNCED, discord_sync_error="")
        CommunityEvent.objects.filter(pk=other.pk).update(discord_sync_state=CommunityEvent.SyncState.FAILED)
        html = _home(client)
        assert _health(html, "google") == ("problem", "1 event with a sync error · 1 event waiting over 15 minutes")
        assert _health(html, "discord") == ("problem", "1 event with a sync error")

    def it_keeps_a_push_in_flight_green(client: Client, admin: Member, settings: Any):
        _syncs_on(settings)
        CommunityEvent.objects.update(sync_state=CommunityEvent.SyncState.SYNCED)
        for minutes in (2, 20):
            event = CommunityEventFactory()
            CommunityEvent.objects.filter(pk=event.pk).update(
                discord_sync_state=CommunityEvent.SyncState.PENDING,
                discord_sync_error="",
                updated_at=timezone.now() - timedelta(minutes=minutes),
            )
        html = _home(client)
        assert _health(html, "discord") == ("problem", "1 event waiting over 15 minutes")
        CommunityEvent.objects.filter(updated_at__lt=timezone.now() - timedelta(minutes=10)).delete()
        assert _health(_home(client), "discord") == ("ok", "OK · on, 1 pushing now")

    def it_reads_google_off_without_the_servers_switch(client: Client, admin: Member, settings: Any):
        _syncs_on(settings)
        settings.GOOGLE_CALENDAR_SYNC_ENABLED = False
        assert _health(_home(client), "google") == ("off", "Off")

    @pytest.mark.parametrize(
        ("status", "hours_ago", "starts"),
        [
            (ScheduledTaskRun.Status.FAILED, 2, "Last run failed, "),
            (ScheduledTaskRun.Status.RUNNING, 3, "Stuck running since "),
            (ScheduledTaskRun.Status.OK, 60, "Late: last ran "),
        ],
    )
    def it_flags_the_airtable_pull(client: Client, admin: Member, status: str, hours_ago: int, starts: str):
        started = timezone.now() - timedelta(hours=hours_ago)
        ScheduledTaskRun.objects.create(
            task_key="airtable_pull",
            trigger="scheduled",
            status=status,
            started_at=started,
            finished_at=None if status == ScheduledTaskRun.Status.RUNNING else started,
        )
        state, text = _health(_home(client), "airtable")
        assert state == "problem" and text.startswith(starts)

    def it_flags_an_airtable_pull_that_never_ran(client: Client, admin: Member):
        assert _health(_home(client), "airtable") == ("problem", "Never ran")

    def it_reads_a_paused_airtable_pull_as_paused(client: Client, admin: Member):
        ScheduledJobState.objects.set_enabled("airtable_pull", False)
        assert _health(_home(client), "airtable") == ("off", "Paused")


def describe_is_late():
    @pytest.fixture
    def now() -> datetime:
        return timezone.now()

    def _run(status: str, *, started: datetime, finished: datetime | None) -> ScheduledTaskRun:
        return ScheduledTaskRun(task_key="x", status=status, started_at=started, finished_at=finished)

    def it_is_late_with_no_run(now: datetime):
        assert is_late(None, "daily", now)

    def it_is_on_time_while_a_fresh_run_is_running(now: datetime):
        assert not is_late(_run("running", started=now - timedelta(minutes=5), finished=None), "always", now)

    @pytest.mark.parametrize(
        ("cadence", "age", "late"),
        [
            ("always", timedelta(minutes=29), False),
            ("always", timedelta(minutes=31), True),
            ("daily", timedelta(hours=47), False),
            ("daily", timedelta(hours=49), True),
            ("weekly", timedelta(days=13), False),
            ("weekly", timedelta(days=15), True),
            ("hourly", timedelta(minutes=119), False),
            ("hourly", timedelta(minutes=121), True),
            ("monthly", timedelta(days=61), False),
            ("monthly", timedelta(days=63), True),
        ],
    )
    def it_allows_twice_the_cadence(now: datetime, cadence: str, age: timedelta, late: bool):
        run = _run("ok", started=now - age - timedelta(minutes=1), finished=now - age)
        assert is_late(run, cadence, now) is late

    def it_knows_every_cadence_a_job_can_run_at(now: datetime):
        # An admin may pick any of these (#1427); a missing one would raise on the Admin tab.
        from core.scheduled_jobs import Cadence

        run = _run("ok", started=now, finished=now)
        assert [is_late(run, cadence, now) for cadence in Cadence.values] == [False] * len(Cadence.values)


def describe_the_new_members_card():
    def it_lists_who_joined_and_whether_they_signed_in(client: Client, admin: Member):
        signed = _user("signed", preferred_name="Quillon")
        _stamp(signed.member, "created_at", _noon(2))
        User.objects.filter(pk=signed.pk).update(last_login=timezone.now())
        waiting = MemberFactory(preferred_name="Brasko")
        _stamp(waiting, "created_at", _noon(1))
        old = MemberFactory(preferred_name="Oldfield")
        _stamp(old, "created_at", _noon(20))
        html = _home(client)
        table = _between(html, "data-admin-new-members", "</table>")
        assert table.index("Brasko") < table.index("Quillon") and "Oldfield" not in table
        assert _between(table, 'data-new-member-signed-in="yes">', "</tr>").count("Quillon") == 1
        assert "Not yet" in _between(table, 'data-new-member-signed-in="no">', "</tr>")
        assert "2 joined in these days, newest first." in html
        assert f'href="{reverse("manage_activity")}?tab=newmembers"' in html

    def it_shows_the_newest_eight(client: Client, admin: Member):
        for days_ago in range(10):
            _stamp(MemberFactory(), "created_at", _noon(days_ago % 6))
        html = _home(client)
        assert _between(html, "data-admin-new-members", "</table>").count("<tr data-new-member") == 8
        assert "10 joined in these days" in html


def describe_the_latest_activity_card():
    def it_lists_the_newest_lines_without_sign_ins(client: Client, admin: Member):
        _login(admin.user, _noon(1))
        member = MemberFactory()
        _stamp(
            SiteActivity.log(SiteActivity.Kind.PROFILE_UPDATED, actor=admin.user, target=member), "created_at", _noon(1)
        )
        _stamp(SiteActivity.log(SiteActivity.Kind.GUILD_JOINED, actor=admin.user), "created_at", _noon(2))
        feed = _between(_home(client), "data-admin-activity", "</ul>")
        assert feed.index("Updated profile") < feed.index("Joined a guild")
        assert "Logged in" not in feed and "· Felix" in feed

    def it_says_when_nothing_happened(client: Client, admin: Member):
        assert "Nothing happened in these days." in _home(client)

    def it_links_the_activity_feed_growth_and_usage(client: Client, admin: Member):
        html = _home(client)
        for name in ("manage_activity", "hub_admin_growth", "hub_admin_usage"):
            assert f'href="{reverse(name)}"' in html


def describe_the_csv():
    def _rows(response: Any) -> list[list[str]]:
        return list(csv.reader(io.StringIO(response.content.decode())))

    def it_downloads_the_tiles_and_every_list_for_the_period(client: Client, admin: Member):
        mel = MemberFactory(preferred_name="Mellow", full_legal_name="Mel Mason")
        _stamp(mel, "created_at", _noon(2))
        for hour in range(12):
            _permission(mel, GRANTED, by=admin.user, when=_noon(1) - timedelta(hours=hour))
        _stamp(SiteActivity.log(SiteActivity.Kind.GUILD_JOINED, actor=admin.user), "created_at", _noon(1))
        response = client.get(f"{CSV_URL}?tab=admin&range=30")
        assert response.status_code == 200
        today = timezone.localdate()
        assert response["Content-Disposition"] == (
            f'attachment; filename="admin-home-{today - timedelta(days=29)}-to-{today}.csv"'
        )
        assert "no-store" in response["Cache-Control"]
        rows = _rows(response)
        assert rows[0] == ["Section", "When", "Name", "Value", "Detail"]
        assert rows[1][:3] == ["Period", "", "Last 30 Days"]
        tiles = {row[2]: row for row in rows if row[0] == "Tiles"}
        assert list(tiles) == ["New Members", "Members Signed In", "Permission Changes", "Class Signups"]
        assert tiles["Permission Changes"][3] == "12"
        assert tiles["Permission Changes"][4].endswith("; 12 granted, 0 removed")
        sections = [row[0] for row in rows]
        assert sections.count("Permission Changes") == 12  # every row, not the card's ten
        assert all(not row[2].startswith("Granted ") for row in rows if row[0] == "Permission Changes")
        assert sections.count("System Health") == 6
        (new_member,) = [row for row in rows if row[0] == "New Members" and row[2] == "Mellow (Mel Mason)"]
        assert new_member[3] == "Not yet"
        assert any(row[0] == "Latest Activity" and row[2] == "Joined a guild" for row in rows)

    def it_opens_a_formula_in_a_name_as_text(client: Client, admin: Member):
        sneaky = MemberFactory(preferred_name="", full_legal_name='=HYPERLINK("http://evil.example","x")')
        _stamp(sneaky, "created_at", _noon(1))
        _permission(sneaky, GRANTED, by=admin.user, when=_noon(1))
        rows = _rows(client.get(CSV_URL))
        names = [row[2] for row in rows if row[0] in ("New Members", "Permission Changes")]
        assert '\'=HYPERLINK("http://evil.example","x")' in names
        assert not any(cell.startswith(("=", "+", "-", "@")) for row in rows for cell in row)

    def it_links_the_csv_for_the_period_on_the_page(client: Client, admin: Member):
        html = _home(client, "?range=90")
        assert (
            f'href="{CSV_URL}?tab=admin&amp;range=90" class="pl-btn pl-btn--secondary" hx-boost="false" data-pl-download'
            in html
        )

    def it_says_why_a_tile_has_no_change_in_the_csv(client: Client, admin: Member):
        response = client.get(f"{CSV_URL}?range=custom&date_from={LAUNCH}&date_to={LAUNCH}")
        tiles = [row for row in _rows(response) if row[0] == "Tiles"]
        assert all(row[4].startswith("Nothing before launch to compare") for row in tiles)

    def it_refuses_a_member(client: Client, plain: Member):
        assert client.get(CSV_URL).status_code == 403

    def it_refuses_an_admin_viewing_as_a_member(client: Client, admin: Member):
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        assert client.get(CSV_URL).status_code == 403

    def it_sends_a_signed_out_visitor_to_sign_in(client: Client):
        response = client.get(CSV_URL)
        assert response.status_code == 302 and "/accounts/login/" in response["Location"]


def describe_query_count():
    def _seed(admin: Member, n: int) -> None:
        guild = GuildFactory()
        for i in range(n):
            # Each round a minute apart, so the newest lines always hold every kind seeded.
            when = _noon(1) - timedelta(minutes=10 * n + i)
            member = MemberFactory()
            _stamp(member, "created_at", when)
            user = _user(f"counted{n}x{i}")
            _login(user, when)
            _permission(member, GRANTED, by=admin.user, when=when, grant=GUILD_LEAD, guild=guild, replaced=member)
            _stamp(RegistrationFactory(), "registered_at", when)
            _stamp(SiteActivity.log(SiteActivity.Kind.PROFILE_UPDATED, actor=user, target=member), "created_at", when)

    def _count(client: Client) -> int:
        # The render before warms the caches a new kind of row fills once (ContentType's, the admin's tab row),
        # so only what every render costs is counted; an N+1 repeats on every render.
        _home(client)
        with CaptureQueriesContext(connection) as queries:
            _home(client)
        return len(queries.captured_queries)

    def it_does_not_grow_with_the_rows(client: Client, admin: Member):
        _every_job_ran()
        _seed(admin, 2)
        few = _count(client)
        _seed(admin, 6)
        assert _count(client) == few
