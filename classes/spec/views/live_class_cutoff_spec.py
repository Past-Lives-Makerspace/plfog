"""BDD specs for #1827: one "When registration closes" choice, changed by a class's own instructors at any time."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.forms import (
    MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE,
    ClassOfferingForm,
    TeachClassOfferingForm,
    TeachPublishedClassForm,
    close_would_cancel_message,
)
from classes.models import ClassOffering, RegistrationStatus
from classes.spec.live_edit import live_facts
from core.integrations.eventbrite import EventbriteClient
from membership.models import Member
from tests.classes.eventbrite_listing_spec import FakeEventbrite, _listed
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory

pytestmark = pytest.mark.django_db

Status = ClassOffering.Status


@pytest.fixture
def instructor(db) -> Member:
    user = UserFactory(username="cutoff-teacher@example.com")
    return InstructorFactory(user=user, full_legal_name="Teacher Cutoff", instructor_slug="teacher-cutoff")


def _live(instructor: Member, *, hours_out: int = 240, confirmed: int = 0, **kwargs: object) -> ClassOffering:
    """A live single class whose one date is ``hours_out`` hours ahead, with ``confirmed`` signups."""
    offering = ClassOfferingFactory(
        instructor=instructor, status=Status.PUBLISHED, published_at=timezone.now() - timedelta(days=30), **kwargs
    )
    start = timezone.now() + timedelta(hours=hours_out)
    ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))
    for _ in range(confirmed):
        RegistrationFactory(class_offering=offering, status=RegistrationStatus.CONFIRMED)
    return offering


def _post(offering: ClassOffering, **overrides: str) -> dict[str, str]:
    """The live class edit page's POST, as the card posts it; ``""`` drops a key, as a hidden box posts nothing."""
    data = {
        **live_facts(offering),
        "minimum_signups": "" if offering.minimum_signups is None else str(offering.minimum_signups),
        "description": offering.description,
        "faq-TOTAL_FORMS": "0",
        "faq-INITIAL_FORMS": "0",
        "faq-MIN_NUM_FORMS": "0",
        "faq-MAX_NUM_FORMS": "1000",
        **overrides,
    }
    return {name: value for name, value in data.items() if value != "" or name not in overrides}


class _Staff:
    """A guild staffer and a Class Type of that guild, for a class someone else teaches."""

    def __init__(self, member: Member, category: object) -> None:
        self.member = member
        self.category = category


def _guild_staff(owner: Member) -> _Staff:
    guild = GuildFactory(name="Cutoff Guild")
    member = InstructorFactory(user=UserFactory(username="cutoff-staff@example.com"), instructor_slug="cutoff-staff")
    GuildStaffMembershipFactory(guild=guild, member=member)
    return _Staff(member, CategoryFactory(guild=guild))


def _edit_url(offering: ClassOffering) -> str:
    return reverse("classes:teach_class_edit", kwargs={"pk": offering.pk})


def _choice(html: str, which: str) -> str:
    found = re.search(rf'<input[^>]*data-registration-close="{which}"[^>]*>', html)
    assert found is not None
    return found.group(0)


def describe_the_composer():
    """AC1 and AC4: the choice sits under Capacity, and a new class starts closing 48 hours before with a minimum of 1."""

    def it_shows_the_choice_under_capacity_and_no_minimum_beside_it(instructor: Member, client: Client):
        client.force_login(instructor.user)
        html = client.get(reverse("classes:teach_class_create")).content.decode()
        seats = html[html.index('data-seats-block="fixed"') : html.index('data-seats-block="flexible"')]
        assert seats.index('name="capacity"') < seats.index("When registration closes")
        assert "Close registration before class" in seats
        assert "Keep registration open until class starts" in seats
        assert "Cancel the class if too few sign up" in seats
        assert "pl-seats-pair" not in html

    @pytest.mark.parametrize("form_class", [TeachClassOfferingForm, ClassOfferingForm], ids=["teach", "admin"])
    def it_starts_a_new_class_on_the_unchanged_defaults(form_class: type):
        form = form_class()
        assert form.fields["registration_cutoff_enabled"].initial is True
        assert form.fields["registration_cutoff_hours"].initial == 48
        assert form.fields["minimum_signups_enabled"].initial is True
        assert form.initial["minimum_signups"] == 1
        assert ClassOffering().registration_cutoff_hours == 48

    def it_renders_close_before_class_chosen_with_cancel_on(admin_user: object, client: Client):
        client.force_login(admin_user)
        html = client.get(reverse("classes:admin_class_create")).content.decode()
        assert "checked" in _choice(html, "close")
        assert "checked" not in _choice(html, "open")
        switch = re.search(r'<input[^>]*name="minimum_signups_enabled"[^>]*>', html)
        assert switch is not None and "checked" in switch.group(0)

    def it_hides_the_switch_and_minimum_from_the_post_while_they_are_hidden():
        form = TeachClassOfferingForm()
        assert form.fields["minimum_signups_enabled"].widget.attrs[":disabled"] == "!on"
        assert form.fields["minimum_signups"].widget.attrs[":disabled"] == "!on || !cancel"


def describe_the_live_edit_page():
    """AC2: the class's own instructors get the same choice with status chips, and change it at any time."""

    def it_shows_the_choice_and_chips_to_the_classs_instructor(instructor: Member, client: Client):
        offering = _live(instructor, capacity=6, registration_cutoff_hours=48, minimum_signups=2, confirmed=3)
        client.force_login(instructor.user)
        html = client.get(_edit_url(offering)).content.decode()
        assert "checked" in _choice(html, "close")
        chips = html[html.index("data-registration-chips") :]
        chips = chips[: chips.index("</div>")]
        assert "Registration open" in chips
        assert "3 of 6 signed up" in chips
        assert "Minimum of 2 met" in chips

    def it_gives_the_guilds_staff_the_same_choice_and_chips(instructor: Member, client: Client):
        staff = _guild_staff(instructor)
        offering = _live(
            instructor, category=staff.category, capacity=6, registration_cutoff_hours=48, minimum_signups=2
        )
        client.force_login(staff.member.user)

        html = client.get(_edit_url(offering)).content.decode()

        assert "checked" in _choice(html, "close")
        assert "data-registration-chips" in html
        assert 'name="minimum_signups"' in html
        # No scheduler on their page, so the card counts from the saved first date.
        first = timezone.localtime(offering.sessions.get().starts_at).strftime("%Y-%m-%dT%H:%M")
        assert f"first: '{first}'" in html

    def it_lets_the_guilds_staff_change_the_cutoff_and_minimum(instructor: Member, client: Client):
        staff = _guild_staff(instructor)
        offering = _live(instructor, category=staff.category, registration_cutoff_hours=48, minimum_signups=2)
        client.force_login(staff.member.user)

        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_hours="24", minimum_signups="3"))

        assert resp.status_code == 302
        offering.refresh_from_db()
        assert (offering.registration_cutoff_hours, offering.minimum_signups) == (24, 3)

    def it_holds_the_guilds_staff_to_the_same_guard(instructor: Member, client: Client):
        staff = _guild_staff(instructor)
        offering = _live(
            instructor,
            hours_out=40,
            category=staff.category,
            registration_cutoff_hours=48,
            minimum_signups=2,
            confirmed=3,
        )
        client.force_login(staff.member.user)

        resp = client.post(_edit_url(offering), _post(offering, minimum_signups="5"))

        assert resp.status_code == 200
        assert resp.context["form"].errors["minimum_signups"] == [
            close_would_cancel_message(signed_up=3, minimum=5, already_closed=True)
        ]
        offering.refresh_from_db()
        assert offering.minimum_signups == 2

    def it_has_no_choice_on_a_flexible_class(instructor: Member):
        offering = _live(instructor, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        fields = TeachPublishedClassForm(instance=offering, can_edit_dates=True).fields
        assert {"registration_cutoff_enabled", "registration_cutoff_hours", "minimum_signups"}.isdisjoint(fields)

    def it_turns_the_cutoff_on_and_moves_when_registration_closes(instructor: Member, client: Client):
        offering = _live(instructor, registration_cutoff_hours=None, minimum_signups=None)
        client.force_login(instructor.user)

        resp = client.post(
            _edit_url(offering),
            _post(offering, registration_cutoff_enabled="on", registration_cutoff_hours="24", minimum_signups="2"),
        )

        assert resp.status_code == 302
        offering.refresh_from_db()
        assert (offering.registration_cutoff_hours, offering.minimum_signups) == (24, 2)
        assert offering.registration_closes_at == offering.sessions.get().starts_at - timedelta(hours=24)

    def it_changes_the_hours(instructor: Member, client: Client):
        offering = _live(instructor, registration_cutoff_hours=48)
        client.force_login(instructor.user)
        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_hours="12"))
        assert resp.status_code == 302
        offering.refresh_from_db()
        assert offering.registration_cutoff_hours == 12

    def it_keeps_registration_open_and_stores_no_minimum(instructor: Member, client: Client):
        # "Keep registration open" disables the switch and the minimum, so neither is posted.
        offering = _live(instructor, registration_cutoff_hours=48, minimum_signups=3)
        client.force_login(instructor.user)

        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_enabled="", minimum_signups=""))

        assert resp.status_code == 302
        offering.refresh_from_db()
        assert (offering.registration_cutoff_hours, offering.minimum_signups) == (None, None)
        assert offering.registration_closes_at is None

    def it_turns_cancelling_off_and_stores_no_minimum(instructor: Member, client: Client):
        offering = _live(instructor, registration_cutoff_hours=48, minimum_signups=3)
        client.force_login(instructor.user)
        resp = client.post(_edit_url(offering), _post(offering, minimum_signups=""))
        assert resp.status_code == 302
        offering.refresh_from_db()
        assert (offering.registration_cutoff_hours, offering.minimum_signups) == (48, None)

    def it_refuses_a_posted_minimum_with_registration_kept_open(instructor: Member, client: Client):
        offering = _live(instructor, registration_cutoff_hours=48, minimum_signups=3)
        client.force_login(instructor.user)
        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_enabled=""))
        assert resp.status_code == 200
        assert resp.context["form"].errors["minimum_signups"] == [MINIMUM_SIGNUPS_NEEDS_CUTOFF_MESSAGE]

    def it_shows_a_minimum_that_is_not_a_number_its_own_error(instructor: Member, client: Client):
        offering = _live(instructor, registration_cutoff_hours=48, minimum_signups=2)
        client.force_login(instructor.user)

        resp = client.post(_edit_url(offering), _post(offering, minimum_signups="lots"))

        assert resp.status_code == 200
        assert resp.context["form"].errors["minimum_signups"] == ["Enter a whole number."]
        assert "data-minimum-errors" in resp.content.decode()
        offering.refresh_from_db()
        assert offering.minimum_signups == 2

    def it_reopens_registration_after_it_has_closed(instructor: Member, client: Client):
        # Closed 8 hours ago (48 hour cutoff, first date 40 hours out); 24 hours reopens it.
        offering = _live(instructor, hours_out=40, registration_cutoff_hours=48, minimum_signups=2, confirmed=3)
        assert offering.minimum_signups_locked
        client.force_login(instructor.user)

        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_hours="24", minimum_signups="3"))

        assert resp.status_code == 302
        offering.refresh_from_db()
        assert (offering.registration_cutoff_hours, offering.minimum_signups) == (24, 3)
        assert offering.registration_open


def describe_a_save_that_would_cancel_the_class_right_away():
    """AC3: refused with the reason under the field, and nothing saved."""

    def it_refuses_raising_the_minimum_after_the_close(instructor: Member, client: Client):
        offering = _live(instructor, hours_out=40, registration_cutoff_hours=48, minimum_signups=2, confirmed=3)
        client.force_login(instructor.user)

        resp = client.post(_edit_url(offering), _post(offering, minimum_signups="5", title="Renamed"))

        assert resp.status_code == 200
        assert resp.context["form"].errors["minimum_signups"] == [
            "3 people are signed up and registration has closed, so a minimum of 5 would cancel the class "
            "right away. Lower the minimum, or turn cancelling off."
        ]
        assert "pl-field-error" in resp.content.decode()
        title = offering.title
        offering.refresh_from_db()
        assert (offering.minimum_signups, offering.title) == (2, title)
        assert offering.status == Status.PUBLISHED

    def it_refuses_a_cutoff_that_closes_registration_on_this_save(instructor: Member, client: Client):
        # The date is 72 hours out: a 100 hour cutoff closes registration now, under a minimum of 3.
        offering = _live(instructor, hours_out=72, registration_cutoff_hours=48, minimum_signups=3)
        client.force_login(instructor.user)

        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_hours="100"))

        assert resp.status_code == 200
        assert resp.context["form"].errors["registration_cutoff_hours"] == [
            close_would_cancel_message(signed_up=0, minimum=3, already_closed=False)
        ]
        offering.refresh_from_db()
        assert offering.registration_cutoff_hours == 48

    def it_saves_a_cutoff_that_still_closes_ahead(instructor: Member, client: Client):
        offering = _live(instructor, hours_out=72, registration_cutoff_hours=48, minimum_signups=3)
        client.force_login(instructor.user)
        resp = client.post(_edit_url(offering), _post(offering, registration_cutoff_hours="60"))
        assert resp.status_code == 302
        offering.refresh_from_db()
        assert offering.registration_cutoff_hours == 60

    def it_keeps_taking_unrelated_edits_on_a_class_already_under_its_minimum(instructor: Member, client: Client):
        # Already under its minimum after the close, which is the sweep's to act on; a rename brings no cancel about.
        offering = _live(instructor, hours_out=40, registration_cutoff_hours=48, minimum_signups=4, confirmed=1)
        client.force_login(instructor.user)
        resp = client.post(_edit_url(offering), _post(offering, title="Renamed"))
        assert resp.status_code == 302
        offering.refresh_from_db()
        assert offering.title == "Renamed"

    def it_words_one_person_in_the_singular():
        assert close_would_cancel_message(signed_up=1, minimum=2, already_closed=True).startswith(
            "1 person is signed up and registration has closed"
        )


def describe_the_status_chips():
    def it_says_closed_and_that_the_class_runs_once_the_minimum_is_met(instructor: Member):
        offering = _live(instructor, hours_out=40, capacity=6, registration_cutoff_hours=48, minimum_signups=2)
        RegistrationFactory.create_batch(3, class_offering=offering, status=RegistrationStatus.CONFIRMED)
        assert offering.registration_status_chips() == [
            ("Registration closed", "closed"),
            ("3 of 6 signed up", ""),
            ("Minimum of 2 met: the class runs", "met"),
        ]

    def it_says_a_minimum_not_yet_met(instructor: Member):
        offering = _live(instructor, capacity=6, registration_cutoff_hours=48, minimum_signups=2, confirmed=1)
        assert offering.registration_status_chips()[2] == ("Minimum of 2 not met yet", "")

    def it_has_no_minimum_chip_with_registration_kept_open(instructor: Member):
        offering = _live(instructor, capacity=6, registration_cutoff_hours=None, minimum_signups=None)
        assert offering.registration_status_chips() == [("Registration open", "open"), ("0 of 6 signed up", "")]


@pytest.fixture
def eventbrite() -> Iterator[FakeEventbrite]:
    fake = FakeEventbrite()
    with patch.object(EventbriteClient, "from_settings", return_value=fake):
        yield fake


def describe_a_change_on_a_class_listed_on_eventbrite():
    def it_moves_the_listings_sales_end_on_the_next_push(
        instructor: Member, eventbrite: FakeEventbrite, client: Client
    ):
        offering = _listed(instructor=instructor, registration_cutoff_hours=48)
        first = offering.sessions.order_by("starts_at").first().starts_at
        client.force_login(instructor.user)
        payload = {
            **_post(offering, registration_cutoff_hours="24"),
            "eventbrite_enabled": "on",
            "eventbrite_fee_payer": offering.eventbrite_fee_payer,
        }

        resp = client.post(_edit_url(offering), payload)
        offering.refresh_from_db()
        assert resp.status_code == 302
        assert offering.eventbrite_sync_state == ClassOffering.EventbriteSyncState.PENDING
        call_command("retry_eventbrite_pushes")

        sent = datetime.strptime(eventbrite.sales_end_on_file or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        assert sent == (first - timedelta(hours=24)).replace(microsecond=0)
