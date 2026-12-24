"""BDD specs for #1300 part 5: every place hours were set opens My Hours, and My Hours keeps what those places had.

Each door is a link to ``/hours/`` (``?member=`` when an admin opens someone else's): the Tours
page's My Hours tab, a Calendar gap's Add My Hours (``?add=``, which opens + Add Dates on that day),
a guild's or tool's Orientation Schedule, Manage Bookings' Your Hours, the "Post your orientation
hours" nudge, Get Set Up, the permission guide and the staff welcome email. What the old editors
had that My Hours lacked comes across: the admin's picker names each person's Google Calendar, a
paused orientation shows (unticked) and comes back with its settings, and the "Off ..." line on an
Orientation Schedule reads the one Days Off list.
"""

from __future__ import annotations

from datetime import date, time, timedelta
from typing import Any

import pytest
from django.urls import reverse
from django.utils import timezone

from hours.days_off import days_off_by_member
from hours.edit import gives_tours, held_owners
from hours.forms import AWAY_HINT, PAUSED_HINT, Context, hours_formset
from hours.models import DayOff
from hours.page import MyHours
from membership.models import AdminCapability, Member, OrientationAvailability, PermissionSetup
from membership.staff_onboarding import tool_links
from tests.membership.factories import (
    GuildFactory,
    GuildOrientationSettingsFactory,
    MemberFactory,
    OrientationAvailabilityFactory,
    OrientationTypeFactory,
)
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourCalendarConnectionFactory, TourDayOffFactory, TourHoursFactory
from tours.models import FacilityTourSettings, TourBooking, TourCalendarConnection
from tours import setup as tour_setup
from tours.setup import TOUR_GUIDE_SETUP

pytestmark = pytest.mark.django_db

URL = reverse("hours:my_hours")


def _orientor() -> tuple[Member, Any]:
    person = make_guide()
    guild = GuildFactory(name="Print Guild", guild_lead=person)
    GuildOrientationSettingsFactory(guild=guild)
    OrientationTypeFactory(guild=guild, name="Intro to Print")
    return person, guild


def _context(person: Member) -> Context:
    return Context(person, gives_tours(person), held_owners(person), FacilityTourSettings.load())


def describe_add_from_a_calendar_gap():
    def it_opens_add_dates_with_the_day_picked():
        guide = make_guide()
        day = timezone.localdate() + timedelta(days=3)
        response = signed_in(guide).get(URL, {"add": day.isoformat()})
        assert response.context["add_dates_open"] is True
        assert response.context["add_dates_calendar"]["picked"] == [day.isoformat()]
        assert 'id="available-on"' in response.content.decode()

    def it_sets_from_and_until_from_an_open_tour_hours_range():
        guide = make_guide()
        day = timezone.localdate() + timedelta(days=3)
        response = signed_in(guide).get(URL, {"add": day.isoformat(), "from": "09:00", "until": "13:30"})
        form = response.context["add_dates"]
        assert form.initial["start_time"] == "09:00" and form.initial["end_time"] == "13:30"
        content = response.content.decode()
        assert '<option value="09:00" selected>' in content and '<option value="13:30" selected>' in content

    @pytest.mark.parametrize(("start", "end"), [("9am", "25:00"), ("09:15", ""), ("", "13:31")])
    def it_leaves_a_time_blank_that_is_not_a_from_or_until_choice(start: str, end: str):
        guide = make_guide()
        day = timezone.localdate() + timedelta(days=3)
        response = signed_in(guide).get(URL, {"add": day.isoformat(), "from": start, "until": end})
        form = response.context["add_dates"]
        assert response.status_code == 200
        assert "start_time" not in form.initial and "end_time" not in form.initial

    def it_ignores_the_times_without_a_day_to_add():
        guide = make_guide()
        response = signed_in(guide).get(URL, {"add": "nope", "from": "09:00", "until": "13:30"})
        assert response.context["add_dates_open"] is False
        assert "start_time" not in response.context["add_dates"].initial

    @pytest.mark.parametrize("raw", ["nope", "2001-01-01", "far"])
    def it_ignores_a_day_add_dates_could_not_pick(raw: str):
        guide = make_guide()
        if raw == "far":
            raw = (timezone.localdate() + timedelta(days=400)).isoformat()
        response = signed_in(guide).get(URL, {"add": raw})
        assert response.context["add_dates_open"] is False
        assert response.context["add_dates_calendar"]["picked"] == []


def describe_the_admins_picker():
    def it_names_each_persons_google_calendar_once_google_is_set_up(admin: Member, google_on: None):
        connected = make_guide(full_legal_name="Cora Connected")
        TourCalendarConnectionFactory(guide=connected)
        broken = make_guide(full_legal_name="Bram Broken")
        TourCalendarConnectionFactory(guide=broken, status=TourCalendarConnection.Status.BROKEN)
        make_guide(full_legal_name="Nell None")
        page = signed_in(admin).get(URL).content.decode()
        assert "Cora Connected · Calendar connected</option>" in page
        assert "Bram Broken · Calendar needs reconnecting</option>" in page
        assert "Nell None · No calendar</option>" in page

    def it_leaves_the_names_plain_while_google_is_not_set_up(admin: Member, settings: Any):
        settings.GOOGLE_OAUTH_CLIENT_ID = ""
        make_guide(full_legal_name="Cora Connected")
        page = signed_in(admin).get(URL).content.decode()
        assert ">Cora Connected</option>" in page
        assert "data-hours-calendar" not in page


def describe_hours_kept_from_a_guild_they_left():
    def it_shows_them_to_delete_but_never_as_open():
        person = make_guide()
        other = GuildFactory(name="Left Guild")
        rule = OrientationAvailabilityFactory(
            guild=other, orienter=person, orientation_type=OrientationTypeFactory(guild=other)
        )
        page = MyHours.for_member(person, week_offset=1)
        assert [row.hours.pk for row in page.weekly] == [rule.hours_id]
        assert page.weekly[0].offers == ()
        assert all(day.chips == [] for day in page.week)
        form = hours_formset(_context(person), dated=False).forms[0]
        block = next(block for block in form.blocks if block.rule == rule)
        assert block.hint == AWAY_HINT
        html = signed_in(person).get(URL).content.decode()
        assert AWAY_HINT in html
        assert "pl-kind None" not in html


def describe_a_paused_orientation():
    def _paused(person: Member, guild: Any) -> OrientationAvailability:
        rule = OrientationAvailability(
            guild=guild,
            orienter=person,
            orientation_type=guild.orientation_types.get(),
            weekday=1,
            start_time=time(16),
            end_time=time(18),
            seats=3,
            is_active=False,
        )
        rule.save()
        return rule

    def it_shows_unticked_with_its_settings_while_the_person_gives_that_kind():
        person, guild = _orientor()
        rule = _paused(person, guild)
        form = hours_formset(_context(person), dated=False).forms[0]
        block = next(block for block in form.blocks if block.rule == rule)
        assert block.hint == PAUSED_HINT
        assert form[f"guild-{guild.pk}-on"].value() is False
        assert form[f"guild-{guild.pk}-seats"].value() == 3
        # The paused row stands for its guild: no second block for it.
        assert [b.key for b in form.blocks] == ["tours", f"guild-{guild.pk}"]

    def it_stays_hidden_once_the_person_no_longer_gives_that_kind():
        person = make_guide()
        other = GuildFactory(name="Left Guild")
        OrientationTypeFactory(guild=other)
        rule = _paused(person, other)
        form = hours_formset(_context(person), dated=False).forms[0]
        assert all(block.rule != rule for block in form.blocks)

    def it_comes_back_with_its_settings_when_ticked_on():
        person, guild = _orientor()
        rule = _paused(person, guild)
        form = hours_formset(_context(person), dated=False).forms[0]
        data: dict[str, Any] = {
            "member": str(person.pk),
            "list": "weekly",
            "weekly-TOTAL_FORMS": "1",
            "weekly-INITIAL_FORMS": "1",
            "weekly-MIN_NUM_FORMS": "0",
            "weekly-MAX_NUM_FORMS": "1000",
        }
        for name in form.fields:
            value = form[name].value()
            if isinstance(value, bool):
                if value:
                    data[f"weekly-0-{name}"] = "on"
            elif value is not None:
                data[f"weekly-0-{name}"] = value.isoformat() if isinstance(value, date) else str(value)
        data[f"weekly-0-guild-{guild.pk}-on"] = "on"
        response = signed_in(person).post(reverse("hours:save"), data, HTTP_X_AUTOSAVE="1")
        assert response.status_code == 200
        rule.refresh_from_db()
        assert rule.is_active is True and rule.seats == 3


def describe_the_off_line():
    def it_reads_every_kinds_days_off_soonest_first_and_none_over():
        person = MemberFactory()
        today = timezone.localdate()
        later = TourDayOffFactory(guide=person, starts_on=today + timedelta(days=9), ends_on=today + timedelta(days=11))
        TourDayOffFactory(guide=person, starts_on=today - timedelta(days=5), ends_on=today - timedelta(days=4))
        soon = TourDayOffFactory(guide=person, starts_on=today + timedelta(days=2), ends_on=today + timedelta(days=2))
        found = days_off_by_member([person])[str(person.pk)]
        assert [(d.starts_on, d.ends_on) for d in found] == [
            (soon.starts_on, soon.ends_on),
            (later.starts_on, later.ends_on),
        ]
        assert all(isinstance(day_off, DayOff) for day_off in found)
        assert days_off_by_member([MemberFactory()]) == {}

    def it_draws_a_run_of_days_off_on_the_orientation_schedule():
        person, guild = _orientor()
        today = timezone.localdate()
        first, last = today + timedelta(days=9), today + timedelta(days=11)
        TourDayOffFactory(guide=person, starts_on=first, ends_on=last)
        page = signed_in(person).get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        label = f"{first:%a, %b} {first.day} to {last:%a, %b} {last.day}"
        assert f"data-days-off-line>Off {label}.</p>" in page


def describe_the_doors():
    def it_sends_the_tours_tab_get_set_up_and_the_permission_guide_to_my_hours():
        guide = make_guide()
        page = signed_in(guide).get(reverse("tours:upcoming")).content.decode()
        assert (
            f'<a href="{URL}" class="vote-tab" data-tours-tab="hours" data-guidance-target="tours.my-hours">My Hours</a>'
            in page
        )
        assert {step.action_url for step in TOUR_GUIDE_SETUP.steps if step.action_url_name.startswith("hours:")} == {
            URL
        }
        assert "tours:hours" not in {step.action_url_name for step in TOUR_GUIDE_SETUP.steps}
        guide_page = AdminCapability.GUIDES[AdminCapability.Capability.FULL_TOUR_GUIDE]  # Full's email (#1451)
        assert ("My Hours", "hours:my_hours") in [(page.label, page.url_name) for page in guide_page.pages]

    def it_lists_my_hours_in_the_staff_welcome_email():
        guild = GuildFactory()
        assert ("My Hours", URL) in [(name, path) for name, _purpose, path in tool_links(guild)]

    def it_lets_an_admin_open_a_staffers_hours_from_the_orientation_schedule(admin: Member):
        guild = GuildFactory(guild_lead=MemberFactory())
        page = signed_in(admin).get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        assert f'href="{URL}?member={guild.guild_lead.pk}" class="hub-btn hub-btn--sm" data-edit-hours-link' in page
        assert f'href="{URL}?member={guild.guild_lead.pk}#days-off"' in page


def describe_the_get_set_up_card():
    def it_sits_atop_a_tour_guides_own_my_hours(admin: Member):
        guide = make_guide()
        assert 'data-permission-setup="tour_guide"' in signed_in(guide).get(URL).content.decode()
        # An admin opening someone else's hours reads theirs, with no card of the admin's own.
        response = signed_in(admin).get(URL, {"member": guide.pk})
        assert response.context["setup"] is None

    def it_toasts_the_badge_once_on_the_load_that_finishes_setup():
        # Every required step done for real: hours, the guide read, a first tour marked Attended.
        guide = make_guide()
        TourHoursFactory(guide=guide)
        PermissionSetup.for_member(guide, AdminCapability.Capability.TOUR_GUIDE).mark_read(tour_setup.LEARN)
        starts = timezone.now() - timedelta(days=1)
        TourBookingFactory(
            guide=guide, starts_at=starts, ends_at=starts + timedelta(hours=1), status=TourBooking.Status.ATTENDED
        )
        client = signed_in(guide)
        first = client.get(URL)
        assert [str(m) for m in first.context["messages"]] == [tour_setup.TOUR_GUIDE_SETUP.celebration]
        assert b"data-setup-done" in first.content
        assert tour_setup.TOUR_GUIDE_SETUP.celebration not in [str(m) for m in client.get(URL).context["messages"]]

    def it_shows_no_card_to_an_orientor_without_the_grant():
        person = MemberFactory()
        GuildFactory(guild_lead=person)
        assert signed_in(person).get(URL).context["setup"] is None
