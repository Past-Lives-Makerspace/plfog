"""BDD specs for Mark No-Show and Undo No-Show on the Orientations Bookings tab (#1680).

Which rows offer the items (status, time, bill, permission), the confirm copy with and without
a fee, the No-show pill and Status filter, and the one POST endpoint: what it changes, where it
lands, and who it refuses. Member names are factory strings no changelog could contain.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from billing.models import LateCancellationFee
from core.models import SiteConfiguration
from membership.models import GuildOrientationSettings, Member, OrientationBooking
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

PAGE = "/orientations/"


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return member


def _site(*, enabled: bool = True) -> None:
    config = SiteConfiguration.load()
    config.late_cancel_fees_enabled = enabled
    config.save()


def _guild(lead: Member | None = None, *, fee_cents: int = 2500) -> Any:
    guild = GuildFactory(guild_lead=lead)
    GuildOrientationSettings.objects.update_or_create(guild=guild, defaults={"late_cancel_fee_cents": fee_cents})
    return guild


def _booking(guild: Any, *, hours: float = -2, name: str = "Nsview Personname", **kwargs: Any) -> OrientationBooking:
    starts = timezone.now() + timedelta(hours=hours)
    slot = OrientationSlotFactory(guild=guild, starts_at=starts, ends_at=starts + timedelta(hours=1))
    kwargs.setdefault("status", OrientationBooking.Status.CONFIRMED)
    return OrientationBookingFactory(slot=slot, member=MemberFactory(full_legal_name=name), **kwargs)


def _equipment_booking(tool: Any) -> OrientationBooking:
    orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=tool)
    starts = timezone.now() - timedelta(hours=2)
    slot = OrientationSlotFactory(
        equipment_owned=True, orientation_type=orientation_type, starts_at=starts, ends_at=starts + timedelta(hours=1)
    )
    return OrientationBookingFactory(
        slot=slot, member=MemberFactory(full_legal_name="Nstool Personname"), status=OrientationBooking.Status.CONFIRMED
    )


def _tab(client: Client, **params: str) -> str:
    response = client.get(PAGE, {"view": "bookings", "show": "all", **params})
    assert response.status_code == 200
    return response.content.decode()


def _row(content: str, booking: OrientationBooking) -> str:
    start = content.index(f'data-booking-row="{booking.pk}"')
    return content[start : content.index("</tr>", start)]


def _offers_mark(content: str, booking: OrientationBooking) -> bool:
    return f'data-booking-no-show="{booking.pk}"' in content


def _url(booking: OrientationBooking) -> str:
    return reverse("hub_orientation_no_show", args=[booking.pk])


def describe_the_row_menu():
    def it_offers_mark_no_show_on_a_started_confirmed_booking_completed_or_not(client: Client):
        guild = _guild(_login(client, "ns_menu_lead"))
        open_booking = _booking(guild)
        done = _booking(guild, is_completed=True)
        content = _tab(client)
        assert _offers_mark(_row(content, open_booking), open_booking)
        assert _offers_mark(_row(content, done), done)
        assert f"'booking-no-show-{open_booking.pk}'" in content
        assert ">Mark No-Show</button>" in _row(content, open_booking)

    def it_does_not_offer_it_on_a_future_booking_a_request_a_cancelled_one_or_a_bill(client: Client):
        guild = _guild(_login(client, "ns_menu_none"))
        future = _booking(guild, hours=5)
        request = _booking(guild, status=OrientationBooking.Status.REQUESTED)
        cancelled = _booking(guild, status=OrientationBooking.Status.CANCELLED)
        bill = _booking(guild, is_completed=True, billed_at=timezone.now(), bill_amount_cents=4000)
        content = _tab(client)
        for booking in (future, request, cancelled, bill):
            assert not _offers_mark(content, booking)

    def it_does_not_offer_it_on_another_guilds_booking(client: Client):
        _guild(_login(client, "ns_menu_other"))
        elsewhere = _booking(_guild())
        assert not _offers_mark(_tab(client), elsewhere)

    def it_offers_it_to_an_equipment_manager_on_their_equipments_orientation(client: Client):
        manager = _login(client, "ns_menu_tool")
        tool = EquipmentFactory(name="Nsview Lathe", late_cancel_fee_cents=1200)
        EquipmentStaffMembershipFactory(equipment=tool, member=manager)
        _site()
        booking = _equipment_booking(tool)
        content = _tab(client)
        assert _offers_mark(content, booking)
        assert "The equipment&#x27;s $12.00 late cancel fee is charged" in content

    def it_puts_the_fee_in_the_confirm_when_one_applies(client: Client):
        _site()
        guild = _guild(_login(client, "ns_menu_fee"))
        _booking(guild, name="Feeview Personname")
        content = _tab(client)
        assert "Mark Feeview Personname as a No-Show?" in content
        assert (
            "We&#x27;ll email Feeview Personname that they missed it. Your guild&#x27;s $25.00 late cancel fee "
            "is charged, and they can&#x27;t book again until it&#x27;s paid."
        ) in content

    @pytest.mark.parametrize(("enabled", "fee_cents"), [(False, 2500), (True, 0)])
    def it_drops_the_fee_sentence_with_no_fee_in_force(client: Client, enabled: bool, fee_cents: int):
        _site(enabled=enabled)
        guild = _guild(_login(client, f"ns_menu_nofee_{fee_cents}"), fee_cents=fee_cents)
        _booking(guild, name="Freeview Personname")
        content = _tab(client)
        assert "We&#x27;ll email Freeview Personname that they missed it." in content
        assert "late cancel fee" not in content

    def it_shows_a_no_show_with_its_pill_and_undo_and_no_oriented_items(client: Client):
        guild = _guild(_login(client, "ns_menu_pill"))
        booking = _booking(guild, status=OrientationBooking.Status.NO_SHOW)
        row = _row(_tab(client), booking)
        assert '<span class="hub-pill hub-pill--danger" data-booking-status="no_show">No-show</span>' in row
        assert f'data-booking-undo-no-show="{booking.pk}"' in row
        assert not _offers_mark(row, booking)
        assert f"'booking-mark-{booking.pk}'" not in row
        assert f"'booking-undo-{booking.pk}'" not in row

    def it_lists_no_show_in_the_status_filter_and_filters_by_it(client: Client):
        guild = _guild(_login(client, "ns_menu_filter"))
        missed = _booking(guild, status=OrientationBooking.Status.NO_SHOW)
        came = _booking(guild)
        content = _tab(client, status="no_show")
        assert '<option value="no_show" selected>No-show</option>' in content
        assert f'data-booking-row="{missed.pk}"' in content
        assert f'data-booking-row="{came.pk}"' not in content

    def it_costs_the_same_queries_for_one_markable_row_as_for_many(client: Client):
        _site()
        guild = _guild(_login(client, "ns_menu_queries"))
        _booking(guild)
        _tab(client)
        with CaptureQueriesContext(connection) as one:
            _tab(client)
        for _ in range(5):
            _booking(guild)
        with CaptureQueriesContext(connection) as six:
            _tab(client)
        assert len(six.captured_queries) == len(one.captured_queries)


def describe_the_endpoint():
    def it_marks_a_no_show_charges_the_fee_and_lands_on_next(client: Client):
        _site()
        guild = _guild(_login(client, "ns_post_lead"))
        booking = _booking(guild, name="Postview Personname")
        response = client.post(_url(booking), {"no_show": "1", "next": "/orientations/?view=bookings&show=past"})
        assert response["Location"] == "/orientations/?view=bookings&show=past"
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW
        fee = LateCancellationFee.objects.get(orientation_booking=booking)
        assert fee.amount_cents == 2500

    def it_says_what_it_did(client: Client):
        _site()
        guild = _guild(_login(client, "ns_post_msg"))
        charged = _booking(guild, name="Saidview Personname")
        page = client.post(_url(charged), {"no_show": "1"}, follow=True)
        assert [str(m) for m in page.context["messages"]] == [
            "Marked Saidview Personname as a no-show. We emailed them. Their $25.00 late fee is charged."
        ]
        undone = client.post(_url(charged), {"no_show": "0"}, follow=True)
        assert [str(m) for m in undone.context["messages"]] == ["Saidview Personname is no longer marked as a no-show."]

    def it_says_nothing_about_a_fee_when_none_was_charged(client: Client):
        _site(enabled=False)
        guild = _guild(_login(client, "ns_post_free"))
        booking = _booking(guild, name="Nofeeview Personname")
        page = client.post(_url(booking), {"no_show": "1"}, follow=True)
        assert [str(m) for m in page.context["messages"]] == [
            "Marked Nofeeview Personname as a no-show. We emailed them."
        ]

    def it_charges_one_fee_when_posted_twice(client: Client):
        _site()
        guild = _guild(_login(client, "ns_post_twice"))
        booking = _booking(guild)
        client.post(_url(booking), {"no_show": "1"}, follow=True)
        again = client.post(_url(booking), {"no_show": "1"}, follow=True)
        assert [str(m) for m in again.context["messages"]] == ["This orientation is already marked as a no-show."]
        assert LateCancellationFee.objects.filter(orientation_booking=booking).count() == 1

    def it_undoes_a_no_show_and_waives_the_unpaid_fee(client: Client):
        _site()
        guild = _guild(_login(client, "ns_post_undo"))
        booking = _booking(guild)
        client.post(_url(booking), {"no_show": "1"})
        response = client.post(_url(booking), {"no_show": "0", "next": "https://evil.example/"})
        assert response["Location"] == "/orientations/?view=bookings"
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        assert booking.is_completed is False
        fee = LateCancellationFee.objects.get(orientation_booking=booking)
        assert fee.status == LateCancellationFee.Status.WAIVED

    def it_refuses_a_missing_state(client: Client):
        guild = _guild(_login(client, "ns_post_bad"))
        assert client.post(_url(_booking(guild))).status_code == 400

    def it_forbids_a_member_who_runs_nothing(client: Client):
        _login(client, "ns_post_member")
        booking = _booking(_guild())
        assert client.post(_url(booking), {"no_show": "1"}).status_code == 403
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED

    def it_forbids_the_lead_of_another_guild(client: Client):
        _guild(_login(client, "ns_post_otherlead"))
        booking = _booking(_guild())
        assert client.post(_url(booking), {"no_show": "1"}).status_code == 403

    def it_lets_an_admin_mark_any_booking(client: Client):
        _login(client, "ns_post_admin", fog_role=Member.FogRole.ADMIN)
        booking = _booking(_guild())
        client.post(_url(booking), {"no_show": "1"})
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW

    def it_rejects_get_requests(client: Client):
        guild = _guild(_login(client, "ns_post_get"))
        assert client.get(_url(_booking(guild))).status_code == 405
