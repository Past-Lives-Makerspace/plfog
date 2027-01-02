"""BDD specs for the guide, "Reserve or Create an Event" (#1952, part 3): who is offered what, the buttons and old
addresses that open it, both reservation services, and an event made by it against one made by the page it replaces.

The steps themselves are the browser's (``tests/e2e/reserve_guide_spec.py``).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.spec.room_uses import a_booking, a_class, a_room, an_event, at, label, the_day
from core.guidance import url_for
from core.models import Notification, SiteActivity, SiteConfiguration
from membership.models import AdminCapability, CommunityEvent, Equipment, EquipmentReservation, Guild, Member
from membership.services.room_clashes import ROOM_FREE
from tests.features import hide, turn_on
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

Capability = AdminCapability.Capability
Access = Equipment.ReserveAccess
Policy = SiteConfiguration.MemberEventPolicy
State = CommunityEvent.ModerationState
GUIDE = "/reserve/"
BUTTON = "Reserve or Create an Event</a>"


@pytest.fixture(autouse=True)
def _production_settings():
    """Reservations on, and members' proposals off, as the live site has them."""
    turn_on("equipment")
    turn_on("teach")
    _policy(Policy.DISABLED)


def _policy(policy: str) -> None:
    config = SiteConfiguration.load()
    config.member_event_policy = policy
    config.save()


def _sign_in(client: Client, username: str = "plover", *, role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.fog_role, member.status = role, Member.Status.ACTIVE
    member.full_legal_name = "Robin Sample"
    member.save()
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return member


def _staff(client: Client, guild: Guild, username: str = "keeper") -> Member:
    member = _sign_in(client, username)
    GuildStaffMembershipFactory(guild=guild, member=member)
    return member


def _preview(client: Client, role: str) -> None:
    session = client.session
    session["view_as_role"] = role
    session.save()


def _stamp(when: datetime) -> str:
    return f"{timezone.localtime(when):%Y-%m-%dT%H:%M}"


def _reservation(room: Equipment, start: datetime | None = None, end: datetime | None = None, **over: Any) -> dict:
    return {
        "what": "room",
        "item": room.pk,
        "starts_at": _stamp(start or at(18)),
        "ends_at": _stamp(end or at(20)),
        "purpose": "Zine Table",
        **over,
    }


def _event(**over: Any) -> dict:
    return {
        "title": "Ink Social",
        "starts_at": _stamp(at(18)),
        "ends_at": _stamp(at(20)),
        "description": "Bring paper.",
        "repeat": "none",
        **over,
    }


def _messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _offered(client: Client, query: str = "") -> list[str]:
    response = client.get(GUIDE + query)
    return [value for value, _label, _hint in response.context["guide"].choices] if response.status_code == 200 else []


@pytest.fixture
def guild() -> Guild:
    return GuildFactory(name="Visual Arts Guild")


@pytest.fixture
def studio(guild):
    """The guild's own room, for its lead and staff alone."""
    return a_room(
        LocationFactory(name="Visual Arts", guild=guild),
        name="Visual Arts",
        guild=guild,
        who_can_reserve=Access.OWNING_GUILD,
    )


@pytest.fixture
def common():
    """A room open to every member."""
    return a_room(LocationFactory(name="Common Area"), name="Common Area", guild=GuildFactory(name="Events Guild"))


def describe_start():
    def it_sends_a_signed_out_visitor_to_sign_in(client):
        assert "login" in client.get(GUIDE)["Location"]
        assert "login" in client.get(reverse("hub_reserve_day"))["Location"]

    def it_refuses_a_member_who_can_do_nothing_here(client, studio):
        _sign_in(client)
        assert client.get(GUIDE).status_code == 403
        assert client.post(GUIDE, _reservation(studio)).status_code == 403
        assert client.post(GUIDE, {"what": "event", **_event()}).status_code == 403
        assert not EquipmentReservation.objects.exists() and not CommunityEvent.objects.exists()

    def it_offers_a_member_the_rooms_open_to_every_member(client, studio, common):
        _sign_in(client)
        response = client.get(GUIDE)
        assert [room.equipment for room in response.context["guide"].rooms] == [common]
        # The only answer, and the only room, are picked already.
        assert response.context["config"]["what"] == "room"
        assert f'<option value="{common.pk}"' in response.content.decode()
        assert 'name="google_calendar_target"' not in response.content.decode()

    def it_starts_an_event_closed_to_others_like_a_reservation(client, guild, studio):
        _staff(client, guild)
        response = client.get(GUIDE)
        for form in ("form", "room_form"):
            assert response.context[form]["space_open"].value() is False

    def it_offers_an_approved_member_the_shared_rooms(client, studio):
        shared = a_room(LocationFactory(name="Dock"), name="Dock", who_can_reserve=Access.APPROVED)
        _sign_in(client).set_admin_capability(Capability.RESERVE_LOCATIONS, True)
        response = client.get(GUIDE)
        assert [room.equipment for room in response.context["guide"].rooms] == [shared]

    def it_offers_a_tool_to_a_member_who_can_reserve_nothing_else(client):
        EquipmentFactory(name="Etching Press")
        _sign_in(client)
        assert _offered(client) == ["tool"]

    def it_offers_guild_staff_their_room_and_an_event(client, guild, studio):
        _staff(client, guild)
        assert _offered(client) == ["room", "event"]
        html = client.get(GUIDE).content.decode()
        assert "Who is it for?" in html and "Goes on the members Google calendar." in html

    @pytest.mark.parametrize("capability", [Capability.EVENT_CREATOR, Capability.EVENTS_APPROVER])
    def it_offers_an_event_to_someone_given_the_duty(client, capability):
        _sign_in(client).set_admin_capability(capability, True)
        assert _offered(client) == ["event"]

    def it_offers_a_member_an_event_only_while_the_site_takes_proposals(client):
        _sign_in(client)
        assert _offered(client) == []
        _policy(Policy.APPROVAL)
        response = client.get(GUIDE)
        assert _offered(client) == ["event"]
        # Someone who may not choose the audience is not asked, nor when it is announced.
        assert "Who is it for?" not in response.content.decode()
        assert "Schedule the announcement for later" not in response.content.decode()

    def it_offers_an_admin_everything_and_honours_a_preview(client, studio, common):
        EquipmentFactory(name="Etching Press")
        _sign_in(client, role=Member.FogRole.ADMIN)
        assert _offered(client) == ["room", "tool", "event"]
        _preview(client, "member")
        response = client.get(GUIDE)
        assert [room.equipment for room in response.context["guide"].rooms] == [common]
        assert _offered(client) == ["room", "tool"]
        assert client.post(GUIDE, _reservation(studio)).status_code == 200
        _preview(client, "guest")
        assert _offered(client) == []
        assert not EquipmentReservation.objects.exists()

    def it_offers_no_reservation_while_reservations_is_hidden(client, guild, studio):
        _staff(client, guild)
        hide("equipment")
        assert _offered(client) == ["event"]

    def it_offers_no_reservation_to_someone_who_is_not_an_active_member(client, common):
        member = _sign_in(client)
        Member.objects.filter(pk=member.pk).update(status=Member.Status.FORMER)
        _policy(Policy.APPROVAL)
        assert "room" not in _offered(client)

    def it_opens_on_what_the_address_knows_and_ignores_what_it_may_not(client, guild, studio, common):
        _staff(client, guild)
        response = client.get(f"{GUIDE}?what=event&step=where&guild={guild.pk}")
        assert response.context["config"]["what"] == "event"
        assert response.context["config"]["phase"] == 2
        assert response.context["road"].guild == guild
        # The guild's own room is the one it opens on.
        assert response.context["guide"].starting_room == studio.pk
        response = client.get(f"{GUIDE}?what=nonsense&step=where&guild=9x9")
        assert (response.context["config"]["what"], response.context["config"]["phase"]) == ("", 1)
        assert client.get(f"{GUIDE}?guild=99999999").context["guide"].guild is None


def describe_cancel():
    def it_goes_back_to_the_page_that_opened_it_and_nowhere_else(client, guild, studio):
        _staff(client, guild)

        def cancel(query: str) -> str:
            return client.get(GUIDE + query).context["guide"].cancel_url

        assert cancel("") == reverse("hub_community_calendar")
        assert cancel("?from=reservations") == reverse("hub_equipment_index")
        assert cancel("?from=manage-events") == reverse("hub_admin_events")
        assert cancel(f"?guild={guild.pk}&from=guild-page") == reverse("hub_guild_detail", args=[guild.slug])
        assert cancel(f"?guild={guild.pk}") == f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=events"
        assert cancel("?from=https://elsewhere.example/") == reverse("hub_community_calendar")
        assert cancel(f"?guild={GuildFactory().pk}") == reverse("hub_community_calendar")


def describe_the_buttons():
    def it_shows_a_plain_member_no_new_button_and_keeps_host_a_class(client, studio):
        EquipmentFactory(name="Etching Press")
        _sign_in(client)
        calendar = client.get(reverse("hub_community_calendar")).content.decode()
        assert BUTTON not in calendar and ">Host a Class</a>" in calendar
        assert BUTTON not in client.get(reverse("hub_equipment_index")).content.decode()
        assert (
            "data-guild-guide" not in client.get(reverse("hub_guild_detail", args=[studio.guild.slug])).content.decode()
        )

    def it_shows_guild_staff_the_guide_everywhere_they_may_use_it(client, guild, studio):
        _staff(client, guild)
        calendar = client.get(reverse("hub_community_calendar")).content.decode()
        assert BUTTON in calendar and ">Host a Class</a>" in calendar
        # The help about proposing is not theirs to read while the site takes no proposals.
        assert 'data-help-key="event.propose"' not in calendar
        assert f'href="{GUIDE}?from=reservations"' in client.get(reverse("hub_equipment_index")).content.decode()
        page = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert f'href="{GUIDE}?guild={guild.pk}&amp;from=guild-page"' in page
        settings = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        assert f'href="{GUIDE}?what=event&amp;guild={guild.pk}"' in settings
        other = GuildFactory()
        assert "data-guild-guide" not in client.get(reverse("hub_guild_detail", args=[other.slug])).content.decode()

    def it_shows_a_member_the_guide_on_the_guild_whose_room_they_may_reserve(client, common):
        _sign_in(client)
        assert BUTTON in client.get(reverse("hub_community_calendar")).content.decode()
        page = client.get(reverse("hub_guild_detail", args=[common.guild.slug])).content.decode()
        assert "data-guild-guide" in page

    def it_replaces_add_event_for_an_event_creator_and_on_manage_events(client):
        _sign_in(client, role=Member.FogRole.ADMIN)
        calendar = client.get(reverse("hub_community_calendar")).content.decode()
        assert BUTTON in calendar and "+ Add event" not in calendar and ">Host a Class</a>" not in calendar
        manage = client.get(reverse("hub_admin_events")).content.decode()
        assert f'href="{GUIDE}?what=event&amp;from=manage-events"' in manage and "+ Add event" not in manage
        # Adding an item keeps its own button beside the guide's.
        reservations = client.get(reverse("hub_equipment_index")).content.decode()
        assert BUTTON in reservations and f'href="{reverse("hub_equipment_add")}"' in reservations

    def it_keeps_propose_for_members_and_visitors_while_the_site_takes_proposals(client):
        _policy(Policy.APPROVAL)
        assert BUTTON in client.get(reverse("hub_community_calendar")).content.decode()
        _sign_in(client)
        calendar = client.get(reverse("hub_community_calendar")).content.decode()
        assert BUTTON in calendar and ">Host a Class</a>" not in calendar
        assert 'data-help-key="event.propose"' in calendar

    def it_shows_a_signed_out_visitor_nothing_while_proposals_are_off(client):
        assert BUTTON not in client.get(reverse("hub_community_calendar")).content.decode()

    def it_is_found_in_search_by_whoever_may_use_it(client, guild, studio, common):
        staffer = _staff(client, guild)
        assert url_for("calendar.reserve-guide", staffer) == GUIDE
        assert url_for("calendar.taken-locations", staffer) == f"{GUIDE}?what=event&step=where"
        member = MemberFactory(status=Member.Status.ACTIVE)
        assert url_for("calendar.reserve-guide", member) == GUIDE
        with pytest.raises(ValueError, match="may not create an event"):
            url_for("calendar.taken-locations", member)
        common.delete()
        with pytest.raises(ValueError, match="neither create an event nor reserve a room"):
            url_for("calendar.reserve-guide", member)


def describe_the_old_addresses():
    def it_opens_the_guide_from_each(client, guild, studio):
        _staff(client, guild)
        response = client.get(reverse("hub_guild_event_add", args=[guild.pk]))
        assert (response.status_code, response["Location"]) == (302, f"{GUIDE}?what=event&guild={guild.pk}")
        assert client.get(reverse("hub_event_add")).status_code == 403
        assert client.get(reverse("hub_propose_event"))["Location"] == reverse("classes:teach_overview")
        _policy(Policy.APPROVAL)
        assert client.get(reverse("hub_propose_event"))["Location"] == f"{GUIDE}?what=event"

    def it_opens_the_guide_for_an_event_creator(client):
        _sign_in(client).set_admin_capability(Capability.EVENT_CREATOR, True)
        response = client.get(reverse("hub_event_add"), follow=True)
        assert response.redirect_chain == [(f"{GUIDE}?what=event", 302)]
        assert response.status_code == 200

    def it_still_refuses_a_guild_that_is_not_theirs(client, guild):
        _staff(client, guild)
        assert client.get(reverse("hub_guild_event_add", args=[GuildFactory().pk])).status_code == 403

    def it_leaves_editing_on_its_own_page(client, guild):
        _staff(client, guild)
        event = an_event(None, at(18), at(20), guild=guild)
        response = client.get(reverse("hub_guild_event_edit", args=[guild.pk, event.pk]))
        assert response.status_code == 200 and "Edit event" in response.content.decode()


def describe_an_event():
    """Each person makes one event on the page they used before the guide and one in the guide: nothing differs."""

    _OWN = {"id", "created_at", "updated_at", "google_event_id", "discord_event_id"}

    def _what_happened(client: Client, url: str, data: dict, mailoutbox: list) -> dict:
        """Post ``data``, and everything that came of it but the row's own identity."""
        mailoutbox.clear()
        client.cookies.pop("messages", None)  # what the last post said, since no page has shown it
        Notification.objects.all().delete()
        SiteActivity.objects.all().delete()
        pushed: list[str] = []
        with (
            patch.object(CommunityEvent, "push_to_google", lambda event, **kw: pushed.append("google")),
            patch.object(CommunityEvent, "push_to_discord", lambda event, **kw: pushed.append("discord")),
        ):
            response = client.post(url, data)
        assert response.status_code == 302, response.content.decode()[:400]
        event = CommunityEvent.objects.get()
        row = {
            field.attname: getattr(event, field.attname)
            for field in CommunityEvent._meta.concrete_fields
            if field.attname not in _OWN and not isinstance(getattr(event, field.attname), datetime)
        }
        told = {
            "row": row,
            "times": (event.starts_at, event.ends_at, event.publish_at),
            "sent": {
                name: getattr(event, name) is not None
                for name in ("announcement_owed_since", "channel_announced_at", "reviewed_at")
            },
            "mail": sorted((mail.subject, tuple(mail.to)) for mail in mailoutbox),
            "bells": sorted(Notification.objects.values_list("user__username", "trigger", "title")),
            "activity": sorted(SiteActivity.objects.values_list("kind", "actor__username")),
            "pushed": pushed,
            "messages": _messages(response),
            "lands_on": response["Location"],
        }
        event.delete()
        return told

    def _same(client, mailoutbox, old: str, guide: str, data: dict) -> dict:
        before = _what_happened(client, old, data, mailoutbox)
        after = _what_happened(client, guide, {"what": "event", **data}, mailoutbox)
        assert after == before
        return after

    @pytest.fixture
    def _listeners():
        """Somebody to tell: a Calendar Administrator and a member, each with an account."""
        MembershipPlanFactory()
        for username, role in (("pepper", Member.FogRole.ADMIN), ("wren", Member.FogRole.MEMBER)):
            user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
            user.member.status, user.member.fog_role = Member.Status.ACTIVE, role
            user.member.save()
        # An admin hears of a proposal only as a Calendar Administrator.
        User.objects.get(username="pepper").member.set_admin_capability(Capability.EVENTS_APPROVER, True)

    @pytest.mark.parametrize("extra", [{}, {"announcement_held": "on"}, {"publish_at": "later"}])
    def it_matches_the_calendars_form_for_an_admin(client, mailoutbox, guild, _listeners, extra):
        _sign_in(client, role=Member.FogRole.ADMIN)
        if "publish_at" in extra:
            extra = {"publish_at": _stamp(at(9, plus=-2))}
        data = _event(google_calendar_target="member", event_type="guild_meeting", guild=guild.pk, **extra)
        made = _same(client, mailoutbox, reverse("hub_event_add"), GUIDE, {**data, "remind_1d": "on", "pitch": "Come."})
        assert made["row"]["remind_1d"] and made["row"]["pitch"] == "Come."
        assert made["lands_on"] == reverse("hub_community_calendar") + "?tab=events"
        assert made["row"]["moderation_state"] == (State.SCHEDULED if "publish_at" in extra else State.PUBLISHED)
        assert made["row"]["announcement_held"] is ("announcement_held" in extra)

    def it_matches_the_guilds_form_for_its_staff(client, mailoutbox, guild, studio, _listeners):
        _staff(client, guild)
        data = _event(google_calendar_target="public", event_type="guild_meeting", area=studio.area_id, repeat="weekly")
        made = _same(
            client, mailoutbox, reverse("hub_guild_event_add", args=[guild.pk]), f"{GUIDE}?guild={guild.pk}", data
        )
        assert made["row"]["guild_id"] == guild.pk and made["row"]["moderation_state"] == State.PUBLISHED
        assert made["pushed"] and made["messages"] == ["Event saved."]
        # Opened from the Calendar it is the same: the one guild they are staff of is theirs to add to.
        assert _what_happened(client, GUIDE, {"what": "event", **data}, mailoutbox) == made

    def it_matches_the_review_first_form_for_an_event_creator(client, mailoutbox, _listeners):
        _sign_in(client).set_admin_capability(Capability.EVENT_CREATOR, True)
        _policy(Policy.OPEN)
        # Never straight out, whatever the policy for members says, nor by asking for it.
        made = _same(
            client,
            mailoutbox,
            reverse("hub_event_add"),
            GUIDE,
            _event(announcement_held="on", publish_at=_stamp(at(9))),
        )
        assert made["row"]["moderation_state"] == State.PENDING and made["times"][2] is None
        assert made["bells"] or made["mail"]

    @pytest.mark.parametrize(("policy", "state"), [(Policy.APPROVAL, State.PENDING), (Policy.OPEN, State.PUBLISHED)])
    def it_matches_the_proposal_for_a_member(client, mailoutbox, guild, _listeners, policy, state):
        _sign_in(client)
        _policy(policy)
        # The audience is not theirs to pick, in the guide as before it.
        data = _event(google_calendar_target="member", guild=guild.pk)
        made = _same(client, mailoutbox, reverse("hub_propose_event"), GUIDE, data)
        assert made["row"]["moderation_state"] == state
        assert made["row"]["google_calendar_target"] == CommunityEvent.GoogleCalendarTarget.PUBLIC

    def it_asks_staff_of_several_guilds_which_and_takes_only_theirs(client, guild):
        keeper = _staff(client, guild)
        second = GuildFactory(name="Zine Guild")
        GuildStaffMembershipFactory(guild=second, member=keeper)
        others = GuildFactory()
        assert client.get(GUIDE).context["road"].must_pick_guild
        response = client.post(GUIDE, {"what": "event", **_event()})
        assert "Pick the guild this event is for." in response.content.decode()
        assert response.context["config"]["errorSteps"] == [3]
        assert client.post(GUIDE, {"what": "event", **_event(guild=others.pk)}).status_code == 200
        assert not CommunityEvent.objects.exists()
        client.post(GUIDE, {"what": "event", **_event(guild=second.pk)})
        assert CommunityEvent.objects.get().guild == second

    def it_gives_nobody_a_guild_by_naming_it_in_the_address(client, guild):
        _policy(Policy.APPROVAL)
        _sign_in(client)
        response = client.get(f"{GUIDE}?guild={guild.pk}")
        assert response.context["road"].is_proposal and response.context["form"]["guild"].value() == guild.pk
        client.post(f"{GUIDE}?guild={guild.pk}", {"what": "event", **_event(guild=guild.pk)})
        assert CommunityEvent.objects.get().moderation_state == State.PENDING

    def it_opens_on_the_steps_with_a_problem_and_keeps_what_was_typed(client, guild, studio):
        _staff(client, guild)
        a_class(studio.area, at(19), at(21))
        photo = SimpleUploadedFile("a.gif", b"GIF89a", content_type="image/gif")
        response = client.post(GUIDE, {"what": "event", **_event(area=studio.area_id, video_url="nope", photo=photo)})
        html = response.content.decode()
        assert response.status_code == 200
        # A box that fails is found first; the room is checked once the rest is right.
        assert response.context["config"]["errorSteps"] == [3]
        assert 'value="Ink Social"' in html and "data-lost-photos" in html
        response = client.post(GUIDE, {"what": "event", **_event(area=studio.area_id)})
        assert response.context["config"]["errorSteps"] == [2]
        assert response.context["config"]["phase"] == 2
        assert response.context["config"]["startsAt"] == _stamp(at(18))
        html = response.content.decode()
        assert "Visual Arts is taken from 7:00 PM to 9:00 PM." in html
        assert "Off means you have the room to yourselves." in html
        assert "data-form-errors" not in html and "data-lost-photos" not in html
        response = client.post(GUIDE, {"what": "event", **_event(ends_at=_stamp(at(17)), title="")})
        assert response.context["config"]["errorSteps"] == [2, 3]
        assert "End time must be after the start." in response.content.decode()
        assert not CommunityEvent.objects.exists()

    def it_says_a_refusal_even_when_the_room_came_free_again(client, guild, studio):
        _staff(client, guild)
        booked = a_class(studio.area, at(19), at(21))
        real = CommunityEvent.save_in_room

        def taken_then_freed(event: CommunityEvent, **kwargs: Any) -> Any:
            try:
                return real(event, **kwargs)
            finally:
                booked.delete()

        with (
            patch.object(CommunityEvent, "check_room", return_value=ROOM_FREE),
            patch.object(CommunityEvent, "save_in_room", taken_then_freed),
        ):
            response = client.post(GUIDE, {"what": "event", **_event(area=studio.area_id)})
        assert "data-where-error" in response.content.decode()
        assert response.context["config"]["errorSteps"] == [2]

    def it_keeps_a_gallery_refusal_on_event_details(client, guild):
        _staff(client, guild)
        files = [SimpleUploadedFile("a.txt", b"not a picture", content_type="text/plain")]
        response = client.post(GUIDE, {"what": "event", **_event(gallery_images=files)})
        assert response.context["config"]["errorSteps"] == [3]
        assert "data-form-errors" in response.content.decode()

    def it_marks_the_first_step_for_a_bad_audience(client, guild):
        _staff(client, guild)
        response = client.post(GUIDE, {"what": "event", **_event(google_calendar_target="everyone")})
        assert response.context["config"]["errorSteps"] == [1]


def describe_a_reservation():
    def it_holds_the_time_for_someone_who_manages_the_room(client, guild, studio, mailoutbox):
        keeper = _staff(client, guild)
        # No hours and no horizon ration a manager.
        response = client.post(GUIDE, _reservation(studio, at(22), at(23), space_open="on", space_note="Front only"))
        held = EquipmentReservation.objects.get()
        assert (held.kind, held.member, held.purpose) == (EquipmentReservation.Kind.BLOCK, keeper, "Zine Table")
        assert (held.starts_at, held.ends_at) == (at(22), at(23))
        assert (held.space_open, held.space_note) == (True, "Front only")
        assert response["Location"] == f"{reverse('hub_equipment_detail', args=[studio.slug])}?day={the_day()}"
        assert _messages(response) == ["Visual Arts is reserved for Zine Table."]
        assert not mailoutbox and not CommunityEvent.objects.exists()

    def it_books_like_anyone_else_for_someone_who_does_not(client, common):
        member = _sign_in(client)
        client.post(GUIDE, _reservation(common))
        booked = EquipmentReservation.objects.get()
        assert (booked.kind, booked.member) == (EquipmentReservation.Kind.RESERVATION, member)
        assert booked.status == EquipmentReservation.Status.CONFIRMED and not booked.space_open

    def it_holds_a_member_to_the_rooms_hours_and_limits(client, common):
        _sign_in(client)
        response = client.post(GUIDE, _reservation(common, at(21), at(23)))
        assert "outside this equipment&#x27;s open hours" in response.content.decode()
        assert response.context["config"]["errorSteps"] == [2]
        assert 'value="Zine Table"' in response.content.decode()
        response = client.post(GUIDE, _reservation(common, at(8), at(18)))
        assert response.status_code == 200
        assert not EquipmentReservation.objects.exists()

    def it_refuses_a_room_that_is_not_theirs(client, studio, common):
        _sign_in(client)
        tool = EquipmentFactory(name="Etching Press")
        for item in (studio.pk, tool.pk, 99999, ""):
            response = client.post(GUIDE, {**_reservation(common), "item": item})
            assert response.status_code == 200
            assert response.context["config"]["errorSteps"] == [2]
        # Nor an answer Start did not offer them.
        assert client.post(GUIDE, {"what": "event", **_event()}).status_code == 403
        assert not EquipmentReservation.objects.exists() and not CommunityEvent.objects.exists()

    def it_refuses_a_time_something_else_has(client, guild, studio):
        _staff(client, guild)
        an_event(studio.area, at(17), at(19), title="Glass Night")
        html = client.post(GUIDE, _reservation(studio)).content.decode()
        assert "Visual Arts is taken from 5:00 PM to 7:00 PM." in html and "data-where-error" not in html
        assert not EquipmentReservation.objects.exists()

    def it_says_so_when_somebody_got_there_first(client, common):
        _sign_in(client)
        with patch("hub.reserve_guide.GuideItem.problem", return_value=""):
            a_booking(common, at(18), at(19), space_open=True)
            html = client.post(GUIDE, _reservation(common)).content.decode()
        assert "data-where-error" in html and "That time was just taken." in html
        assert EquipmentReservation.objects.count() == 1

    def it_needs_to_be_for_something_and_to_end_after_it_starts(client, common):
        _sign_in(client)
        response = client.post(GUIDE, _reservation(common, purpose=" "))
        assert response.context["config"]["errorSteps"] == [4]
        assert "Say what it is for." in response.content.decode()
        response = client.post(GUIDE, _reservation(common, at(20), at(18)))
        assert response.context["config"]["errorSteps"] == [2]
        assert "End time must be after the start." in response.content.decode()
        assert client.post(GUIDE, {"what": "room"}).context["config"]["errorSteps"] == [2, 4]

    def it_says_a_request_was_sent_when_the_room_began_needing_approval_meanwhile(client, common):
        _sign_in(client)
        with patch.object(Equipment, "books_by_time_alone", return_value=True):
            Equipment.objects.filter(pk=common.pk).update(requires_approval=True)
            response = client.post(GUIDE, _reservation(common))
        assert EquipmentReservation.objects.get().is_awaiting_approval
        assert _messages(response) == ["Request sent. We'll email you when a manager decides."]

    @pytest.mark.parametrize("start", ["spring", "autumn", "new year"])
    def it_keeps_the_clock_times_across_a_clock_change_and_new_year(client, start):
        """Midnight to 6 AM is five hours long one night and seven another; the booking reads as it was picked."""
        today = timezone.localdate()

        def sunday(year: int, month: int, nth: int) -> date:
            first = date(year, month, 1)
            return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

        day = next(
            found
            for year in (today.year, today.year + 1)
            for found in [
                {"spring": sunday(year, 3, 2), "autumn": sunday(year, 11, 1), "new year": date(year, 1, 1)}[start]
            ]
            if found > today + timedelta(days=1)
        )
        room = a_room(LocationFactory(name="Night Room"), name="Night Room")
        Equipment.objects.filter(pk=room.pk).update(max_advance_days=800)
        EquipmentHoursFactory(equipment=room, weekday=day.weekday(), start_time=time(0), end_time=time(8))
        _sign_in(client)
        starts, ends = (timezone.make_aware(datetime.combine(day, time(hour))) for hour in (0, 6))
        assert client.post(GUIDE, _reservation(room, starts, ends)).status_code == 302
        booked = EquipmentReservation.objects.get()
        assert (booked.starts_at, booked.ends_at) == (starts, ends)


def describe_what_opens_its_own_page():
    def _page(item: Equipment, day: str = "") -> str:
        return reverse("hub_equipment_detail", args=[item.slug]) + (f"?day={day}" if day else "")

    def it_opens_a_tool_for_everyone_on_the_day_picked(client, guild):
        tool = EquipmentFactory(name="Etching Press", guild=guild)
        _staff(client, guild)
        response = client.post(GUIDE, {**_reservation(tool), "what": "tool"})
        assert response["Location"] == _page(tool, str(the_day()))
        assert client.post(GUIDE, {"what": "tool", "item": tool.pk})["Location"] == _page(tool)
        past = str(timezone.localdate() - timedelta(days=3))
        assert client.post(GUIDE, {"what": "tool", "item": tool.pk, "starts_at": past})["Location"] == _page(tool)
        assert client.post(GUIDE, {"what": "tool", "item": ""}).status_code == 200
        assert not EquipmentReservation.objects.exists()

    @pytest.mark.parametrize(
        "needs",
        [
            {"requires_approval": True},
            {"pricing": Equipment.Pricing.HOURLY, "hourly_rate_cents": 1000},
            {"usage_agreement_text": "Sweep up after."},
            {"is_closed": True},
            {"season_starts_on": date(2036, 3, 1), "season_ends_on": date(2036, 9, 1)},
            "orientation",
        ],
    )
    def it_opens_a_room_that_needs_more_than_a_time(client, common, needs):
        if needs == "orientation":
            common.set_unlocking_ways([[OrientationTypeFactory(name="Room Basics", guild=common.guild)]])
        else:
            Equipment.objects.filter(pk=common.pk).update(**needs)
        _sign_in(client)
        assert 'data-own="1"' in client.get(GUIDE).content.decode()
        response = client.post(GUIDE, _reservation(common))
        assert response["Location"] == _page(common, str(the_day()))
        assert not EquipmentReservation.objects.exists()
        # Whoever manages it holds the time as ever.
        _staff(client, common.guild)
        assert 'data-own="1"' not in client.get(GUIDE).content.decode()
        client.post(GUIDE, _reservation(common))
        assert EquipmentReservation.objects.get().is_block


def describe_the_day():
    DAY = "/reserve/day/"

    def _ask(client: Client, **data: Any) -> str:
        response = client.get(DAY, {key: value for key, value in data.items()})
        assert response.status_code == 200
        return response.content.decode()

    def it_is_refused_like_the_guide(client, studio):
        _sign_in(client)
        assert client.get(DAY, {"what": "event", "area": studio.area_id}).status_code == 403
        assert client.get(DAY, {"what": "room", "item": studio.pk}).status_code == 403
        assert client.get(DAY).status_code == 403

    def it_shows_the_rooms_day_as_soon_as_a_date_is_picked(client, guild, studio):
        _staff(client, guild)
        an_event(studio.area, at(15), at(17), title="Open Studio")
        an_event(studio.area, at(9), at(10), title="Coffee", space_open=True)
        html = _ask(client, what="event", area=studio.area_id, starts_at=str(the_day()))
        assert f"Visual Arts on {the_day():%A, %B} {the_day().day}" in html
        for line in ("8:00 AM to 3:00 PM", "3:00 PM to 5:00 PM", "Open Studio · Event", "Coffee · Open to others"):
            assert line in html
        assert "data-room-clash" not in html

    def it_names_a_clash_and_a_shared_space(client, guild, studio):
        _staff(client, guild)
        a_class(studio.area, at(19), at(21))
        asked = {"what": "event", "area": studio.area_id, "starts_at": _stamp(at(18)), "ends_at": _stamp(at(20))}
        html = _ask(client, **asked)
        assert 'data-room-clash="taken"' in html and f"{label()}, 7:00 PM to 9:00 PM · Class" in html
        asked = {"what": "room", "item": studio.pk, "starts_at": _stamp(at(18)), "ends_at": _stamp(at(20))}
        assert "Visual Arts is taken from 7:00 PM to 9:00 PM." in _ask(client, **asked)
        assert "data-room-clash" not in _ask(client, **{**asked, "ends_at": _stamp(at(19))})

    def it_names_the_rooms_own_reservation_and_what_the_service_would_refuse(client, common):
        _sign_in(client)
        a_booking(common, at(18), at(19), purpose="Quilt Circle")
        asked = {"what": "room", "item": common.pk, "starts_at": _stamp(at(18)), "ends_at": _stamp(at(20))}
        html = _ask(client, **asked)
        assert "Common Area is taken from 6:00 PM to 7:00 PM." in html and "Quilt Circle" in html
        html = _ask(client, **{**asked, "starts_at": _stamp(at(21)), "ends_at": _stamp(at(23))})
        assert 'data-room-clash="taken"' in html and "open hours" in html
        assert "data-room-clash" not in _ask(
            client, **{**asked, "starts_at": _stamp(at(19)), "ends_at": _stamp(at(20))}
        )

    def it_lists_only_what_is_there_for_a_location_no_item_reserves(client):
        area = LocationFactory(name="Wood Shop")
        _sign_in(client, role=Member.FogRole.ADMIN)
        assert "Nothing else is there this day." in _ask(client, what="event", area=area.pk, starts_at=str(the_day()))
        # One that runs all night is cut to the day.
        an_event(area, at(20, plus=-1), at(2), title="Night Shift")
        html = _ask(client, what="event", area=area.pk, starts_at=str(the_day()))
        assert "12:00 AM to 2:00 AM" in html and "Night Shift · Event" in html

    def it_reads_a_shared_spaces_own_schedule(client, guild):
        bed = EquipmentFactory(name="Bed 4", kind=Equipment.Kind.SPACE, guild=guild, max_advance_days=90)
        for weekday in range(7):
            EquipmentHoursFactory(equipment=bed, weekday=weekday, start_time=time(8), end_time=time(22))
        _staff(client, guild)
        wren = MemberFactory(full_legal_name="Wren Sample")
        Status = EquipmentReservation.Status
        a_booking(bed, at(9), at(10), member=wren, purpose="Tomatoes")
        a_booking(bed, at(10), at(11), member=wren, purpose="")
        a_booking(bed, at(11), at(12), member=wren, status=Status.PENDING_APPROVAL)
        a_booking(bed, at(12), at(13), member=wren, status=Status.PENDING_PAYMENT)
        slot = OrientationSlotFactory(
            guild=None,
            orientation_type=OrientationTypeFactory(name="Bed Basics", guild=None, equipment=bed),
            starts_at=at(14),
            ends_at=at(15),
        )
        OrientationBookingFactory(slot=slot, member=wren)
        html = _ask(client, what="room", item=bed.pk, starts_at=str(the_day()))
        name = wren.display_name
        for line in (f"{name} · Tomatoes", f">{name}<", f"{name} · Awaiting approval", ">Held<", "Orientation ·"):
            assert line in html
        assert "No open hours this day." not in html

    def it_says_when_the_room_is_shut_that_day(client, common):
        _sign_in(client)
        common.hours_rules.all().delete()
        assert "No open hours this day." in _ask(client, what="room", item=common.pk, starts_at=str(the_day()))

    def it_answers_half_typed_and_absurd_input_with_nothing(client, guild, studio):
        _staff(client, guild)
        for asked in (
            {"what": "event"},
            {"what": "event", "area": "x"},
            {"what": "room", "item": "x"},
            {"what": "room", "item": studio.pk, "starts_at": "0202-01-01T10:00", "ends_at": "9999-12-31T10:00"},
            {"what": "event", "area": studio.area_id, "starts_at": "9999-12-31T10:00", "ends_at": "9999-12-31T11:00"},
        ):
            html = _ask(client, **asked)
            assert "data-reserve-day" not in html and "data-room-clash" not in html

    def it_shows_a_room_with_its_own_page_its_day_and_no_verdict(client, common):
        Equipment.objects.filter(pk=common.pk).update(requires_approval=True)
        _sign_in(client)
        asked = {"what": "room", "item": common.pk, "starts_at": _stamp(at(23)), "ends_at": _stamp(at(22))}
        html = _ask(client, **asked)
        assert "data-reserve-day" in html and "data-room-clash" not in html


def describe_the_calendar():
    def _titles(client: Client) -> str:
        months = (the_day().year - timezone.localdate().year) * 12 + the_day().month - timezone.localdate().month
        url = reverse("hub_community_calendar_events")
        return client.get(url, {"view": "month", "month_offset": months}).content.decode()

    def it_shows_a_room_with_what_it_is_for_a_hold_included(client, guild, studio, common):
        tool = EquipmentFactory(name="Etching Press", guild=guild)
        block = EquipmentReservation.Kind.BLOCK
        a_booking(studio, at(18), at(20), kind=block, purpose="Guild Meeting")
        a_booking(common, at(18), at(20), purpose="Zine Table")
        a_booking(tool, at(10), at(11), kind=block, purpose="New rollers")
        wren = MemberFactory(full_legal_name="Wren Sample")
        a_booking(tool, at(12), at(13), member=wren, purpose="Posters")
        _sign_in(client)
        shown = _titles(client)
        assert "Visual Arts · Guild Meeting" in shown and "Common Area · Zine Table" in shown
        # A tool reads as it did: whose it is, and nothing about a manager's hold.
        assert f"Etching Press · {wren.short_name}" in shown and "New rollers" not in shown

    def it_tells_a_signed_out_visitor_only_that_it_is_reserved(client, common):
        a_booking(common, at(18), at(20), purpose="Zine Table")
        shown = _titles(client)
        assert "Zine Table" not in shown
