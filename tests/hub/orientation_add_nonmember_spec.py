"""The Bookings tab's Add a Member window (#626, #1893): Someone on File and Someone New.

What each side asks for and keeps, who it books, who may use it, and a guest's row, CSV and staff
actions once they are booked. Names are factory strings.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import SiteConfiguration
from membership.models import GuildStaffMembership, Member, OrientationBooking
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationSlotFactory,
)

pytestmark = pytest.mark.django_db

ADD = reverse("hub_orientation_add_member")
TAB = "/orientations/?view=bookings"
NEW_EMAIL = "nia.newcomer@example.com"
WINDOW = {"HTTP_HX_REQUEST": "true"}


def _login(client: Client, username: str, *, admin: bool = False) -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=username, password="pass").member
    if admin:
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
        member.sync_user_permissions()
    client.login(username=username, password="pass")
    return member


def _slot(guild: Any = None) -> Any:
    starts = timezone.now() + timedelta(days=2)
    return OrientationSlotFactory(guild=guild or GuildFactory(), starts_at=starts, ends_at=starts + timedelta(hours=1))


def _new(slot: Any, **fields: Any) -> dict[str, Any]:
    return {"who": "new", "name": "Nia Newcomer", "email": NEW_EMAIL, "slot": slot.pk if slot else "", **fields}


def _errors(response: Any) -> dict[str, list[str]]:
    return {name: list(messages) for name, messages in response.context["add_member_form"].errors.items()}


def _messages(client: Client) -> list[str]:
    return [str(message) for message in client.get(TAB).context["messages"]]


def describe_someone_new():
    def it_books_them_and_says_who(client: Client):
        _login(client, "an_admin", admin=True)
        slot = _slot()

        response = client.post(ADD, _new(slot, next="/orientations/?view=bookings&show=all"), **WINDOW)

        assert response["HX-Redirect"] == "/orientations/?view=bookings&show=all"
        booking = OrientationBooking.objects.get()
        assert (booking.member.status, booking.member.primary_email) == (Member.Status.GUEST, NEW_EMAIL)
        assert [NEW_EMAIL] in [message.to for message in mail.outbox]
        assert _messages(client) == ["Added Nia Newcomer. We emailed them."]

    def it_puts_each_problem_beside_its_field(client: Client):
        _login(client, "an_blank", admin=True)
        _slot()

        response = client.post(ADD, {"who": "new"}, **WINDOW)

        assert response.status_code == 200
        assert _errors(response) == {
            "name": ["Enter their name."],
            "email": ["Enter their email."],
            "slot": ["Pick a time."],
        }
        content = response.content.decode()
        assert "<html" not in content
        assert content.count('class="pl-field-error"') == 3

    def it_keeps_what_was_typed_beside_a_bad_email(client: Client):
        _login(client, "an_kept", admin=True)
        slot = _slot()

        response = client.post(ADD, _new(slot, email="nia at example"), **WINDOW)

        assert _errors(response) == {"email": ["Enter a valid email address."]}
        content = response.content.decode()
        assert 'value="Nia Newcomer"' in content and 'value="nia at example"' in content
        assert f'<option value="{slot.pk}" selected' in content
        assert 'who: "new"' in content and f'sel: "{slot.pk}"' in content
        assert not OrientationBooking.objects.exists()

    @pytest.mark.parametrize("status", [Member.Status.ACTIVE, Member.Status.FORMER, Member.Status.GUEST])
    def it_books_whoever_the_email_belongs_to_and_says_so(client: Client, status: str):
        _login(client, "an_known", admin=True)
        known = MemberFactory(full_legal_name="Kaz Known", _pre_signup_email=NEW_EMAIL)
        Member.objects.filter(pk=known.pk).update(status=status)
        people = Member.objects.count()

        client.post(ADD, _new(_slot(), email="NIA.Newcomer@example.com"), **WINDOW)

        assert OrientationBooking.objects.get().member == known
        known.refresh_from_db()
        assert known.status == status
        assert Member.objects.filter(status=Member.Status.GUEST).count() == (1 if status == Member.Status.GUEST else 0)
        assert Member.objects.count() >= people
        assert _messages(client) == ["That email already belongs to Kaz Known, so we booked them. We emailed them."]

    def it_refuses_someone_suspended_beside_the_email(client: Client):
        _login(client, "an_suspended", admin=True)
        MemberFactory(full_legal_name="Sy Suspendo", _pre_signup_email=NEW_EMAIL, status=Member.Status.SUSPENDED)

        response = client.post(ADD, _new(_slot()), **WINDOW)

        assert _errors(response) == {"email": ["Sy Suspendo is suspended, so they can't be booked."]}
        assert not OrientationBooking.objects.exists()

    def it_puts_a_time_that_cannot_be_booked_beside_the_slot(client: Client):
        _login(client, "an_twice", admin=True)
        slot = _slot()
        client.post(ADD, _new(slot), **WINDOW)

        response = client.post(ADD, _new(slot), **WINDOW)

        assert _errors(response) == {"slot": ["You already have a pending booking for this orientation."]}
        assert OrientationBooking.objects.count() == 1

    def it_ignores_what_was_left_on_the_other_side(client: Client):
        _login(client, "an_other_side", admin=True)
        client.post(ADD, _new(_slot(), member="Nobody Atall"), **WINDOW)
        assert OrientationBooking.objects.get().member.staff_label == "Nia Newcomer"


def describe_someone_on_file():
    def it_ignores_a_half_typed_new_person(client: Client):
        _login(client, "af_other_side", admin=True)
        member = MemberFactory(full_legal_name="Fia Filed")

        client.post(ADD, _new(_slot(), who="file", member="fia  FILED", name="", email="bad"), **WINDOW)

        assert OrientationBooking.objects.get().member == member

    def it_refuses_a_name_not_on_the_list_and_keeps_it(client: Client):
        _login(client, "af_unlisted", admin=True)
        MemberFactory(full_legal_name="Fred Formerly", status=Member.Status.FORMER)

        response = client.post(ADD, {"member": "Fred Formerly", "slot": _slot().pk}, **WINDOW)

        assert _errors(response) == {"member": ["Pick a person from the list."]}
        assert 'value="Fred Formerly"' in response.content.decode()

    def it_lists_active_members_found_by_a_name_or_an_email(client: Client):
        _login(client, "af_list", admin=True)
        _slot()
        MemberFactory(full_legal_name="Fia Filed", _pre_signup_email="fia@example.com")
        content = client.get(TAB).content.decode()
        assert 'data-member-option="Fia Filed" data-member-search="fia@example.com"' in content
        assert "Someone on File" in content and "Someone New" in content

    def it_gives_an_account_with_no_name_a_row_that_can_be_picked(client: Client):
        nameless = _login(client, "af_nameless", admin=True)
        assert nameless.staff_label == ""
        client.post(ADD, {"member": f"Member #{nameless.pk}", "slot": _slot().pk}, **WINDOW)
        assert OrientationBooking.objects.get().member == nameless

    def it_keeps_a_private_email_from_a_guild_lead(client: Client):
        lead = _login(client, "af_lead")
        _slot(GuildFactory(guild_lead=lead))
        MemberFactory(
            full_legal_name="Pru Private",
            _pre_signup_email="pru@example.com",
            show_in_directory=True,
            directory_visibility={"email": False},
        )
        MemberFactory(full_legal_name="Hal Hidden", _pre_signup_email="hal@example.com", show_in_directory=False)
        MemberFactory(full_legal_name="Olly Open", _pre_signup_email="olly@example.com", show_in_directory=True)
        content = client.get(TAB).content.decode()
        assert 'data-member-option="Pru Private"' in content and "pru@example.com" not in content
        # Every new member starts out of the directory, so a lead can pick them by name alone.
        assert 'data-member-option="Hal Hidden"' in content and "hal@example.com" not in content
        assert 'data-member-search="olly@example.com"' in content


def describe_who_may_use_it():
    def it_refuses_a_member_who_runs_no_orientations(client: Client):
        _login(client, "aw_member")
        assert client.post(ADD, _new(_slot()), **WINDOW).status_code == 403
        assert not Member.objects.filter(status=Member.Status.GUEST).exists()

    @pytest.mark.parametrize("lead", [True, False])
    def it_lets_a_lead_and_an_orientor_add_to_their_own_guild_alone(client: Client, lead: bool):
        person = _login(client, "aw_runner")
        guild = GuildFactory(guild_lead=person) if lead else GuildFactory()
        if not lead:
            GuildStaffMembershipFactory(guild=guild, member=person, role=GuildStaffMembership.Role.ORIENTER)
        elsewhere = _slot()

        refused = client.post(ADD, _new(elsewhere), **WINDOW)

        assert _errors(refused) == {"slot": ["That time isn't open to you. Pick another."]}
        assert not Member.objects.filter(status=Member.Status.GUEST).exists()
        client.post(ADD, _new(_slot(guild)), **WINDOW)
        assert OrientationBooking.objects.get().guild == guild


def describe_a_guest_in_the_bookings_tab():
    @pytest.fixture
    def booking(client: Client) -> OrientationBooking:
        _login(client, "gr_admin", admin=True)
        config = SiteConfiguration.load()
        config.late_cancel_fees_enabled = True
        config.save()
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, late_cancel_fee_cents=2500)
        client.post(ADD, _new(_slot(guild)), **WINDOW)
        return OrientationBooking.objects.get()

    def _row(client: Client, booking: OrientationBooking, show: str = "all") -> str:
        content = client.get(TAB, {"view": "bookings", "show": show}).content.decode()
        start = content.index(f'data-booking-row="{booking.pk}"')
        return content[start : content.index("</tr>", start)]

    def _begin(booking: OrientationBooking) -> None:
        starts = timezone.now() - timedelta(hours=2)
        type(booking.slot).objects.filter(pk=booking.slot_id).update(
            starts_at=starts, ends_at=starts + timedelta(hours=1)
        )

    def it_says_not_a_member_beside_the_name(client: Client, booking: OrientationBooking):
        assert "Not a member" in _row(client, booking)
        Member.objects.filter(pk=booking.member_id).update(status=Member.Status.ACTIVE)
        assert "Not a member" not in _row(client, booking)

    def it_exports_them_with_a_formula_in_the_name_made_safe(client: Client, booking: OrientationBooking):
        Member.objects.filter(pk=booking.member_id).update(full_legal_name="=Nia()")
        response = client.get(reverse("hub_orientations_export"))
        assert "'=Nia()" in b"".join(response.streaming_content).decode()

    def it_confirms_moves_and_cancels(client: Client, booking: OrientationBooking):
        client.post(reverse("hub_orientation_respond", args=[booking.pk]), {"action": "confirm"})
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CONFIRMED
        day = timezone.localdate() + timedelta(days=5)
        client.post(
            reverse("hub_orientation_move", args=[booking.pk]), {"date": day, "start_time": "10:00", "mode": "now"}
        )
        booking.refresh_from_db()
        assert timezone.localdate(booking.slot.starts_at) == day
        client.post(reverse("hub_orientation_lead_cancel", args=[booking.pk]))
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.CANCELLED

    def it_declines(client: Client, booking: OrientationBooking):
        client.post(reverse("hub_orientation_respond", args=[booking.pk]), {"action": "decline", "note": "Full."})
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.DECLINED

    def it_marks_oriented_without_making_them_a_member(client: Client, booking: OrientationBooking):
        OrientationBooking.objects.filter(pk=booking.pk).update(status=OrientationBooking.Status.CONFIRMED)
        client.post(reverse("hub_orientation_toggle_completed", args=[booking.pk]), {"completed": "1"})
        booking.refresh_from_db()
        assert booking.is_completed is True
        assert booking.member.status == Member.Status.GUEST

    def it_marks_a_no_show_and_names_no_fee(client: Client, booking: OrientationBooking):
        OrientationBooking.objects.filter(pk=booking.pk).update(status=OrientationBooking.Status.CONFIRMED)
        _begin(booking)
        page = client.get(TAB, {"view": "bookings", "show": "past"})
        assert "$25.00" not in page.content.decode()
        client.post(reverse("hub_orientation_no_show", args=[booking.pk]), {"no_show": "1"})
        booking.refresh_from_db()
        assert booking.status == OrientationBooking.Status.NO_SHOW

    def it_says_a_message_reaches_them_by_email(client: Client, booking: OrientationBooking):
        url = reverse("hub_orientation_respond", args=[booking.pk])
        assert client.get(url).context["member_hears_line"] == "Nia Newcomer gets it by email."
        Member.objects.filter(pk=booking.member_id).update(status=Member.Status.ACTIVE)
        assert "in the app and by email" in client.get(url).context["member_hears_line"]
        Member.objects.filter(pk=booking.member_id).update(user=None)
        assert client.get(url).context["member_hears_line"] == ""
