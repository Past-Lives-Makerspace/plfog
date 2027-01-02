"""Editing an event made in Google Calendar makes it a portal event (#1953 part 2).

Google and Discord are fakes that keep what they are sent, so every spec reads the end state: what
each calendar holds after the save, and after the next sync.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from googleapiclient.errors import HttpError

from core.integrations import google_calendar as gc
from core.integrations.discord_events import DiscordEventsError, DiscordScheduledEventsClient
from core.integrations.google_calendar import GoogleCalendarClient, GoogleCalendarError
from core.models import CalendarFeed, EventDelivery, SiteConfiguration
from hub import google_takeover as gt
from hub.calendar_service import sync_discord_feed_events, sync_guild_calendar
from hub.discord_calendar_posts import announce_new_events
from hub.officer_home import next_council_meeting
from membership.models import (
    AdminCapability,
    CalendarEvent,
    CommunityEvent,
    EventUnpublishError,
    Guild,
    Member,
)
from membership.serializers import CommunityEventSerializer
from tests.membership.factories import CommunityEventFactory, GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

MEMBER_CAL = "members@group.calendar.google.com"
PUBLIC_CAL = "public@group.calendar.google.com"
GUILD_ICAL = "https://calendar.google.com/calendar/ical/guild%40group.calendar.google.com/private-abc/basic.ics"
UID = "evt1@google.com"
NOW = timezone.make_aware(datetime(2027, 1, 4, 10))  # a Monday
TYPE = CommunityEvent.EventType


def _at(month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return timezone.make_aware(datetime(2027, month, day, hour, minute))


def _when(moment: datetime) -> dict[str, str]:
    return {"dateTime": moment.isoformat(), "timeZone": "America/Los_Angeles"}


def _item(begins: datetime, *, hours: int = 2, **fields: Any) -> dict[str, Any]:
    """A Google event resource as the API answers with one."""
    return {
        "id": "evt1",
        "iCalUID": UID,
        "summary": "Food Bank",
        "description": "Bring a bag.",
        "location": "Main Studio",
        "start": _when(begins),
        "end": _when(begins + timedelta(hours=hours)),
    } | fields


class FakeGoogle:
    """The Google Calendar API itself (the client's ``service``): what the calendars hold, and every write.

    A patch behaves as Google documents one: a field left out stays, null clears, an object is
    merged and a list replaced. ``events.update`` is not here, so using it fails.
    """

    def __init__(self) -> None:
        self.master: dict[str, Any] | None = None
        self.instances: list[dict[str, Any]] = []
        self.made: dict[str, dict[str, Any]] = {}
        self.made_on: dict[str, str] = {}
        self.writes: list[tuple[str, str, str]] = []
        self.bodies: dict[str, dict[str, Any]] = {}
        self.emailed: set[str] = set()
        self.reads_fail = self.loses_answer = False
        self.writes_fail: int = 0  # the HTTP status every write answers with

    def client(self) -> GoogleCalendarClient:
        return GoogleCalendarClient(service=self)

    def events(self) -> FakeEvents:
        return FakeEvents(self)

    def held(self, event_id: str) -> dict[str, Any]:
        """The stored event of this id, wherever it is."""
        stored = {item["id"]: item for item in [*self.instances, *([self.master] if self.master else [])]}
        return {**self.made, **stored}[event_id]


class FakeEvents:
    def __init__(self, google: FakeGoogle) -> None:
        self.google = google

    def _read(self, answer: Any) -> Any:
        broken = OSError("timed out") if self.google.reads_fail else None
        return SimpleNamespace(execute=MagicMock(return_value=answer, side_effect=broken))

    def _write(self, verb: str, calendar_id: str, event_id: str, send_updates: str, answer: Any) -> Any:
        def execute() -> Any:
            if self.google.writes_fail:
                raise HttpError(MagicMock(status=self.google.writes_fail, reason="no"), b"{}")
            self.google.writes.append((verb, calendar_id, event_id))
            self.google.emailed.add(send_updates)
            return answer()

        return SimpleNamespace(execute=execute)

    def list(self, *, calendarId: str, iCalUID: str, **_: Any) -> Any:  # noqa: N803
        made = [item for event_id, item in self.google.made.items() if self.google.made_on[event_id] == calendarId]
        held = [*([self.google.master] if self.google.master else []), *made]
        return self._read({"items": [item for item in held if item["iCalUID"] == iCalUID]})

    def instances(self, **_: Any) -> Any:
        return self._read({"items": self.google.instances})

    def get(self, *, calendarId: str, eventId: str) -> Any:  # noqa: N803 - Google's own names
        return self._read(self.google.held(eventId))

    def insert(self, *, calendarId: str, body: dict[str, Any], sendUpdates: str) -> Any:  # noqa: N803
        event_id = f"new{len(self.google.writes)}"

        def answer() -> dict[str, Any]:
            if "iCalUID" in body and any(made["iCalUID"] == body["iCalUID"] for made in self.google.made.values()):
                self.google.writes.pop()
                raise HttpError(MagicMock(status=409, reason="duplicate"), b"{}")
            self.google.bodies[event_id] = body
            self.google.made[event_id] = {"iCalUID": f"{event_id}@google.com", **body, "id": event_id}
            self.google.made_on[event_id] = calendarId
            if self.google.loses_answer:
                self.google.loses_answer = False
                raise OSError("timed out")
            return self.google.made[event_id]

        return self._write("insert", calendarId, event_id, sendUpdates, answer)

    def patch(
        self,
        *,
        calendarId: str,  # noqa: N803
        eventId: str,  # noqa: N803
        body: dict[str, Any],
        sendUpdates: str,  # noqa: N803
        supportsAttachments: bool,  # noqa: N803
    ) -> Any:
        def answer() -> dict[str, Any]:
            self.google.bodies[eventId] = body
            held = self.google.held(eventId)
            for key, value in body.items():
                merged = {**held.get(key, {}), **value} if isinstance(value, dict) else value
                held[key] = {k: v for k, v in merged.items() if v is not None} if isinstance(merged, dict) else merged
                if value is None:
                    del held[key]
            return held

        return self._write("patch", calendarId, eventId, sendUpdates, answer)

    def move(self, *, calendarId: str, eventId: str, destination: str, sendUpdates: str) -> Any:  # noqa: N803
        return self._write("move", destination, eventId, sendUpdates, lambda: self.google.held(eventId))

    def delete(self, *, calendarId: str, eventId: str, sendUpdates: str) -> Any:  # noqa: N803
        return self._write("delete", calendarId, eventId, sendUpdates, lambda: "")


class FakeDiscord(DiscordScheduledEventsClient):
    """The server's Scheduled Events: the ones there, and every write."""

    def __init__(self) -> None:
        super().__init__(enabled=True, server_id="srv")
        self.live: dict[str, dict[str, Any]] = {}
        self.deletes_fail = False

    def insert_event(self, server_id: str, body: dict[str, Any], **_: Any) -> dict[str, Any]:
        event_id = f"made{len(self.live)}"
        self.live[event_id] = body
        return {"id": event_id}

    def update_event(self, server_id: str, event_id: str, body: dict[str, Any], **_: Any) -> dict[str, Any]:
        self.live[event_id] = body
        return {"id": event_id}

    def delete_event(self, server_id: str, event_id: str, **_: Any) -> None:
        if self.deletes_fail:
            raise DiscordEventsError("Discord API 500")
        self.live.pop(event_id, None)

    def list_event_ids(self, server_id: str, **_: Any) -> set[str]:
        return set(self.live)


@pytest.fixture(autouse=True)
def clock():
    with patch("django.utils.timezone.now", return_value=NOW):
        yield


@pytest.fixture
def google():
    fake = FakeGoogle()
    with patch.object(GoogleCalendarClient, "from_settings", return_value=fake.client()):
        yield fake
    assert fake.emailed <= {"none"}  # whatever a spec did, no guest was emailed


@pytest.fixture
def discord():
    fake = FakeDiscord()
    with patch.object(DiscordScheduledEventsClient, "from_settings", return_value=fake):
        yield fake


@pytest.fixture(autouse=True)
def feeds(google, discord) -> dict[str, CalendarFeed]:
    config = SiteConfiguration.load()
    config.google_calendar_sync_enabled = True
    config.member_google_calendar_id, config.public_google_calendar_id = MEMBER_CAL, PUBLIC_CAL
    config.save()
    address = "https://calendar.google.com/calendar/ical/{}/public/basic.ics"
    return {
        key: CalendarFeed.objects.create(name=key, ical_url=address.format(calendar_id))
        for key, calendar_id in (("member", MEMBER_CAL), ("public", PUBLIC_CAL))
    }


def _user(client: Client, name: str, *, capability: str = "", admin: bool = False) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=name, password="pass")
    if admin:
        user.member.fog_role = Member.FogRole.ADMIN
        user.member.save(update_fields=["fog_role"])
        user.member.sync_user_permissions()
    if capability:
        user.member.admin_capabilities.create(capability=capability)
    client.login(username=name, password="pass")
    return user


@pytest.fixture
def manager(client: Client) -> User:
    """A signed in Calendar Administrator who is not an admin."""
    return _user(client, "calendar_manager", capability=AdminCapability.Capability.EVENTS_APPROVER)


def _row(feed: CalendarFeed | None, start: datetime, *, hours: int = 2, **fields: Any) -> CalendarEvent:
    values = {
        "source": "general",
        "uid": UID,
        "title": "Food Bank",
        "start_dt": start,
        "end_dt": start + timedelta(hours=hours),
        "fetched_at": NOW,
    } | fields
    return CalendarEvent.objects.create(feed=feed, **values)


def _edit_url(row: CalendarEvent) -> str:
    return reverse("hub_calendar_entry_edit", args=[row.pk])


def _payload(form: Any, **changes: Any) -> dict[str, Any]:
    """What the browser posts for the composer as it was drawn, with ``changes`` typed over it."""
    data = {}
    for bound in form:
        value = bound.value()
        if value in (None, False, "") or bound.name.startswith(("photo", "repeat")):
            continue
        data[bound.html_name] = bound.field.widget.format_value(value) if isinstance(value, datetime) else value
    picker = form.repeat_picker()
    data |= {
        "repeat": str(picker.pick),
        "repeat_interval": picker.builder.interval,
        "repeat_unit": picker.builder.freq,
        "repeat_days": list(picker.builder.days),
        "repeat_monthly": picker.builder.monthly,
        "repeat_month_day": picker.builder.month_day,
        "repeat_ordinal": picker.builder.ordinal,
        "repeat_weekday": picker.builder.weekday,
        "repeat_current": picker.current_rule,
    }
    return {
        name: value[0] if isinstance(value, list) and len(value) == 1 else value for name, value in data.items()
    } | changes


def _save(client: Client, row: CalendarEvent, capture: Any, **changes: Any) -> Any:
    """Open the composer and press Save, running what the save queued."""
    opened = client.get(_edit_url(row))
    assert opened.status_code == 200
    with capture(execute=True):
        return client.post(_edit_url(row), _payload(opened.context["form"], **changes))


def _weekly(google: FakeGoogle, *, weeks: int = 120, without: tuple[int, ...] = (), rule: str = "") -> None:
    """A Thursday 6 PM series from January 7 on Google, less the weeks in ``without``."""
    first = _at(1, 7, 18)
    google.master = _item(first, recurrence=[rule or "RRULE:FREQ=WEEKLY;WKST=SU;BYDAY=TH"])
    for week in range(weeks):
        start = timezone.make_aware(first.replace(tzinfo=None) + timedelta(weeks=week))
        if week not in without:
            google.instances.append(
                _item(start, id=f"evt1_{week}", recurringEventId="evt1", originalStartTime=_when(start))
            )


def _titles(client: Client, title: str) -> int:
    """How many lines the Events tab gives an event of this name."""
    page = client.get(reverse("hub_community_calendar")).context["events_page_obj"]
    return sum(1 for entry in page if entry.title == title)


def describe_who_gets_edit():
    @pytest.mark.parametrize("who", ["admin", "manager"])
    def it_shows_edit_on_a_google_event_to_those_who_run_the_calendar(client, feeds, google, who):
        capability = AdminCapability.Capability.EVENTS_APPROVER if who == "manager" else ""
        _user(client, who, admin=who == "admin", capability=capability)
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        page = client.get(reverse("hub_community_calendar")).content.decode()
        menu = page[page.index('aria-label="Actions for Food Bank"') :]
        assert f'href="{_edit_url(row)}"' in menu
        assert "pl-row-menu__item--danger" not in menu  # Google's event is not ours to delete from here
        assert client.get(_edit_url(row)).status_code == 200

    @pytest.mark.parametrize("capability", ["", AdminCapability.Capability.EVENT_CREATOR])
    def it_shows_it_to_no_other_member_and_refuses_the_address(client, feeds, capability):
        user = _user(client, "someone", capability=capability)
        GuildFactory(guild_lead=user.member)  # leading a guild opens that guild's calendar, not this one
        row = _row(feeds["public"], _at(1, 9, 12))
        assert _edit_url(row) not in client.get(reverse("hub_community_calendar")).content.decode()
        assert client.get(_edit_url(row)).status_code == 403
        assert client.post(_edit_url(row)).status_code == 403

    def it_sends_a_signed_out_visitor_to_sign_in(client, feeds):
        row = _row(feeds["public"], _at(1, 9, 12))
        assert _edit_url(row) not in client.get(reverse("hub_community_calendar")).content.decode()
        assert client.get(_edit_url(row)).status_code == 302

    def it_lets_a_guilds_lead_edit_their_own_calendars_event_and_no_other_guilds(client):
        lead = _user(client, "lead").member
        mine, other = (GuildFactory(calendar_url=GUILD_ICAL, guild_lead=owner) for owner in (lead, None))
        rows = {guild: _row(None, _at(1, 7, 12), guild=guild, source="guild") for guild in (mine, other)}
        for guild, allowed in ((mine, True), (other, False)):
            page = client.get(reverse("hub_guild_calendar_events", args=[guild.pk])).content.decode()
            assert (_edit_url(rows[guild]) in page) is allowed
        assert _edit_url(rows[mine]) in client.get(reverse("hub_guild_detail", args=[mine.slug])).content.decode()
        assert client.get(_edit_url(rows[other])).status_code == 403

    def it_keeps_a_busy_event_closed_and_its_name_private(client, feeds, google, manager):
        row = _row(feeds["public"], _at(1, 9, 12), title="Busy")
        google.master = _item(_at(1, 9, 12), summary="Secret Party", visibility="private")
        page = client.get(reverse("hub_community_calendar")).content.decode()
        assert "Busy" in page
        assert "Actions for Busy" not in page
        assert _edit_url(row) not in page
        assert client.get(_edit_url(row)).status_code == 403

    def it_says_nothing_of_an_event_made_private_since_the_last_sync(client, feeds, google, manager):
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12), summary="Secret Party", visibility="private")
        page = client.get(_edit_url(row)).content.decode()
        assert gt.PRIVATE in page
        assert "Secret Party" not in page

    def it_offers_no_edit_on_a_class_or_a_calendar_that_is_not_ours(client, feeds, manager):
        elsewhere = CalendarFeed.objects.create(name="Elsewhere", ical_url="https://example.com/a.ics")
        foreign = _row(elsewhere, _at(1, 9, 12))
        lesson = _row(None, _at(1, 10, 12), source="classes", uid="local-class-1")
        page = client.get(reverse("hub_community_calendar")).content.decode()
        assert _edit_url(foreign) not in page
        assert _edit_url(lesson) not in page
        assert client.get(_edit_url(lesson)).status_code == 403
        assert gt.UNREACHABLE in client.get(_edit_url(foreign)).content.decode()


def describe_opening_the_composer():
    def it_fills_in_what_google_has_and_writes_nothing(client, feeds, google, discord, manager):
        row = _row(feeds["public"], _at(1, 7, 18), discord_event_id="d1")
        _weekly(google)
        before = list(CalendarEvent.objects.values())
        response = client.get(_edit_url(row))
        form, page = response.context["form"], response.content.decode()
        assert form["title"].value() == "Food Bank"
        assert form["location"].value() == "Main Studio"
        assert "Bring a bag." in form["description"].value()
        assert 'value="2027-01-07T18:00"' in page
        assert 'value="2027-01-07T20:00"' in page
        assert form.repeat_picker().preview.sentence == "Every week on Thursday"
        assert form["google_calendar_target"].value() == "public"
        assert "data-from-google" in page
        assert "make changes here and not in Google Calendar" in page
        assert 'id="event-save">Save</button>' in page
        assert not CommunityEvent.objects.exists()
        assert list(CalendarEvent.objects.values()) == before
        assert google.writes == []
        assert discord.live == {}

    def it_opens_an_all_day_event_as_midnight_to_the_last_minute_and_saves_it(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        row = _row(feeds["member"], _at(1, 9, 0), hours=48, all_day=True)
        google.master = _item(_at(1, 9, 0), start={"date": "2027-01-09"}, end={"date": "2027-01-11"})
        assert _save(client, row, django_capture_on_commit_callbacks).status_code == 302
        event = CommunityEvent.objects.get()
        assert (event.starts_at, event.ends_at) == (_at(1, 9, 0), _at(1, 10, 23, 59))
        assert event.google_calendar_target == "member"

    def it_cleans_the_html_google_keeps_in_a_description(client, feeds, google, manager):
        row = _row(feeds["public"], _at(1, 9, 12))
        text = 'Bring <b>two</b> bags\nand a <a href="https://example.com">friend</a><script>alert(1)</script>'
        google.master = _item(_at(1, 9, 12), description=text)
        value = client.get(_edit_url(row)).context["form"]["description"].value()
        assert value.startswith("<p>Bring <b>two</b> bags<br>and a <a href=")
        assert "script" not in value

    def it_keeps_line_breaks_in_html_that_has_its_own():
        assert gt._composer_description("One<br>two") == "One<br>two"

    def it_says_so_when_google_cannot_be_read_and_keeps_the_typing(client, feeds, google, manager):
        row = _row(feeds["public"], _at(1, 7, 18))
        _weekly(google)
        typed = _payload(client.get(_edit_url(row)).context["form"], title="Food Bank Night")
        google.reads_fail = True
        opened = client.get(_edit_url(row))
        assert opened.context["form"] is None
        assert gt.UNREACHABLE in opened.content.decode()
        saved = client.post(
            _edit_url(row), typed | {"repeat": "current", "repeat_current": "FREQ=MONTHLY;BYDAY=1TH,3TH"}
        )
        page = saved.content.decode()
        assert gt.UNREACHABLE in page
        assert 'value="Food Bank Night"' in page
        assert "FREQ=MONTHLY;BYDAY=1TH,3TH" in page
        assert not CommunityEvent.objects.exists()

    def it_says_so_while_the_calendar_sync_is_off(client, feeds, google, manager):
        config = SiteConfiguration.load()
        config.google_calendar_sync_enabled = False
        config.save()
        google.master = _item(_at(1, 9, 12))
        assert gt.UNREACHABLE in client.get(_edit_url(_row(feeds["public"], _at(1, 9, 12)))).content.decode()

    def it_says_an_event_deleted_in_google_is_gone(client, feeds, google, manager):
        assert gt.GONE in client.get(_edit_url(_row(feeds["public"], _at(1, 9, 12)))).content.decode()

    def it_sends_a_row_that_is_no_longer_there_back_to_the_events_tab(client, feeds, manager):
        response = client.get(reverse("hub_calendar_entry_edit", args=[999]))
        assert response["Location"] == reverse("hub_community_calendar") + "?tab=events"

    @pytest.mark.parametrize(
        "recurrence",
        [
            ["RRULE:FREQ=DAILY;INTERVAL=3"],
            ["RRULE:FREQ=WEEKLY;BYDAY=FR"],  # not the dates Google shows
            ["RDATE:20270114T020000Z"],
        ],
    )
    def it_refuses_a_repeat_the_portal_cannot_keep(client, feeds, google, manager, recurrence):
        _weekly(google)
        google.master["recurrence"] = recurrence
        assert gt.UNSUPPORTED in client.get(_edit_url(_row(feeds["public"], _at(1, 7, 18)))).content.decode()


def describe_saving_a_general_calendars_event():
    def it_updates_the_same_google_event_and_lists_it_once(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        row = _row(feeds["public"], _at(1, 9, 12), discord_event_id="d1")
        discord.live["d1"] = {}
        google.master = _item(_at(1, 9, 12))
        response = _save(
            client,
            row,
            django_capture_on_commit_callbacks,
            title="Food Bank Day",
            video_url="https://meet.example.com/x",
        )
        assert response.status_code == 302
        event = CommunityEvent.objects.get()
        assert google.writes == [("patch", PUBLIC_CAL, "evt1")]
        assert google.bodies["evt1"]["summary"] == "Food Bank Day"
        assert (event.google_event_id, event.google_ical_uid, event.created_by) == ("evt1", UID, manager)
        assert event.event_type == TYPE.COMMUNITY
        # Discord: the event it had, updated.
        assert list(discord.live) == ["d1"]
        assert discord.live["d1"]["name"] == "Food Bank Day"
        assert event.discord_event_id == "d1"
        assert not CalendarEvent.objects.exists()
        assert (_titles(client, "Food Bank Day"), _titles(client, "Food Bank")) == (1, 0)

    def it_still_lists_once_after_the_next_sync_and_in_the_export(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        from hub.calendar_service import sync_calendar_feed

        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        _save(client, row, django_capture_on_commit_callbacks)
        with patch("hub.calendar_service.fetch_ical", return_value=_ical(_vevent("20270109T120000"))):
            sync_calendar_feed(feeds["public"])
        assert _titles(client, "Food Bank") == 1
        export = client.get(reverse("hub_calendar_export_ics")).content.decode()
        assert export.count("SUMMARY:Food Bank") == 1

    def it_stays_off_when_the_feed_is_removed_and_added_again(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        from hub.calendar_service import sync_calendar_feed

        google.master = _item(_at(1, 9, 12))
        _save(client, _row(feeds["public"], _at(1, 9, 12)), django_capture_on_commit_callbacks)
        address = feeds["public"].ical_url.replace("@", "%40")
        feeds["public"].delete()
        again = CalendarFeed.objects.create(name="Public again", ical_url=address)
        with patch("hub.calendar_service.fetch_ical", return_value=_ical(_vevent("20270109T120000"))):
            sync_calendar_feed(again)
        assert not CalendarEvent.objects.exists()
        _row(again, _at(1, 9, 12))  # a row from before, which every reader leaves out
        assert _titles(client, "Food Bank") == 1

    def it_announces_nothing(client, feeds, google, discord, manager, django_capture_on_commit_callbacks):
        config = SiteConfiguration.load()
        config.discord_calendar_posts_enabled, config.discord_calendar_channel_id = True, "chan"
        config.save()
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        _save(client, row, django_capture_on_commit_callbacks)
        with patch("hub.discord_calendar_posts.post_channel_message") as post:
            assert announce_new_events() == 0
        post.assert_not_called()
        event = CommunityEvent.objects.get()
        assert event.announcement_owed_since is None
        assert not EventDelivery.objects.exists()

    def it_keeps_the_council_meeting_on_home(client, feeds, google, manager, django_capture_on_commit_callbacks):
        row = _row(feeds["member"], _at(1, 7, 18), title="Council Meeting")
        _weekly(google)
        GuildFactory(name="Council")  # a guild the title names as well: the Council comes first
        google.master["summary"] = "Council Meeting"
        for instance in google.instances:
            instance["summary"] = "Council Meeting"
        _save(client, row, django_capture_on_commit_callbacks, video_url="https://meet.example.com/council")
        event = CommunityEvent.objects.get()
        assert event.event_type == TYPE.LEAD_MEETING
        found = next_council_meeting()
        assert found is not None
        assert (found.title, found.start) == ("Council Meeting", _at(1, 7, 18))
        assert _titles(client, "Council Meeting") == 1

    def it_files_a_guilds_meeting_under_the_guild_it_names(client, feeds, google, manager):
        guild = GuildFactory(name="Woodshop Guild")
        google.master = _item(_at(1, 9, 12), summary="Woodshop Guild Meeting")
        form = client.get(_edit_url(_row(feeds["member"], _at(1, 9, 12)))).context["form"]
        assert (form["guild"].value(), form["event_type"].value()) == (guild.pk, TYPE.GUILD_MEETING)

    def it_writes_nothing_when_google_refuses_the_save(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        row = _row(feeds["public"], _at(1, 9, 12), discord_event_id="d1")
        google.master = _item(_at(1, 9, 12))
        google.writes_fail = 503
        response = _save(client, row, django_capture_on_commit_callbacks, title="Food Bank Day")
        page = response.content.decode()
        assert gt.UNREACHABLE in page
        assert 'value="Food Bank Day"' in page
        assert "Gallery" in page
        assert not CommunityEvent.objects.exists()
        row.refresh_from_db()
        assert row.discord_event_id == "d1"
        assert discord.live == {}

    def it_shows_the_composers_own_errors(client, feeds, google, manager, django_capture_on_commit_callbacks):
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        response = _save(client, row, django_capture_on_commit_callbacks, ends_at="2027-01-09T11:00")
        assert response.context["form"].errors["ends_at"] == ["End time must be after the start."]
        assert google.writes == []


#: What the portal knows nothing of, on a Google event.
EXTRAS: dict[str, Any] = {
    "attendees": [
        {"email": "calendar@example.com", "organizer": True, "self": True, "responseStatus": "accepted"},
        {"email": "guest@example.com", "responseStatus": "accepted"},
        {"email": "other@example.com", "responseStatus": "declined"},
    ],
    "attachments": [{"fileUrl": "https://drive.example.com/agenda", "title": "Agenda"}],
    "conferenceData": {"conferenceId": "abc-defg-hij"},
    "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 30}]},
    "colorId": "5",
    "visibility": "public",
    "guestsCanModify": True,
    "guestsCanSeeOtherGuests": False,
}


def _extras(item: dict[str, Any]) -> dict[str, Any]:
    return {key: item.get(key) for key in EXTRAS}


def describe_what_only_google_knows():
    """Guests and their replies, attachments, the video call and the rest outlast every save here."""

    def it_survives_the_first_save_a_later_one_and_a_retry(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        google.master = _item(_at(1, 9, 12), **EXTRAS)
        _save(client, _row(feeds["public"], _at(1, 9, 12)), django_capture_on_commit_callbacks, title="First")
        assert (google.master["summary"], _extras(google.master)) == ("First", EXTRAS)

        event = CommunityEvent.objects.get()
        edit = reverse("hub_event_edit", args=[event.pk])
        later = _payload(client.get(edit).context["form"], title="Second", starts_at="2027-01-09T13:00")
        google.writes_fail = 503
        assert client.post(edit, later).status_code == 302
        event.refresh_from_db()
        assert event.sync_state == CommunityEvent.SyncState.FAILED
        google.writes_fail = 0
        call_command("retry_calendar_pushes")
        assert (google.master["summary"], _extras(google.master)) == ("Second", EXTRAS)
        assert datetime.fromisoformat(google.master["start"]["dateTime"]) == _at(1, 9, 13)
        assert [write[0] for write in google.writes] == ["patch", "patch"]
        assert google.emailed == {"none"}

    def it_still_clears_what_the_portal_does_keep(client, feeds, google, manager, django_capture_on_commit_callbacks):
        _weekly(google)
        google.master |= EXTRAS
        row = _row(feeds["public"], _at(1, 7, 18))
        _save(client, row, django_capture_on_commit_callbacks, location="", repeat="none")
        assert "location" not in google.master
        assert "recurrence" not in google.master
        assert _extras(google.master) == EXTRAS

    def it_leaves_a_schedule_nobody_changed_out_of_the_save(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        # Rewriting a series' schedule could cost the replies guests gave for one date of it.
        _weekly(google, without=(1,))
        _save(client, _row(feeds["public"], _at(1, 7, 18)), django_capture_on_commit_callbacks, title="Renamed")
        assert set(google.bodies["evt1"]) == {"summary", "location", "description"}
        event = CommunityEvent.objects.get()
        event.skip_dates(date(2027, 1, 28), date(2027, 1, 28), by=manager)
        assert [line[-15:] for line in google.bodies["evt1"]["recurrence"][1:]] == [
            "20270114T180000",
            "20270128T180000",
        ]

    def it_turns_an_all_day_event_into_a_timed_one_only_when_its_times_change(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        google.master = _item(_at(1, 9, 0), start={"date": "2027-01-09"}, end={"date": "2027-01-10"})
        _save(client, _row(feeds["public"], _at(1, 9, 0)), django_capture_on_commit_callbacks)
        assert google.master["start"] == {"date": "2027-01-09"}
        event = CommunityEvent.objects.get()
        event.starts_at = _at(1, 9, 9)
        event.save()
        event.push_to_google()
        assert set(google.master["start"]) == {"dateTime", "timeZone"}
        assert datetime.fromisoformat(google.master["start"]["dateTime"]) == _at(1, 9, 9)


def describe_changing_the_audience():
    """The audience is the calendar an event is on, so a change moves it: the same event, all of it."""

    def it_moves_the_event_with_everything_on_it(client, feeds, google, manager, django_capture_on_commit_callbacks):
        extras = EXTRAS | {"attendees": [{"email": "room@example.com", "resource": True}]}
        google.master = _item(_at(1, 9, 12), **extras)
        row = _row(feeds["public"], _at(1, 9, 12))
        _save(client, row, django_capture_on_commit_callbacks, google_calendar_target="member")
        assert google.writes == [("move", MEMBER_CAL, "evt1"), ("patch", MEMBER_CAL, "evt1")]
        assert _extras(google.master) == extras
        event = CommunityEvent.objects.get()
        assert (event.google_event_id, event.google_calendar_id) == ("evt1", MEMBER_CAL)
        # It keeps its UID there, so the other calendar's next import is its echo.
        from hub.calendar_service import sync_calendar_feed

        with patch("hub.calendar_service.fetch_ical", return_value=_ical(_vevent("20270109T120000"))):
            sync_calendar_feed(feeds["member"])
        _row(feeds["member"], _at(1, 9, 12))
        assert _titles(client, "Food Bank") == 1

    def it_keeps_a_save_google_took_half_of_for_the_retry_to_finish(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        google.master = _item(_at(1, 9, 12))
        row = _row(feeds["public"], _at(1, 9, 12))
        with patch.object(GoogleCalendarClient, "update_event", side_effect=GoogleCalendarError("backend error")):
            response = _save(client, row, django_capture_on_commit_callbacks, google_calendar_target="member")
        assert response.status_code == 302
        event = CommunityEvent.objects.get()
        assert (event.sync_state, event.google_calendar_id) == (CommunityEvent.SyncState.FAILED, MEMBER_CAL)
        call_command("retry_calendar_pushes")
        assert google.writes == [("move", MEMBER_CAL, "evt1"), ("patch", MEMBER_CAL, "evt1")]

    def it_writes_nothing_when_google_refuses(client, feeds, google, manager, django_capture_on_commit_callbacks):
        google.master = _item(_at(1, 9, 12))
        google.writes_fail = 403
        row = _row(feeds["public"], _at(1, 9, 12))
        response = _save(client, row, django_capture_on_commit_callbacks, google_calendar_target="member")
        assert gt.UNREACHABLE in response.content.decode()
        assert not CommunityEvent.objects.exists()

    def it_refuses_beside_the_field_when_people_are_invited(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        google.master = _item(_at(1, 9, 12), **EXTRAS)
        row = _row(feeds["public"], _at(1, 9, 12))
        response = _save(client, row, django_capture_on_commit_callbacks, google_calendar_target="member")
        assert response.context["form"].errors["google_calendar_target"] == [gc.GUESTS_STAY]
        assert google.writes == []
        # And the same from the portal event it becomes, from the API, and while Google cannot say.
        _save(client, row, django_capture_on_commit_callbacks)
        event = CommunityEvent.objects.get()
        edit = reverse("hub_event_edit", args=[event.pk])
        typed = _payload(client.get(edit).context["form"], google_calendar_target="member")
        assert client.post(edit, typed).context["form"].errors["google_calendar_target"] == [gc.GUESTS_STAY]
        api = CommunityEventSerializer(event, data={"google_calendar_target": "member"}, partial=True)
        assert not api.is_valid()
        assert api.errors["google_calendar_target"] == [gc.GUESTS_STAY]
        google.reads_fail = True
        assert client.post(edit, typed).context["form"].errors["google_calendar_target"] == [gc.UNREADABLE]
        api = CommunityEventSerializer(event, data={"google_calendar_target": "public"}, partial=True)
        assert api.is_valid()

    def it_refuses_for_a_series_with_dates_of_their_own(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        _weekly(google)
        google.instances[2]["summary"] = "Reworded"
        row = _row(feeds["public"], _at(1, 7, 18))
        response = _save(client, row, django_capture_on_commit_callbacks, google_calendar_target="member")
        assert response.context["form"].errors["google_calendar_target"] == [gc.DATES_STAY]
        _save(client, row, django_capture_on_commit_callbacks)
        for event in CommunityEvent.objects.all():
            assert gc.audience_hold(event) == gc.DATES_STAY

    def it_sees_the_guests_of_a_single_date(client, feeds, google, manager, django_capture_on_commit_callbacks):
        _weekly(google)
        _save(client, _row(feeds["public"], _at(1, 7, 18)), django_capture_on_commit_callbacks)
        event = CommunityEvent.objects.get()
        assert gc.audience_hold(event) == ""
        google.instances[4]["attendees"] = EXTRAS["attendees"]
        assert gc.audience_hold(event) == gc.GUESTS_STAY

    def it_lets_an_event_gone_from_google_or_a_sync_that_is_off_change(google):
        event = CommunityEventFactory(google_event_id="evt1", google_calendar_id=PUBLIC_CAL)
        gone = GoogleCalendarError("gone")
        gone.__cause__ = HttpError(MagicMock(status=404, reason="gone"), b"{}")
        with patch.object(GoogleCalendarClient, "get_event", side_effect=gone):
            assert gc.audience_hold(event) == ""
        with patch.object(GoogleCalendarClient, "from_settings", return_value=GoogleCalendarClient(service=None)):
            assert gc.audience_hold(event) == ""


def describe_one_uid_on_two_calendars():
    """A guild chooses the UIDs on its own calendar, and one event can sit on two: each is edited by itself."""

    def _ical_of(start: str) -> bytes:
        return _ical(_vevent(start, summary="Ours"))

    def it_gives_a_guild_lead_nothing_of_a_general_event_with_their_uid(
        client, feeds, google, discord, django_capture_on_commit_callbacks
    ):
        guild = GuildFactory(calendar_url=GUILD_ICAL, guild_lead=_user(client, "lead").member)
        general = _row(feeds["public"], _at(1, 9, 12), discord_event_id="d1")
        mine = _row(None, _at(1, 9, 12), guild=guild, source="guild", title="Ours")
        discord.live["d1"] = {"name": "Food Bank"}
        with patch("hub.google_takeover.fetch_ical", return_value=_ical_of("20270109T120000")):
            _save(client, mine, django_capture_on_commit_callbacks)
        event = CommunityEvent.objects.get()
        assert (event.import_source, event.guild) == (f"guild:{guild.pk}", guild)
        general.refresh_from_db()
        assert general.discord_event_id == "d1"
        assert event.discord_event_id != "d1"
        assert discord.live["d1"] == {"name": "Food Bank"}
        assert (_titles(client, "Food Bank"), _titles(client, "Ours")) == (1, 1)
        assert "SUMMARY:Food Bank" in client.get(reverse("hub_calendar_export_ics")).content.decode()
        # The nightly pass and the next import leave it there too.
        sync_discord_feed_events()
        from hub.calendar_service import sync_calendar_feed

        with patch("hub.calendar_service.fetch_ical", return_value=_ical(_vevent("20270109T120000"))):
            sync_calendar_feed(feeds["public"])
        general.refresh_from_db()
        assert general.discord_event_id == "d1"
        # And whoever runs the calendar can still edit it, Discord event and all.
        _user(client, "boss", capability=AdminCapability.Capability.EVENTS_APPROVER)
        google.master = _item(_at(1, 9, 12))
        _save(client, general, django_capture_on_commit_callbacks)
        assert CommunityEvent.objects.get(import_source=f"google:{PUBLIC_CAL}").discord_event_id == "d1"

    def it_leaves_a_guilds_event_alone_when_the_general_one_is_edited(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        guild = GuildFactory(calendar_url=GUILD_ICAL)
        theirs = _row(None, _at(1, 9, 12), guild=guild, source="guild", title="Ours")
        other_feed = _row(feeds["member"], _at(1, 9, 12), title="Member Copy")
        google.master = _item(_at(1, 9, 12))
        _save(client, _row(feeds["public"], _at(1, 9, 12)), django_capture_on_commit_callbacks)
        assert set(CalendarEvent.objects.all()) == {theirs, other_feed}
        page = client.get(reverse("hub_guild_calendar_events", args=[guild.pk])).content.decode()
        assert _edit_url(theirs) in page
        assert (_titles(client, "Food Bank"), _titles(client, "Member Copy")) == (1, 1)

    def it_keeps_two_guilds_apart(client, feeds, google, django_capture_on_commit_callbacks):
        lead = _user(client, "lead").member
        mine, other = (GuildFactory(calendar_url=GUILD_ICAL, guild_lead=owner) for owner in (lead, None))
        row, theirs = (_row(None, _at(1, 9, 12), guild=guild, source="guild") for guild in (mine, other))
        with patch("hub.google_takeover.fetch_ical", return_value=_ical_of("20270109T120000")):
            _save(client, row, django_capture_on_commit_callbacks)
            assert list(CalendarEvent.objects.all()) == [theirs]
            with patch("hub.calendar_service.fetch_ical", return_value=_ical_of("20270109T120000")):
                sync_guild_calendar(mine)
                sync_guild_calendar(other)
            assert list(CalendarEvent.objects.all()) == [theirs]
            assert client.get(_edit_url(theirs)).status_code == 403
            _user(client, "boss", capability=AdminCapability.Capability.EVENTS_APPROVER)
            _save(client, theirs, django_capture_on_commit_callbacks)
        assert set(CommunityEvent.objects.values_list("import_source", flat=True)) == {
            f"guild:{mine.pk}",
            f"guild:{other.pk}",
        }


def describe_two_people_at_once():
    def it_makes_one_event_and_opens_it_for_the_second(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        original = gt.read_original(row)
        first, second = gt.draft_event(row, original), gt.draft_event(row, original)
        gt.take_over(row, original, first, by=manager)
        with pytest.raises(gt.AlreadyTakenOver) as caught:
            gt.take_over(row, original, second, by=manager)
        assert caught.value.event == first
        assert CommunityEvent.objects.count() == 1
        assert [write[0] for write in google.writes] == ["patch"]
        # The row is still there until the queue runs, so its address still opens: the portal event.
        edit = reverse("hub_event_edit", args=[first.pk])
        assert client.get(_edit_url(row))["Location"] == edit

    @pytest.mark.postgres_only
    def it_locks_the_rows_before_looking_for_the_other_save(client, feeds, google, manager):
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        original = gt.read_original(row)
        with CaptureQueriesContext(connection) as ran:
            gt.take_over(row, original, gt.draft_event(row, original), by=manager)
        statements = [query["sql"] for query in ran.captured_queries]
        locked = next(
            n for n, sql in enumerate(statements) if 'FROM "membership_calendarevent"' in sql and "FOR UPDATE" in sql
        )
        looked = next(n for n, sql in enumerate(statements) if 'FROM "membership_communityevent"' in sql)
        assert locked < looked

    def it_sends_the_second_save_on_when_the_first_landed_mid_request(client, feeds, google, manager):
        row = _row(feeds["public"], _at(1, 9, 12))
        google.master = _item(_at(1, 9, 12))
        typed = _payload(client.get(_edit_url(row)).context["form"])
        won = CommunityEvent(title="Theirs", event_type=TYPE.COMMUNITY, starts_at=_at(1, 9, 12), ends_at=_at(1, 9, 14))

        def read_while_they_save(entry: CalendarEvent) -> gt.Original:
            found = gt._read_from_api(entry)
            won.import_source, won.import_source_uid = entry.origin, UID
            won.save()
            return found

        with patch.object(gt, "read_original", side_effect=read_while_they_save):
            response = client.post(_edit_url(row), typed)
        assert response["Location"] == reverse("hub_event_edit", args=[won.pk])
        assert CommunityEvent.objects.get() == won


def describe_a_repeating_event():
    def it_keeps_its_rule_its_cancelled_dates_and_its_moved_ones(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        # The 2nd date cancelled, the 3rd moved to Friday at 7 PM.
        _weekly(google, without=(1,))
        moved = google.instances[1]
        assert moved["originalStartTime"] == _when(_at(1, 21, 18))
        moved |= {
            "start": _when(_at(1, 22, 19)),
            "end": _when(_at(1, 22, 21)),
            "summary": "Food Bank (moved)",
            **EXTRAS,
        }
        rows = [
            _row(feeds["public"], start, recurrence_id=str(number), discord_event_id=f"d{number}")
            for number, start in enumerate([_at(1, 7, 18), _at(1, 22, 19), _at(1, 28, 18)])
        ]
        discord.live = {"d0": {}, "d1": {}, "d2": {}}
        _save(client, rows[2], django_capture_on_commit_callbacks)

        series = CommunityEvent.objects.get(import_source_uid=UID)
        other = CommunityEvent.objects.exclude(pk=series.pk).get()
        assert series.rrule == "FREQ=WEEKLY;BYDAY=TH"
        assert [timezone.localdate(start) for start in series.occurrences_in(date(2027, 1, 1), date(2027, 2, 5))] == [
            date(2027, 1, 7),
            date(2027, 1, 28),
            date(2027, 2, 4),
        ]
        assert (other.title, other.starts_at, other.ends_at) == ("Food Bank (moved)", _at(1, 22, 19), _at(1, 22, 21))
        assert other.channel_announced_at is not None
        # Google: both where they were. The moved date is the same date of the series, guests and all.
        assert google.writes == [("patch", PUBLIC_CAL, "evt1"), ("patch", PUBLIC_CAL, "evt1_2")]
        assert _extras(moved) == EXTRAS
        assert moved["start"] == _when(_at(1, 22, 19))
        # A later change of the series cancels the cancelled date there, never the moved one.
        series.skip_dates(date(2027, 1, 28), date(2027, 1, 28), by=manager)
        recurrence = google.bodies["evt1"]["recurrence"]
        assert recurrence[0] == "RRULE:FREQ=WEEKLY;BYDAY=TH"
        assert [line[-15:] for line in recurrence[1:]] == ["20270114T180000", "20270128T180000"]
        # Nor does giving the moved date a new time write a repeat on it.
        other.starts_at += timedelta(hours=1)
        other.save()
        other.push_to_google()
        assert "recurrence" not in google.bodies["evt1_2"]
        assert _extras(moved) == EXTRAS
        # Discord: each keeps an event it had, and the later single date goes.
        assert (series.discord_event_id, other.discord_event_id) == ("d0", "d1")
        assert set(discord.live) == {"d0", "d1"}
        assert discord.live["d0"]["scheduled_start_time"] == _at(1, 7, 18).isoformat()
        assert "recurrence_rule" not in discord.live["d0"]  # a skipped date ahead: Discord holds the next date alone

    def it_leaves_empty_the_day_of_a_date_moved_forward_that_has_happened(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        _weekly(google)
        google.instances[3] |= {
            "start": _when(_at(1, 3, 18)),
            "end": _when(_at(1, 3, 20)),
        }  # January 28, held on the 3rd
        _save(client, _row(feeds["public"], _at(1, 7, 18)), django_capture_on_commit_callbacks)
        assert CommunityEvent.objects.get().skipped_dates == {date(2027, 1, 28)}

    @pytest.fixture
    def split(client, feeds, google, manager, django_capture_on_commit_callbacks):
        """A series taken over with one date reworded in Google: ``(series, that date)``."""
        _weekly(google)
        google.instances[2]["summary"] = "Reworded"
        _save(client, _row(feeds["public"], _at(1, 7, 18)), django_capture_on_commit_callbacks)
        google.writes.clear()
        return CommunityEvent.objects.get(import_source_uid=UID), CommunityEvent.objects.get(title="Reworded")

    def _post(client, event, **changes):
        edit = reverse("hub_event_edit", args=[event.pk])
        return client.post(edit, _payload(client.get(edit).context["form"], **changes))

    @pytest.mark.parametrize(
        "changes", [{"repeat": "none"}, {"starts_at": "2027-01-07T19:00", "ends_at": "2027-01-07T21:00"}]
    )
    def it_makes_a_changed_date_anew_when_the_series_times_change(client, google, split, changes):
        series, other = split
        assert _post(client, series, **changes).status_code == 302
        other.refresh_from_db()
        assert (other.google_event_id, other.sync_state) == ("", CommunityEvent.SyncState.PENDING)
        assert google.writes == [("patch", PUBLIC_CAL, "evt1"), ("delete", PUBLIC_CAL, "evt1_2")]
        if "starts_at" in changes:  # the series leaves that day to the event it became
            assert google.bodies["evt1"]["recurrence"][1].endswith("20270121T190000")
        call_command("retry_calendar_pushes")
        other.refresh_from_db()
        assert (google.writes[-1][0], other.sync_state) == ("insert", CommunityEvent.SyncState.SYNCED)

    def it_asks_for_a_plain_first_save_before_new_times(
        client, feeds, google, manager, django_capture_on_commit_callbacks
    ):
        _weekly(google)
        google.instances[2]["summary"] = "Reworded"
        row = _row(feeds["public"], _at(1, 7, 18))
        response = _save(client, row, django_capture_on_commit_callbacks, repeat="none")
        assert response.context["form"].errors["starts_at"] == [gc.SAVE_FIRST]
        assert google.writes == []

    def it_finishes_letting_a_date_go_on_the_retry(client, google, split):
        series, other = split
        with patch.object(GoogleCalendarClient, "delete_event", side_effect=GoogleCalendarError("backend error")):
            _post(client, series, starts_at="2027-01-07T19:00", ends_at="2027-01-07T21:00")
        for event in (series, other):
            event.refresh_from_db()
        assert (series.sync_state, other.google_event_id) == (CommunityEvent.SyncState.FAILED, "evt1_2")
        call_command("retry_calendar_pushes")
        for event in (series, other):
            event.refresh_from_db()
        assert (series.sync_state, other.google_event_id) == (CommunityEvent.SyncState.SYNCED, "")

    def it_makes_a_series_deleted_in_google_again_with_its_changed_date(client, google, split):
        series, other = split
        gone = gc.GoogleCalendarGone("deleted")
        with (
            patch.object(GoogleCalendarClient, "update_event", side_effect=gone),
            patch.object(GoogleCalendarClient, "get_event", side_effect=gone),
            patch.object(GoogleCalendarClient, "delete_event", side_effect=gone),
        ):
            _post(client, series, title="Renamed")
        for event in (series, other):
            event.refresh_from_db()
        made = google.made[series.google_event_id]
        assert [line[-15:] for line in made["recurrence"][1:]] == ["20270121T180000"]
        assert (other.google_event_id, other.sync_state) == ("", CommunityEvent.SyncState.PENDING)

    def it_leaves_a_changed_date_that_is_over_alone(client, google, split):
        series, other = split
        with patch("django.utils.timezone.now", return_value=_at(2, 10, 9)):
            series.starts_at, series.ends_at = _at(1, 7, 19), _at(1, 7, 21)
            series.save()
            series.push_to_google()
        other.refresh_from_db()
        assert other.google_event_id == "evt1_2"
        assert [write[0] for write in google.writes] == ["patch"]
        assert not any("20270121" in line for line in google.bodies["evt1"]["recurrence"])

    def it_changes_nothing_while_google_will_not_let_the_date_go(client, google, split):
        series, other = split
        google.writes_fail = 503
        _post(client, series, starts_at="2027-01-07T19:00", ends_at="2027-01-07T21:00")
        for event in (series, other):
            event.refresh_from_db()
        assert (series.sync_state, other.google_event_id) == (CommunityEvent.SyncState.FAILED, "evt1_2")
        google.writes_fail = 0
        call_command("retry_calendar_pushes")
        assert [write[:1] + write[2:] for write in google.writes[:2]] == [("patch", "evt1"), ("delete", "evt1_2")]

    def it_refuses_new_times_when_a_changed_date_has_guests(client, google, split):
        series, _other = split
        google.instances[2]["attendees"] = EXTRAS["attendees"]
        refused = _post(client, series, starts_at="2027-01-07T19:00", ends_at="2027-01-07T21:00")
        assert refused.context["form"].errors["starts_at"] == [gc.TIMES_STAY]
        api = CommunityEventSerializer(
            series, data={"starts_at": _at(1, 7, 19), "ends_at": _at(1, 7, 21)}, partial=True
        )
        assert not api.is_valid()
        assert api.errors["starts_at"] == [gc.TIMES_STAY]
        google.reads_fail = True
        refused = _post(client, series, repeat="none")
        assert refused.context["form"].errors["starts_at"] == [gc.UNREADABLE]
        google.reads_fail = False
        assert _post(client, series, title="Renamed").status_code == 302
        api = CommunityEventSerializer(series, data={"ends_at": series.ends_at}, partial=True)
        assert api.is_valid()

    def it_refuses_new_times_on_the_first_save_too(client, feeds, google, manager, django_capture_on_commit_callbacks):
        _weekly(google)
        google.instances[2] |= {"summary": "Reworded", "attendees": EXTRAS["attendees"]}
        row = _row(feeds["public"], _at(1, 7, 18))
        response = _save(client, row, django_capture_on_commit_callbacks, repeat="none")
        assert response.context["form"].errors["starts_at"] == [gc.TIMES_STAY]
        assert not CommunityEvent.objects.exists()

    def it_keeps_one_copy_of_a_changed_date_when_unpublishing_is_refused(google, manager, split):
        series, other = split
        google.writes_fail = 503
        with pytest.raises(EventUnpublishError, match="Google Calendar"):
            series.unpublish(actor=manager)
        for event in (series, other):
            event.refresh_from_db()
        assert series.is_published
        assert (series.sync_state, other.google_event_id) == (CommunityEvent.SyncState.FAILED, "evt1_2")
        google.writes_fail = 0
        call_command("retry_calendar_pushes")
        assert [write[0] for write in google.writes] == ["patch"]

    def it_deletes_the_series_even_when_google_is_down(google, split):
        series, other = split
        google.writes_fail = 503
        assert series.delete_or_end() is False
        other.refresh_from_db()
        assert (other.google_event_id, other.sync_state) == ("", CommunityEvent.SyncState.PENDING)

    def it_leaves_a_changed_date_off_the_skipped_dates_to_restore(google, manager, split):
        series, other = split
        assert date(2027, 1, 21) not in {row.on for row in series.skip_card_dates()}
        assert series.restore_date(date(2027, 1, 21), by=manager) is False
        assert series.events_kept_on_google() == [other]
        other.delete_or_end()
        series = CommunityEvent.objects.get(pk=series.pk)
        assert date(2027, 1, 21) in {row.on for row in series.skip_card_dates() if row.skipped}
        assert series.restore_date(date(2027, 1, 21), by=manager) is True

    @pytest.mark.parametrize("unpublish", [False, True])
    def it_puts_a_changed_date_back_by_itself_when_its_series_goes(
        client, feeds, google, manager, django_capture_on_commit_callbacks, unpublish
    ):
        _weekly(google)
        google.instances[2]["summary"] = "Reworded"
        _save(client, _row(feeds["public"], _at(1, 7, 18)), django_capture_on_commit_callbacks)
        series = CommunityEvent.objects.get(import_source_uid=UID)
        if unpublish:
            series.unpublish(actor=manager)
        else:
            assert series.delete_or_end() is False
        other = CommunityEvent.objects.get(title="Reworded")
        assert (other.google_event_id, other.sync_state) == ("", CommunityEvent.SyncState.PENDING)
        call_command("retry_calendar_pushes")
        assert [write[:2] for write in google.writes[2:]] == [
            ("delete", PUBLIC_CAL),
            ("delete", PUBLIC_CAL),
            ("insert", PUBLIC_CAL),
        ]
        assert google.made[google.writes[-1][2]]["summary"] == "Reworded"

    def it_hands_discord_the_whole_series_when_it_can_hold_one(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        _weekly(google)
        running = _row(feeds["public"], NOW - timedelta(hours=1), recurrence_id="0", discord_event_id="now")
        _row(feeds["public"], _at(1, 7, 18), recurrence_id="1", discord_event_id="next")
        discord.live = {"now": {}, "next": {}}
        _save(client, running, django_capture_on_commit_callbacks)
        event = CommunityEvent.objects.get()
        assert event.discord_event_id == "next"
        assert discord.live["next"]["recurrence_rule"]["frequency"] == 2

    def it_keeps_an_end_google_gave_the_series(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        _weekly(google, weeks=5, rule="RRULE:FREQ=WEEKLY;UNTIL=20270205T075959Z;BYDAY=TH")
        row = _row(feeds["public"], _at(1, 7, 18), discord_event_id="d0")
        discord.live = {"d0": {}}
        assert "It repeats until Feb 4, 2027." in client.get(_edit_url(row)).content.decode()
        _save(client, row, django_capture_on_commit_callbacks)
        event = CommunityEvent.objects.get()
        assert event.series_ends_on == date(2027, 2, 4)
        assert google.master["recurrence"] == ["RRULE:FREQ=WEEKLY;UNTIL=20270205T075959Z;BYDAY=TH"]
        assert list(discord.live) == ["d0"]
        assert "recurrence_rule" not in discord.live["d0"]

    def it_drops_the_end_when_it_stops_repeating(client, feeds, google, manager, django_capture_on_commit_callbacks):
        _weekly(google, weeks=5, rule="RRULE:FREQ=WEEKLY;COUNT=5;BYDAY=TH")
        row = _row(feeds["public"], _at(1, 7, 18))
        _save(client, row, django_capture_on_commit_callbacks, repeat="none")
        event = CommunityEvent.objects.get()
        assert (event.rrule, event.series_ends_on) == ("", None)
        assert google.writes == [("patch", PUBLIC_CAL, "evt1")]

    def it_refuses_a_start_after_the_series_ends(client, feeds, google, manager, django_capture_on_commit_callbacks):
        _weekly(google, weeks=5, rule="RRULE:FREQ=WEEKLY;COUNT=5;BYDAY=TH")
        row = _row(feeds["public"], _at(1, 7, 18))
        response = _save(
            client, row, django_capture_on_commit_callbacks, starts_at="2027-03-04T18:00", ends_at="2027-03-04T20:00"
        )
        assert response.context["form"].errors["starts_at"] == [
            "This event repeats until Feb 4, 2027. Start on or before it."
        ]

    def it_leaves_a_discord_copy_it_could_not_delete_for_the_nightly_mirror(
        client, feeds, google, discord, manager, django_capture_on_commit_callbacks
    ):
        _weekly(google)
        rows = [
            _row(feeds["public"], _at(1, day, 18), recurrence_id=str(day), discord_event_id=f"d{day}")
            for day in (7, 14)
        ]
        discord.live, discord.deletes_fail = {"d7": {}, "d14": {}}, True
        _save(client, rows[0], django_capture_on_commit_callbacks)
        assert list(CalendarEvent.objects.values_list("discord_event_id", flat=True)) == ["d14"]
        assert _titles(client, "Food Bank") == 1
        discord.deletes_fail = False
        with patch("hub.calendar_service.time.sleep"):
            sync_discord_feed_events()
        assert list(discord.live) == ["d7"]
        assert not CalendarEvent.objects.exists()


def _vevent(start: str, *extra: str, summary: str = "Food Bank", hours: int = 2) -> str:
    end = f"{start[:9]}{int(start[9:11]) + hours:02d}{start[11:]}"
    zone = "TZID=America/Los_Angeles"
    lines = ["BEGIN:VEVENT", f"UID:{UID}", f"DTSTART;{zone}:{start}", f"DTEND;{zone}:{end}", f"SUMMARY:{summary}"]
    return "\r\n".join([*lines, *extra, "END:VEVENT"])


def _ical(*events: str) -> bytes:
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//x//x//EN", *events, "END:VCALENDAR", ""]).encode()


def describe_a_guilds_own_calendar():
    @pytest.fixture
    def guild(client) -> Guild:
        return GuildFactory(calendar_url=GUILD_ICAL, guild_lead=_user(client, "lead").member)

    @pytest.fixture
    def feed():
        with patch("hub.google_takeover.fetch_ical") as fetch, patch("hub.calendar_service.fetch_ical", fetch):
            yield fetch

    def it_becomes_the_guilds_event_on_the_member_calendar_and_the_original_goes(
        client, guild, feed, google, discord, django_capture_on_commit_callbacks
    ):
        feed.return_value = _ical(
            _vevent(
                "20270107T180000",
                "RRULE:FREQ=WEEKLY;BYDAY=TH",
                "EXDATE;TZID=America/Los_Angeles:20270114T180000",
                summary="Textiles Meeting",
            ),
            _vevent(
                "20270122T190000", "RECURRENCE-ID;TZID=America/Los_Angeles:20270121T180000", summary="Textiles Meeting"
            ),
        )
        sync_guild_calendar(guild)
        _save(client, CalendarEvent.objects.order_by("start_dt")[0], django_capture_on_commit_callbacks)
        series = CommunityEvent.objects.get(import_source_uid=UID)
        moved = CommunityEvent.objects.exclude(pk=series.pk).get()
        assert (series.guild, series.event_type) == (guild, TYPE.GUILD_MEETING)
        assert series.skipped_dates == {date(2027, 1, 14), date(2027, 1, 21)}
        assert (moved.guild, moved.starts_at) == (guild, _at(1, 22, 19))
        # Only the member calendar is ever written to, and only with new events.
        assert [write[:2] for write in google.writes] == [("insert", MEMBER_CAL)] * 2
        assert not CalendarEvent.objects.exists()
        sync_guild_calendar(guild)
        assert not CalendarEvent.objects.exists()
        page = client.get(reverse("hub_guild_calendar_events", args=[guild.pk]))
        days = [timezone.localdate(entry.start_dt) for entry in page.context["month_events"]]
        assert days == [date(2027, 1, 7), date(2027, 1, 22), date(2027, 1, 28)]

    def it_makes_one_copy_when_googles_answer_is_lost(client, guild, feed, google, django_capture_on_commit_callbacks):
        row = _row(None, _at(1, 9, 12), guild=guild, source="guild")
        feed.return_value = _ical(_vevent("20270109T120000"))
        google.loses_answer = True
        assert gt.UNREACHABLE in _save(client, row, django_capture_on_commit_callbacks).content.decode()
        assert not CommunityEvent.objects.exists()
        assert _save(client, row, django_capture_on_commit_callbacks, title="Again").status_code == 302
        assert [made["summary"] for made in google.made.values()] == ["Again"]
        assert CommunityEvent.objects.get().google_event_id == next(iter(google.made))

    def it_follows_the_lost_copy_to_the_other_calendar(client, guild, feed, google, django_capture_on_commit_callbacks):
        row = _row(None, _at(1, 9, 12), guild=guild, source="guild")
        feed.return_value = _ical(_vevent("20270109T120000"))
        google.loses_answer = True
        _save(client, row, django_capture_on_commit_callbacks)
        google.writes.clear()
        _save(client, row, django_capture_on_commit_callbacks, google_calendar_target="public")
        made = next(iter(google.made))
        assert google.writes == [("patch", MEMBER_CAL, made), ("move", PUBLIC_CAL, made)]
        assert CommunityEvent.objects.get().google_calendar_id == PUBLIC_CAL

    def it_reads_a_one_off_and_an_all_day_event(client, guild, feed):
        row = _row(None, _at(1, 9, 12), guild=guild, source="guild")
        feed.return_value = _ical(_vevent("20270109T120000"))
        assert client.get(_edit_url(row)).context["event"].event_type == TYPE.COMMUNITY
        feed.return_value = _ical(
            f"BEGIN:VEVENT\r\nUID:{UID}\r\nDTSTART;VALUE=DATE:20270109\r\nDTEND;VALUE=DATE:20270110\r\nEND:VEVENT"
        )
        event = client.get(_edit_url(row)).context["event"]
        assert (event.starts_at, event.ends_at) == (_at(1, 9, 0), _at(1, 9, 23, 59))

    def it_gives_an_event_of_no_length_a_minute(client, guild, feed):
        row = _row(None, _at(1, 9, 12), guild=guild, source="guild")
        feed.return_value = _ical(f"BEGIN:VEVENT\r\nUID:{UID}\r\nDTSTART:20270109T200000Z\r\nEND:VEVENT")
        event = client.get(_edit_url(row)).context["event"]
        assert (event.starts_at, event.ends_at) == (_at(1, 9, 12), _at(1, 9, 12, 1))

    @pytest.mark.parametrize("marked", ["PRIVATE", "confidential"])
    def it_refuses_a_private_event_or_one_private_date(client, guild, feed, marked):
        row = _row(None, _at(1, 7, 18), guild=guild, source="guild")
        weekly = _vevent("20270107T180000", "RRULE:FREQ=WEEKLY;BYDAY=TH")
        moved = "RECURRENCE-ID;TZID=America/Los_Angeles:20270121T180000"
        for answer in (
            _ical(_vevent("20270107T180000", f"CLASS:{marked}", summary="Secret Party")),
            _ical(weekly, _vevent("20270122T190000", moved, f"CLASS:{marked}", summary="Secret Party")),
        ):
            feed.return_value = answer
            page = client.get(_edit_url(row)).content.decode()
            assert gt.PRIVATE in page
            assert "Secret Party" not in page
        feed.return_value = _ical(_vevent("20270107T180000", "CLASS:PUBLIC"))
        assert client.get(_edit_url(row)).context["form"] is not None

    @pytest.mark.parametrize(
        ("answer", "says"),
        [
            (OSError("no route"), gt.UNREACHABLE),
            ([b"not a calendar"], gt.UNREACHABLE),
            ([_ical()], gt.GONE),
            ([_ical(_vevent("20270107T180000", "RDATE;TZID=America/Los_Angeles:20270109T180000"))], gt.UNSUPPORTED),
            (
                [_ical(_vevent("20270107T180000", "RRULE:FREQ=WEEKLY;BYDAY=TH", "RRULE:FREQ=WEEKLY;BYDAY=FR"))],
                gt.UNSUPPORTED,
            ),
        ],
        ids=["unreachable", "not a calendar", "gone", "dates by hand", "two rules"],
    )
    def it_says_why_it_cannot_be_edited(client, guild, feed, answer, says):
        row = _row(None, _at(1, 7, 18), guild=guild, source="guild")
        feed.side_effect = answer
        assert says in client.get(_edit_url(row)).content.decode()
