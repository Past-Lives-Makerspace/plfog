"""Walk In at the front desk kiosk, and I'm Giving This Tour (#1451 part 2: criteria 5, 6 and 8 for walk ins).

Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape
from typing import Any

import pytest
from django.core import mail
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import Notification
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, make_limited_guide, signed_in
from tours import coverage, kiosk, kiosk_views
from tours.calendar_sync import event_body
from tours.booking import (
    ALREADY_GIVEN_MESSAGE,
    NO_LONGER_GIVEN_MESSAGE,
    NOT_A_GUIDE_MESSAGE,
    GiveRefusedError,
    WalkIn,
    cancel_tour_by_staff,
    give_tour,
    mark_tour_outcome,
    walk_in_tour,
)
from tours.forms import REACH_YOU_MESSAGE, SET_THIS_LATER, WalkInForm
from tours.models import FacilityTourSettings, TourBooking

pytestmark = pytest.mark.django_db

HOST = "tours.pastlives.space"
HOME = reverse("tours_kiosk:home")
WALK_IN = reverse("tours_kiosk:walk_in")
RESULT = reverse("tours_kiosk:check_in_result")
UPCOMING = reverse("tours:upcoming")
PAST = reverse("tours:past")


@pytest.fixture(autouse=True)
def _fresh_rate_limits() -> None:
    cache.clear()


@pytest.fixture
def kiosk_client() -> Client:
    """A client on the tours host holding the kiosk cookie."""
    key = FacilityTourSettings.load().rotate_kiosk_key()
    client = Client(HTTP_HOST=HOST)
    assert client.get(HOME, {"key": key}).status_code == 302
    return client


@pytest.fixture
def wren() -> Member:
    """A Limited Tour Guide with an account, so a bell can reach them."""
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


def _walk_in(guide: Member | None = None, **fields: str) -> TourBooking:
    data = {"name": "Odessa Thorn", "preferred_name": "", "email": "", "phone": "555 0100", "notes": ""} | fields
    return walk_in_tour(WalkIn(**data), guide=guide)


def describe_the_kiosk_home():
    def it_offers_walk_in_as_its_third_choice(kiosk_client: Client):
        content = unescape(kiosk_client.get(HOME).content.decode())
        assert content.count("data-kiosk-go=") == 3
        assert f'href="{WALK_IN}" class="pl-kiosk__choice" data-kiosk-go="walk-in"' in content
        assert "Walk In</span>" in content
        assert "Here now without a booking? Tell us who you are." in content


def describe_the_walk_in_form():
    def it_lists_every_tour_guide_of_either_tier_by_first_name_after_set_this_later(wren: Member, quill: Member):
        MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
        make_limited_guide(full_legal_name="Fenwick Gone", status=Member.Status.FORMER)
        MemberFactory(full_legal_name="Pell Plain")
        choices = list(WalkInForm().fields["guide"].choices)
        assert choices == [(SET_THIS_LATER, "Set This Later"), (str(quill.pk), "Quillon"), (str(wren.pk), "Wren")]
        assert WalkInForm().fields["guide"].initial == SET_THIS_LATER

    def it_adds_a_last_initial_where_two_guides_share_a_first_name():
        one = make_limited_guide(full_legal_name="Juniper Ashby")
        two = make_guide(full_legal_name="Juniper Vale")
        labels = dict(WalkInForm().fields["guide"].choices)
        assert (labels[str(one.pk)], labels[str(two.pk)]) == ("Juniper A.", "Juniper V.")

    def it_wants_a_name_and_an_email_or_a_phone():
        form = WalkInForm({"guide": SET_THIS_LATER})
        assert not form.is_valid()
        assert form.errors["name"] and form.errors["email"] == [REACH_YOU_MESSAGE]
        assert WalkInForm({"name": "Odessa Thorn", "phone": "555 0100", "guide": SET_THIS_LATER}).is_valid()
        assert WalkInForm({"name": "Odessa Thorn", "email": "o@example.com", "guide": SET_THIS_LATER}).is_valid()

    def it_keeps_its_own_email_error_over_the_reach_you_one():
        form = WalkInForm({"name": "Odessa Thorn", "email": "not an email", "guide": SET_THIS_LATER})
        assert not form.is_valid()
        assert REACH_YOU_MESSAGE not in form.errors["email"]

    def it_refuses_a_guide_who_is_not_on_the_list():
        stranger = MemberFactory()
        form = WalkInForm({"name": "Odessa Thorn", "phone": "1", "guide": str(stranger.pk)})
        assert not form.is_valid() and "guide" in form.errors

    def it_renders_every_field_with_autocomplete_off_uncached(kiosk_client: Client, wren: Member):
        response = kiosk_client.get(WALK_IN)
        content = response.content.decode()
        assert "no-store" in response["Cache-Control"]
        assert 'data-kiosk-screen="walk-in"' in content and 'class="pl-form-group"' in content
        for name in ("name", "preferred_name", "email", "phone", "notes", "guide"):
            assert re.search(rf'name="{name}"[^>]*autocomplete="off"|autocomplete="off"[^>]*name="{name}"', content)
        assert '<option value="later" selected>Set This Later</option>' in content

    def it_sends_a_screen_without_the_kiosk_cookie_to_the_booking_page():
        assert Client(HTTP_HOST=HOST).get(WALK_IN)["Location"] == "/"


def describe_submitting_a_walk_in():
    def it_logs_a_confirmed_checked_in_tour_for_one_starting_now_and_welcomes_them(
        kiosk_client: Client, wren: Member, django_capture_on_commit_callbacks: Any
    ):
        before = timezone.now()
        with django_capture_on_commit_callbacks(execute=True):
            response = kiosk_client.post(
                WALK_IN,
                {
                    "name": "Odessa Thorn",
                    "preferred_name": "Dess",
                    "email": "odessa@example.com",
                    "phone": "",
                    "notes": "Wants to see the forge",
                    "guide": str(wren.pk),
                },
            )
        assert response["Location"] == RESULT
        booking = TourBooking.objects.get()
        minutes = FacilityTourSettings.load().default_tour_minutes
        assert before <= booking.starts_at <= timezone.now()
        assert booking.ends_at - booking.starts_at == timedelta(minutes=minutes)
        assert (booking.source, booking.status, booking.party_size) == ("walk_in", "booked", 1)
        assert booking.checked_in_at == booking.starts_at
        assert (booking.guide, booking.visitor_preferred_name, booking.guest_notes) == (
            wren,
            "Dess",
            "Wants to see the forge",
        )
        welcome = unescape(kiosk_client.get(RESULT).content.decode())
        assert "Welcome, Dess!" in welcome and "Wren will be right with you." in welcome
        assert 'data-kiosk-done="8"' in welcome and "Your tour starts at" not in welcome
        assert kiosk_client.get(RESULT)["Location"] == HOME

    def it_bells_the_guide_they_picked_and_emails_the_visitor_nothing(
        kiosk_client: Client, wren: Member, django_capture_on_commit_callbacks: Any
    ):
        with django_capture_on_commit_callbacks(execute=True):
            kiosk_client.post(WALK_IN, {"name": "Odessa Thorn", "email": "odessa@example.com", "guide": str(wren.pk)})
        assert Notification.objects.filter(user=wren.user, trigger="tour.checked_in").count() == 1
        assert [message.to for message in mail.outbox if "odessa@example.com" in message.to] == []

    def it_tells_nobody_for_set_this_later(kiosk_client: Client, wren: Member, django_capture_on_commit_callbacks: Any):
        admin = MemberFactory(fog_role=Member.FogRole.ADMIN)
        signed_in(admin)
        with django_capture_on_commit_callbacks(execute=True):
            kiosk_client.post(WALK_IN, {"name": "Odessa Thorn", "phone": "555 0100", "guide": SET_THIS_LATER})
        booking = TourBooking.objects.get()
        assert booking.guide is None and booking.visitor_email == ""
        assert not Notification.objects.exists() and mail.outbox == []
        assert "Someone will be right with you." in unescape(kiosk_client.get(RESULT).content.decode())

    def it_comes_back_with_the_reach_you_error_and_logs_nothing(kiosk_client: Client):
        response = kiosk_client.post(WALK_IN, {"name": "Odessa Thorn", "guide": SET_THIS_LATER})
        assert response.status_code == 200
        assert REACH_YOU_MESSAGE in unescape(response.content.decode())
        assert 'aria-invalid="true"' in response.content.decode()
        assert not TourBooking.objects.exists()

    def it_stops_logging_past_this_screens_rate_limit(kiosk_client: Client, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(kiosk_views, "WALK_IN_HOURLY_LIMIT", 1)
        data = {"name": "Odessa Thorn", "phone": "555 0100", "guide": SET_THIS_LATER}
        kiosk_client.post(WALK_IN, data)
        limited = kiosk_client.post(WALK_IN, data)
        assert limited.status_code == 200 and "data-kiosk-walk-in-limited" in limited.content.decode()
        assert TourBooking.objects.count() == 1

    def it_never_shows_a_walk_in_in_todays_check_in_list(wren: Member):
        _walk_in(wren)
        assert list(kiosk.todays_tours(timezone.localdate())) == []


def describe_im_giving_this_tour():
    def it_lets_a_limited_guide_take_a_set_this_later_walk_in_from_upcoming(wren: Member):
        booking = _walk_in()
        client = signed_in(wren)
        content = client.get(UPCOMING).content.decode()
        assert f'data-tour-booking="{booking.pk}"' in content
        assert "data-tour-booking-guide>No guide<" in content
        assert f'data-tour-give="{booking.pk}">I\'m Giving This Tour<' in content
        response = client.post(reverse("tours:booking_give", args=[booking.pk]))
        assert response.status_code == 302
        booking.refresh_from_db()
        assert booking.guide == wren
        assert "Odessa Thorn&#x27;s tour is yours." in client.get(UPCOMING).content.decode()

    def it_offers_it_to_a_full_guide_but_not_to_an_admin_without_a_grant(quill: Member):
        booking = _walk_in()
        assert f'data-tour-give="{booking.pk}"' in signed_in(quill).get(UPCOMING).content.decode()
        admin = MemberFactory(fog_role=Member.FogRole.ADMIN)
        assert f'data-tour-give="{booking.pk}"' not in signed_in(admin).get(UPCOMING).content.decode()
        with pytest.raises(GiveRefusedError, match=NOT_A_GUIDE_MESSAGE):
            give_tour(booking, guide=admin)

    def it_never_offers_it_on_a_tour_that_has_a_guide(wren: Member, quill: Member):
        booking = _walk_in(quill)
        assert f'data-tour-give="{booking.pk}"' not in signed_in(wren).get(UPCOMING).content.decode()

    def it_refuses_the_second_press_and_a_tour_that_is_over_or_cancelled(wren: Member, quill: Member):
        booking = _walk_in()
        give_tour(booking, guide=wren)
        with pytest.raises(GiveRefusedError, match=ALREADY_GIVEN_MESSAGE):
            give_tour(booking, guide=quill)
        over = _walk_in()
        TourBooking.objects.filter(pk=over.pk).update(
            starts_at=timezone.now() - timedelta(hours=3), ends_at=timezone.now() - timedelta(hours=2)
        )
        with pytest.raises(GiveRefusedError, match=NO_LONGER_GIVEN_MESSAGE):
            give_tour(over, guide=wren)
        cancelled = _walk_in()
        TourBooking.objects.filter(pk=cancelled.pk).update(status=TourBooking.Status.CANCELLED)
        with pytest.raises(GiveRefusedError, match=NO_LONGER_GIVEN_MESSAGE):
            give_tour(cancelled, guide=wren)

    def it_flashes_the_refusal_on_a_post(wren: Member, quill: Member):
        booking = _walk_in(quill)
        client = signed_in(wren)
        client.post(reverse("tours:booking_give", args=[booking.pk]))
        assert ALREADY_GIVEN_MESSAGE in client.get(UPCOMING).content.decode()


def describe_a_walk_in_on_the_tours_pages():
    def it_shows_where_it_came_from_and_only_the_contact_it_left(quill: Member):
        booking = _walk_in(quill, preferred_name="Dess")
        content = signed_in(quill).get(UPCOMING).content.decode()
        assert 'data-tour-booking-source="walk_in">Walked in at the kiosk<' in content
        assert 'href="tel:5550100" data-tour-booking-phone>555 0100<' in content
        assert "mailto:" not in content.split(f'data-tour-booking="{booking.pk}"')[1].split("</tr>")[0]
        assert "<strong>Goes by:</strong> Dess" in content

    def it_is_on_exactly_one_tab_at_every_moment_like_a_website_booking(quill: Member):
        # A running walk in is on Upcoming alone until it ends, then on Past alone; a running website
        # booking is on Past alone, as before (#1451).
        walk_in = _walk_in(quill)
        now = timezone.now()
        website = TourBooking.objects.create(
            guide=quill,
            starts_at=now - timedelta(minutes=5),
            ends_at=now + timedelta(minutes=55),
            party_size=1,
            visitor_name="Pell Website",
            visitor_email="pell@example.com",
        )
        after = walk_in.ends_at + timedelta(minutes=1)
        for moment, upcoming, past in ((now, [walk_in], [website]), (after, [], [website, walk_in])):
            assert list(TourBooking.objects.upcoming(moment)) == upcoming
            assert set(TourBooking.objects.past(moment)) == set(past)
        assert (walk_in.table_url_name(now), walk_in.table_url_name(after)) == ("tours:upcoming", "tours:past")
        assert website.table_url_name(now) == "tours:past"
        tabs = {tab: signed_in(quill).get(url).content.decode() for tab, url in (("up", UPCOMING), ("past", PAST))}
        assert (
            f'data-tour-booking="{walk_in.pk}"' in tabs["up"]
            and f'data-tour-booking="{walk_in.pk}"' not in tabs["past"]
        )
        assert (
            f'data-tour-booking="{website.pk}"' in tabs["past"]
            and f'data-tour-booking="{website.pk}"' not in tabs["up"]
        )

    def it_offers_cancel_tour_while_it_is_under_way_and_emails_nobody_without_an_address(
        quill: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = _walk_in(quill)
        content = signed_in(quill).get(UPCOMING).content.decode()
        assert f'data-tour-cancel="{booking.pk}"' in content and "data-tour-booking-guide>You<" in content
        with django_capture_on_commit_callbacks(execute=True):
            cancel_tour_by_staff(booking, actor=quill.user)
        booking.refresh_from_db()
        assert booking.status == TourBooking.Status.CANCELLED
        assert all(message.to != [""] for message in mail.outbox)

    def it_is_marked_attended_or_no_show_on_past_once_it_ends(quill: Member):
        booking = _walk_in(quill)
        TourBooking.objects.filter(pk=booking.pk).update(
            starts_at=timezone.now() - timedelta(hours=2), ends_at=timezone.now() - timedelta(hours=1)
        )
        content = signed_in(quill).get(PAST).content.decode()
        assert f'data-tour-booking="{booking.pk}"' in content and 'data-tour-mark="attended"' in content
        mark_tour_outcome(booking, outcome=TourBooking.Status.ATTENDED, actor=quill.user)
        booking.refresh_from_db()
        assert booking.status == TourBooking.Status.ATTENDED

    def it_shows_on_the_calendar(quill: Member):
        _walk_in(quill)
        cal = coverage.calendar_context(viewer=quill, is_admin=False, week_offset=0, month_offset=0, event_page=1)
        assert "Tour: Odessa T., 1 person with Quillon Brask" in str(cal)

    def it_writes_no_email_line_on_the_guides_calendar_event_without_an_address(quill: Member):
        assert "mailto:" not in event_body(_walk_in(quill))["description"]
        assert "mailto:odessa@example.com" in event_body(_walk_in(quill, email="odessa@example.com"))["description"]

    def it_offers_no_follow_up_without_an_email(quill: Member):
        no_email = _walk_in(quill)
        with_email = _walk_in(quill, email="odessa@example.com")
        assert not no_email.offers_follow_up and with_email.offers_follow_up
        since = timezone.now() - timedelta(days=1)
        later = timezone.now() + timedelta(hours=5)
        due = list(TourBooking.objects.follow_ups_due(later, timedelta(hours=1), since))
        assert due == [with_email]

    def it_says_what_each_source_is():
        assert TourBooking.SOURCE_NOTES == {
            "website": "",
            "kiosk": "Booked at the kiosk",
            "walk_in": "Walked in at the kiosk",
            "added": "Added by a guide",
        }
