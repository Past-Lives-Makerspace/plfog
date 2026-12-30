"""BDD specs for the booking an unpaid fine closes (#1676, part 4): that guild's orientations and equipment, to that member."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from django.core import mail
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from billing import fines
from billing.models import Fine
from membership.equipment import reserve
from membership.models import (
    Equipment,
    EquipmentError,
    EquipmentReservation,
    Guild,
    Member,
    OrientationBooking,
    OrientationError,
    WikiPage,
)
from membership.orientations import request_orientation, start_orientation_checkout
from tests.billing.factories import LateCancellationFeeFactory
from tests.billing.fine_work_spec import _work_pk
from tests.hub.fine_views_spec import _as, _executor, _officer, _person, _said
from tests.hub.fine_work_views_spec import _agreed, _invoiced
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentReservationFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
    WikiPageFactory,
)

pytestmark = pytest.mark.django_db

SAYS = "Pay your $20.00 fine from Wood Shop to book its orientations or reserve its equipment again."


def _wood() -> Guild:
    guild = GuildFactory(name="Wood Shop")
    GuildOrientationSettingsFactory(guild=guild)
    return guild


def _type(guild: Guild, **fields: Any) -> Any:
    return OrientationTypeFactory(guild=guild, **fields)


def _slot(orientation_type: Any) -> Any:
    guild = orientation_type.guild or orientation_type.equipment.guild
    return OrientationSlotFactory(orientation_type=orientation_type, guild=guild)


def _reserve(equipment: Equipment, member: Member) -> EquipmentReservation:
    """Tomorrow at 10, on equipment open every day."""
    for weekday in range(7):
        EquipmentHoursFactory(equipment=equipment, weekday=weekday, start_time=time(8), end_time=time(20))
    day = timezone.localdate() + timedelta(days=1)
    return reserve(equipment, member, timezone.make_aware(datetime.combine(day, time(10))), 60)


def describe_what_it_closes():
    def it_closes_that_guild_s_orientations_and_leaves_no_booking():
        guild = _wood()
        fine = _invoiced(guild=guild)
        for orientation_type in (
            _type(guild),
            OrientationTypeFactory(equipment_owned=True, equipment=EquipmentFactory(guild=guild)),
        ):
            with pytest.raises(OrientationError) as refused:
                request_orientation(_slot(orientation_type), fine.member)
            assert str(refused.value) == SAYS
        with pytest.raises(OrientationError, match="Pay your"):
            start_orientation_checkout(_slot(_type(guild, price_cents=2500)), fine.member)
        assert not OrientationBooking.objects.exists()

    def it_closes_that_guild_s_equipment():
        guild = _wood()
        fine = _invoiced(guild=guild)
        equipment = EquipmentFactory(guild=guild)
        with pytest.raises(EquipmentError) as refused:
            _reserve(equipment, fine.member)
        assert str(refused.value) == SAYS
        assert equipment.access_state(fine.member) == Equipment.AccessState.NEEDS_FINE

    def it_leaves_other_guilds_and_other_members_alone():
        guild, other = _wood(), GuildFactory()
        fine = _invoiced(guild=guild)
        assert request_orientation(_slot(_type(other)), fine.member).pk
        assert _reserve(EquipmentFactory(guild=other), fine.member).pk
        assert _reserve(EquipmentFactory(guild=None), fine.member).pk
        somebody = _person("Sam Somebody")
        assert request_orientation(_slot(_type(guild)), somebody).pk
        assert _reserve(EquipmentFactory(guild=guild), somebody).pk

    def it_closes_nothing_for_a_fine_with_no_guild():
        admin = _person("Ada Admin", admin=True)
        fine = fines.save_draft(
            Fine(
                member=_person("Finn Fined"),
                issued_by=admin,
                source_of_authority=admin,
                incident_date=timezone.localdate(),
                description="Left the gate open.",
                tier=1,
            ),
            nuisance_amount=Decimal(20),
        )
        Fine.objects.filter(pk=fines.submit(fine).pk).update(contest_deadline=timezone.now())
        assert fines.invoice(fine) == "sent"
        assert _reserve(EquipmentFactory(guild=None), fine.member).pk
        assert request_orientation(_slot(_type(GuildFactory())), fine.member).pk

    def it_leaves_bookings_already_made_and_lets_staff_seat_them_by_hand():
        guild = _wood()
        orientation_type, equipment = _type(guild, name="Lathe"), EquipmentFactory(guild=guild)
        fined = _person("Finn Fined")
        booked = _slot(_type(guild))
        booking = OrientationBookingFactory(member=fined, slot=booked, orientation_type=booked.orientation_type)
        reservation = EquipmentReservationFactory(member=fined, equipment=equipment)
        _invoiced(guild=guild, member=fined)
        before = (booking.status, reservation.status)
        booking.refresh_from_db()
        reservation.refresh_from_db()
        assert (booking.status, reservation.status) == before
        assert request_orientation(_slot(orientation_type), fined, by_staff=True).pk


def describe_when_it_opens_again():
    def _open(fine: Fine) -> bool:
        assert fine.guild is not None
        try:
            _slot(_type(fine.guild)).ensure_bookable_for(fine.member)
        except OrientationError:
            return False
        return True

    def it_is_open_before_the_invoice():
        fine = _invoiced()
        assert not _open(fine)
        Fine.objects.update(invoiced_at=None)
        assert _open(fine)

    @pytest.mark.parametrize("ended", ["paid", "held", "worked off", "voided"])
    def it_opens_once_the_fine_is_paid_held_worked_off_or_voided(ended):
        fine = _invoiced()
        assert not _open(fine)
        if ended == "paid":
            fines.mark_paid(fine, payment_intent="pi_1", session_id="cs_1", amount_total=2000)
        elif ended == "voided":
            fines.decide(fine, by=_executor(), decision="void", note="No.")
        else:
            _as(fine.source_of_authority).post(reverse("hub_fine_hold", args=[fine.pk]), _agreed())
            if ended == "worked off":
                fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=True)
        assert _open(fine)

    def it_closes_again_when_the_work_is_not_good_enough():
        fine = _invoiced()
        _as(fine.source_of_authority).post(reverse("hub_fine_hold", args=[fine.pk]), _agreed())
        fines.mark_work(fine, by=fine.source_of_authority, work_pk=_work_pk(fine), done=False)
        assert not _open(fine)


def _fine_reads(captured: CaptureQueriesContext) -> int:
    return sum("billing_fine" in query["sql"] for query in captured.captured_queries)


def describe_what_the_member_is_told():
    def it_says_why_with_a_link_on_every_page_that_books():
        guild = _wood()
        fine = _invoiced(guild=guild)
        equipment = EquipmentFactory(guild=guild)
        slot = _slot(_type(guild))
        client = _as(fine.member)
        link = f'href="{reverse("hub_fine", args=[fine.pk])}"'
        for url in (
            reverse("hub_orientations"),
            reverse("hub_equipment_detail", args=[equipment.slug]),
            reverse("hub_guild_detail", args=[guild.slug]),
        ):
            page = client.get(url).content.decode()
            assert SAYS in page and link in page, url
            assert f'data-fine-block-notice="{fine.pk}"' in page
        refused = client.post(reverse("hub_orientation_book", args=[slot.pk]))
        assert SAYS in _said(refused)
        assert not slot.bookings.exists()

    def it_marks_only_that_guild_s_equipment_in_one_lookup():
        guild = _wood()
        fine = _invoiced(guild=guild)
        EquipmentFactory(name="Bench", guild=guild)
        EquipmentFactory(name="Kiln", guild=GuildFactory())
        client, url = _as(fine.member), reverse("hub_equipment_index")
        client.get(url)
        with CaptureQueriesContext(connection) as few:
            response = client.get(url)
        states = {card["equipment"].name: card["access_state"] for card in response.context["cards"]}
        assert states == {"Bench": "needs_fine", "Kiln": "ok"}
        assert "Pay your fine to book again" in response.content.decode()
        for name in ("Saw", "Sander", "Router"):
            EquipmentFactory(name=name, guild=guild)
        with CaptureQueriesContext(connection) as many:
            client.get(url)
        assert _fine_reads(many) == _fine_reads(few)

    def it_says_it_on_the_equipment_s_wiki_page_too():
        guild = _wood()
        fine = _invoiced(guild=guild)
        page = WikiPageFactory(kind=WikiPage.Kind.MACHINE, equipment=EquipmentFactory(guild=guild))
        block = page.official_block_context(fine.member)
        assert block is not None and block["access_line"] == "Pay your fine to book again."

    def it_comes_after_a_late_fee_which_closes_every_guild():
        guild = _wood()
        fine = _invoiced(guild=guild)
        LateCancellationFeeFactory(
            orientation_booking=OrientationBookingFactory(member=fine.member, status="cancelled")
        )
        equipment = EquipmentFactory(guild=guild)
        assert equipment.access_state(fine.member) == Equipment.AccessState.NEEDS_FEE
        with pytest.raises(OrientationError, match="late cancellation fee"):
            request_orientation(_slot(_type(guild)), fine.member)


def describe_what_everyone_else_sees():
    def it_shows_nobody_else_anything_of_the_fine():
        guild = _wood()
        fine = _invoiced(guild=guild)
        equipment, _ = EquipmentFactory(guild=guild), _slot(_type(guild))
        officer = _officer(guild)
        admin = _person("Ada Admin", admin=True)
        for viewer in (_person("Sam Somebody"), officer, admin):
            for url in (
                reverse("hub_orientations"),
                reverse("hub_equipment_detail", args=[equipment.slug]),
                reverse("hub_equipment_index"),
                reverse("hub_guild_detail", args=[guild.slug]),
            ):
                page = _as(viewer).get(url).content.decode()
                assert "data-fine-block-notice" not in page and "Pay your fine" not in page
                assert reverse("hub_fine", args=[fine.pk]) not in page

    def it_sends_staff_seating_them_no_word_of_it():
        guild = _wood()
        fine = _invoiced(guild=guild)
        request_orientation(_slot(_type(guild)), fine.member, by_staff=True)
        assert all("fine" not in message.body.lower().split() for message in mail.outbox)
