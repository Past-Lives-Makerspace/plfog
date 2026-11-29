"""Home's Guild Officers tab (#1359): who gets it and where it sits, Next Council Meeting, the notes and the shortcuts."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from hub.officer_home import NOTES_ON_HOME, clock_range, next_council_meeting, when_label
from hub.view_as import ROLE_MEMBER, SESSION_ROLE_KEY
from membership.models import CommunityEvent, Member, OrientationBooking
from tests.hq.factories import EventHubFactory
from tests.membership.factories import (
    CommunityEventFactory,
    GuildFactory,
    GuildMeetingNoteAttachmentFactory,
    GuildMeetingNoteFactory,
    GuildStaffMembershipFactory,
    MeetingFactory,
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


def describe_next_council_meeting():
    def it_shows_the_soonest_council_meeting_with_its_date_and_time(client: Client, lead: Member):
        soon = timezone.localdate() + timedelta(days=3)
        MeetingFactory(guild=None, scheduled_date=soon + timedelta(days=30), scheduled_time=time(18, 30))
        MeetingFactory(guild=None, scheduled_date=soon, scheduled_time=time(18, 30), scheduled_end_time=time(20))
        html = _home(client)
        assert f"data-council-next-when>{soon:%A, %B} {soon.day} · 6:30 to 8:00 pm<" in html

    def it_never_shows_a_guilds_own_meeting(client: Client, lead: Member):
        MeetingFactory(scheduled_date=timezone.localdate() + timedelta(days=1), scheduled_time=time(18))
        html = _home(client)
        assert "data-council-next-empty" in html and "data-council-next-when" not in html

    def it_says_so_in_one_line_with_none_upcoming(client: Client, lead: Member):
        MeetingFactory(guild=None, scheduled_date=timezone.localdate() - timedelta(days=2))
        html = _home(client)
        assert "data-council-next-empty>No Council Meeting is scheduled yet.<" in html
        assert "data-council-next-calendar" not in html

    def it_offers_add_to_my_calendar_from_its_live_event(client: Client, lead: Member):
        when = timezone.localdate() + timedelta(days=5)
        event = CommunityEventFactory(
            lead_meeting=True,
            starts_at=timezone.make_aware(datetime.combine(when, time(18, 30))),
            ends_at=timezone.make_aware(datetime.combine(when, time(20))),
        )
        MeetingFactory(
            guild=None,
            scheduled_date=when,
            scheduled_time=time(18, 30),
            event=event,
            event_occurrence=when,
            owns_event=True,
        )
        html = _home(client)
        block = html.split("data-council-next-calendar", 1)[1].split("</section>", 1)[0]
        assert "Add to my calendar" in block
        assert "calendar.google.com" in block
        assert f'href="{reverse("hub_event_ics", args=[event.pk])}"' in block

    def it_leaves_the_calendar_off_while_the_event_is_not_live(client: Client, lead: Member):
        when = timezone.localdate() + timedelta(days=5)
        event = CommunityEventFactory(lead_meeting=True, moderation_state=CommunityEvent.ModerationState.PENDING)
        MeetingFactory(guild=None, scheduled_date=when, scheduled_time=time(18), event=event, event_occurrence=when)
        html = _home(client)
        assert "data-council-next-when" in html and "data-council-next-calendar" not in html

    def it_skips_a_meeting_from_earlier_today_that_is_over():
        today = timezone.localdate()
        MeetingFactory(guild=None, scheduled_date=today, scheduled_time=time(9), scheduled_end_time=time(10))
        later = MeetingFactory(guild=None, scheduled_date=today + timedelta(days=7), scheduled_time=time(18))
        noon = timezone.make_aware(datetime.combine(today, time(12)))
        found = next_council_meeting(noon)
        assert found is not None and found.meeting == later

    def it_keeps_a_started_meeting_with_no_end_time_for_the_rest_of_its_day():
        today = timezone.localdate()
        meeting = MeetingFactory(guild=None, scheduled_date=today, scheduled_time=time(18, 30), scheduled_end_time=None)
        found = next_council_meeting(timezone.make_aware(datetime.combine(today, time(18, 45))))
        assert found is not None and found.meeting == meeting

    def it_keeps_an_untimed_meeting_dated_today():
        today = timezone.localdate()
        meeting = MeetingFactory(guild=None, scheduled_date=today, scheduled_time=None)
        found = next_council_meeting(timezone.make_aware(datetime.combine(today, time(23))))
        assert found is not None and found.meeting == meeting and found.when == f"{today:%A, %B} {today.day}"

    def it_words_the_times_without_a_dash():
        assert clock_range(time(18, 30), time(20)) == "6:30 to 8:00 pm"
        assert clock_range(time(11, 30), time(13)) == "11:30 am to 1:00 pm"
        assert clock_range(time(0, 15), None) == "12:15 am"

    def it_refuses_an_undated_meeting():
        with pytest.raises(ValueError, match="undated"):
            when_label(MeetingFactory(guild=None, scheduled_date=None))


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
