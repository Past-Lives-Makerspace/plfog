"""BDD specs for Make It an Event on the pages (#1952, part 4): which rows offer it, what the guide opens with, what a
save does for each kind of person, and what a crafted address or a form sent twice gets.

The rule in the service is ``tests/membership/make_event_spec.py``; the browser's part is ``tests/e2e/make_event_spec.py``.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.spec.room_uses import a_booking, a_room, an_event, at, the_day
from core.models import SiteConfiguration
from membership.models import AdminCapability, CommunityEvent, Equipment, EquipmentReservation, Guild, Member
from tests.features import hide, turn_on
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

Kind = EquipmentReservation.Kind
Status = EquipmentReservation.Status
Policy = SiteConfiguration.MemberEventPolicy
State = CommunityEvent.ModerationState
BUTTON = "Make It an Event</a>"


@pytest.fixture(autouse=True)
def _production_settings():
    """Reservations on, and members' proposals off, as the live site has them."""
    turn_on("equipment")
    _policy(Policy.DISABLED)


def _policy(policy: str) -> None:
    config = SiteConfiguration.load()
    config.member_event_policy = policy
    config.save()


def _person(username: str, *, role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass").member
    member.status, member.fog_role, member.full_legal_name = Member.Status.ACTIVE, role, f"{username.title()} Sample"
    member.save()
    member.sync_user_permissions()
    return member


def _as(client: Client, member: Member) -> Client:
    client.force_login(member.user)
    return client


@pytest.fixture
def guild() -> Guild:
    return GuildFactory(name="Visual Arts Guild")


@pytest.fixture
def room(guild) -> Equipment:
    return a_room(LocationFactory(name="Visual Arts", guild=guild), name="Visual Arts", guild=guild)


@pytest.fixture
def owner() -> Member:
    return _person("plover")


@pytest.fixture
def keeper(guild) -> Member:
    member = _person("keeper")
    GuildStaffMembershipFactory(guild=guild, member=member)
    return member


@pytest.fixture
def booking(room, owner) -> EquipmentReservation:
    return a_booking(room, at(18), at(20), member=owner, purpose="Zine Table", space_note="Bring a chair.")


@pytest.fixture
def hold(room, keeper) -> EquipmentReservation:
    return a_booking(room, at(10), at(12), member=keeper, kind=Kind.BLOCK, purpose="Guild Meeting")


def _guide(reservation: EquipmentReservation | int) -> str:
    return f"/reserve/?reservation={getattr(reservation, 'pk', reservation)}"


def _stamp(when: Any) -> str:
    return f"{timezone.localtime(when):%Y-%m-%dT%H:%M}"


def _post(booking: EquipmentReservation, **over: Any) -> dict:
    return {
        "what": "event",
        "title": "Zine Table",
        "area": booking.equipment.area_id,
        "starts_at": _stamp(booking.starts_at),
        "ends_at": _stamp(booking.ends_at),
        "description": "Bring paper.",
        "repeat": "none",
        **over,
    }


def _messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _status(booking: EquipmentReservation) -> str:
    return EquipmentReservation.objects.get(pk=booking.pk).status


def describe_where_it_is_offered():
    def it_is_beside_cancel_on_the_members_own_reservation(client, room, owner, booking):
        page = reverse("hub_equipment_detail", args=[room.slug])
        schedule = reverse("hub_equipment_schedule", args=[room.slug])
        bookings = reverse("hub_equipment_index") + "?view=bookings"
        _as(client, owner)
        # Somebody who may make no event sees no button.
        for address in (page, schedule, bookings):
            html = client.get(address).content.decode()
            assert BUTTON not in html and "data-make-event-hint" not in html
        _policy(Policy.APPROVAL)
        for address in (page, schedule, bookings):
            html = client.get(address).content.decode()
            assert f'href="{_guide(booking)}"' in html and BUTTON in html, address
            assert ("data-make-event-hint" in html) is (address != bookings)

    def it_is_on_the_manage_page_for_a_hold_and_a_members_reservation(client, room, keeper, booking, hold):
        manage = reverse("hub_equipment_manage", args=[room.slug]) + "?tab=reservations"
        html = _as(client, keeper).get(manage).content.decode()
        assert html.count(BUTTON) == 2
        assert f'href="{_guide(booking)}"' in html and f'href="{_guide(hold)}"' in html
        html = client.get(reverse("hub_equipment_index") + "?view=bookings").content.decode()
        assert html.count(BUTTON) == 1

    def it_is_on_no_tool_season_paid_or_waiting_row(client, room, keeper, guild):
        tool = EquipmentFactory(name="Etching Press", guild=guild, area=room.area)
        a_booking(tool, at(9), at(10), member=keeper)
        a_booking(room, at(9), at(10), member=keeper, amount_paid_cents=2500, stripe_payment_id="pi_x")
        a_booking(room, at(10), at(11), member=keeper, credit_minutes=60)
        a_booking(room, at(11), at(12), member=keeper, is_season=True)
        a_booking(room, at(12), at(13), member=keeper, status=Status.PENDING_APPROVAL)
        _as(client, keeper)
        for address in (
            reverse("hub_equipment_index") + "?view=bookings",
            reverse("hub_equipment_detail", args=[room.slug]),
            reverse("hub_equipment_manage", args=[room.slug]) + "?tab=reservations",
        ):
            html = client.get(address).content.decode()
            assert BUTTON not in html, address

    def it_goes_while_the_event_waits_for_review(client, room, owner, booking):
        _policy(Policy.APPROVAL)
        _as(client, owner).post(_guide(booking), _post(booking))
        assert _status(booking) == Status.CONFIRMED
        html = client.get(reverse("hub_equipment_detail", args=[room.slug])).content.decode()
        assert "Zine Table" in html and BUTTON not in html

    def it_costs_the_manage_page_one_query_however_many_rows(client, room, keeper, django_assert_max_num_queries):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        manage = reverse("hub_equipment_manage", args=[room.slug]) + "?tab=reservations"
        a_booking(room, at(8), at(9), member=keeper)
        _as(client, keeper).get(manage)
        with CaptureQueriesContext(connection) as one:
            client.get(manage)
        for hour in range(10, 16):
            a_booking(room, at(hour), at(hour + 1), member=keeper)
        with django_assert_max_num_queries(len(one)):
            client.get(manage)

    def it_is_offered_on_review_only_for_a_whole_room_and_somebody_who_may_make_an_event(client, room, keeper, guild):
        EquipmentFactory(name="Print Shelf", kind=Equipment.Kind.SPACE, guild=guild, area=room.area)
        html = _as(client, keeper).get("/reserve/?what=room").content.decode()
        assert "Want people to come?" in html
        assert html.count("data-area=") == 1 and f'data-area="{room.area_id}"' in html
        html = _as(client, _person("wren")).get("/reserve/?what=room").content.decode()
        assert 'name="what" value="room"' in html and "Want people to come?" not in html


def describe_opening_it():
    def it_opens_for_a_superuser_without_the_admin_role(client, room, owner, booking):
        boss = _person("boss")
        boss.user.is_superuser = True
        boss.user.save()
        assert _as(client, boss).get(_guide(booking)).context["config"]["reservation"] == booking.pk

    def it_opens_event_details_with_the_room_time_and_purpose(client, room, owner, booking):
        _policy(Policy.APPROVAL)
        response = _as(client, owner).get(_guide(booking))
        config = json.loads(response.context["config_json"])
        assert (config["what"], config["phase"], config["reservation"]) == ("event", 3, booking.pk)
        assert (config["startsAt"], config["endsAt"]) == (_stamp(at(18)), _stamp(at(20)))
        form = response.context["form"]
        assert (form["title"].value(), form["area"].value()) == ("Zine Table", room.area_id)
        assert (form["space_open"].value(), form["space_note"].value()) == (False, "Bring a chair.")
        assert [value for value, _label, _hint in response.context["guide"].choices] == ["event"]
        assert response.context["guide"].cancel_url == f"/reservations/{room.slug}/?day={the_day()}"
        assert booking.request_span in response.content.decode()
        # Opening it changed nothing.
        assert _status(booking) == Status.CONFIRMED and not CommunityEvent.objects.exists()

    def it_opens_for_the_rooms_managers_and_an_admin(client, keeper, booking, hold):
        for member in (keeper, _person("pepper", role=Member.FogRole.ADMIN)):
            for row in (booking, hold):
                assert _as(client, member).get(_guide(row)).status_code == 200

    def it_is_not_found_for_anyone_else_or_any_odd_address(client, room, guild, booking):
        _policy(Policy.APPROVAL)
        other = _person("wren")
        GuildStaffMembershipFactory(guild=GuildFactory(name="Glass Guild"), member=other)
        _as(client, other)
        for named in (booking, 0, "abc", "", "9" * 30, "²"):
            assert client.get(_guide(named)).status_code == 404
            assert client.post(_guide(named), _post(booking)).status_code == 404
            assert client.get(f"/reserve/day/?what=event&reservation={getattr(named, 'pk', named)}").status_code == 404
        assert _status(booking) == Status.CONFIRMED and not CommunityEvent.objects.exists()

    def it_is_not_found_while_reservations_is_hidden(client, owner, booking):
        _policy(Policy.APPROVAL)
        hide("equipment")
        assert _as(client, owner).get(_guide(booking)).status_code == 404

    def it_is_refused_to_an_owner_who_may_make_no_event(client, owner, booking):
        _as(client, owner)
        assert client.get(_guide(booking)).status_code == 403
        assert client.post(_guide(booking), _post(booking)).status_code == 403
        assert _status(booking) == Status.CONFIRMED

    def it_honours_a_preview(client, room, booking):
        admin = _person("pepper", role=Member.FogRole.ADMIN)
        admin.admin_capabilities.filter(capability=AdminCapability.Capability.EQUIPMENT).delete()
        _as(client, admin)
        session = client.session
        session["view_as_role"] = "member"
        session.save()
        assert client.get(_guide(booking)).status_code == 404

    @pytest.mark.parametrize(
        "changes",
        [{"amount_paid_cents": 2500}, {"is_season": True}, {"status": Status.CANCELLED}, {"credit_minutes": 30}],
    )
    def it_goes_back_to_the_room_when_it_may_not_become_one(client, room, keeper, booking, changes):
        EquipmentReservation.objects.filter(pk=booking.pk).update(**changes)
        response = _as(client, keeper).get(_guide(booking))
        assert response["Location"] == f"/reservations/{room.slug}/?day={the_day()}"
        assert _messages(response) == ["That reservation can't be made an event."]

    def it_leaves_the_reservation_out_of_the_live_check(client, room, keeper, booking):
        ask = {"what": "event", "area": room.area_id, "starts_at": _stamp(at(18)), "ends_at": _stamp(at(21))}
        _as(client, keeper)
        assert client.get("/reserve/day/", ask).context["panel"].refuses
        assert not client.get("/reserve/day/", {**ask, "reservation": booking.pk}).context["panel"].refuses
        an_event(room.area, at(20), at(21))
        assert client.get("/reserve/day/", {**ask, "reservation": booking.pk}).context["panel"].refuses


def describe_saving_it():
    def it_gives_a_guild_staffers_event_the_time(client, guild, room, keeper, hold):
        response = _as(client, keeper).post(
            _guide(hold), _post(hold, title="Guild Meeting", event_type="guild_meeting")
        )
        event = CommunityEvent.objects.get()
        assert (event.guild, event.area, event.starts_at, event.moderation_state) == (
            guild,
            room.area,
            at(10),
            State.PUBLISHED,
        )
        assert event.replaces == hold and _status(hold) == Status.CANCELLED
        assert _messages(response) == ["Event saved."]
        assert response["Location"] == reverse("hub_guild_edit", args=[guild.pk]) + "?tab=events"

    def it_gives_an_admins_calendar_event_the_time_when_it_is_scheduled(client, booking):
        _as(client, _person("pepper", role=Member.FogRole.ADMIN))
        client.post(_guide(booking), _post(booking, publish_at=_stamp(at(9, plus=-2))))
        assert CommunityEvent.objects.get().moderation_state == State.SCHEDULED
        assert _status(booking) == Status.CANCELLED

    @pytest.mark.parametrize(
        ("policy", "state", "left"),
        [(Policy.OPEN, State.PUBLISHED, Status.CANCELLED), (Policy.APPROVAL, State.PENDING, Status.CONFIRMED)],
    )
    def it_follows_the_sites_rule_for_a_member(client, owner, booking, policy, state, left):
        _policy(policy)
        _as(client, owner).post(_guide(booking), _post(booking))
        event = CommunityEvent.objects.get()
        assert (event.moderation_state, event.replaces, _status(booking)) == (state, booking, left)

    def it_releases_the_reservation_when_the_event_moved_away(client, keeper, booking):
        _as(client, keeper).post(
            _guide(booking), _post(booking, area="", starts_at=_stamp(at(8)), ends_at=_stamp(at(9)))
        )
        assert CommunityEvent.objects.get().area is None
        assert _status(booking) == Status.CANCELLED

    def it_keeps_the_reservation_when_the_event_is_refused(client, room, keeper, booking):
        an_event(room.area, at(20), at(21))
        response = _as(client, keeper).post(_guide(booking), _post(booking, ends_at=_stamp(at(21))))
        assert response.status_code == 200 and response.context["panel"].refuses
        config = json.loads(response.context["config_json"])
        assert (config["phase"], config["reservation"]) == (2, booking.pk)
        assert _status(booking) == Status.CONFIRMED and CommunityEvent.objects.count() == 1

    def it_takes_nothing_but_an_event(client, keeper, booking):
        data = {**_post(booking), "what": "room", "item": booking.equipment_id, "purpose": "Zine Table"}
        assert _as(client, keeper).post(_guide(booking), data).status_code == 403

    @pytest.mark.parametrize("space", [{}, {"space_open": "on"}])
    def it_makes_one_event_of_a_form_sent_twice(client, guild, keeper, booking, space):
        _as(client, keeper)
        first = client.post(_guide(booking), _post(booking, **space))
        client.cookies.pop("messages", None)
        second = client.post(_guide(booking), _post(booking, **space))
        assert second["Location"] == first["Location"]
        assert _messages(second) == ["That reservation is already an event."]
        assert CommunityEvent.objects.count() == 1

    def it_lands_a_second_proposal_back_at_the_room(client, room, owner, booking):
        _policy(Policy.APPROVAL)
        _as(client, owner)
        client.post(_guide(booking), _post(booking))
        second = client.post(_guide(booking), _post(booking))
        assert second["Location"] == f"/reservations/{room.slug}/?day={the_day()}"
        assert CommunityEvent.objects.count() == 1

    def it_says_so_when_another_tab_made_the_event_first(client, keeper, booking):
        """Both forms passed their checks before either saved; the lock lets one in."""
        _as(client, keeper)
        real = CommunityEvent.save_in_room

        def beaten_to_it(event: CommunityEvent, **kwargs: Any) -> Any:
            other = CommunityEvent(created_by=keeper.user, event_type=CommunityEvent.EventType.COMMUNITY)
            other.take_over(EquipmentReservation.objects.get(pk=booking.pk), by=keeper)
            real(other, state=State.PUBLISHED)
            return real(event, **kwargs)

        with patch.object(CommunityEvent, "save_in_room", beaten_to_it):
            response = client.post(_guide(booking), _post(booking))
        assert _messages(response) == ["That reservation is already an event."]
        assert CommunityEvent.objects.count() == 1

    def it_saves_a_normal_event_when_the_reservation_was_cancelled_meanwhile(client, room, keeper, booking):
        EquipmentReservation.objects.filter(pk=booking.pk).update(status=Status.CANCELLED)
        _as(client, keeper)
        taken = an_event(room.area, at(18), at(19))
        assert client.post(_guide(booking), _post(booking)).status_code == 200
        taken.delete()
        assert client.post(_guide(booking), _post(booking)).status_code == 302
        assert CommunityEvent.objects.get().replaces is None

    @pytest.mark.parametrize("changes", [{"amount_paid_cents": 2500}, {"is_season": True}, {"credit_cents": 500}])
    def it_never_releases_a_booking_that_was_paid_or_a_season(client, keeper, booking, changes):
        EquipmentReservation.objects.filter(pk=booking.pk).update(**changes)
        response = _as(client, keeper).post(_guide(booking), _post(booking))
        # The event is held to the clash check like any other, and that booking is in its way.
        assert response.status_code == 200 and response.context["panel"].refuses
        assert _status(booking) == Status.CONFIRMED and not CommunityEvent.objects.exists()


def describe_what_review_says():
    def _config(client: Client, booking: EquipmentReservation) -> dict:
        return json.loads(client.get(_guide(booking)).context["config_json"])

    def it_knows_where_a_proposal_takes_the_time_at_once(client, room, keeper, booking):
        creator = _person("finch")
        creator.set_admin_capability(AdminCapability.Capability.EVENT_CREATOR, True)
        mine = a_booking(room, at(9), at(10), member=creator)
        _as(client, creator)
        assert _config(client, mine)["heldWhileWaiting"] == []
        room.who_can_reserve = Equipment.ReserveAccess.APPROVED
        room.save()
        GuildStaffMembershipFactory(guild=room.guild, member=creator)
        assert _config(client, mine)["heldWhileWaiting"] == [room.area_id]


def describe_the_released_row():
    def it_reads_as_made_an_event_and_never_as_cancelled(client, room, owner, keeper, booking):
        _as(client, keeper).post(_guide(booking), _post(booking))
        _as(client, owner)
        html = client.get(reverse("hub_equipment_detail", args=[room.slug])).content.decode()
        assert "data-made-event>Made into an event." in html and "Cancelled by the manager" not in html
        html = client.get(reverse("hub_equipment_index") + "?view=bookings&show=all").content.decode()
        assert 'data-reservation-status="made-event">Made an event' in html

    def it_leaves_the_calendar_as_the_event_arrives(client, owner, keeper, booking):
        calendar = reverse("hub_equipment_calendar_events")
        _as(client, keeper)
        client.post(_guide(booking), _post(booking))
        assert "Zine Table" not in client.get(calendar).content.decode()
