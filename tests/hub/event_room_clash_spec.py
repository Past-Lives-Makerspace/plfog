"""BDD specs for what the event forms, the review queue, a room's schedule and the events API say about a clash (#1952).

The rule itself is ``tests/membership/room_clashes_spec.py``; here it is each page that asks it. A refused
save keeps everything typed, and the live check never writes, never leaks and is refused to strangers.
"""

from __future__ import annotations

from datetime import timedelta

from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.models import SiteConfiguration
from membership.models import AdminCapability, CommunityEvent, Equipment, EquipmentReservation, Member
from membership.services.room_clashes import ROOM_FREE
from tests.membership.factories import GuildFactory, LocationFactory, MembershipPlanFactory
from classes.spec.room_uses import a_booking, a_class, a_room, an_event, at, label, the_day

pytestmark = pytest.mark.django_db

State = CommunityEvent.ModerationState
TITLE = "Visual Arts is taken from 7:00 PM to 9:00 PM."


@pytest.fixture(autouse=True)
def _no_sends():
    with patch.object(CommunityEvent, "publish"), patch.object(CommunityEvent, "_emit_submitted"):
        yield


@pytest.fixture
def area():
    return LocationFactory(name="Visual Arts")


@pytest.fixture
def taken(area):
    return a_class(area, at(19), at(21))


def _user(client: Client, username: str, *, role: str = Member.FogRole.MEMBER, capability: str = "") -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.fog_role = role
    member.status = Member.Status.ACTIVE
    member.save()
    member.sync_user_permissions()
    if capability:
        member.admin_capabilities.create(capability=capability)
    client.login(username=username, password="pass")
    return user


@pytest.fixture
def admin(client):
    return _user(client, "pepper", role=Member.FogRole.ADMIN)


def _payload(area, start=None, end=None, **overrides) -> dict:
    return {
        "title": "Ink Social",
        "starts_at": f"{start or at(18):%Y-%m-%dT%H:%M}",
        "ends_at": f"{end or at(21):%Y-%m-%dT%H:%M}",
        "area": area.pk,
        "description": "Bring paper.",
        "repeat": "none",
        **overrides,
    }


def _messages(response) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _policy(policy: str) -> None:
    config = SiteConfiguration.load()
    config.member_event_policy = policy
    config.save()


def describe_the_three_event_forms():
    def _urls():
        guild = GuildFactory()
        return [
            reverse("hub_event_add"),
            reverse("hub_guild_event_add", args=[guild.pk]),
            reverse("hub_propose_event"),
        ]

    @pytest.mark.parametrize("form", [0, 1, 2])
    def it_refuses_a_taken_location_and_keeps_what_was_typed(client, admin, area, taken, form):
        _policy(SiteConfiguration.MemberEventPolicy.OPEN)
        response = client.post(_urls()[form], _payload(area))
        html = response.content.decode()
        assert response.status_code == 200
        assert 'data-room-clash="taken"' in html
        assert TITLE in html
        assert f"{label()}, 7:00 PM to 9:00 PM · Class" in html
        assert 'value="Ink Social"' in html
        assert not CommunityEvent.objects.exists()

    @pytest.mark.parametrize("form", [0, 1, 2])
    def it_saves_beside_something_open_and_says_so(client, admin, area, form):
        _policy(SiteConfiguration.MemberEventPolicy.OPEN)
        a_class(area, at(19), at(21), space_open=True)
        response = client.post(_urls()[form], _payload(area))
        assert response.status_code == 302
        assert CommunityEvent.objects.get().area == area
        assert any(said.startswith("You would share the Visual Arts from 7:00 PM") for said in _messages(response))

    @pytest.mark.parametrize("form", [0, 1, 2])
    def it_says_it_was_taken_when_somebody_got_there_between_the_check_and_the_save(client, admin, area, taken, form):
        _policy(SiteConfiguration.MemberEventPolicy.OPEN)
        with patch.object(CommunityEvent, "check_room", return_value=ROOM_FREE):
            response = client.post(_urls()[form], _payload(area))
        assert response.status_code == 200
        assert TITLE in response.content.decode()
        assert not CommunityEvent.objects.exists()

    def it_refuses_a_member_proposal_too(client, area, taken):
        _policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        _user(client, "plover")
        assert TITLE in client.post(reverse("hub_propose_event"), _payload(area)).content.decode()
        client.post(reverse("hub_propose_event"), _payload(area, at(10), at(12)))
        assert CommunityEvent.objects.get().moderation_state == State.PENDING

    def it_finds_a_clash_on_a_later_date_of_a_series(client, admin, area):
        a_class(area, at(19, plus=14), at(21, plus=14))
        html = client.post(reverse("hub_event_add"), _payload(area, repeat="weekly")).content.decode()
        assert "Visual Arts is taken on 1 date of this event." in html
        assert 'data-room-clash="taken"' in html


def describe_editing_an_event():
    def it_saves_a_new_title_on_one_that_already_overlaps(client, admin, area, taken):
        event = an_event(area, at(18), at(20), community=True)
        response = client.post(reverse("hub_event_edit", args=[event.pk]), _payload(area, at(18), at(20)))
        assert response.status_code == 302
        event.refresh_from_db()
        assert event.title == "Ink Social"

    def it_saves_a_new_title_when_the_stored_times_carry_seconds(client, admin, area, taken):
        ends_at = at(20) - timedelta(seconds=1)
        event = an_event(area, at(18), ends_at, community=True)
        response = client.post(reverse("hub_event_edit", args=[event.pk]), _payload(area, at(18), ends_at))
        assert response.status_code == 302
        event.refresh_from_db()
        assert event.title == "Ink Social"

    def it_refuses_to_move_one_onto_a_taken_time(client, admin, area, taken):
        event = an_event(area, at(10), at(12), community=True)
        response = client.post(reverse("hub_event_edit", args=[event.pk]), _payload(area))
        assert TITLE in response.content.decode()
        event.refresh_from_db()
        assert event.starts_at == at(10)

    def it_refuses_to_publish_a_draft_onto_a_taken_time(client, admin, area, taken):
        event = an_event(area, at(18), at(21), moderation_state=State.DRAFT, community=True)
        response = client.post(reverse("hub_event_edit", args=[event.pk]), _payload(area))
        assert TITLE in response.content.decode()
        event.refresh_from_db()
        assert event.moderation_state == State.DRAFT

    def it_lets_a_declined_one_be_edited_whatever_is_there(client, admin, area, taken):
        event = an_event(area, at(10), at(12), declined=True, community=True)
        assert client.post(reverse("hub_event_edit", args=[event.pk]), _payload(area)).status_code == 302

    def it_refuses_to_restore_a_date_somebody_took(client, admin, area):
        series = an_event(area, at(18), at(20), recurrence="weekly", community=True)
        series.skip_dates(the_day(7), the_day(7), by=None)
        a_class(area, at(18, plus=7), at(20, plus=7))
        url = reverse("hub_event_skip_dates", args=[series.pk])
        response = client.post(url, {"action": "restore", "first": the_day(7).isoformat()})
        assert _messages(response)[0].startswith("Visual Arts is taken from 6:00 PM to 8:00 PM")
        assert series.skips.count() == 1

    def it_refuses_to_approve_a_proposal_whose_time_is_gone(client, admin, area, taken):
        event = an_event(area, at(18), at(20), moderation_state=State.CHANGES_REQUESTED, community=True)
        response = client.post(reverse("hub_event_review_decision", args=[event.pk]) + "?decision=approve")
        assert _messages(response)[0].startswith("Visual Arts is taken")
        event.refresh_from_db()
        assert event.moderation_state == State.CHANGES_REQUESTED


def describe_the_live_check():
    def _ask(client, room, url="hub_event_room_check", args=(), *, start=None, end=None, **fields):
        return client.get(reverse(url, args=args), {**_payload(room, start, end), **fields})

    def it_shows_what_a_save_would_refuse_and_writes_nothing(client, admin, area, taken):
        html = _ask(client, area).content.decode()
        assert TITLE in html
        assert 'role="alert"' in html
        assert not CommunityEvent.objects.exists()

    def it_shows_nothing_when_the_location_is_free(client, admin, area, taken):
        assert _ask(client, area, start=at(10), end=at(12)).content.decode().strip() == ""

    @pytest.mark.parametrize(
        "fields",
        [{"area": ""}, {"area": "x"}, {"starts_at": ""}, {"ends_at": ""}, {"ends_at": "2020-01-01T10:00"}],
    )
    def it_shows_nothing_until_there_is_a_location_and_a_time(client, admin, area, taken, fields):
        assert _ask(client, area, **fields).content.decode().strip() == ""

    def it_shows_nothing_for_a_repeat_that_makes_no_sense(client, admin, area, taken):
        response = _ask(client, area, repeat="custom", repeat_unit="WEEKLY", repeat_interval="0")
        assert response.content.decode().strip() == ""

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            ("2027-03-10T18:00", "9999-12-31T23:00"),
            ("9999-12-31T22:00", "9999-12-31T23:00"),
            ("0001-01-01T00:00", "0001-01-01T01:00"),
            ("2027-13-45T18:00", "soon"),
        ],
    )
    @pytest.mark.parametrize("repeat", ["none", "weekly"])
    def it_answers_an_absurd_time_with_nothing(client, admin, area, taken, start, end, repeat):
        response = _ask(client, area, starts_at=start, ends_at=end, repeat=repeat)
        assert (response.status_code, response.content.decode().strip()) == (200, "")

    def it_asks_about_every_time_of_a_proposal_going_in_again(client, area, taken):
        _policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        author = _user(client, "plover")
        event = an_event(
            area, at(18), at(21), community=True, moderation_state=State.CHANGES_REQUESTED, submitted_by=author
        )
        assert TITLE in _ask(client, area, "hub_saved_event_room_check", [event.pk]).content.decode()
        assert TITLE in client.post(reverse("hub_event_edit", args=[event.pk]), _payload(area)).content.decode()

    def it_keeps_the_events_own_rule_for_current_whatever_the_request_names(client, admin, area):
        a_class(area, at(18, plus=7), at(20, plus=7))
        event = an_event(area, at(10), at(12), recurrence="custom", rrule="FREQ=WEEKLY;INTERVAL=2")
        fields = {"repeat": "current", "repeat_current": "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR,SA,SU"}
        html = _ask(client, area, "hub_saved_event_room_check", [event.pk], **fields).content.decode()
        assert html.strip() == ""
        new = _ask(client, area, **fields).content.decode()
        assert new.strip() == ""

    def it_never_names_a_private_class(client, admin, area):
        a_class(area, at(19), at(21), title="Dana's Birthday", is_private=True)
        html = _ask(client, area).content.decode()
        assert "Private class" in html
        assert "Dana" not in html

    def it_leaves_out_the_event_being_edited(client, admin, area):
        event = an_event(area, at(18), at(20))
        html = _ask(client, area, "hub_saved_event_room_check", [event.pk]).content.decode()
        assert html.strip() == ""

    def it_is_for_whoever_may_open_one_of_the_forms(client, area, taken):
        _policy(SiteConfiguration.MemberEventPolicy.APPROVAL)
        _user(client, "wren")
        assert _ask(client, area).status_code == 200
        _policy(SiteConfiguration.MemberEventPolicy.DISABLED)
        assert _ask(client, area).status_code == 403
        event = an_event(area, at(10), at(12))
        assert _ask(client, area, "hub_saved_event_room_check", [event.pk]).status_code == 403
        client.logout()
        assert _ask(client, area).status_code == 302
        _user(client, "finch", capability=AdminCapability.Capability.EVENT_CREATOR)
        assert _ask(client, area).status_code == 200


def describe_a_rooms_schedule():
    def _schedule(client, room):
        url = reverse("hub_equipment_schedule", args=[room.slug])
        return client.get(url, {"day": the_day().isoformat(), "week": (the_day() - the_day()).days}).content.decode()

    def it_shows_a_class_as_taken_and_never_offers_its_time(client, admin, area, taken):
        room = a_room(area, who_can_reserve=Equipment.ReserveAccess.EVERYONE)
        html = _schedule(client, room)
        assert "Figure Drawing · Class" in html
        assert "data-room-slot" in html
        assert f'value="{at(18, 30).isoformat()}"' in html
        assert f'value="{at(19).isoformat()}"' not in html

    def it_says_what_is_open_to_others_and_still_offers_the_time(client, admin, area):
        room = a_room(area, name="Studio A")
        a_class(area, at(19), at(21), space_open=True)
        html = _schedule(client, room)
        assert "You may share Studio A that day." in html
        assert "data-room-slot" not in html
        assert f'value="{at(19).isoformat()}"' in html

    def it_shows_the_refusal_of_a_crafted_booking(client, admin, area, taken):
        room = a_room(area)
        response = client.post(
            reverse("hub_equipment_reserve", args=[room.slug]),
            {"starts_at": at(19).isoformat(), "duration_minutes": "60", "day": the_day().isoformat(), "week": "0"},
        )
        assert not EquipmentReservation.objects.exists()
        assert any("Visual Arts is taken" in said for said in _messages(response)) or (
            "Visual Arts is taken" in response.content.decode() + str(response.headers)
        )

    def it_holds_the_room_against_an_event(client, admin, area):
        a_booking(a_room(area), at(18), at(20), purpose="Guild meeting", kind=EquipmentReservation.Kind.BLOCK)
        html = client.post(reverse("hub_event_add"), _payload(area)).content.decode()
        assert "Guild meeting" in html
        assert "· Reservation" in html


def describe_the_events_api():
    @pytest.fixture
    def api(admin):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=admin)[0].key}")
        return client

    def it_refuses_to_move_an_event_onto_a_taken_time(api, area, taken):
        event = an_event(area, at(10), at(12))
        body = {"starts_at": at(18).isoformat(), "ends_at": at(20).isoformat()}
        response = api.patch(f"/api/v1/events/{event.pk}/", body, format="json")
        assert response.status_code == 400
        assert response.json()["non_field_errors"][0].startswith(TITLE.removesuffix("."))
        event.refresh_from_db()
        assert event.starts_at == at(10)

    def it_changes_the_title_of_one_that_already_overlaps(api, area, taken):
        event = an_event(area, at(18), at(20))
        response = api.patch(f"/api/v1/events/{event.pk}/", {"title": "Renamed"}, format="json")
        assert (response.status_code, response.json()["title"]) == (200, "Renamed")

    @pytest.mark.parametrize("state", [State.PENDING, State.CHANGES_REQUESTED, State.DECLINED])
    def it_refuses_to_put_an_event_not_live_on_a_taken_time_and_sends_nothing(api, area, taken, state):
        event = an_event(area, at(18), at(20), moderation_state=state)
        with (
            patch.object(CommunityEvent, "publish") as publish,
            patch.object(CommunityEvent, "push_to_google") as google,
            patch.object(CommunityEvent, "push_to_discord") as discord,
        ):
            response = api.post(f"/api/v1/events/{event.pk}/sync/")
        assert response.status_code == 400
        assert response.json()["detail"].startswith("Visual Arts is taken")
        event.refresh_from_db()
        assert event.moderation_state == state
        for sent in (publish, google, discord):
            sent.assert_not_called()

    @pytest.mark.parametrize("state", [State.PUBLISHED, State.SCHEDULED])
    def it_still_syncs_one_already_live_that_overlaps(api, area, taken, state):
        event = an_event(area, at(18), at(20), moderation_state=state)
        assert api.post(f"/api/v1/events/{event.pk}/sync/").status_code == 200
