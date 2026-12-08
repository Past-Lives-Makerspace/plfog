"""Home's Guild Officers tab (#1359): who gets it and where it sits, Next Council Meeting, the notes and the shortcuts."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import CalendarFeed
from hub.calendar_entries import google_calendar_entry_url
from hub.officer_home import NOTES_ON_HOME, clock_range, next_council_meeting, when_label
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership.models import CalendarEvent, CommunityEvent, Member, OrientationBooking
from tests.hq.factories import EventHubFactory
from tests.membership.factories import (
    CommunityEventFactory,
    GuildFactory,
    GuildMeetingNoteAttachmentFactory,
    GuildMeetingNoteFactory,
    GuildStaffMembershipFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
)

pytestmark = pytest.mark.django_db

HOME = reverse("hub_home")


def _user(username: str, **member_fields: Any) -> User:
    """A signed in once User with its auto created Member."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass", email=f"{username}@example.com")
    User.objects.filter(pk=user.pk).update(last_login=timezone.now())
    member = user.member
    for name, value in member_fields.items():
        setattr(member, name, value)
    if member_fields:
        member.save(update_fields=list(member_fields))
    member.sync_user_permissions()
    return user


def _signed_in(client: Client, user: User) -> Member:
    client.login(username=user.username, password="pass")
    return user.member


@pytest.fixture
def lead(client: Client) -> Member:
    member = _signed_in(client, _user("lead", preferred_name="Jordan"))
    GuildFactory(name="Woodshop Guild", guild_lead=member)
    return member


@pytest.fixture
def staffer(client: Client) -> Member:
    member = _signed_in(client, _user("staffer"))
    GuildStaffMembershipFactory(member=member, guild=GuildFactory(name="Metal Guild"))
    return member


@pytest.fixture
def admin(client: Client) -> Member:
    return _signed_in(client, _user("boss", fog_role=Member.FogRole.ADMIN, preferred_name="Felix"))


@pytest.fixture
def plain(client: Client) -> Member:
    return _signed_in(client, _user("plain"))


def _home(client: Client, query: str = "") -> str:
    response = client.get(f"{HOME}{query}")
    assert response.status_code == 200
    return response.content.decode()


def _row(html: str) -> str:
    return html.split('class="pl-tabs"', 1)[1].split("</nav>", 1)[0]


def _tabs(html: str) -> list[str]:
    row = _row(html)
    return [part.split('"', 1)[0] for part in row.split('data-home-tab="')[1:]]


def describe_the_tab_row():
    def it_opens_a_guild_leads_home_on_guild_officers_with_my_home_next(client: Client, lead: Member):
        html = _home(client)
        assert _tabs(html) == ["officers", "mine"]
        assert 'aria-current="page" data-home-tab="officers"' in html
        assert "data-officer-home" in html and 'class="pl-quicklinks"' not in html

    def it_gives_a_staffer_the_same_tabs(client: Client, staffer: Member):
        assert _tabs(_home(client)) == ["officers", "mine"]

    def it_reads_admin_guild_officers_my_home_for_an_admin_and_opens_on_admin(client: Client, admin: Member):
        html = _home(client)
        assert _tabs(html) == ["admin", "officers", "mine"]
        assert "data-admin-home" in html and "data-officer-home" not in html

    def it_shows_an_admin_the_officer_tab_when_asked(client: Client, admin: Member):
        html = _home(client, "?tab=officers")
        assert "data-officer-home" in html and 'aria-current="page" data-home-tab="officers"' in html

    def it_puts_the_row_inside_the_section_picker_reading_1_of_2(client: Client, lead: Member):
        picker = _home(client).split("data-home-tabs", 1)[1].split("data-officer-home", 1)[0]
        assert "pl-tab-picker" in picker and "1 of 2" in picker

    def it_shows_todays_home_on_my_home(client: Client, lead: Member):
        html = _home(client, "?tab=mine")
        assert "data-officer-home" not in html and 'class="pl-quicklinks"' in html
        assert 'aria-current="page" data-home-tab="mine"' in html

    def it_gives_a_plain_member_no_row_and_the_same_home(client: Client, plain: Member):
        for query in ("", "?tab=officers"):
            html = _home(client, query)
            assert "data-home-tab" not in html and "data-officer-home" not in html
            assert 'class="pl-quicklinks"' in html

    def it_gives_an_inactive_member_with_a_staff_row_no_tab(client: Client):
        member = _signed_in(client, _user("former", status=Member.Status.FORMER))
        GuildStaffMembershipFactory(member=member)
        response = client.get(f"{HOME}?tab=officers", follow=True)
        assert b"data-home-tab" not in response.content and b"data-officer-home" not in response.content

    def it_gives_a_guest_account_no_tab(client: Client):
        member = _signed_in(client, _user("guestacct", status=Member.Status.GUEST))
        GuildFactory(guild_lead=member)
        response = client.get(HOME, follow=True)
        assert b"data-home-tab" not in response.content and b"data-officer-home" not in response.content

    def it_drops_the_tab_on_the_next_load_once_the_last_staff_row_goes(client: Client, staffer: Member):
        assert "officers" in _tabs(_home(client))
        staffer.guild_staff_roles.all().delete()
        html = _home(client)
        assert "data-home-tab" not in html and 'class="pl-quicklinks"' in html

    def it_follows_view_as_a_member_for_an_admin(client: Client, admin: Member):
        session = client.session
        session[SESSION_ROLE_KEY] = ROLE_MEMBER
        session.save()
        html = _home(client, "?tab=officers")
        assert "data-home-tab" not in html and "data-officer-home" not in html

    def it_opens_my_home_for_a_tour(client: Client, lead: Member):
        html = _home(client, "?tour=member-welcome")
        assert "data-officer-home" not in html and 'aria-current="page" data-home-tab="mine"' in html

    def it_greets_the_officer_by_name(client: Client, lead: Member):
        html = _home(client)
        assert any(f"Good {part}, Jordan" in html for part in ("morning", "afternoon", "evening"))

    def it_keeps_the_tab_private_and_unstored(client: Client, lead: Member):
        control = client.get(HOME)["Cache-Control"]
        assert "private" in control and "no-store" in control

    def it_shows_an_unlinked_admin_the_officer_tab(client: Client):
        user = User.objects.create_superuser(username="root", email="root@example.com", password="pass")
        Member.objects.filter(user=user).delete()
        client.login(username="root", password="pass")
        html = _home(client, "?tab=officers")
        assert "data-officer-home" in html and 'data-officer-shortcut="guild-' not in html


def _evening(days: int) -> datetime:
    """6:30 pm in Portland, ``days`` from today."""
    return timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=days), time(18, 30)))


def _council_entry(start: datetime, *, title: str = "Guild Council Meeting", **fields: Any) -> CalendarEvent:
    """A General Calendar row as the Google sync writes one, an hour and a half long unless ``end_dt`` says otherwise."""
    feed, _ = CalendarFeed.objects.get_or_create(
        name="General Calendar", defaults={"ical_url": "https://example.test/general.ics"}
    )
    row: dict[str, Any] = {
        "source": CalendarEvent.Source.GENERAL,
        "feed": feed,
        "uid": f"{uuid4().hex}@google.com",
        "title": title,
        "start_dt": start,
        "end_dt": start + timedelta(hours=1, minutes=30),
        "fetched_at": timezone.now(),
    }
    return CalendarEvent.objects.create(**{**row, **fields})


def _lead_meeting(start: datetime, **fields: Any) -> CommunityEvent:
    """A published Guild Lead Meeting event, an hour and a half long."""
    return CommunityEventFactory(
        lead_meeting=True, starts_at=start, ends_at=start + timedelta(hours=1, minutes=30), **fields
    )


def _google_params(url: str) -> dict[str, str]:
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://calendar.google.com/calendar/render"
    return {key: values[0] for key, values in parse_qs(parts.query).items()}


def _calendar_block(html: str) -> str:
    return html.split("data-council-next-calendar", 1)[1].split("</section>", 1)[0]


def describe_next_council_meeting():
    def it_shows_a_general_calendar_entry_naming_the_council_with_its_date_and_time(client: Client, lead: Member):
        start = _evening(3)
        _council_entry(_evening(40))
        _council_entry(start)
        day = timezone.localdate(start)
        assert f"data-council-next-when>{day:%A, %B} {day.day} · 6:30 to 8:00 pm<" in _home(client)

    def it_offers_add_to_my_calendar_for_a_synced_entry(client: Client, lead: Member):
        entry = _council_entry(_evening(3))
        block = _calendar_block(_home(client))
        assert "Add to my calendar" in block and "calendar.google.com" in block
        assert f'href="{reverse("hub_calendar_entry_ics", args=[entry.pk])}"' in block

    def it_builds_the_entrys_google_link_from_its_title_times_place_and_description():
        start = _evening(3)
        entry = _council_entry(start, description="Budget vote.", location="Classroom")
        local = timezone.localtime(start)
        assert _google_params(google_calendar_entry_url(entry)) == {
            "action": "TEMPLATE",
            "text": "Guild Council Meeting",
            "dates": f"{local:%Y%m%d}T183000/{local:%Y%m%d}T200000",
            "ctz": "America/Los_Angeles",
            "details": "Budget vote.",
            "location": "Classroom",
        }

    def it_leaves_out_what_the_entry_does_not_have():
        entry = _council_entry(_evening(3))
        assert set(_google_params(google_calendar_entry_url(entry))) == {"action", "text", "dates", "ctz"}

    def it_shows_a_published_guild_lead_meeting_event_with_its_calendar_links(client: Client, lead: Member):
        start = _evening(5)
        event = _lead_meeting(start)
        html = _home(client)
        day = timezone.localdate(start)
        assert f"data-council-next-when>{day:%A, %B} {day.day} · 6:30 to 8:00 pm<" in html
        block = _calendar_block(html)
        assert "Add to my calendar" in block and "calendar.google.com" in block
        assert f'href="{reverse("hub_event_ics", args=[event.pk])}"' in block

    def it_shows_a_series_at_its_next_date(client: Client, lead: Member):
        # Anchored on the 10th of last month: always the second week, so every month has the date.
        today = timezone.localdate()
        anchor_day = (today.replace(day=1) - timedelta(days=1)).replace(day=10)
        anchor = timezone.make_aware(datetime.combine(anchor_day, time(18, 30)))
        event = _lead_meeting(anchor, recurrence=CommunityEvent.Recurrence.MONTHLY)
        upcoming = next(
            occ
            for occ in event.occurrences_in(today, today + timedelta(days=62))
            if occ + timedelta(hours=1, minutes=30) >= timezone.now()
        )
        day = timezone.localdate(upcoming)
        html = _home(client)
        assert f"data-council-next-when>{day:%A, %B} {day.day} · 6:30 to 8:00 pm<" in html
        assert f'href="{reverse("hub_event_ics", args=[event.pk])}?date={day.isoformat()}"' in html

    def it_shows_a_weekly_series_that_met_yesterday_at_next_weeks_date(client: Client, lead: Member):
        _lead_meeting(_evening(-1), recurrence=CommunityEvent.Recurrence.WEEKLY)
        day = timezone.localdate(_evening(6))
        assert f"data-council-next-when>{day:%A, %B} {day.day} · 6:30 to 8:00 pm<" in _home(client)

    def it_leaves_out_a_series_whose_first_date_is_over_ten_years_away(client: Client, lead: Member):
        _lead_meeting(_evening(3700), recurrence=CommunityEvent.Recurrence.MONTHLY)
        html = _home(client)
        assert "data-council-next-empty" in html and "data-council-next-when" not in html

    def it_never_shows_a_guild_lead_meeting_that_is_not_live(client: Client, lead: Member):
        _lead_meeting(_evening(1), pending=True)
        html = _home(client)
        assert "data-council-next-empty" in html and "data-council-next-when" not in html

    def it_shows_the_soonest_of_a_portal_event_and_a_synced_entry(client: Client, lead: Member):
        _lead_meeting(_evening(10))
        entry = _council_entry(_evening(3))
        assert f'href="{reverse("hub_calendar_entry_ics", args=[entry.pk])}"' in _home(client)
        sooner = _lead_meeting(_evening(1))
        html = _home(client)
        assert f'href="{reverse("hub_event_ics", args=[sooner.pk])}"' in html
        assert reverse("hub_calendar_entry_ics", args=[entry.pk]) not in html

    def it_skips_a_council_meeting_whose_end_has_passed():
        now = timezone.now()
        _council_entry(now - timedelta(hours=2), end_dt=now - timedelta(hours=1))
        CommunityEventFactory(lead_meeting=True, starts_at=now - timedelta(hours=3), ends_at=now - timedelta(hours=1))
        later = _council_entry(_evening(7))
        found = next_council_meeting()
        assert found is not None and found.ics_url == reverse("hub_calendar_entry_ics", args=[later.pk])

    def it_keeps_a_meeting_that_has_started_until_its_end_passes():
        now = timezone.now()
        running = _council_entry(now - timedelta(minutes=30), end_dt=now + timedelta(hours=1))
        event = CommunityEventFactory(
            lead_meeting=True, starts_at=now - timedelta(minutes=20), ends_at=now + timedelta(minutes=40)
        )
        found = next_council_meeting()
        assert found is not None and found.ics_url == reverse("hub_calendar_entry_ics", args=[running.pk])
        running.delete()
        found = next_council_meeting()
        assert found is not None and found.ics_url == reverse("hub_event_ics", args=[event.pk])

    def it_never_shows_a_guilds_own_meeting_or_an_entry_that_does_not_name_the_council(client: Client, lead: Member):
        CommunityEventFactory(starts_at=_evening(1), ends_at=_evening(1) + timedelta(hours=1))
        _council_entry(_evening(2), source=CalendarEvent.Source.GUILD, guild=lead.led_guilds.get(), feed=None)
        _council_entry(_evening(2), title="Potluck Night")
        html = _home(client)
        assert "data-council-next-empty" in html and "data-council-next-when" not in html

    def it_counts_the_google_echo_of_a_pushed_portal_event_once(client: Client, lead: Member):
        start = _evening(5)
        event = _lead_meeting(start, pushed=True, title="Council zq Monthly Meeting")
        # A minute off, so only the echo rule, not the tie on the start, keeps the copy out.
        echo = _council_entry(start - timedelta(minutes=1), title=event.title, uid=event.google_ical_uid)
        html = _home(client)
        assert html.count("data-council-next-when") == 1
        assert f'href="{reverse("hub_event_ics", args=[event.pk])}"' in html
        assert reverse("hub_calendar_entry_ics", args=[echo.pk]) not in html

    def it_says_so_in_one_line_with_none_upcoming(client: Client, lead: Member):
        _council_entry(timezone.now() - timedelta(days=2))
        html = _home(client)
        assert "data-council-next-empty>No Council Meeting is scheduled yet.<" in html
        assert "data-council-next-calendar" not in html

    def it_words_an_all_day_entry_as_its_date_alone(client: Client, lead: Member):
        day = timezone.localdate() + timedelta(days=4)
        start = timezone.make_aware(datetime.combine(day, time.min))
        entry = _council_entry(start, title="Council Retreat", all_day=True, end_dt=start + timedelta(days=1))
        assert f"data-council-next-when>{day:%A, %B} {day.day}<" in _home(client)
        next_day = day + timedelta(days=1)
        assert _google_params(google_calendar_entry_url(entry))["dates"] == f"{day:%Y%m%d}/{next_day:%Y%m%d}"
        assert f"DTSTART;VALUE=DATE:{day:%Y%m%d}\r\nDTEND;VALUE=DATE:{next_day:%Y%m%d}" in entry.ics_document()

    def it_downloads_the_entrys_ics_for_a_signed_in_member(client: Client, lead: Member):
        entry = _council_entry(_evening(3), description="Budget vote.", location="Classroom")
        response = client.get(reverse("hub_calendar_entry_ics", args=[entry.pk]))
        assert response.status_code == 200
        assert response["Content-Type"] == "text/calendar; charset=utf-8"
        assert response["Content-Disposition"] == f'attachment; filename="calendar-entry-{entry.pk}.ics"'
        body = response.content.decode()
        assert body.startswith("BEGIN:VCALENDAR\r\n") and body.count("BEGIN:VEVENT") == 1
        assert f"UID:{entry.uid}" in body and "SUMMARY:Guild Council Meeting" in body
        assert f"DTSTART:{entry.start_dt.astimezone(UTC):%Y%m%dT%H%M%SZ}" in body
        assert "DESCRIPTION:Budget vote." in body and "LOCATION:Classroom" in body
        assert client.get(reverse("hub_calendar_entry_ics", args=[entry.pk + 1])).status_code == 404

    def it_sends_a_signed_out_visitor_to_sign_in(client: Client):
        entry = _council_entry(_evening(3))
        response = client.get(reverse("hub_calendar_entry_ics", args=[entry.pk]))
        assert response.status_code == 302 and "login" in response["Location"]

    def it_reads_the_calendar_in_two_queries(client: Client, lead: Member, django_assert_max_num_queries):
        _council_entry(_evening(3))
        _lead_meeting(_evening(5))
        _home(client)  # warm the session and the site settings
        with django_assert_max_num_queries(60) as captured:
            _home(client)
        # The entry read carries the pushed uids as a subquery, so the two are one query each.
        entry_reads = [q["sql"] for q in captured.captured_queries if "membership_calendarevent" in q["sql"]]
        event_reads = [q["sql"] for q in captured.captured_queries if "lead_meeting" in q["sql"]]
        assert len(entry_reads) == 1 and len(event_reads) == 1

    def it_words_a_meeting_by_its_day_and_times():
        assert when_label(date(2026, 12, 17), time(18, 30), time(20)) == "Thursday, December 17 · 6:30 to 8:00 pm"
        assert when_label(date(2026, 12, 17), None, None) == "Thursday, December 17"

    def it_words_the_times_without_a_dash():
        assert clock_range(time(18, 30), time(20)) == "6:30 to 8:00 pm"
        assert clock_range(time(11, 30), time(13)) == "11:30 am to 1:00 pm"
        assert clock_range(time(0, 15), None) == "12:15 am"


def describe_council_meeting_notes():
    def it_is_a_disclosure_with_title_hint_and_chevron_open_on_load(client: Client, lead: Member):
        html = _home(client)
        notes = html.split('<details class="pl-disclosure pl-officer-notes"', 1)[1].split("</summary>", 1)[0]
        assert notes.startswith(' id="council-notes" open data-council-notes>')
        assert "pl-disclosure__title" in notes and "Guild officers and admins only" in notes
        assert 'class="pl-disclosure__chevron"' in notes

    def it_lists_council_notes_newest_meeting_first_with_everything_on_them(client: Client, lead: Member):
        poster = _user("daisy", preferred_name="Daisy")
        older = GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 10, 6), title="October zq")
        newer = GuildMeetingNoteFactory(
            guild=None,
            meeting_date=date(2026, 11, 19),
            title="November zq",
            body="- **Vendor** tables",
            created_by=poster,
        )
        GuildMeetingNoteAttachmentFactory(note=newer, label="Budget sheet", url="https://docs.example.com/budget")
        GuildMeetingNoteAttachmentFactory(note=newer, file_doc=True, label="Slides")
        html = _home(client)
        assert html.index(f'data-council-note="{newer.pk}"') < html.index(f'data-council-note="{older.pk}"')
        note = html.split(f'data-council-note="{newer.pk}"', 1)[1].split("</article>", 1)[0]
        assert "Thursday, November 19, 2026 · posted by Daisy" in note
        assert "<strong>Vendor</strong>" in note
        assert 'href="https://docs.example.com/budget"' in note and "data-council-note-link" in note
        assert "data-council-note-file" in note and ">Slides<" in note
        assert f'href="{reverse("hub_council_note_edit", args=[newer.pk])}"' in note
        assert "data-council-note-delete" in note

    def it_never_lists_a_guilds_notes(client: Client, lead: Member):
        guild_note = GuildMeetingNoteFactory(guild=lead.led_guilds.first(), title="Guild only zq")
        html = _home(client)
        assert f'data-council-note="{guild_note.pk}"' not in html and "data-council-notes-empty" in html

    def it_shows_the_newest_few_and_links_all_of_them(client: Client, lead: Member):
        for day in range(NOTES_ON_HOME + 2):
            GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 1, day + 1))
        html = _home(client)
        assert html.count("data-council-note=") == NOTES_ON_HOME
        assert (
            f'href="{reverse("hub_council_notes")}" data-council-notes-all>All Council Notes ({NOTES_ON_HOME + 2}) →<'
            in html
        )

    def it_has_no_all_link_while_every_note_shows(client: Client, lead: Member):
        GuildMeetingNoteFactory(guild=None)
        assert "data-council-notes-all" not in _home(client)

    def it_offers_add_notes(client: Client, lead: Member):
        assert (
            f'href="{reverse("hub_council_note_add")}" class="pl-btn pl-btn--primary" data-council-note-add'
            in _home(client)
        )

    def it_reads_the_notes_in_a_fixed_number_of_queries(client: Client, lead: Member, django_assert_max_num_queries):
        for day in range(NOTES_ON_HOME):
            note = GuildMeetingNoteFactory(guild=None, meeting_date=date(2026, 2, day + 1), created_by=lead.user)
            GuildMeetingNoteAttachmentFactory(note=note)
        _home(client)  # warm the session and the site settings
        with django_assert_max_num_queries(60) as captured:
            _home(client)
        note_queries = [q for q in captured.captured_queries if "guildmeetingnote" in q["sql"]]
        assert len(note_queries) == 3  # the notes with their posters, every attachment, and the total for the All link


def describe_officer_shortcuts():
    def it_links_each_guild_the_officer_runs(client: Client, lead: Member):
        guild = lead.led_guilds.first()
        GuildStaffMembershipFactory(member=lead, guild=GuildFactory(name="Ceramics Guild"))
        html = _home(client)
        assert f'href="{reverse("hub_guild_detail", args=[guild.slug])}" class="pl-officer-shortcuts__tile"' in html
        assert html.count('data-officer-shortcut="guild-') == 2

    def it_links_the_hq_only_while_one_is_open(client: Client, lead: Member):
        EventHubFactory(title="Closed HQ zq")
        assert 'data-officer-shortcut="hq"' not in _home(client)
        hub = EventHubFactory(title="Holiday Bizarre HQ", is_open=True)
        html = _home(client)
        assert (
            f'href="{reverse("hq:page", args=[hub.slug])}" class="pl-officer-shortcuts__tile" data-officer-shortcut="hq"'
            in html
        )

    def it_counts_the_orientation_requests_waiting(client: Client, lead: Member):
        tile = 'data-officer-shortcut="orientation-requests">Orientation requests<small>'
        assert f"{tile}none waiting</small>" in _home(client)
        guild = lead.led_guilds.get()
        starts = timezone.now() + timedelta(days=2)
        for _ in range(2):
            slot = OrientationSlotFactory(guild=guild, starts_at=starts, ends_at=starts + timedelta(hours=1))
            OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)
        # Another guild's request waits on its own lead, never this one.
        other = OrientationSlotFactory(guild=GuildFactory(), starts_at=starts, ends_at=starts + timedelta(hours=1))
        OrientationBookingFactory(slot=other, status=OrientationBooking.Status.REQUESTED)
        assert f"{tile}2 waiting</small>" in _home(client)
        assert f'href="{reverse("hub_orientations")}?view=bookings&amp;show=reply"' in _home(client)

    def it_links_the_running_a_guild_help_category(client: Client, lead: Member):
        assert f'href="{reverse("hub_help_category", args=["running-a-guild"])}"' in _home(client)
