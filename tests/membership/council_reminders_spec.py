"""Council Meeting reminders (#1737): the schedule, when each one is due, what it says, and the once-per-meeting send."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from io import StringIO
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from core.events.channels import EmailAdapter
from core.integrations import discord_channel
from core.models import CalendarFeed
from hub.officer_home import NextCouncilMeeting, council_meetings_on, next_council_meeting
from membership import council_reminders
from membership.council_reminders import (
    LEADERSHIP_GENERAL_CHANNEL_ID,
    LEADERSHIP_ROLE_ID,
    CouncilReminderNotDeliveredError,
    discord_nonce,
    discord_text,
    email_context,
    email_subject,
    schedule_rows,
    send_due,
)
from membership.models import CalendarEvent, CouncilReminder, CouncilReminderSend
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

DISCORD = CouncilReminder.Channel.DISCORD
EMAIL = CouncilReminder.Channel.EMAIL


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


def _day(days_ahead: int = 10) -> date:
    return timezone.localdate() + timedelta(days=days_ahead)


def _entry(start: datetime, **fields: Any) -> CalendarEvent:
    """A General Calendar Council Meeting as the Google sync writes one, an hour and a half long."""
    feed, _ = CalendarFeed.objects.get_or_create(
        name="General Calendar", defaults={"ical_url": "https://example.test/general.ics"}
    )
    row: dict[str, Any] = {
        "source": CalendarEvent.Source.GENERAL,
        "feed": feed,
        "uid": f"{uuid4().hex}@google.com",
        "title": "Guild Council Meeting",
        "location": "Common Area",
        "start_dt": start,
        "end_dt": start + timedelta(hours=1, minutes=30),
        "fetched_at": timezone.now(),
    }
    return CalendarEvent.objects.create(**{**row, **fields})


def _meeting(start: datetime, *, end: datetime | None = None, location: str = "Common Area") -> NextCouncilMeeting:
    return NextCouncilMeeting(
        start=start,
        when="Thursday, January 21 · 6:30 to 8:00 pm",
        google_event_url="https://calendar.google.com/calendar/render",
        ics_url="/calendar/entries/7/event.ics",
        title="Guild Council Meeting",
        end=end,
        location=location,
    )


THURSDAY = _at(date(2027, 1, 21), 18, 30)
THURSDAY_END = _at(date(2027, 1, 21), 20, 0)


def _reminder(channel: str = DISCORD, days: int = 3, at: time = time(10, 0)) -> CouncilReminder:
    reminder = CouncilReminder.objects.create(channel=channel, days_before=days, send_time=at)
    # Saved long before every meeting a spec names, fixed or relative to today, so none is "saved after its time".
    CouncilReminder.objects.filter(pk=reminder.pk).update(updated_at=_at(date(2020, 1, 1), 0, 0))
    reminder.refresh_from_db()
    return reminder


@pytest.fixture
def no_defaults() -> None:
    CouncilReminder.objects.all().delete()


@pytest.fixture
def posts(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every Discord post the bot would make, recorded instead of sent."""
    sent: list[dict[str, Any]] = []

    def fake_post(channel_id: str, embeds: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        sent.append({"channel_id": channel_id, "embeds": embeds, **kwargs})
        return {"id": "1"}

    monkeypatch.setattr(discord_channel, "post_channel_message", fake_post)
    return sent


def _lead(username: str) -> User:
    """A signed in guild lead, the email reminder's audience."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    GuildFactory(name=f"{username} guild", guild_lead=user.member)
    return user


def describe_the_shipped_schedule():
    def it_seeds_email_and_discord_three_days_before_and_discord_at_noon_the_day_of():
        rows = [(r.channel, r.days_before, r.send_time) for r in CouncilReminder.objects.all()]
        assert rows == [(EMAIL, 3, time(10, 0)), (DISCORD, 3, time(10, 0)), (DISCORD, 0, time(12, 0))]

    def it_counts_the_defaults_as_saved_no_earlier_than_the_day_after_the_first_deploys_meeting():
        # The December 17 2026 day of post went out by hand; the first deploy must never send it again.
        floor = _at(date(2026, 12, 18), 0)
        noon = CouncilReminder.objects.get(days_before=0)
        assert noon.updated_at >= floor
        assert not noon.is_due(date(2026, 12, 17), _at(date(2026, 12, 17), 12))


def describe_CouncilReminder():
    def it_reads_its_schedule_in_words(no_defaults: None):
        assert _reminder(days=3).when_label == "3 days before at 10:00 am"
        assert _reminder(days=1, at=time(9, 0)).when_label == "1 day before at 9:00 am"
        assert _reminder(days=0, at=time(12, 0)).when_label == "The day of at 12:00 pm"
        assert str(_reminder(EMAIL, days=5)) == "Email: 5 days before at 10:00 am"

    def it_fires_in_local_clock_time_across_a_daylight_saving_change(no_defaults: None):
        # Daylight saving starts March 14 2027; a week before a March 18 meeting is still standard time.
        reminder = _reminder(days=7)
        assert timezone.localtime(reminder.fire_at(date(2027, 3, 18))) == _at(date(2027, 3, 11), 10)
        assert timezone.localtime(reminder.fire_at(date(2027, 3, 18))).hour == 10

    def describe_is_due():
        def it_is_due_from_the_tick_at_its_time_for_six_hours(no_defaults: None):
            reminder = _reminder(days=3)
            meeting_day = date(2027, 1, 21)
            assert not reminder.is_due(meeting_day, _at(date(2027, 1, 18), 9, 45))
            assert reminder.is_due(meeting_day, _at(date(2027, 1, 18), 10))
            assert reminder.is_due(meeting_day, _at(date(2027, 1, 18), 15, 45))
            assert not reminder.is_due(meeting_day, _at(date(2027, 1, 18), 16))

        def it_goes_on_the_quarter_hour_tick_before_an_odd_time(no_defaults: None):
            reminder = _reminder(days=0, at=time(10, 7))
            assert reminder.is_due(date(2027, 1, 21), _at(date(2027, 1, 21), 10))
            assert not reminder.is_due(date(2027, 1, 21), _at(date(2027, 1, 21), 9, 45))

        def it_waits_for_the_next_meeting_when_saved_after_its_time(no_defaults: None):
            reminder = CouncilReminder.objects.create(channel=DISCORD, days_before=0, send_time=time(0, 0))
            assert not reminder.is_due(timezone.localdate(), timezone.now())

    def it_claims_a_meeting_once(no_defaults: None):
        reminder = _reminder()
        assert reminder.claim(date(2027, 1, 21)) is not None
        assert reminder.claim(date(2027, 1, 21)) is None
        assert reminder.claim(date(2027, 2, 18)) is not None
        assert str(CouncilReminderSend.objects.first()) == "Discord: 3 days before at 10:00 am for 2027-01-21"


def describe_discord_text():
    def it_says_the_mondays_reminder_with_the_calendar_link(settings: Any):
        settings.MEMBER_BASE_URL = "https://pastlives.space"
        text = discord_text(CouncilReminder(days_before=3), _meeting(THURSDAY, end=THURSDAY_END))
        assert text == (
            f"<@&{LEADERSHIP_ROLE_ID}> Reminder: the **Guild Council Meeting** is this "
            "**Thursday, January 21 · 6:30 to 8:00 pm** in the Common Area.\n"
            "Add it to your calendar: https://pastlives.space/calendar/entries/7/event.ics"
        )

    def it_says_tonight_on_the_day_of_an_evening_meeting():
        text = discord_text(CouncilReminder(days_before=0), _meeting(THURSDAY, end=THURSDAY_END))
        assert text == (
            f"<@&{LEADERSHIP_ROLE_ID}> The **Guild Council Meeting** is **tonight, 6:30 to 8:00 pm** "
            "in the Common Area. See you there."
        )

    def it_says_today_for_a_daytime_meeting_and_for_an_all_day_entry():
        morning = _at(date(2027, 1, 21), 9)
        day = discord_text(CouncilReminder(days_before=0), _meeting(morning, end=morning + timedelta(hours=1)))
        assert "is **today, 9:00 to 10:00 am**" in day
        assert "is **today** in the Common Area." in discord_text(CouncilReminder(days_before=0), _meeting(morning))

    def it_says_tomorrow_and_on_by_how_far_ahead_and_leaves_out_a_blank_place():
        tomorrow = discord_text(CouncilReminder(days_before=1), _meeting(THURSDAY, end=THURSDAY_END, location=""))
        assert "is tomorrow, **Thursday, January 21 · 6:30 to 8:00 pm**.\n" in tomorrow
        week = discord_text(CouncilReminder(days_before=7), _meeting(THURSDAY, location="The Loft"))
        assert "is on **Thursday, January 21 · 6:30 to 8:00 pm** in the Loft.\n" in week


def describe_the_email():
    def it_names_the_day_in_the_subject():
        meeting = _meeting(THURSDAY, end=THURSDAY_END)
        assert email_subject(CouncilReminder(days_before=3), meeting) == "Council Meeting this Thursday, January 21"
        assert (
            email_subject(CouncilReminder(days_before=1), meeting) == "Council Meeting tomorrow, Thursday, January 21"
        )
        assert email_subject(CouncilReminder(days_before=9), meeting) == "Council Meeting on Thursday, January 21"
        assert email_subject(CouncilReminder(days_before=0), meeting) == "Council Meeting tonight"

    def it_heads_the_body_and_lists_when_and_where(settings: Any):
        settings.MEMBER_BASE_URL = "https://pastlives.space"
        meeting = _meeting(THURSDAY, end=THURSDAY_END)
        assert email_context(CouncilReminder(days_before=3), meeting) == {
            "headline": "Council Meeting this Thursday",
            "meets": "this week",
            "when": "Thursday, January 21 · 6:30 to 8:00 pm",
            "where": "Common Area",
            "calendar_url": "https://pastlives.space/calendar/entries/7/event.ics",
        }
        assert email_context(CouncilReminder(days_before=0), meeting)["meets"] == "tonight"
        tomorrow = email_context(CouncilReminder(days_before=1), meeting)
        assert (tomorrow["headline"], tomorrow["meets"]) == ("Council Meeting tomorrow", "tomorrow")
        far = email_context(CouncilReminder(days_before=10), _meeting(THURSDAY, location=""))
        assert far["headline"] == "Council Meeting on Thursday, January 21"
        assert far["where"] == ""


def describe_send_due():
    def it_posts_the_discord_reminder_once_in_leadership_general_mentioning_leadership(
        no_defaults: None, posts: list[dict[str, Any]]
    ):
        day = _day()
        _entry(_at(day, 18, 30))
        _reminder(DISCORD, days=3)
        _reminder(DISCORD, days=0, at=time(12, 0))
        tick = _at(day - timedelta(days=3), 10)
        assert send_due(tick) == 1
        assert send_due(tick + timedelta(minutes=15)) == 0
        assert len(posts) == 1
        post = posts[0]
        assert post["channel_id"] == LEADERSHIP_GENERAL_CHANNEL_ID
        assert post["embeds"] == []
        assert post["allowed_mentions"] == {"parse": [], "roles": [LEADERSHIP_ROLE_ID]}
        assert post["content"].startswith(
            f"<@&{LEADERSHIP_ROLE_ID}> Reminder: the **Guild Council Meeting** is this **"
        )

    def it_emails_every_signed_in_guild_lead_once(no_defaults: None, posts: list[dict[str, Any]]):
        day = _day()
        _entry(_at(day, 18, 30))
        _lead("leadone")
        _lead("leadtwo")
        _reminder(EMAIL, days=3)
        tick = _at(day - timedelta(days=3), 10)
        assert send_due(tick) == 1
        assert send_due(tick) == 0
        assert sorted(address for message in mail.outbox for address in message.to) == [
            "leadone@example.com",
            "leadtwo@example.com",
        ]
        assert mail.outbox[0].subject.endswith(f"Council Meeting this {day:%A, %B} {day.day}")
        assert "Where: Common Area" in mail.outbox[0].body
        assert posts == []

    def it_reminds_a_portal_lead_meeting_too(no_defaults: None, posts: list[dict[str, Any]]):
        day = _day()
        CommunityEventFactory(lead_meeting=True, starts_at=_at(day, 18, 30), ends_at=_at(day, 20), location="Back Room")
        _reminder(DISCORD, days=0, at=time(12, 0))
        assert send_due(_at(day, 12)) == 1
        assert "is **tonight, 6:30 to 8:00 pm** in the Back Room. See you there." in posts[0]["content"]

    def it_sends_nothing_with_no_council_meeting_on_the_calendar(no_defaults: None, posts: list[dict[str, Any]]):
        _reminder(DISCORD, days=0, at=time(0, 0))
        assert send_due(timezone.now()) == 0
        assert posts == [] and not CouncilReminderSend.objects.exists()

    def it_reminds_a_moved_meeting_again_for_its_new_date(no_defaults: None, posts: list[dict[str, Any]]):
        day = _day()
        entry = _entry(_at(day, 18, 30))
        _reminder(DISCORD, days=3)
        assert send_due(_at(day - timedelta(days=3), 10)) == 1
        moved = day + timedelta(days=7)
        CalendarEvent.objects.filter(pk=entry.pk).update(start_dt=_at(moved, 18, 30), end_dt=_at(moved, 20))
        assert send_due(_at(moved - timedelta(days=3), 10)) == 1
        assert len(posts) == 2
        assert set(CouncilReminderSend.objects.values_list("meeting_date", flat=True)) == {day, moved}

    def it_gives_back_the_claim_when_discord_refuses_so_the_next_tick_retries(
        no_defaults: None, monkeypatch: pytest.MonkeyPatch
    ):
        day = _day()
        _entry(_at(day, 18, 30))
        failing = _reminder(DISCORD, days=3)
        _reminder(DISCORD, days=3, at=time(10, 5))
        calls: list[str] = []

        def refuse_first(channel_id: str, embeds: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs["content"])
            if len(calls) == 1:
                raise discord_channel.DiscordChannelError("403", status_code=403)
            return {"id": "1"}

        monkeypatch.setattr(discord_channel, "post_channel_message", refuse_first)
        tick = _at(day - timedelta(days=3), 10)
        with pytest.raises(discord_channel.DiscordChannelError):
            send_due(tick)
        assert not CouncilReminderSend.objects.filter(reminder=failing).exists()
        assert send_due(tick + timedelta(minutes=15)) == 1
        assert CouncilReminderSend.objects.filter(reminder=failing, meeting_date=day).exists()
        assert len(calls) == 3


def describe_every_meeting_in_reach():
    def it_sends_a_long_lead_reminder_for_a_later_meeting_while_an_earlier_one_is_next(
        no_defaults: None, posts: list[dict[str, Any]]
    ):
        # A 30 day reminder for the later meeting falls due while the earlier one is still the next meeting.
        soon, later = _day(3), _day(31)
        _entry(_at(soon, 18, 30))
        _entry(_at(later, 18, 30))
        _reminder(DISCORD, days=30)
        tick = _at(later - timedelta(days=30), 10)
        assert next_council_meeting() is not None and timezone.localdate(next_council_meeting().start) == soon
        assert send_due(tick) == 1
        assert list(CouncilReminderSend.objects.values_list("meeting_date", flat=True)) == [later]

    def it_sends_a_day_of_reminder_set_after_the_meeting_has_ended(no_defaults: None, posts: list[dict[str, Any]]):
        day = timezone.localdate() - timedelta(days=1)
        CommunityEventFactory(lead_meeting=True, starts_at=_at(day, 9), ends_at=_at(day, 10))
        _reminder(DISCORD, days=0, at=time(21, 0))
        assert send_due(_at(day, 21)) == 1
        assert CouncilReminderSend.objects.filter(meeting_date=day).exists()

    def it_counts_the_google_echo_of_a_pushed_portal_meeting_once():
        day = _day(5)
        event = CommunityEventFactory(
            lead_meeting=True, pushed=True, starts_at=_at(day, 18, 30), ends_at=_at(day, 20), title="Council Meeting"
        )
        _entry(_at(day, 18, 29), title=event.title, uid=event.google_ical_uid)
        meetings = council_meetings_on(day, day)
        assert len(meetings) == 1
        assert meetings[0].ics_url.startswith(f"/events/{event.pk}/")

    def it_leaves_out_meetings_outside_the_days_asked_for():
        _entry(_at(_day(5), 18, 30))
        assert council_meetings_on(_day(6), _day(9)) == []


def describe_an_all_day_entry():
    def it_is_reminded_on_the_day_it_names_when_stored_at_utc_midnight(no_defaults: None, posts: list[dict[str, Any]]):
        day = _day(5)
        midnight = datetime.combine(day, time.min, tzinfo=UTC)
        _entry(midnight, all_day=True, end_dt=midnight + timedelta(days=1))
        _reminder(DISCORD, days=0, at=time(12, 0))
        assert send_due(_at(day, 12)) == 1
        assert list(CouncilReminderSend.objects.values_list("meeting_date", flat=True)) == [day]
        assert "is **today** in the Common Area." in posts[0]["content"]


def _failing_for(monkeypatch: pytest.MonkeyPatch, failing: set[str]) -> None:
    """The email adapter fails for the usernames in ``failing`` (as a provider refusal does) and sends the rest."""
    deliver = EmailAdapter.deliver

    def flaky(self: EmailAdapter, user: User, message: Any, **kwargs: Any) -> bool:
        if user.username in failing:
            return False
        return deliver(self, user, message, **kwargs)

    monkeypatch.setattr(EmailAdapter, "deliver", flaky)


def describe_a_missed_email():
    def it_counts_as_sent_when_anyone_was_reached_and_leaves_the_failed_address_alone(
        no_defaults: None, monkeypatch: pytest.MonkeyPatch
    ):
        day = _day()
        meeting = _entry(_at(day, 18, 30))
        _lead("reached")
        _lead("missed")
        reminder = _reminder(EMAIL, days=3)
        _failing_for(monkeypatch, {"missed"})
        tick = _at(day - timedelta(days=3), 10)
        assert send_due(tick) == 1
        assert [message.to for message in mail.outbox] == [["reached@example.com"]]
        assert CouncilReminderSend.objects.filter(reminder=reminder, meeting_date=day).exists()
        rows = schedule_rows(_meeting(meeting.start_dt, end=meeting.end_dt), tick + timedelta(minutes=15))
        assert [row.next_send for row in rows] == ["Sent"]
        assert send_due(tick + timedelta(minutes=15)) == 0
        assert len(mail.outbox) == 1

    def it_gives_back_the_claim_when_nobody_was_reached_and_the_next_tick_reaches_everyone(
        no_defaults: None, monkeypatch: pytest.MonkeyPatch
    ):
        day = _day()
        _entry(_at(day, 18, 30))
        _lead("first")
        _lead("second")
        reminder = _reminder(EMAIL, days=3)
        failing = {"first", "second"}
        _failing_for(monkeypatch, failing)
        tick = _at(day - timedelta(days=3), 10)
        with pytest.raises(CouncilReminderNotDeliveredError):
            send_due(tick)
        assert mail.outbox == []
        assert not CouncilReminderSend.objects.filter(reminder=reminder).exists()

        failing.clear()
        assert send_due(tick + timedelta(minutes=15)) == 1
        assert sorted(address for message in mail.outbox for address in message.to) == [
            "first@example.com",
            "second@example.com",
        ]
        assert CouncilReminderSend.objects.filter(reminder=reminder, meeting_date=day).exists()


def describe_the_discord_nonce():
    def it_is_the_ledger_key_in_25_characters_or_fewer(no_defaults: None):
        reminder = _reminder()
        nonce = discord_nonce(reminder, date(2027, 1, 21))
        assert nonce == f"cr{reminder.pk}-20270121"
        assert len(discord_nonce(CouncilReminder(pk=2**31 - 1), date(2027, 1, 21))) <= 25

    def it_asks_discord_to_enforce_it(monkeypatch: pytest.MonkeyPatch):
        sent: list[dict[str, Any]] = []
        monkeypatch.setattr(discord_channel, "bot_disabled", lambda _what: False)
        monkeypatch.setattr(
            discord_channel, "_send_payload", lambda method, url, payload, count, **kwargs: sent.append(payload) or {}
        )
        discord_channel.post_channel_message("1", [], content="hi", nonce="cr1-20270121")
        discord_channel.post_channel_message("1", [], content="hi")
        assert sent[0] == {"embeds": [], "content": "hi", "nonce": "cr1-20270121", "enforce_nonce": True}
        assert sent[1] == {"embeds": [], "content": "hi"}

    def it_tries_a_timed_out_post_once_more_at_once_with_the_same_nonce(
        no_defaults: None, monkeypatch: pytest.MonkeyPatch
    ):
        day = _day()
        _entry(_at(day, 18, 30))
        reminder = _reminder(DISCORD, days=3)
        nonces: list[str] = []

        def time_out_first(channel_id: str, embeds: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            nonces.append(kwargs["nonce"])
            if len(nonces) == 1:
                raise discord_channel.DiscordChannelError("timed out")
            return {"id": "1"}

        monkeypatch.setattr(discord_channel, "post_channel_message", time_out_first)
        assert send_due(_at(day - timedelta(days=3), 10)) == 1
        assert nonces == [discord_nonce(reminder, day)] * 2

    def it_gives_back_the_claim_when_the_second_try_times_out_too(no_defaults: None, monkeypatch: pytest.MonkeyPatch):
        day = _day()
        _entry(_at(day, 18, 30))
        reminder = _reminder(DISCORD, days=3)

        def time_out(channel_id: str, embeds: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
            raise discord_channel.DiscordChannelError("timed out")

        monkeypatch.setattr(discord_channel, "post_channel_message", time_out)
        with pytest.raises(discord_channel.DiscordChannelError):
            send_due(_at(day - timedelta(days=3), 10))
        assert not CouncilReminderSend.objects.filter(reminder=reminder).exists()


def describe_schedule_rows():
    def it_says_when_each_reminder_next_goes_out(no_defaults: None):
        day = _day()
        meeting = _meeting(_at(day, 18, 30), end=_at(day, 20))
        ahead = _reminder(DISCORD, days=3)
        sent = _reminder(EMAIL, days=3)
        passed = _reminder(DISCORD, days=9)
        CouncilReminderSend.objects.create(reminder=sent, meeting_date=day)
        rows = {row.reminder.pk: row.next_send for row in schedule_rows(meeting, _at(day - timedelta(days=5), 9))}
        fire = day - timedelta(days=3)
        assert rows[ahead.pk] == f"{fire:%a, %b} {fire.day} · 10:00 am"
        assert rows[sent.pk] == "Sent"
        assert rows[passed.pk] == "Passed for this meeting"

    def it_says_there_is_no_meeting(no_defaults: None):
        _reminder()
        assert [row.next_send for row in schedule_rows(None, timezone.now())] == ["No meeting on the calendar"]


def describe_the_command():
    def it_reports_what_it_sent(no_defaults: None, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("membership.management.commands.send_council_reminders.send_due", lambda now: 2)
        out = StringIO()
        call_command("send_council_reminders", stdout=out)
        assert "Sent 2 council meeting reminder(s)." in out.getvalue()

    def it_says_when_nothing_was_due(no_defaults: None):
        out = StringIO()
        call_command("send_council_reminders", stdout=out)
        assert "No council meeting reminder due this tick." in out.getvalue()


def describe_the_discord_target():
    def it_is_leadership_general_and_the_leadership_role():
        assert council_reminders.LEADERSHIP_GENERAL_CHANNEL_ID == "1024430487722270770"
        assert council_reminders.LEADERSHIP_ROLE_ID == "1534289988139880519"
