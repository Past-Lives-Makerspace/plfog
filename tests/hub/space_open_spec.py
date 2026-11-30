"""Space still open to others: the checkbox, the calendar's door and line, the pages, the slot toggle (#512 part 4)."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.forms import ClassOfferingForm, TeachClassOfferingForm, TeachPublishedClassForm
from classes.models import ClassOffering
from hub.forms import (
    CommunityEventForm,
    EquipmentBlockForm,
    EquipmentOrientationSlotForm,
    EquipmentReservationForm,
    OrientationSlotForm,
)
from hub.views import _get_calendar_context
from membership import equipment as equipment_service
from membership.models import (
    CommunityEvent,
    EquipmentReservation,
    Member,
    OrientationBooking,
    OrientationSlot,
)
from membership.serializers import CommunityEventSerializer
from membership.space_open import SPACE_OPEN_LABEL, SpaceUse
from tests.membership.factories import (
    CommunityEventFactory,
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentReservationFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _soon(days: int = 1) -> Any:
    return timezone.now() + timedelta(days=days)


def _request() -> Any:
    request = RequestFactory().get("/calendar/")
    request.user = AnonymousUser()
    return request


def _user(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pw")
    user.member.fog_role = fog_role
    user.member.save()
    user.member.sync_user_permissions()
    client.force_login(user)
    return user


def _open_class(**fields: Any) -> ClassOffering:
    offering = ClassOfferingFactory(
        category=CategoryFactory(guild=GuildFactory()), status=ClassOffering.Status.PUBLISHED, **fields
    )
    ClassSessionFactory(class_offering=offering, starts_at=_soon(), ends_at=_soon() + timedelta(hours=2))
    return offering


def describe_the_columns():
    def it_leaves_events_and_classes_open_by_default():
        assert CommunityEventFactory().space_open is True
        assert ClassOfferingFactory().space_open is True

    def it_closes_orientation_slots_and_reservations_by_default():
        assert OrientationSlotFactory().space_open is False
        assert EquipmentReservationFactory().space_open is False

    @pytest.mark.parametrize("model", [CommunityEvent, ClassOffering, OrientationSlot, EquipmentReservation])
    def it_labels_and_explains_both_fields_on_every_model(model: Any):
        assert model._meta.get_field("space_open").verbose_name == SPACE_OPEN_LABEL
        assert model._meta.get_field("space_open").help_text
        assert model._meta.get_field("space_note").help_text
        assert model._meta.get_field("space_note").max_length == 140


def describe_where_it_is_set():
    @pytest.mark.parametrize(
        "form_class",
        [
            CommunityEventForm,
            ClassOfferingForm,
            TeachClassOfferingForm,
            TeachPublishedClassForm,
            OrientationSlotForm,
            EquipmentOrientationSlotForm,
        ],
    )
    def it_is_on_every_form_that_makes_or_edits_one(form_class: Any):
        assert {"space_open", "space_note"} <= set(form_class._meta.fields)

    @pytest.mark.parametrize("form_class", [EquipmentReservationForm, EquipmentBlockForm])
    def it_is_on_the_book_a_time_and_block_time_forms(form_class: Any):
        assert form_class.base_fields["space_open"].label == SPACE_OPEN_LABEL

    def it_hands_the_booking_form_s_answer_to_the_service():
        form = EquipmentReservationForm(
            {"starts_at": _soon().isoformat(), "duration_minutes": 60, "space_open": "on", "space_note": " Bay 2 free "}
        )
        assert form.is_valid(), form.errors
        assert form.space() == SpaceUse(open=True, note="Bay 2 free")

    def it_stores_what_a_reservation_says_about_its_space():
        day = timezone.localdate() + timedelta(days=2)
        equipment = EquipmentFactory(name="Etching press")
        EquipmentHoursFactory(equipment=equipment, weekday=day.weekday(), start_time=time(9, 0), end_time=time(17, 0))
        MembershipPlanFactory()
        member = User.objects.create_user(username="reserver", email="reserver@example.com", password="x").member
        member.status = Member.Status.ACTIVE
        member.full_legal_name = "Dana Rivers"
        member.save(update_fields=["status", "full_legal_name"])
        start = timezone.make_aware(datetime.combine(day, time(10, 0)))
        reservation = equipment_service.reserve(
            equipment, member, start, 60, space=SpaceUse(open=True, note="  Rest of the room is free ")
        )
        assert (reservation.space_open, reservation.space_note) == (True, "Rest of the room is free")

    def it_stores_what_a_manager_s_hold_says_about_its_space():
        equipment = EquipmentFactory(name="Etching press")
        manager = MemberFactory(fog_role=Member.FogRole.ADMIN)
        start = timezone.localtime(_soon(3)).replace(hour=9, minute=0, second=0, microsecond=0)
        hold = equipment_service.block_time(
            equipment, manager, start, start + timedelta(hours=2), reason="Maintenance", space=SpaceUse(open=True)
        )
        assert hold.space_open is True
        assert hold.space_note == ""

    def it_keeps_a_hold_closed_when_nothing_is_said():
        equipment = EquipmentFactory(name="Etching press")
        manager = MemberFactory(fog_role=Member.FogRole.ADMIN)
        start = timezone.localtime(_soon(3)).replace(hour=9, minute=0, second=0, microsecond=0)
        hold = equipment_service.block_time(equipment, manager, start, start + timedelta(hours=2), reason="Maintenance")
        assert hold.space_open is False

    def it_reads_and_writes_both_on_the_events_api():
        event = CommunityEventFactory(space_open=False, space_note="Whole shop")
        data = CommunityEventSerializer(event).data
        assert (data["space_open"], data["space_note"]) == (False, "Whole shop")


def describe_the_calendar():
    def it_draws_a_door_and_the_line_on_an_open_booking(client: Client):
        _open_class(title="Intro to Linocut", space_note="Both presses are free.")
        html = client.get(reverse("hub_community_calendar")).content.decode()
        assert 'class="pl-calendar-grid__chip-open"' in html
        assert "Intro to Linocut · Space still open to others" in html
        assert (
            'Space still open to others</span><span class="pl-space-open__note">Both presses are free.</span>' in html
        )

    def it_draws_nothing_on_a_closed_booking(client: Client):
        _open_class(title="Kiln Firing", space_open=False, space_note="Hot.")
        html = client.get(reverse("hub_community_calendar")).content.decode()
        assert "pl-calendar-grid__chip-open" not in html
        assert "data-space-open" not in html

    def it_carries_each_kind_s_answer_onto_its_entry():
        guild = GuildFactory()
        CommunityEventFactory(guild=guild, title="Social", starts_at=_soon(), ends_at=_soon() + timedelta(hours=1))
        slot = OrientationSlotFactory(
            guild=guild,
            orientation_type=OrientationTypeFactory(guild=guild, name="Press Orientation"),
            starts_at=_soon(2),
            space_open=True,
            space_note="Back bench free",
        )
        OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.CONFIRMED)
        shown = {entry.title: entry for entry in _get_calendar_context(_request(), guild=guild)["month_events"]}
        assert shown["Social"].space_open is True
        assert (shown["Press Orientation"].space_open, shown["Press Orientation"].space_note) == (
            True,
            "Back bench free",
        )


def describe_the_pages():
    def it_says_so_on_the_event_page(client: Client):
        event = CommunityEventFactory(community=True, space_note="Front tables only")
        html = client.get(reverse("hub_event_detail", args=[event.pk])).content.decode()
        assert "Space still open to others" in html
        assert "Front tables only" in html

    def it_says_nothing_on_a_closed_event_page(client: Client):
        event = CommunityEventFactory(community=True, space_open=False)
        assert "data-space-open" not in client.get(reverse("hub_event_detail", args=[event.pk])).content.decode()

    def it_says_so_on_the_class_page(client: Client):
        offering = _open_class(space_note="The big press is free")
        html = client.get(reverse("classes:public_class_detail", kwargs={"slug": offering.slug})).content.decode()
        assert "data-space-open" in html
        assert "The big press is free" in html

    def it_says_so_on_the_member_s_orientation_booking_page(client: Client):
        user = _user(client, "booker")
        slot = OrientationSlotFactory(starts_at=_soon(), space_open=True, space_note="Lathe 3 is free")
        booking = OrientationBookingFactory(slot=slot, member=user.member, status=OrientationBooking.Status.CONFIRMED)
        html = client.get(reverse("hub_orientation_booking", args=[booking.pk])).content.decode()
        assert "Lathe 3 is free" in html

    def it_draws_the_line_only_for_an_open_item():
        assert "data-space-open" in render_to_string(
            "components/space_open_line.html", {"item": SpaceUseItem(True, "")}
        )
        assert render_to_string("components/space_open_line.html", {"item": SpaceUseItem(False, "x")}).strip() == ""


class SpaceUseItem:
    """Anything with the two attributes the line reads."""

    def __init__(self, space_open: bool, space_note: str) -> None:
        self.space_open = space_open
        self.space_note = space_note


def describe_the_slot_toggle():
    def _slot(guild: Any) -> OrientationSlot:
        return OrientationSlotFactory(
            guild=guild, orientation_type=OrientationTypeFactory(guild=guild), starts_at=_soon()
        )

    def _url(guild: Any, slot: OrientationSlot) -> str:
        return reverse("hub_guild_orientation_slot_space", args=[guild.pk, slot.pk])

    def _data(slot: OrientationSlot, *, open_: bool = True, note: str = "Bench 2 free") -> dict[str, str]:
        prefix = f"slot-space-{slot.pk}"
        data = {f"{prefix}-space_note": note}
        if open_:
            data[f"{prefix}-space_open"] = "on"
        return data

    def it_lets_guild_staff_mark_a_slot_open_with_a_note(client: Client):
        guild = GuildFactory()
        user = _user(client, "slotstaff")
        GuildStaffMembershipFactory(guild=guild, member=user.member)
        slot = _slot(guild)
        response = client.post(_url(guild, slot), _data(slot))
        assert response.status_code == 302
        slot.refresh_from_db()
        assert (slot.space_open, slot.space_note) == (True, "Bench 2 free")

    def it_answers_the_autosave_script_in_json(client: Client):
        guild = GuildFactory()
        _user(client, "slotadmin", fog_role=Member.FogRole.ADMIN)
        slot = _slot(guild)
        response = client.post(_url(guild, slot), _data(slot, open_=False, note=""), HTTP_X_AUTOSAVE="1")
        assert response.json()["saved"] is True
        slot.refresh_from_db()
        assert slot.space_open is False

    def it_refuses_a_note_longer_than_one_line(client: Client):
        guild = GuildFactory()
        _user(client, "slotlong", fog_role=Member.FogRole.ADMIN)
        slot = _slot(guild)
        assert client.post(_url(guild, slot), _data(slot, note="x" * 141), HTTP_X_AUTOSAVE="1").status_code == 422
        assert client.post(_url(guild, slot), _data(slot, note="x" * 141)).status_code == 302
        slot.refresh_from_db()
        assert slot.space_note == ""

    def it_refuses_a_plain_member(client: Client):
        guild = GuildFactory()
        _user(client, "slotmember")
        slot = _slot(guild)
        assert client.post(_url(guild, slot), _data(slot)).status_code == 403

    def it_refuses_a_crafted_post_for_another_guild_s_slot(client: Client):
        mine, theirs = GuildFactory(), GuildFactory()
        user = _user(client, "slotcraft")
        GuildStaffMembershipFactory(guild=mine, member=user.member)
        their_slot = _slot(theirs)
        assert client.post(_url(mine, their_slot), _data(their_slot)).status_code == 404
        assert client.post(_url(theirs, their_slot), _data(their_slot)).status_code == 403
        their_slot.refresh_from_db()
        assert their_slot.space_open is False

    def it_draws_a_toggle_on_each_upcoming_slot(client: Client):
        guild = GuildFactory()
        _user(client, "slotpage", fog_role=Member.FogRole.ADMIN)
        slot = _slot(guild)
        html = client.get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        assert f'data-slot-space="{slot.pk}"' in html
        assert _url(guild, slot) in html
