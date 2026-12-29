"""Upcoming Members (#1895): the list, the forms, Add a Member's person list, the booking's own pages, and who may."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from hub.membership_views import UpcomingRow
from membership import memberships, orientations
from membership.memberships import Terms
from membership.models import (
    Guild,
    GuildStaffMembership,
    Member,
    MembershipPlan,
    OrientationBooking,
    OrientationError,
    OrientationSlot,
    OrientationStart,
)
from tests.membership.factories import (
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

HTMX = {"HTTP_HX_REQUEST": "true"}
EMAIL = "morgan@example.com"
NOTE = "Morgan&#x27;s membership starts when this orientation is marked oriented."
ADD = reverse("hub_admin_membership_add")
LIST = reverse("hub_admin_memberships")
SEAT = reverse("hub_orientation_add_member")
TAB = f"{reverse('hub_orientations')}?view=bookings"


def _login(username: str, *, admin: bool = False) -> tuple[Client, Member]:
    MembershipPlan.objects.no_plan()
    member = User.objects.create_user(username=username, email=f"{username}@example.com").member
    if admin:
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
        member.sync_user_permissions()
    client = Client()
    client.force_login(member.user)
    return client, member


@pytest.fixture()
def ada() -> tuple[Client, Member]:
    return _login("ada", admin=True)


@pytest.fixture()
def admin(ada: tuple[Client, Member]) -> Client:
    return ada[0]


@pytest.fixture()
def plan() -> MembershipPlan:
    return MembershipPlanFactory(name="Standard", monthly_price=Decimal(130))


@pytest.fixture()
def guild() -> Guild:
    return GuildFactory(name="Wood Shop")


@pytest.fixture()
def lead(guild: Guild) -> Client:
    client, member = _login("lee")
    guild.guild_lead = member
    guild.save()
    return client


def _slot(guild: Guild, *, name: str = "Bench Basics", days: int = 3, **kwargs: Any) -> OrientationSlot:
    starts = timezone.now() + timedelta(days=days)
    return OrientationSlotFactory(
        guild=guild,
        orientation_type=OrientationTypeFactory(guild=guild, name=name),
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
        **kwargs,
    )


def _waiting(ada: tuple[Client, Member], plan: MembershipPlan, slot: OrientationSlot | None = None) -> Member:
    terms = Terms(plan, Decimal(95))
    return memberships.add(name="Morgan Upcoming", email=EMAIL, terms=terms, starts_on=None, by=ada[1].user, slot=slot)


def _booked(ada: tuple[Client, Member], plan: MembershipPlan, guild: Guild) -> OrientationBooking:
    booking = _waiting(ada, plan, _slot(guild)).orientation_start.booking
    orientations.confirm_orientation(booking)
    return booking


def _pass_time(booking: OrientationBooking) -> None:
    starts = timezone.now() - timedelta(hours=3)
    OrientationSlot.objects.filter(pk=booking.slot_id).update(starts_at=starts, ends_at=starts + timedelta(hours=1))


def _post(client: Client, plan: MembershipPlan | None, **values: Any) -> Any:
    data = {
        "full_legal_name": "Morgan Upcoming",
        "email": EMAIL,
        "plan": plan.pk if plan else "",
        "paid": "outside",
        "own_price": "",
        "starts": "orientation",
        "starts_on": "",
        "slot": "",
        **values,
    }
    return client.post(ADD, data)


def _said(response: Any) -> str:
    return " ".join(str(message) for message in get_messages(response.wsgi_request))


def _url(name: str, member: Member) -> str:
    return reverse(f"hub_admin_membership_{name}", args=[member.pk])


def _toggle(client: Client, booking: OrientationBooking, completed: str = "1") -> Any:
    return client.post(reverse("hub_orientation_toggle_completed", args=[booking.pk]), {"completed": completed})


STAYS = "The membership it started stays."


def _confirm(body: str, key: str) -> str:
    """The confirm window ``key`` as the page draws it."""
    start = body.index(f"$event.detail === '{key}'")
    return body[start : body.index("</form>", start)]


def _states() -> list[tuple[str, str]]:
    return [UpcomingRow(member).state for member in Member.objects.upcoming_members()]


def describe_the_list():
    def it_offers_book_orientation_to_someone_with_none(ada, admin, plan):
        member = _waiting(ada, plan)
        body = admin.get(LIST).content.decode()
        assert "No Orientation Yet" in body and "data-membership-book>Book Orientation" in body
        assert _url("book", member) in body and EMAIL in body and "Standard, $95 a month" in body

    def it_shows_the_booking_and_whether_it_is_confirmed(ada, admin, plan, guild):
        booking = _waiting(ada, plan, _slot(guild)).orientation_start.booking
        body = admin.get(LIST).content.decode()
        assert "Orientation Booked" in body and "not confirmed yet" in body
        assert f'href="{reverse("hub_orientation_respond", args=[booking.pk])}">Bench Basics</a>' in body
        orientations.confirm_orientation(booking)
        assert "not confirmed yet" not in admin.get(LIST).content.decode()

    def it_asks_for_mark_oriented_once_the_time_has_passed(ada, plan, guild):
        booking = _booked(ada, plan, guild)
        assert _states() == [("Orientation Booked", "neutral")]
        _pass_time(booking)
        assert _states() == [("Needs Mark Oriented", "warn")]

    def it_puts_nothing_booked_first_then_the_soonest(ada, admin, plan, guild):
        def add(name: str, days: int | None = None, slot: OrientationSlot | None = None) -> None:
            starts_on = None if days is None else timezone.localdate() + timedelta(days=days)
            email = f"{name.lower()}@example.com"
            memberships.add(
                name=name, email=email, terms=Terms(plan, None), starts_on=starts_on, by=ada[1].user, slot=slot
            )

        add("Alma", days=9)
        add("Bea", slot=_slot(guild, days=5))
        add("Cy", days=2)
        add("Dee")
        rows = admin.get(LIST).context["upcoming"]
        assert [row.member.full_legal_name for row in rows] == ["Dee", "Cy", "Bea", "Alma"]

    def it_costs_the_same_for_more_people(ada, admin, plan, guild):
        def add(number: int) -> None:
            slot = _slot(guild, name=f"Type {number}")
            name, email = f"Person {number}", f"p{number}@example.com"
            memberships.add(name=name, email=email, terms=Terms(plan, None), starts_on=None, by=ada[1].user, slot=slot)

        add(1)
        admin.get(LIST)
        with CaptureQueriesContext(connection) as few:
            admin.get(LIST)
        for number in range(2, 7):
            add(number)
        with CaptureQueriesContext(connection) as many:
            admin.get(LIST)
        assert len(many.captured_queries) == len(few.captured_queries)


def describe_add_upcoming_member():
    def it_opens_with_after_an_orientation_chosen_and_the_open_times(admin, plan, guild):
        _slot(guild)
        full = _slot(guild, name="Full Up", seats=1)
        OrientationBookingFactory(slot=full)
        _slot(guild, name="Called Off").mark_cancelled()
        body = admin.get(f"{ADD}?starts=orientation").content.decode()
        assert 'name="starts" value="orientation"' in body and "Add Upcoming Member</button>" in body
        assert '<optgroup label="Wood Shop">' in body and "Bench Basics, " in body
        assert "Book It Later" in body
        assert "Full Up" not in body and "Called Off" not in body

    def it_reads_an_unknown_choice_as_a_date(admin):
        body = admin.get(f"{ADD}?starts=nonsense").content.decode()
        assert 'name="starts" value="date"' in body and "Add New Member</button>" in body

    def it_adds_with_book_it_later(admin, plan):
        response = _post(admin, plan, starts_on="not a date")
        assert "is an upcoming member. Book their orientation when you are ready." in _said(response)
        member = Member.objects.get(full_legal_name="Morgan Upcoming")
        assert (member.status, member.waits_for_orientation) == (Member.Status.GUEST, True)

    def it_adds_with_an_orientation(admin, plan, guild):
        slot = _slot(guild)
        response = _post(admin, plan, slot=slot.pk)
        assert "becomes a member when their orientation is marked oriented" in _said(response)
        assert OrientationStart.objects.get().booking.slot == slot

    def it_ignores_an_orientation_left_picked_beside_a_date(admin, plan):
        _post(admin, plan, starts="date", starts_on=timezone.localdate().isoformat(), slot="999999")
        assert Member.objects.get(full_legal_name="Morgan Upcoming").status == Member.Status.ACTIVE

    def it_keeps_everything_typed_when_the_time_closed_meanwhile(admin, plan, guild):
        slot = _slot(guild)
        slot.mark_cancelled()
        response = _post(admin, plan, slot=slot.pk, own_price="80")
        assert response.context["form"].errors == {"slot": ["That time is no longer open. Pick another."]}
        body = response.content.decode()
        assert 'value="Morgan Upcoming"' in body and f'value="{EMAIL}"' in body and 'value="80"' in body
        assert "first: 'Morgan'" in body and 'name="starts" value="orientation"' in body
        assert not Member.objects.filter(full_legal_name="Morgan Upcoming").exists()

    def it_says_so_beside_the_field_when_it_filled_during_the_save(admin, plan, guild):
        slot = _slot(guild)
        with patch("membership.orientations.seat_by_staff", side_effect=OrientationError("Too late.")):
            response = _post(admin, plan, slot=slot.pk)
        assert response.context["form"].errors == {"slot": ["Too late."]}
        assert not Member.objects.filter(full_legal_name="Morgan Upcoming").exists()

    def it_offers_to_take_someone_on_file_and_never_makes_a_second(admin, plan):
        known = MemberFactory(full_legal_name="Kim Known", _pre_signup_email=EMAIL, status=Member.Status.FORMER)
        offer = _post(admin, plan).content.decode()
        assert (
            "a former member" in offer and "Make them an upcoming member with the terms below instead?</span>" in offer
        )
        _post(admin, plan, existing=known.pk)
        assert known in Member.objects.upcoming_members()
        assert Member.objects.filter(_pre_signup_email=EMAIL).count() == 1
        assert "already starts after an orientation" in _post(admin, plan).content.decode()

    def it_refuses_a_member_with_a_link_to_them(admin, plan):
        known = MemberFactory(_pre_signup_email=EMAIL)
        body = _post(admin, plan, existing=known.pk).content.decode()
        assert reverse("hub_admin_member_edit", args=[known.pk]) in body
        assert not OrientationStart.objects.exists()


def describe_book_orientation():
    def it_books_ties_and_refreshes_the_list(ada, admin, plan, guild):
        member, slot = _waiting(ada, plan), _slot(guild)
        body = admin.get(_url("book", member), **HTMX).content.decode()
        assert "Morgan is emailed about it" in body and "Pick a time" in body
        response = admin.post(_url("book", member), {"slot": slot.pk}, **HTMX)
        assert response["HX-Refresh"] == "true"
        assert "Booked Morgan Upcoming on Bench Basics, " in _said(response)
        assert OrientationStart.objects.get().live_booking.slot == slot

    def it_needs_a_time(ada, admin, plan):
        assert "slot" in admin.post(_url("book", _waiting(ada, plan)), {"slot": ""}, **HTMX).context["form"].errors

    def it_offers_a_time_they_already_hold(ada, admin, plan, guild):
        member, slot = _waiting(ada, plan), _slot(guild, seats=1)
        held = OrientationBookingFactory(slot=slot, member=member)
        assert ", already booked</option>" in admin.get(_url("book", member), **HTMX).content.decode()
        admin.post(_url("book", member), {"slot": slot.pk}, **HTMX)
        assert OrientationStart.objects.get().booking == held

    def it_keeps_a_refusal_in_the_window(ada, admin, plan, guild):
        member, slot = _waiting(ada, plan), _slot(guild)
        with patch("membership.orientations.seat_by_staff", side_effect=OrientationError("Too late.")):
            assert "Too late." in admin.post(_url("book", member), {"slot": slot.pk}, **HTMX).content.decode()


def describe_edit():
    def _data(plan: MembershipPlan, opened: str, **values: Any) -> dict[str, Any]:
        base = {"plan": plan.pk, "paid": "outside", "own_price": "95", "note": "", "opened": opened}
        return {**base, "starts": "orientation", "starts_on": "", "slot": "", **values}

    def _open(admin: Client, member: Member) -> Any:
        return admin.get(_url("edit", member), **HTMX).context["form"]

    def it_changes_them_to_a_date_and_back_with_a_booking(ada, admin, plan, guild):
        member = _waiting(ada, plan)
        later = timezone.localdate() + timedelta(days=8)
        form = _open(admin, member)
        admin.post(_url("edit", member), _data(plan, form["opened"].value(), starts="date", starts_on=later), **HTMX)
        assert Member.objects.get(pk=member.pk).membership_starts_on == later
        form, slot = _open(admin, member), _slot(guild)
        response = admin.post(_url("edit", member), _data(plan, form["opened"].value(), slot=slot.pk), **HTMX)
        assert response.status_code == 204
        assert OrientationStart.objects.get().live_booking.slot == slot

    def it_needs_the_day_when_changed_to_a_date(ada, admin, plan):
        member = _waiting(ada, plan)
        opened = _open(admin, member)["opened"].value()
        response = admin.post(_url("edit", member), _data(plan, opened, starts="date"), **HTMX)
        assert response.context["form"].errors == {"starts_on": ["This field is required."]}

    def it_shows_the_orientation_already_booked_in_place_of_the_picker(ada, admin, plan, guild):
        booking = _booked(ada, plan, guild)
        response = admin.get(_url("edit", booking.member), **HTMX)
        assert "data-membership-booked" in response.content.decode()
        opened = response.context["form"]["opened"].value()
        saved = admin.post(_url("edit", booking.member), _data(plan, opened, own_price="70"), **HTMX)
        assert saved.status_code == 204
        assert OrientationStart.objects.get().live_booking == booking
        assert Member.objects.get(pk=booking.member_id).own_monthly_price == 70

    def it_says_when_they_became_a_member_while_the_window_was_open(ada, admin, plan, guild):
        booking = _booked(ada, plan, guild)
        opened = _open(admin, booking.member)["opened"].value()
        orientations.mark_oriented(booking, by=ada[1].user)
        body = admin.post(_url("edit", booking.member), _data(plan, opened, note="Hi"), **HTMX).content.decode()
        assert "Morgan Upcoming is no longer an upcoming member." in body

    @pytest.mark.parametrize("mine", ["date", "orientation"])
    def it_names_what_another_admin_changed_the_start_to(ada, admin, plan, mine):
        """Two admins on one person: the second is told, keeps their own choice, and a second press saves it."""
        member = _waiting(ada, plan)
        day = timezone.localdate() + timedelta(days=8)
        first = {"terms": Terms(plan, Decimal(95)), "note": "", "by": ada[1].user}
        memberships.edit(member, starts_on=day, **first)
        opened = _open(admin, member)["opened"].value()
        if mine == "date":
            memberships.edit(member, starts_on=None, after_orientation=True, **first)
            values, words = {"starts": "date", "starts_on": day + timedelta(days=1)}, "to after an orientation while"
        else:
            memberships.edit(member, starts_on=day + timedelta(days=2), **first)
            values, words = {}, "while this window was open"
        response = admin.post(_url("edit", member), _data(plan, opened, **values), **HTMX)
        form = response.context["form"]
        assert words in form.errors["starts_on" if mine == "date" else "starts"][0]
        assert form.after_orientation is (mine == "orientation")
        assert words in response.content.decode()
        again = admin.post(_url("edit", member), _data(plan, form["opened"].value(), **values), **HTMX)
        assert again.status_code == 204
        assert Member.objects.get(pk=member.pk).waits_for_orientation is (mine == "orientation")


def describe_the_person_list_in_add_a_member():
    def it_lists_upcoming_members_first_with_their_email_for_an_admin(ada, admin, plan, guild):
        _waiting(ada, plan)
        _slot(guild)
        body = admin.get(TAB).content.decode()
        row = f'data-member-option="Morgan Upcoming, {EMAIL}" data-member-group="upcoming" data-member-note="{NOTE}"'
        assert row in body
        assert body.index(">Upcoming Members</li>") < body.index(row) < body.index(">Members</li>")

    def it_gives_a_lead_the_name_and_nothing_else_about_them(ada, lead, plan, guild):
        _waiting(ada, plan)
        _slot(guild)
        body = lead.get(TAB).content.decode()
        assert f'data-member-option="Morgan Upcoming" data-member-group="upcoming" data-member-note="{NOTE}"' in body
        for private in (EMAIL, "Standard", "$95"):
            assert private not in body

    def it_has_no_headings_with_nobody_upcoming(admin, guild):
        _slot(guild)
        assert "data-member-picker-heading" not in admin.get(TAB).content.decode()

    def it_lets_a_lead_book_and_tie_them(ada, lead, plan, guild):
        member, slot = _waiting(ada, plan), _slot(guild)
        data = {"who": "file", "member": "Morgan Upcoming", "slot": slot.pk}
        lead.post(SEAT, data, **HTMX)
        assert OrientationStart.objects.get().live_booking.member == member
        page = lead.get(TAB)
        assert [str(m) for m in page.context["messages"]] == [
            "Added Morgan Upcoming. We emailed them. Their membership starts when it is marked oriented."
        ]
        assert 'data-member-note=""' in page.content.decode()  # Booked now, so another would not start it.

    def it_does_not_let_a_lead_book_another_guilds_time(ada, lead, plan):
        slot = _slot(GuildFactory(name="Ceramics"))
        _waiting(ada, plan)
        lead.post(SEAT, {"who": "file", "member": "Morgan Upcoming", "slot": slot.pk}, **HTMX)
        assert not OrientationBooking.objects.exists()

    def it_never_ties_someone_new(ada, admin, plan, guild):
        _waiting(ada, plan)
        data = {"who": "new", "name": "Morgan", "email": EMAIL, "slot": _slot(guild).pk}
        admin.post(SEAT, data, **HTMX)
        assert OrientationBooking.objects.count() == 1
        assert OrientationStart.objects.get().booking is None

    def it_costs_the_same_with_more_upcoming_members(ada, admin, plan, guild):
        _slot(guild)
        _waiting(ada, plan)
        admin.get(TAB)
        with CaptureQueriesContext(connection) as few:
            admin.get(TAB)
        for number in range(5):
            name, email = f"Person {number}", f"p{number}@example.com"
            memberships.add(name=name, email=email, terms=Terms(plan, None), starts_on=None, by=ada[1].user)
        with CaptureQueriesContext(connection) as many:
            admin.get(TAB)
        assert len(many.captured_queries) == len(few.captured_queries)


def describe_the_booking():
    def it_says_what_marking_it_does_and_nothing_private(ada, lead, plan, guild):
        booking = _booked(ada, plan, guild)
        page = reverse("hub_orientation_respond", args=[booking.pk])
        body = lead.get(TAB).content.decode()
        assert "Membership starts when marked oriented" in body
        assert "This counts as their orientation and starts their membership today." in body
        shown = lead.get(page).content.decode()
        assert "Membership starts when marked oriented." in shown
        for private in ("Standard", "$95"):
            assert private not in body and private not in shown

    def it_asks_for_mark_oriented_once_its_time_has_passed(ada, lead, plan, guild):
        booking = _booked(ada, plan, guild)
        _pass_time(booking)
        body = lead.get(f"{TAB}&show=past").content.decode()
        assert "data-booking-needs-mark" in body and ">Mark No-Show</button>" in body
        assert "Needs Mark Oriented" in lead.get(reverse("hub_orientation_respond", args=[booking.pk])).content.decode()

    def it_says_nothing_of_it_on_an_ordinary_booking(admin, guild):
        booking = OrientationBookingFactory(slot=_slot(guild))
        booking.confirm()
        body = admin.get(TAB).content.decode()
        assert "Membership start" not in body and "so they can book what it unlocks" in body

    @pytest.mark.parametrize("role", ["lead", GuildStaffMembership.Role.ORIENTER])
    def it_starts_the_membership_when_a_lead_or_orientor_marks_it(ada, plan, guild, role):
        client, member = _login("lee")
        if role == "lead":
            guild.guild_lead = member
            guild.save()
        else:
            GuildStaffMembershipFactory(guild=guild, member=member, role=role)
        booking = _booked(ada, plan, guild)
        _toggle(client, booking)
        # A second press says nothing more.
        assert _said(_toggle(client, booking)) == "Marked Morgan Upcoming as oriented. Their membership started today."
        assert Member.objects.get(pk=booking.member_id).status == Member.Status.ACTIVE

    def it_says_why_when_the_membership_did_not_start(ada, admin, plan, guild):
        booking = _booked(ada, plan, guild)
        Member.objects.filter(pk=booking.member_id).update(status=Member.Status.SUSPENDED)
        said = _said(_toggle(admin, booking))
        assert "Marked Morgan Upcoming as oriented." in said
        assert "Their membership did not start. Morgan Upcoming is suspended." in said

    def it_keeps_a_started_membership_when_undone_and_links_an_admin_to_it(ada, admin, lead, plan, guild):
        booking = _booked(ada, plan, guild)
        _toggle(admin, booking)
        page = reverse("hub_orientation_respond", args=[booking.pk])
        assert "The membership it started stays." in admin.get(TAB).content.decode()
        undone = _toggle(admin, booking, "0")
        assert undone["Location"] == page
        assert "Their membership has started and stays." in _said(undone)
        assert Member.objects.get(pk=booking.member_id).status == Member.Status.ACTIVE
        link = f"{LIST}?status=all&amp;q=morgan%40example.com"
        seen_by_admin, seen_by_lead = admin.get(page).content.decode(), lead.get(page).content.decode()
        assert "Undoing that did not cancel it." in seen_by_admin and "Undoing that did not cancel it." in seen_by_lead
        assert link in seen_by_admin and link in admin.get(TAB).content.decode()
        assert LIST not in seen_by_lead and LIST not in lead.get(TAB).content.decode()

    @pytest.mark.parametrize("road", ["no_show", "cancel"])
    def it_says_the_started_membership_stays_on_every_other_way_out(ada, admin, lead, plan, guild, road):
        booking = _booked(ada, plan, guild)
        _toggle(admin, booking)
        page = reverse("hub_orientation_respond", args=[booking.pk])
        if road == "no_show":
            _pass_time(booking)
            url, data = reverse("hub_orientation_no_show", args=[booking.pk]), {"no_show": "1"}
        else:
            url, data = reverse("hub_orientation_lead_cancel", args=[booking.pk]), {}
            assert STAYS in _confirm(admin.get(page).content.decode(), "respond-cancel")
        asked = _confirm(
            admin.get(f"{TAB}&show=all").content.decode(), f"booking-{road.replace('_', '-')}-{booking.pk}"
        )
        assert STAYS in asked
        left = admin.post(url, {**data, "next": f"{TAB}&show=all"})
        assert left["Location"] == page
        assert "Their membership has started and stays." in _said(left)
        shown = admin.get(page).content.decode()
        assert "did not cancel it." in shown and "Open Their Membership" in shown
        assert "Open Their Membership" not in lead.get(page).content.decode()
        assert Member.objects.get(pk=booking.member_id).status == Member.Status.ACTIVE

    @pytest.mark.parametrize("road", ["no_show", "cancel"])
    def it_says_nothing_of_a_membership_on_an_ordinary_booking(admin, guild, road):
        booking = OrientationBookingFactory(slot=_slot(guild))
        booking.confirm()
        if road == "no_show":
            _pass_time(booking)
        assert STAYS not in admin.get(f"{TAB}&show=all").content.decode()
        name = "hub_orientation_no_show" if road == "no_show" else "hub_orientation_lead_cancel"
        left = admin.post(reverse(name, args=[booking.pk]), {"no_show": "1", "next": f"{TAB}&show=all"})
        assert left["Location"] == f"{TAB}&show=all"
        assert "membership" not in _said(left)


def describe_a_name_that_is_an_email():
    """An invite stores the email as the name, so a name can say what the viewer may not see."""

    @pytest.fixture()
    def invited(ada, plan):
        member = MemberFactory(
            full_legal_name=EMAIL, preferred_name="", _pre_signup_email=EMAIL, status=Member.Status.INVITED
        )
        return memberships.start(member, starts_on=None, terms=Terms(plan, None), by=ada[1].user)

    def it_is_never_shown_to_a_lead(lead, invited, guild):
        slot = _slot(guild)
        body = lead.get(TAB).content.decode()
        label = f"Upcoming member #{invited.pk}"
        assert f'data-member-option="{label}"' in body
        assert 'data-member-note="Their membership starts when this orientation is marked oriented."' in body
        assert EMAIL not in body
        lead.post(SEAT, {"who": "file", "member": label, "slot": slot.pk}, **HTMX)
        booking = OrientationStart.objects.get().live_booking
        assert booking is not None
        orientations.confirm_orientation(booking)
        page = lead.get(TAB)
        assert f"Added {label}. " in " ".join(str(message) for message in page.context["messages"])
        body = page.content.decode().replace(f"mailto:{EMAIL}", "")  # Whoever runs a booking may email its person.
        assert f"{label}</a>" in body and EMAIL not in body
        assert f"Marked {label} as oriented. Their membership started today." in _said(_toggle(lead, booking))

    def it_is_shown_to_an_admin(admin, invited, guild):
        _slot(guild)
        assert f'data-member-option="{EMAIL}, {EMAIL}"' in admin.get(TAB).content.decode()

    def it_keeps_the_name_beside_it(invited):
        invited.preferred_name = "Morgan"
        assert invited.label_without_email == "Morgan"

    @pytest.mark.parametrize("public", [True, False])
    def it_follows_an_ordinary_members_own_choice_about_their_email(lead, guild, public):
        _slot(guild)
        member = MemberFactory(full_legal_name="kit@example.com", _pre_signup_email="kit@example.com")
        member.directory_visibility = {**member.directory_visibility, "email": public}
        member.save()
        page = lead.get(TAB).content.decode()
        start = page.index("data-add-member-form")
        body = page[start : page.index("</form>", start)]
        assert ("kit@example.com" in body) is public
        assert (f'data-member-option="Member #{member.pk}"' in body) is not public

    @pytest.mark.parametrize("stored", [EMAIL, "Kim Known"])
    def it_takes_the_name_typed_only_when_the_stored_one_is_their_email(admin, plan, stored):
        known = MemberFactory(full_legal_name=stored, _pre_signup_email=EMAIL, status=Member.Status.INVITED)
        offer = _post(admin, plan).content.decode()
        assert ("They take the name typed below." in offer) is (stored == EMAIL)
        assert ("They keep the name on file." in offer) is (stored != EMAIL)
        _post(admin, plan, existing=known.pk)
        known.refresh_from_db()
        assert known.full_legal_name == ("Morgan Upcoming" if stored == EMAIL else stored)


def describe_who_may_use_it():
    @pytest.mark.parametrize("method", ["get", "post"])
    @pytest.mark.parametrize("name", ["add", "edit", "book", "remove_start"])
    def it_answers_403_to_a_guild_lead(ada, lead, plan, guild, name, method):
        member = _waiting(ada, plan)
        url = ADD if name == "add" else _url(name, member)
        expected = 405 if (name, method) == ("remove_start", "get") else 403
        response = getattr(lead, method)(url, {"slot": _slot(guild).pk, "starts": "orientation"}, **HTMX)
        assert response.status_code == expected
        assert not OrientationBooking.objects.exists()
        assert OrientationStart.objects.count() == 1

    def it_answers_403_when_a_member_marks_or_books_them(ada, plan, guild):
        booking = _booked(ada, plan, guild)
        client, _member = _login("max")
        assert _toggle(client, booking).status_code == 403
        assert client.post(SEAT, {"who": "file", "member": "Morgan Upcoming"}).status_code == 403
        assert Member.objects.get(pk=booking.member_id).status == Member.Status.GUEST
