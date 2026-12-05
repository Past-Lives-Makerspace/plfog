"""BDD specs for people going on the guild page's orientations (#1473).

Within each orientation type, a time with people going (requested or confirmed bookings) and a
seat left comes first, soonest first, with "N people going, join them"; every other time stays
plain in date order. The Overview's Get Involved card points at the soonest such time across the
types the member can still book. The guild's Show how many people are going setting turns both off.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import dateformat, timezone

from hub.forms import GuildOrientationSettingsForm
from membership.orientations import going_first, mark_going, soonest_going
from membership.models import (
    Guild,
    GuildOrientationSettings,
    Member,
    OrientationBooking,
    OrientationSlot,
    OrientationType,
)
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

CONFIRMED = OrientationBooking.Status.CONFIRMED
REQUESTED = OrientationBooking.Status.REQUESTED
PENDING = OrientationBooking.Status.PENDING_PAYMENT
GOING_CARD = "data-orientation-going-card="
HELP_LINE = (
    "Orientation times people already booked, with seats left, come first and say how many are going, "
    "to invite others to join them. Names are never shown."
)


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    if fog_role != Member.FogRole.MEMBER:
        member = user.member
        member.fog_role = fog_role
        member.save()
        member.sync_user_permissions()
    client.login(username=username, password="pass")
    return user


def _guild(**settings: Any) -> Guild:
    guild = GuildFactory()
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True, **settings)
    return guild


def _slot(guild: Guild, orientation_type: OrientationType, days: int, *, seats: int = 4) -> OrientationSlot:
    starts = timezone.now() + timedelta(days=days)
    return OrientationSlotFactory(
        guild=guild,
        orientation_type=orientation_type,
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
        seats=seats,
    )


def _book(slot: OrientationSlot, status: str, count: int = 1, **fields: Any) -> None:
    for _ in range(count):
        OrientationBookingFactory(slot=slot, status=status, **fields)


def _get(client: Client, guild: Guild) -> Any:
    response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
    assert response.status_code == 200
    return response


def _section_slots(response: Any, orientation_type: OrientationType) -> list[OrientationSlot]:
    (section,) = [s for s in response.context["orientation_sections"] if s["type"].pk == orientation_type.pk]
    return section["slots"]


def _when(starts_at: datetime) -> str:
    local = timezone.localtime(starts_at)
    return f"{dateformat.format(local, 'D M j')}, {dateformat.time_format(local, 'g:i A')}"


def describe_the_orientations_tab():
    def it_lists_a_time_two_people_are_going_to_first_with_its_count(client: Client):
        _login(client, "go1")
        guild = _guild()
        basics = OrientationTypeFactory(guild=guild, name="Shop Basics")
        unbooked = _slot(guild, basics, 3)
        going = _slot(guild, basics, 5)
        _book(going, CONFIRMED, 2)
        response = _get(client, guild)
        assert _section_slots(response, basics) == [going, unbooked]
        assert [slot.going for slot in _section_slots(response, basics)] == [2, 0]
        content = response.content.decode()
        assert content.count("going, join them") == 2  # the row and the Overview card
        row = content.split("pl-orient-slots__row pl-orient-slots__row--going", 1)[1].split("</li>", 1)[0]
        assert '<span class="pl-orient-going" data-orientation-going="2">2 people going, join them</span>' in row
        assert f"book-slot-{going.pk}" in row
        assert content.index(f"book-slot-{going.pk}") < content.index(f"book-slot-{unbooked.pk}")
        assert content.count("pl-orient-slots__row--going") == 1

    def it_says_one_person_for_one_requested_booking(client: Client):
        _login(client, "go2")
        guild = _guild()
        slot = _slot(guild, OrientationTypeFactory(guild=guild), 3)
        _book(slot, REQUESTED)
        content = _get(client, guild).content.decode()
        assert '<span class="pl-orient-going" data-orientation-going="1">1 person going, join them</span>' in content

    def it_puts_going_times_first_soonest_first_then_the_rest_in_date_order(client: Client):
        _login(client, "go3")
        guild = _guild()
        basics = OrientationTypeFactory(guild=guild)
        first_plain = _slot(guild, basics, 3)
        later_going = _slot(guild, basics, 7)
        second_plain = _slot(guild, basics, 4)
        sooner_going = _slot(guild, basics, 6)
        _book(later_going, CONFIRMED)
        _book(sooner_going, REQUESTED, 3)
        response = _get(client, guild)
        assert _section_slots(response, basics) == [sooner_going, later_going, first_plain, second_plain]

    def it_shows_no_label_on_a_full_time_or_one_holding_only_a_checkout(client: Client):
        _login(client, "go4")
        guild = _guild()
        basics = OrientationTypeFactory(guild=guild)
        unbooked = _slot(guild, basics, 3)
        full = _slot(guild, basics, 4, seats=2)
        _book(full, CONFIRMED, 2)
        checkout = _slot(guild, basics, 5)
        _book(checkout, PENDING)
        response = _get(client, guild)
        assert _section_slots(response, basics) == [unbooked, full, checkout]
        assert [slot.going for slot in _section_slots(response, basics)] == [0, 0, 0]
        content = response.content.decode()
        assert "going, join them" not in content
        assert "pl-orient-slots__row--going" not in content
        assert GOING_CARD not in content

    def it_counts_a_checkout_toward_full_but_not_toward_going(client: Client):
        _login(client, "go5")
        guild = _guild()
        slot = _slot(guild, OrientationTypeFactory(guild=guild), 3, seats=4)
        _book(slot, CONFIRMED, 2)
        _book(slot, PENDING)
        response = _get(client, guild)
        assert [s.going for s in response.context["orientation_sections"][0]["slots"]] == [2]

    def it_never_names_or_pictures_the_people_going(client: Client):
        _login(client, "go6")
        guild = _guild()
        slot = _slot(guild, OrientationTypeFactory(guild=guild), 3)
        _book(slot, CONFIRMED, member=MemberFactory(preferred_name="Zebulonia", full_legal_name="Zebulonia Quist"))
        content = _get(client, guild).content.decode()
        assert "1 person going, join them" in content
        assert "Zebulonia" not in content
        assert "Quist" not in content

    def describe_when_the_setting_is_off():
        def it_lists_times_in_plain_date_order_with_no_labels_and_no_card(client: Client):
            _login(client, "off1")
            guild = _guild(show_going=False)
            basics = OrientationTypeFactory(guild=guild)
            unbooked = _slot(guild, basics, 3)
            booked = _slot(guild, basics, 5)
            _book(booked, CONFIRMED, 2)
            response = _get(client, guild)
            assert _section_slots(response, basics) == [unbooked, booked]
            assert [slot.going for slot in _section_slots(response, basics)] == [0, 0]
            assert response.context["orientation_going_slot"] is None
            content = response.content.decode()
            assert "going, join them" not in content
            assert "pl-orient-slots__row--going" not in content
            assert GOING_CARD not in content


def describe_the_overview_going_card():
    def it_points_at_the_soonest_going_time_across_the_types(client: Client):
        _login(client, "card1")
        guild = _guild()
        lathe = OrientationTypeFactory(guild=guild, name="Lathe Basics")
        saw = OrientationTypeFactory(guild=guild, name="Table Saw Basics")
        later = _slot(guild, lathe, 6)
        _book(later, CONFIRMED)
        soonest = _slot(guild, saw, 4)
        _book(soonest, CONFIRMED, 3)
        _slot(guild, lathe, 3)  # sooner, but nobody is going
        response = _get(client, guild)
        assert response.context["orientation_going_slot"] == soonest
        content = response.content.decode()
        card = content.split(f'{GOING_CARD}"{saw.pk}"', 1)[1].split("</button>", 1)[0]
        assert f"document.getElementById('orientation-type-{saw.pk}')" in card
        # Scrolled to, never outlined: the green rows are enough (Felix, 2026-12-04).
        assert "pl-orient-type--highlight" not in card
        assert "el?.scrollIntoView" in card
        assert "section = 'orientations'" in card
        assert '<span class="pl-orient-going">3 people going, join them</span>' in card
        assert f'<span class="pl-orient-going-card__what">Table Saw Basics, {_when(soonest.starts_at)}</span>' in card
        # The card sits above Join an Orientation, inside Get Involved.
        assert content.index(GOING_CARD) < content.index("Join an Orientation")
        assert content.count(GOING_CARD) == 1

    def it_is_absent_with_no_qualifying_time(client: Client):
        _login(client, "card2")
        guild = _guild()
        _slot(guild, OrientationTypeFactory(guild=guild), 3)
        response = _get(client, guild)
        assert response.context["orientation_going_slot"] is None
        content = response.content.decode()
        assert "Join an Orientation" in content
        assert GOING_CARD not in content

    def it_is_absent_while_orientations_are_paused(client: Client):
        _login(client, "card3")
        guild = _guild(is_closed=True)
        slot = _slot(guild, OrientationTypeFactory(guild=guild), 3)
        _book(slot, CONFIRMED)
        assert GOING_CARD not in _get(client, guild).content.decode()

    def it_is_absent_once_the_member_completed_every_type(client: Client):
        user = _login(client, "card4")
        guild = _guild()
        basics = OrientationTypeFactory(guild=guild)
        _book(_slot(guild, basics, 3), CONFIRMED)
        OrientationRecordFactory(member=user.member, orientation_type=basics)
        response = _get(client, guild)
        assert response.context["orientation_all_done"] is True
        content = response.content.decode()
        assert GOING_CARD not in content
        assert "Join an Orientation" not in content

    @pytest.mark.parametrize("state", ["completed", "booked", "checkout"])
    def it_skips_a_type_the_member_completed_booked_or_holds_a_checkout_on(client: Client, state: str):
        user = _login(client, f"card5{state}")
        guild = _guild()
        taken = OrientationTypeFactory(guild=guild, name="Taken Type")
        _book(_slot(guild, taken, 3), CONFIRMED)
        other = OrientationTypeFactory(guild=guild, name="Other Type")
        other_going = _slot(guild, other, 6)
        _book(other_going, REQUESTED)
        if state == "completed":
            OrientationRecordFactory(member=user.member, orientation_type=taken)
        else:
            _book(_slot(guild, taken, 8), CONFIRMED if state == "booked" else PENDING, member=user.member)
        response = _get(client, guild)
        assert response.context["orientation_going_slot"] == other_going
        assert f'{GOING_CARD}"{other.pk}"' in response.content.decode()

    def it_is_absent_when_the_only_going_time_is_on_a_type_the_member_booked(client: Client):
        user = _login(client, "card6")
        guild = _guild()
        basics = OrientationTypeFactory(guild=guild)
        OrientationTypeFactory(guild=guild, name="Second Type")  # still open, so Join an Orientation shows
        _book(_slot(guild, basics, 3), CONFIRMED)
        _book(_slot(guild, basics, 5), REQUESTED, member=user.member)
        response = _get(client, guild)
        assert response.context["orientation_going_slot"] is None
        content = response.content.decode()
        assert "Join an Orientation" in content
        assert GOING_CARD not in content


def describe_query_count():
    def it_adds_no_query_per_going_slot(client: Client):
        _login(client, "goq1")
        guild = _guild()
        basics = OrientationTypeFactory(guild=guild)
        url = reverse("hub_guild_detail", args=[guild.slug])

        def count_queries() -> int:
            client.get(url)  # warm the session and per-request caches so both samples are steady state
            with CaptureQueriesContext(connection) as ctx:
                assert client.get(url).status_code == 200
            return len(ctx.captured_queries)

        for days in (3, 4):
            _book(_slot(guild, basics, days), CONFIRMED, 2)
        with_two = count_queries()
        for days in range(5, 15):
            _book(_slot(guild, basics, days), REQUESTED)
        assert count_queries() == with_two


def describe_the_setting():
    def it_is_on_by_default_for_a_new_guild(client: Client):
        assert GuildOrientationSettings.objects.create(guild=GuildFactory()).show_going is True

    def it_is_on_the_form_with_its_label_and_help_line():
        field = GuildOrientationSettingsForm().fields["show_going"]
        assert field.label == "Show how many people are going"
        assert field.help_text == HELP_LINE

    def it_renders_on_the_guild_orientations_editor_checked(client: Client):
        _login(client, "set1", fog_role=Member.FogRole.ADMIN)
        guild = _guild()
        content = client.get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        assert "Show how many people are going" in content
        assert HELP_LINE in content
        assert 'name="show_going"' in content
        checkbox = content.split('name="show_going"', 1)[1].split(">", 1)[0]
        assert "checked" in checkbox

    @pytest.mark.parametrize(("posted", "saved"), [({}, False), ({"show_going": "on"}, True)])
    def it_saves_the_setting(client: Client, posted: dict[str, str], saved: bool):
        _login(client, f"set2{saved}", fog_role=Member.FogRole.ADMIN)
        guild = _guild(show_going=not saved)
        payload = {"is_enabled": "on", "allow_custom_requests": "on", "info": "", "closed_message": "", **posted}
        response = client.post(reverse("hub_guild_orientation_edit", args=[guild.pk]), payload)
        assert response.status_code == 302
        assert GuildOrientationSettings.objects.get(guild=guild).show_going is saved


def describe_the_going_helpers():
    """membership.orientations.mark_going / going_first / soonest_going, directly (#1473)."""

    def _annotated(*slots: OrientationSlot) -> list[OrientationSlot]:
        by_pk = {
            slot.pk: slot
            for slot in OrientationSlot.objects.filter(pk__in=[s.pk for s in slots])
            .with_seat_holding_count()
            .with_active_booking_count()
        }
        return [by_pk[slot.pk] for slot in slots]

    def describe_mark_going():
        def it_counts_requested_and_confirmed_but_not_a_checkout():
            guild = _guild()
            slot = _slot(guild, OrientationTypeFactory(guild=guild), 3)
            _book(slot, CONFIRMED)
            _book(slot, REQUESTED)
            _book(slot, PENDING)
            (loaded,) = _annotated(slot)
            mark_going([loaded], show_going=True)
            assert loaded.going == 2

        def it_marks_a_full_time_zero():
            guild = _guild()
            slot = _slot(guild, OrientationTypeFactory(guild=guild), 3, seats=2)
            _book(slot, CONFIRMED)
            _book(slot, PENDING)
            (loaded,) = _annotated(slot)
            mark_going([loaded], show_going=True)
            assert loaded.going == 0

        def it_marks_every_time_zero_with_the_setting_off():
            guild = _guild()
            slot = _slot(guild, OrientationTypeFactory(guild=guild), 3)
            _book(slot, CONFIRMED, 2)
            (loaded,) = _annotated(slot)
            mark_going([loaded], show_going=False)
            assert loaded.going == 0

        def it_reads_the_annotations_with_no_query(django_assert_num_queries: Any):
            guild = _guild()
            basics = OrientationTypeFactory(guild=guild)
            slots = [_slot(guild, basics, days) for days in (3, 4, 5)]
            _book(slots[0], CONFIRMED)
            loaded = _annotated(*slots)
            with django_assert_num_queries(0):
                mark_going(loaded, show_going=True)
            assert [slot.going for slot in loaded] == [1, 0, 0]

    def _marked(days: int, going: int) -> OrientationSlot:
        slot = OrientationSlot(starts_at=timezone.now() + timedelta(days=days))
        slot.going = going
        return slot

    def describe_going_first():
        def it_lists_going_times_soonest_first_then_the_rest_in_date_order():
            plain_soon, going_late, plain_late, going_soon = _marked(1, 0), _marked(9, 1), _marked(4, 0), _marked(6, 3)
            assert going_first([plain_soon, going_late, plain_late, going_soon]) == [
                going_soon,
                going_late,
                plain_soon,
                plain_late,
            ]

        def it_returns_an_empty_list_for_no_slots():
            assert going_first([]) == []

    def describe_soonest_going():
        def it_picks_the_soonest_time_people_are_going_to():
            later, sooner = _marked(8, 2), _marked(5, 1)
            assert soonest_going([_marked(1, 0), later, sooner]) is sooner

        def it_is_none_when_nobody_is_going():
            assert soonest_going([_marked(1, 0), _marked(2, 0)]) is None
            assert soonest_going([]) is None
