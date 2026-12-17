"""Specs for Change Time on the hub (#1738).

The member's booking card (Change time, the waiting change with Keep My Current Time), the
picker and its POST, who is refused, the request page's Confirm and Decline, and the no-login
change links. Member names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from membership import orientations
from membership.models import ChangeTarget, Member, OrientationBooking, OrientationSlot
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MembershipPlanFactory,
    OrientationAvailabilityBlockFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _user(username: str) -> Member:
    MembershipPlanFactory()
    return User.objects.create_user(username=username, password="pass", email=f"{username}@example.com").member


class _World:
    """A guild with a lead, a 60 minute type, the member's booking 5 days out and a free time 7 days out."""

    def __init__(self, client: Client, *, status: str = OrientationBooking.Status.REQUESTED) -> None:
        self.client = client
        self.lead = _user("chv_lead")
        self.guild = GuildFactory(guild_lead=self.lead, name="Fernhollow Guild")
        GuildOrientationSettingsFactory(guild=self.guild, is_enabled=True)
        self.type = OrientationTypeFactory(guild=self.guild, name="Bandsaw Basics", duration_minutes=60)
        self.old_slot = self.slot(5)
        self.member = _user("chv_member")
        self.booking = OrientationBookingFactory(slot=self.old_slot, member=self.member, status=status)
        self.new_slot = self.slot(7)
        client.force_login(self.member.user)

    def slot(self, days: int, *, seats: int = 4) -> OrientationSlot:
        local = timezone.localtime(timezone.now() + timedelta(days=days))
        start = local.replace(hour=14, minute=0, second=0, microsecond=0)
        return OrientationSlotFactory(
            guild=self.guild,
            orientation_type=self.type,
            starts_at=start,
            ends_at=start + timedelta(hours=1),
            seats=seats,
        )

    def fresh(self) -> OrientationBooking:
        return OrientationBooking.objects.get(pk=self.booking.pk)

    def guild_page(self, query: str = "") -> str:
        return self.client.get(reverse("hub_guild_detail", args=[self.guild.slug]) + query).content.decode()

    def picker_url(self) -> str:
        return reverse("hub_orientation_change_mine", args=[self.booking.pk])

    def ask(self) -> OrientationBooking:
        orientations.change_orientation_time(
            self.booking, ChangeTarget(starts_at=self.new_slot.starts_at, slot=self.new_slot)
        )
        return self.fresh()


def _messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def describe_the_booking_card():
    def it_shows_change_time_beside_cancel_on_a_request(client: Client):
        world = _World(client)

        content = world.guild_page()

        assert f'data-change-time="{world.booking.pk}"' in content
        assert world.picker_url() in content
        assert f'id="change-time-{world.booking.pk}-body"' in content
        assert 'hx-trigger="click, load"' not in content

    def it_shows_it_on_a_confirmed_booking_and_on_the_orientations_page(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)

        content = client.get("/orientations/").content.decode()

        assert f'data-change-time="{world.booking.pk}"' in content
        assert "?next=/orientations/" in content

    def it_shows_it_until_the_start_with_no_late_window(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        start = timezone.now() + timedelta(hours=2)
        OrientationSlot.objects.filter(pk=world.old_slot.pk).update(starts_at=start, ends_at=start + timedelta(hours=1))

        assert f'data-change-time="{world.booking.pk}"' in world.guild_page()

    def it_opens_the_picker_on_arrival_from_the_emailed_link(client: Client):
        world = _World(client)

        content = world.guild_page(f"?tab=orientations&type={world.type.pk}&change={world.booking.pk}")

        assert 'hx-trigger="click, load"' in content
        assert f"$dispatch('open-modal', 'change-time-{world.booking.pk}')" in content

    def it_shows_the_waiting_change_with_keep_my_current_time(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        world.ask()

        content = world.guild_page()

        assert f'data-orientation-change="{world.booking.pk}"' in content
        assert "You asked to move to" in content
        assert "Your time stays the same until an Orientor confirms." in content
        assert "data-change-keep" in content
        assert reverse("hub_orientation_change_keep", args=[world.booking.pk]) in content

    def it_shows_nothing_on_a_cancelled_booking(client: Client):
        world = _World(client)
        world.booking.cancel()

        content = world.guild_page()

        assert "data-change-time" not in content
        assert "data-orientation-change" not in content


def describe_the_picker():
    def it_lists_the_open_times_without_the_current_one(client: Client):
        world = _World(client)
        start = timezone.localtime(world.new_slot.starts_at) + timedelta(days=1, hours=-4)
        OrientationAvailabilityBlockFactory(guild=world.guild, starts_at=start, ends_at=start + timedelta(hours=1))

        content = client.get(world.picker_url() + "?next=/orientations/").content.decode()

        assert f'data-change-picker="{world.booking.pk}"' in content
        assert f'value="slot:{world.new_slot.pk}"' in content
        assert f'value="slot:{world.old_slot.pk}"' not in content
        assert content.count("data-change-option") == 2
        assert "Your request moves to the new time right away." in content
        assert 'name="next" value="/orientations/"' in content

    def it_says_a_confirmed_booking_stays_until_an_orientor_confirms(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)

        content = client.get(world.picker_url()).content.decode()

        assert "It stays until an Orientor confirms the new time." in content
        assert 'name="next"' not in content

    def it_ignores_a_next_off_site(client: Client):
        world = _World(client)

        content = client.get(world.picker_url() + "?next=https://example.com/").content.decode()

        assert 'name="next"' not in content

    def it_says_when_there_are_no_other_times(client: Client):
        world = _World(client)
        world.new_slot.delete()

        content = client.get(world.picker_url()).content.decode()

        assert "No other open times right now. Write to the Orientors below." in content

    def it_says_a_booking_that_started_cannot_change(client: Client):
        world = _World(client)
        start = timezone.now() - timedelta(minutes=5)
        OrientationSlot.objects.filter(pk=world.old_slot.pk).update(starts_at=start)

        content = client.get(world.picker_url()).content.decode()

        assert "data-change-closed" in content

    def it_refuses_someone_elses_booking(client: Client):
        world = _World(client)
        client.force_login(_user("chv_stranger").user)

        assert client.get(world.picker_url()).status_code == 403
        assert client.post(world.picker_url(), {"time": f"slot:{world.new_slot.pk}"}).status_code == 403
        assert world.fresh().slot == world.old_slot

    def it_sends_a_signed_out_visitor_to_log_in(client: Client):
        world = _World(client)
        client.logout()

        response = client.get(world.picker_url())

        assert response.status_code == 302
        assert "/login" in response["Location"] or "/accounts/" in response["Location"]


def describe_posting_a_change():
    def it_moves_a_request_and_lands_on_the_owner_page(client: Client):
        world = _World(client)

        response = client.post(world.picker_url(), {"time": f"slot:{world.new_slot.pk}"})

        assert response.status_code == 302
        assert response["Location"].startswith(reverse("hub_guild_detail", args=[world.guild.slug]))
        assert world.fresh().slot == world.new_slot
        assert _messages(response) == ["Your request moved to the new time. The Orientors for it will confirm it."]

    def it_asks_for_a_confirmed_booking_and_lands_on_next(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)

        response = client.post(world.picker_url(), {"time": f"slot:{world.new_slot.pk}", "next": "/orientations/"})

        assert response["Location"] == "/orientations/"
        booking = world.fresh()
        assert booking.slot == world.old_slot
        assert booking.change_slot == world.new_slot
        assert _messages(response) == [
            "We asked the Orientors to move you. Your time stays the same until one confirms."
        ]

    def it_refuses_a_time_no_longer_offered(client: Client):
        world = _World(client)

        response = client.post(world.picker_url(), {"time": f"slot:{world.old_slot.pk}"})

        assert _messages(response) == ["That time is no longer open. Pick another one."]
        assert world.fresh().slot == world.old_slot

    def it_shows_the_services_refusal(client: Client):
        world = _World(client)
        start = timezone.now() - timedelta(minutes=5)
        OrientationSlot.objects.filter(pk=world.old_slot.pk).update(starts_at=start)

        response = client.post(world.picker_url(), {"time": f"slot:{world.new_slot.pk}"})

        assert _messages(response) == ["This orientation can't change time anymore."]
        assert world.fresh().slot == world.old_slot


def describe_keep_my_current_time():
    def it_withdraws_the_change(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        world.ask()
        url = reverse("hub_orientation_change_keep", args=[world.booking.pk])

        first = client.post(url)
        second = client.post(url)

        assert _messages(first) == ["You kept your current time."]
        assert _messages(second)[-1] == "That change was already answered. Your booking shows where things stand."
        assert world.fresh().change_requested_at is None

    def it_refuses_someone_elses_booking(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        world.ask()
        client.force_login(_user("chv_keep_stranger").user)

        assert client.post(reverse("hub_orientation_change_keep", args=[world.booking.pk])).status_code == 403
        assert world.fresh().change_requested_at is not None


def describe_the_request_page():
    def _as_lead(world: _World) -> str:
        world.client.force_login(world.lead.user)
        return reverse("hub_orientation_respond", args=[world.booking.pk])

    def it_shows_the_change_with_confirm_and_decline(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        url = _as_lead(world)

        content = client.get(url).content.decode()

        assert "data-booking-change" in content
        assert "asked to move from" in content
        assert f'name="change" value="{booking.change_key}"' in content
        assert "data-change-confirm" in content
        assert "data-change-decline" in content

    def it_confirms_the_change(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        url = _as_lead(world)

        response = client.post(url, {"action": "confirm_change", "change": booking.change_key})

        assert world.fresh().slot == world.new_slot
        assert _messages(response) == ["The new time is confirmed. We emailed the member an updated invite."]

    def it_declines_the_change(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        url = _as_lead(world)

        response = client.post(url, {"action": "decline_change", "change": booking.change_key})

        assert world.fresh().slot == world.old_slot
        assert _messages(response) == ["Change declined. The booking keeps its time, and we let the member know."]

    def it_says_a_replaced_change_is_no_longer_open(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        world.ask()
        url = _as_lead(world)

        response = client.post(url, {"action": "confirm_change", "change": "1"})

        assert _messages(response) == ["That change was withdrawn or replaced. The page shows where things stand."]

    def it_shows_no_change_panel_without_one(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)

        assert "data-booking-change" not in client.get(_as_lead(world)).content.decode()


def describe_the_no_login_change_links():
    def _link(booking: OrientationBooking, action: str) -> str:
        token = orientations.make_action_token(booking, action, proposal=booking.change_key)
        return reverse("hub_orientation_action", args=[token])

    def it_asks_before_confirming_and_shows_both_times(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        client.logout()

        content = client.get(_link(booking, "confirm_change")).content.decode()

        assert "Confirm the new time?" in content
        assert "data-change-times" in content
        assert "Confirm new time" in content
        assert world.fresh().change_requested_at is not None

    def it_confirms_on_post(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        client.logout()

        content = client.post(_link(booking, "confirm_change")).content.decode()

        assert "New Time Confirmed" in content
        assert world.fresh().slot == world.new_slot

    def it_declines_on_post(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        client.logout()

        get_content = client.get(_link(booking, "decline_change")).content.decode()
        content = client.post(_link(booking, "decline_change")).content.decode()

        assert "Decline this change?" in get_content
        assert "Decline change" in get_content
        assert "Change Declined" in content

    def it_says_a_withdrawn_change_is_no_longer_open_before_the_click(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        link = _link(booking, "confirm_change")
        orientations.withdraw_member_change(booking)
        client.logout()

        assert "This Change Is No Longer Open" in client.get(link).content.decode()

    def it_says_a_passed_change_has_passed(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        booking = world.ask()
        link = _link(booking, "decline_change")
        OrientationBooking.objects.filter(pk=booking.pk).update(change_starts_at=timezone.now() - timedelta(minutes=1))
        client.logout()

        assert "That New Time Has Passed" in client.get(link).content.decode()

    def it_never_says_a_paid_booking_is_refunded_on_a_change_link(client: Client):
        world = _World(client, status=OrientationBooking.Status.CONFIRMED)
        OrientationBooking.objects.filter(pk=world.booking.pk).update(amount_paid_cents=4000)
        booking = world.ask()
        client.logout()

        content = client.get(_link(booking, "confirm_change")).content.decode()

        assert "refunds" not in content
