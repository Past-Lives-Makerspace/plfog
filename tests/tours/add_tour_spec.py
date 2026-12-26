"""Add a Tour on the Tours page (#1451 part 3: criterion 7, and criterion 8 for added tours).

Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

from datetime import timedelta
from html import unescape
from typing import Any

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import Notification
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, make_limited_guide, signed_in
from tests.tours.factories import local
from tours import coverage
from tours.booking import cancel_tour_by_staff, mark_tour_outcome
from tours.forms import REACH_YOU_MESSAGE, AddTourForm
from tours.models import FacilityTourSettings, TourBooking

pytestmark = pytest.mark.django_db

ADD = reverse("tours:add")
UPCOMING = reverse("tours:upcoming")
PAST = reverse("tours:past")
BUTTON = 'data-guidance-target="tours.add-tour" data-tours-add>+ Add a Tour</a>'


def _tomorrow() -> str:
    return (timezone.localdate() + timedelta(days=1)).isoformat()


def _post(**fields: str) -> dict[str, str]:
    data = {
        "name": "Odessa Thorn",
        "preferred_name": "",
        "email": "",
        "phone": "555 0100",
        "notes": "",
        "day": _tomorrow(),
        "start_time": "14:00",
        "party_size": "3",
    }
    return data | fields


@pytest.fixture
def wren() -> Member:
    member = make_limited_guide(full_legal_name="Wren Halloway")
    signed_in(member)
    member.refresh_from_db()
    return member


@pytest.fixture
def quill() -> Member:
    member = make_guide(full_legal_name="Quillon Brask")
    signed_in(member)
    member.refresh_from_db()
    return member


@pytest.fixture
def ada() -> Member:
    member = MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
    signed_in(member)
    member.refresh_from_db()
    return member


def describe_the_add_a_tour_button():
    def it_is_on_upcoming_for_every_tour_guide_and_admin(wren: Member, quill: Member, ada: Member):
        for member in (wren, quill, ada):
            content = signed_in(member).get(UPCOMING).content.decode()
            assert f'href="{ADD}" class="pl-btn pl-btn--primary" {BUTTON}' in content

    def it_is_not_on_past(wren: Member):
        assert "data-tours-add" not in signed_in(wren).get(PAST).content.decode()

    def it_sends_a_member_who_gives_no_tours_to_give_tours_and_refuses_their_post():
        plain = MemberFactory()
        client = signed_in(plain)
        assert client.get(ADD)["Location"] == reverse("tours:give")
        assert client.post(ADD, _post()).status_code == 403
        assert not TourBooking.objects.exists()


def describe_the_page():
    def it_has_the_walk_in_fields_plus_when_and_how_many_and_no_guide_for_a_guide(wren: Member):
        content = unescape(signed_in(wren).get(ADD).content.decode())
        for name in ("name", "preferred_name", "email", "phone", "notes", "day", "start_time", "party_size"):
            assert f'name="{name}"' in content
        assert 'name="guide"' not in content
        assert "Visitor's name (required)" in content and 'class="pl-form-group"' in content
        assert '<option value="14:00">2:00 PM</option>' in content
        assert "data-tours-add-save>Save</button>" in content

    def it_lets_an_admin_pick_any_tour_guide_of_either_tier(ada: Member, wren: Member, quill: Member):
        form = AddTourForm(viewer=ada, is_admin=True)
        assert list(form.fields["guide"].choices) == [
            ("", "Pick a guide"),
            (str(quill.pk), "Quillon"),
            (str(wren.pk), "Wren"),
        ]
        assert form.fields["guide"].initial == ""
        quill_admin = AddTourForm(viewer=quill, is_admin=True)
        assert quill_admin.fields["guide"].initial == str(quill.pk)
        assert 'name="guide"' in signed_in(ada).get(ADD).content.decode()

    def it_wants_an_admin_to_pick_a_guide(ada: Member):
        form = AddTourForm(_post(), viewer=ada, is_admin=True)
        assert not form.is_valid() and "guide" in form.errors


def describe_saving():
    def it_adds_a_booked_tour_from_the_viewer_and_returns_to_upcoming_with_a_toast(
        wren: Member, django_capture_on_commit_callbacks: Any
    ):
        client = signed_in(wren)
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(ADD, _post(preferred_name="Dess", notes="Silversmith"))
        assert response["Location"] == UPCOMING
        booking = TourBooking.objects.get()
        starts = local(timezone.localdate() + timedelta(days=1), 14)
        minutes = FacilityTourSettings.load().default_tour_minutes
        assert (booking.guide, booking.source, booking.status, booking.party_size) == (wren, "added", "booked", 3)
        assert booking.starts_at == starts and booking.ends_at == starts + timedelta(minutes=minutes)
        assert (booking.visitor_preferred_name, booking.guest_notes, booking.checked_in_at) == (
            "Dess",
            "Silversmith",
            None,
        )
        page = unescape(client.get(UPCOMING).content.decode())
        assert "Added Odessa Thorn's tour on" in page
        assert f'data-tour-booking="{booking.pk}"' in page
        # They added it themself: no "New tour booked" bell for them, and no email to a visitor who gave none.
        assert not Notification.objects.filter(user=wren.user, trigger="tour.booked").exists()
        assert mail.outbox == []

    def it_emails_a_visitor_who_gave_an_email_the_confirmation_with_its_invite(
        wren: Member, django_capture_on_commit_callbacks: Any
    ):
        with django_capture_on_commit_callbacks(execute=True):
            signed_in(wren).post(ADD, _post(email="odessa@example.com", phone=""))
        [email] = [message for message in mail.outbox if message.to == ["odessa@example.com"]]
        assert email.subject.startswith("Your Past Lives tour is booked: ")
        (part,) = email.attachments
        assert (part.get_content_type(), part.get_filename()) == ("text/calendar", "tour.ics")

    def it_lets_an_admin_add_one_for_another_guide_who_is_told(
        ada: Member, quill: Member, django_capture_on_commit_callbacks: Any
    ):
        with django_capture_on_commit_callbacks(execute=True):
            response = signed_in(ada).post(ADD, _post(guide=str(quill.pk)))
        assert response["Location"] == UPCOMING
        assert TourBooking.objects.get().guide == quill
        assert Notification.objects.filter(user=quill.user, trigger="tour.booked").count() == 1

    def it_comes_back_with_the_reach_you_error(wren: Member):
        response = signed_in(wren).post(ADD, _post(phone=""))
        assert response.status_code == 200 and REACH_YOU_MESSAGE in unescape(response.content.decode())
        assert not TourBooking.objects.exists()

    def it_logs_a_tour_already_given_on_past_with_no_visitor_email(
        wren: Member, django_capture_on_commit_callbacks: Any
    ):
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        client = signed_in(wren)
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(ADD, _post(day=yesterday, email="odessa@example.com"))
        assert response["Location"] == UPCOMING
        booking = TourBooking.objects.get()
        assert (booking.source, booking.status) == ("added", "booked")
        assert booking not in TourBooking.objects.upcoming(timezone.now())
        past = client.get(PAST).content.decode()
        assert f'data-tour-booking="{booking.pk}"' in past and 'data-tour-mark="attended"' in past
        assert 'data-tour-mark="no_show"' in past
        assert [message for message in mail.outbox if "odessa@example.com" in message.to] == []

    def it_emails_a_tour_still_to_come_its_confirmation_and_invite(
        wren: Member, django_capture_on_commit_callbacks: Any
    ):
        with django_capture_on_commit_callbacks(execute=True):
            signed_in(wren).post(ADD, _post(email="odessa@example.com"))
        [email] = [message for message in mail.outbox if message.to == ["odessa@example.com"]]
        (part,) = email.attachments
        assert part.get_content_type() == "text/calendar"
        assert TourBooking.objects.get() in TourBooking.objects.upcoming(timezone.now())

    def it_wants_a_date(wren: Member):
        form = AddTourForm(_post(day=""), viewer=wren, is_admin=False)
        assert not form.is_valid() and "day" in form.errors and "starts_at" not in form.cleaned_data

    def it_refuses_a_party_bigger_than_a_tour_holds(wren: Member):
        form = AddTourForm(_post(party_size="51"), viewer=wren, is_admin=False)
        assert not form.is_valid() and "party_size" in form.errors


def describe_an_added_tour_on_the_tours_pages():
    @pytest.fixture
    def added(wren: Member, django_capture_on_commit_callbacks: Any) -> TourBooking:
        with django_capture_on_commit_callbacks(execute=True):
            signed_in(wren).post(ADD, _post())
        return TourBooking.objects.get()

    def it_shows_where_it_came_from_with_notes_and_cancel_tour(wren: Member, added: TourBooking):
        content = signed_in(wren).get(UPCOMING).content.decode()
        assert 'data-tour-booking-source="added">Added by a guide<' in content
        assert f'data-tour-notes="{added.pk}"' in content and f'data-tour-cancel="{added.pk}"' in content
        cancel_tour_by_staff(added, actor=wren.user)
        added.refresh_from_db()
        assert added.status == TourBooking.Status.CANCELLED

    def it_moves_to_past_once_it_ends_and_can_be_marked(wren: Member, added: TourBooking):
        assert added in TourBooking.objects.upcoming(timezone.now())
        started, later = added.starts_at + timedelta(minutes=1), added.ends_at + timedelta(minutes=1)
        assert added in TourBooking.objects.upcoming(started) and added not in TourBooking.objects.past(started)
        assert added not in TourBooking.objects.upcoming(later) and added in TourBooking.objects.past(later)
        TourBooking.objects.filter(pk=added.pk).update(
            starts_at=timezone.now() - timedelta(hours=2), ends_at=timezone.now() - timedelta(hours=1)
        )
        past = signed_in(wren).get(PAST).content.decode()
        assert 'data-tour-mark="attended"' in past and 'data-tour-mark="no_show"' in past
        mark_tour_outcome(added, outcome=TourBooking.Status.NO_SHOW, actor=wren.user)
        added.refresh_from_db()
        assert added.status == TourBooking.Status.NO_SHOW

    def it_shows_on_the_calendar(wren: Member, added: TourBooking):
        cal = coverage.calendar_context(viewer=wren, is_admin=False, week_offset=0, month_offset=0, event_page=1)
        assert "Tour: Odessa T., 3 people with Wren Halloway" in str(cal)


def describe_the_client_gate():
    def it_needs_a_signed_in_member(client: Client):
        assert client.get(ADD).status_code == 302
