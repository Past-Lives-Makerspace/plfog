"""The Council Reminders page (#1737): who may open it, the table, and adding, editing and deleting a reminder."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.models import CalendarFeed
from core.search import GATES
from hub.view_as import has_council_secretary_access
from membership.models import AdminCapability, AnnouncementDraft, CalendarEvent, CouncilReminder, Member
from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

PAGE = reverse("hub_council_reminders")
ADD = reverse("hub_council_reminder_add")
HOME_OFFICERS = reverse("hub_home") + "?tab=officers"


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
def secretary(client: Client) -> Member:
    member = _signed_in(client, _user("secretary"))
    GuildFactory(name="Woodshop Guild", guild_lead=member)
    member.admin_capabilities.create(capability=AdminCapability.Capability.COUNCIL_SECRETARY)
    return member


@pytest.fixture
def admin(client: Client) -> Member:
    return _signed_in(client, _user("boss", fog_role=Member.FogRole.ADMIN))


@pytest.fixture
def lead(client: Client) -> Member:
    member = _signed_in(client, _user("lead"))
    GuildFactory(name="Metal Guild", guild_lead=member)
    return member


def _council_entry(days_ahead: int = 10) -> CalendarEvent:
    feed, _ = CalendarFeed.objects.get_or_create(
        name="General Calendar", defaults={"ical_url": "https://example.test/general.ics"}
    )
    start = timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=days_ahead), time(18, 30)))
    return CalendarEvent.objects.create(
        source=CalendarEvent.Source.GENERAL,
        feed=feed,
        uid=f"{uuid4().hex}@google.com",
        title="Guild Council Meeting",
        start_dt=start,
        end_dt=start + timedelta(hours=1, minutes=30),
        fetched_at=timezone.now(),
    )


def _page(client: Client) -> str:
    response = client.get(PAGE)
    assert response.status_code == 200
    return response.content.decode()


def describe_who_may_open_it():
    def it_sends_a_signed_out_visitor_to_sign_in(client: Client):
        response = client.get(PAGE)
        assert response.status_code == 302
        assert "login" in response["Location"]

    def it_refuses_a_guild_lead_without_the_permission(client: Client, lead: Member):
        assert client.get(PAGE).status_code == 403
        assert (
            client.post(ADD, {"add-channel": "email", "add-days_before": "2", "add-send_time": "09:00"}).status_code
            == 403
        )
        assert CouncilReminder.objects.count() == 3

    def it_opens_for_the_council_secretary(client: Client, secretary: Member):
        assert "Council Reminders" in _page(client)

    def it_opens_for_an_admin(client: Client, admin: Member):
        assert "Council Reminders" in _page(client)

    def it_answers_the_template_and_search_test_the_same_way(rf: RequestFactory, secretary: Member, lead: Member):
        for member, expected in ((secretary, True), (lead, False)):
            request = rf.get(PAGE)
            request.user = member.user
            assert has_council_secretary_access(request) is expected
            assert GATES["council-secretary"](request) is expected


def describe_the_table():
    def it_lists_the_shipped_reminders_with_the_next_meeting(client: Client, secretary: Member):
        _council_entry()
        html = _page(client)
        assert "Next meeting: <strong>" in html
        assert html.count("data-council-reminder=") == 3
        assert '<span class="hub-pill" data-council-reminder-channel>Email</span>' in html
        assert "3 days before at 10:00 am" in html
        assert "The day of at 12:00 pm" in html
        assert "+ Add Reminder" in html
        assert "Discord (#leadership-general)" in html

    def it_says_when_no_meeting_is_on_the_calendar(client: Client, secretary: Member):
        html = _page(client)
        assert "data-council-reminders-next>No council meeting is on the calendar" in html
        assert "No meeting on the calendar" in html

    def it_says_council_meetings_go_unannounced_with_no_reminders(client: Client, secretary: Member):
        CouncilReminder.objects.all().delete()
        html = _page(client)
        assert "No reminders. Council meetings will go unannounced." in html
        assert "data-council-reminders-table" not in html


def describe_adding():
    def it_adds_a_reminder(client: Client, secretary: Member):
        response = client.post(ADD, {"add-channel": "email", "add-days_before": "7", "add-send_time": "09:30"})
        assert response.status_code == 302
        assert response["Location"] == PAGE
        assert CouncilReminder.objects.filter(channel="email", days_before=7, send_time=time(9, 30)).exists()

    def it_refuses_more_than_thirty_days_and_reopens_the_modal(client: Client, secretary: Member):
        response = client.post(ADD, {"add-channel": "email", "add-days_before": "31", "add-send_time": "09:30"})
        assert response.status_code == 200
        html = response.content.decode()
        assert "$dispatch('open-modal', 'council-reminder-add')" in html
        assert "less than or equal to 30" in html
        assert CouncilReminder.objects.count() == 3

    def it_refuses_a_second_reminder_sent_the_same_way_at_the_same_time(client: Client, secretary: Member):
        response = client.post(ADD, {"add-channel": "email", "add-days_before": "3", "add-send_time": "10:00"})
        assert response.status_code == 200
        assert "There is already a reminder sent that way at that time." in response.content.decode()
        assert CouncilReminder.objects.count() == 3

    def it_never_answers_a_get(client: Client, secretary: Member):
        assert client.get(ADD).status_code == 405


def describe_editing():
    def it_saves_a_change(client: Client, admin: Member):
        reminder = CouncilReminder.objects.get(days_before=0)
        prefix = f"r{reminder.pk}"
        response = client.post(
            reverse("hub_council_reminder_edit", args=[reminder.pk]),
            {f"{prefix}-channel": "discord", f"{prefix}-days_before": "1", f"{prefix}-send_time": "18:00"},
        )
        assert response.status_code == 302
        reminder.refresh_from_db()
        assert (reminder.days_before, reminder.send_time) == (1, time(18, 0))

    def it_reopens_its_own_modal_when_refused(client: Client, admin: Member):
        reminder = CouncilReminder.objects.get(days_before=0)
        prefix = f"r{reminder.pk}"
        response = client.post(
            reverse("hub_council_reminder_edit", args=[reminder.pk]),
            {f"{prefix}-channel": "discord", f"{prefix}-days_before": "", f"{prefix}-send_time": "18:00"},
        )
        assert response.status_code == 200
        assert f"$dispatch('open-modal', 'council-reminder-edit-{reminder.pk}')" in response.content.decode()
        reminder.refresh_from_db()
        assert reminder.days_before == 0

    def it_answers_404_for_a_reminder_that_is_gone(client: Client, admin: Member):
        assert client.post(reverse("hub_council_reminder_edit", args=[999999]), {}).status_code == 404


def describe_deleting():
    def it_deletes_a_reminder_after_the_confirm(client: Client, secretary: Member):
        reminder = CouncilReminder.objects.get(days_before=0)
        html = _page(client)
        assert f"council-reminder-delete-{reminder.pk}" in html
        response = client.post(reverse("hub_council_reminder_delete", args=[reminder.pk]))
        assert response.status_code == 302
        assert not CouncilReminder.objects.filter(pk=reminder.pk).exists()

    def it_never_deletes_on_a_get(client: Client, secretary: Member):
        reminder = CouncilReminder.objects.get(days_before=0)
        assert client.get(reverse("hub_council_reminder_delete", args=[reminder.pk])).status_code == 405
        assert CouncilReminder.objects.filter(pk=reminder.pk).exists()


def describe_the_guild_officers_tab_link():
    def it_shows_reminders_to_the_council_secretary(client: Client, secretary: Member):
        html = client.get(HOME_OFFICERS).content.decode()
        assert "data-council-reminders-link" in html

    def it_hides_reminders_from_a_lead_without_the_permission(client: Client, lead: Member):
        html = client.get(HOME_OFFICERS).content.decode()
        assert "data-council-next" in html
        assert "data-council-reminders-link" not in html


COMPOSE = reverse("hub_compose")
SEND = reverse("hub_compose_send")


def _send(client: Client, audience: str) -> Any:
    return client.post(
        SEND,
        {
            "audience": audience,
            "body": "<p>Council Thursday.</p>",
            "send_email": "on",
            "discord_channel": "none",
            "mention": "none",
            "draft_pk": "",
        },
    )


@pytest.fixture
def lone_secretary(client: Client) -> Member:
    """A Council Secretary who leads, staffs and teaches nothing, and is no admin."""
    member = _signed_in(client, _user("lonesecretary"))
    member.admin_capabilities.create(capability=AdminCapability.Capability.COUNCIL_SECRETARY)
    return member


def describe_email_council_members():
    def it_links_the_composer_locked_to_guild_leads(client: Client, secretary: Member):
        html = _page(client)
        assert f'href="{COMPOSE}?audience=leads&lock=1"' in html
        assert "Email Council Members</a>" in html

    def it_opens_the_locked_composer_for_a_secretary_who_is_not_an_admin(client: Client, lone_secretary: Member):
        response = client.get(f"{COMPOSE}?audience=leads&lock=1")
        assert response.status_code == 200
        html = response.content.decode()
        assert "Email Council Members" in html
        assert "Council Members (every guild lead and staffer)" in html
        assert "This goes to every guild lead and staffer." in html
        assert '<input type="hidden" name="audience" value="leads">' in html
        assert '<input type="hidden" name="lock" value="1">' in html

    def it_offers_guild_leads_and_nothing_admin_only_unlocked(client: Client, lone_secretary: Member):
        html = client.get(f"{COMPOSE}?audience=leads").content.decode()
        assert '<option value="leads"' in html
        assert '<option value="site"' not in html and '<option value="instructor"' not in html

    def it_sends_to_guild_leads_for_a_secretary(client: Client, lone_secretary: Member):
        _send(client, "leads")
        draft = AnnouncementDraft.objects.get()
        assert draft.audience == AnnouncementDraft.Audience.LEADS
        assert draft.sent_at is not None

    def it_still_refuses_everyone_and_all_instructors_to_a_secretary(client: Client, lone_secretary: Member):
        assert _send(client, "site").status_code == 403
        assert _send(client, "instructor").status_code == 403
        assert AnnouncementDraft.objects.count() == 0

    def it_refuses_guild_leads_to_a_lead_without_the_permission(client: Client, lead: Member):
        assert _send(client, "leads").status_code == 403
        assert AnnouncementDraft.objects.count() == 0
        assert '<option value="leads"' not in client.get(f"{COMPOSE}?audience=leads&lock=1").content.decode()

    def it_turns_away_a_member_who_neither_composes_nor_keeps_the_council(client: Client):
        _signed_in(client, _user("plainmember"))
        response = client.get(f"{COMPOSE}?audience=leads&lock=1")
        assert response.status_code == 302
        assert AnnouncementDraft.objects.count() == 0
