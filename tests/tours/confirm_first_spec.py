"""Confirm First (#1166): a guide's bookings wait as requests holding their seats until they confirm or decline.

A guide picks it on My Hours' Confirming Bookings card (#1408, ``confirm_mode_card_spec.py``); these
specs set the mode on the row directly.
"""

from __future__ import annotations

import threading
import time as clock
from datetime import UTC, date, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.db import connection
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import Notification
from membership.models import AdminCapability, Member
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourHoursFactory, local
from tours import booking as booking_service
from tours import signals
from tours.availability import open_tour_at, open_tours
from tours.booking import (
    TourFullError,
    TourLockedError,
    Visitor,
    book_tour,
    cancel_tour_by_staff,
    cancel_tour_by_visitor,
    confirm_tour_request,
    decline_tour_request,
    lapse_request,
    reschedule_tour,
    propose_tour_time,
)
from tours.models import FacilityTourSettings, TourBooking, TourGuideSettings
from core.events.scheduling import daily_batch
from tours.notify import request_url, tour_reminder_occurrences
from tours.tasks import lapse_tour_request

pytestmark = pytest.mark.django_db

# NOW is Sunday 2030-01-06, 55 hours before Tuesday the 8th's tours at 4:00 and 5:00 PM: past the 48 hours a
# Confirm First guide's tour needs on the website (#1592).
NOW = local(date(2030, 1, 6), 9)
TUESDAY = date(2030, 1, 8)
FOUR = local(TUESDAY, 16)
FIVE = local(TUESDAY, 17)
HTMX = {"HTTP_HX_REQUEST": "true"}
UPCOMING = reverse("tours:upcoming")
HOST = "tours.pastlives.space"


def _visitor(party: int = 2, email: str = "sam@example.com") -> Visitor:
    return Visitor(name="Sam Rivera", email=email, phone="", party_size=party)


def _confirms_first(guide: Member, notice: int = 25) -> None:
    """Confirm First, with a notice short enough for NOW's Tuesday tours (55 hours off)."""
    TourGuideSettings.objects.update_or_create(
        guide=guide,
        defaults={"confirm_mode": TourGuideSettings.ConfirmMode.FIRST, "min_notice_minutes": notice * 60},
    )


def _flashes(response: HttpResponse) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _to(address: str) -> list[Any]:
    return [message for message in mail.outbox if message.to == [address]]


@pytest.fixture
def hours(guide: Member) -> Any:
    return TourHoursFactory(guide=guide, seats=4)


@pytest.fixture
def first(guide: Member, hours: Any) -> Member:
    _confirms_first(guide)
    signed_in(guide)
    guide.refresh_from_db()
    return guide


@pytest.fixture
def request_(guide: Member) -> TourBooking:
    """A request on the guide's tour three days out, past every cutoff."""
    day = timezone.localdate() + timedelta(days=3)
    TourHoursFactory(guide=guide, weekday=day.weekday(), seats=4)
    return TourBookingFactory(
        guide=guide,
        starts_at=local(day, 16),
        status=TourBooking.Status.PENDING,
        visitor_name="Sam Rivera",
        visitor_email="sam@example.com",
    )


def describe_the_guides_choice():
    def it_confirms_automatically_until_the_guide_picks(guide: Member):
        assert TourGuideSettings.confirm_mode_for(guide) == TourGuideSettings.ConfirmMode.AUTOMATIC
        assert not TourGuideSettings.confirms_first(guide)
        _confirms_first(guide)
        assert TourGuideSettings.confirms_first(guide)

    def it_names_the_guide_and_says_what_each_choice_means(guide: Member):
        chosen = TourGuideSettings(guide=guide)
        assert chosen.summary == "New bookings are confirmed at once, and you are told."
        chosen.confirm_mode = TourGuideSettings.ConfirmMode.FIRST
        assert chosen.summary == "Each booking waits for you to confirm or decline it."
        assert str(chosen) == f"{guide} (Confirm First)"


def describe_the_tour_guide_permission_email():
    def it_describes_the_choice():
        # permission_grants_spec holds that the email carries this line word for word.
        how = AdminCapability.GUIDES[AdminCapability.Capability.FULL_TOUR_GUIDE].how  # hours are Full's (#1451)
        assert "confirmed at once, unless you pick Confirm First on My Hours" in how
        assert "nothing to confirm" not in how


def describe_booking_a_guide_who_confirms_first():
    def it_holds_the_seats_as_a_request_and_tells_both(first: Member, django_capture_on_commit_callbacks: Any):
        with django_capture_on_commit_callbacks(execute=True):
            booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(3), now=NOW)
        assert booking.status == TourBooking.Status.PENDING and booking.is_request
        tour = open_tour_at(first, FOUR, now=NOW)
        assert tour is not None and tour.seats_left == 1
        # To the visitor it is booked (#1510): the booked email with its invite, naming no guide.
        (visitor,) = _to("sam@example.com")
        assert visitor.subject.startswith("Your Past Lives tour is booked:")
        (invite,) = visitor.attachments
        assert "METHOD:REQUEST" in invite.get_content() and "SEQUENCE:0" in invite.get_content()
        assert booking.self_serve_token in visitor.body
        assert "as your guide" not in visitor.body and "Gina" not in visitor.body
        assert "request" not in visitor.body.lower() and "request" not in visitor.subject.lower()
        (guide_email,) = _to(first.user.email)
        assert guide_email.subject.startswith("Tour request to confirm:")
        assert request_url(booking) in guide_email.body
        bell = Notification.objects.get(user=first.user)
        assert (bell.title, bell.url) == ("New tour request", f"{UPCOMING}#tour-booking-{booking.pk}")

    def it_refuses_a_party_the_held_seats_leave_no_room_for(first: Member):
        book_tour(guide=first, starts_at=FOUR, visitor=_visitor(3), now=NOW)
        with pytest.raises(TourFullError):
            book_tour(guide=first, starts_at=FOUR, visitor=_visitor(2, "kim@example.com"), now=NOW)

    def it_books_a_kiosk_walk_in_at_once(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), source=TourBooking.Source.KIOSK, now=NOW)
        assert booking.status == TourBooking.Status.BOOKED

    def it_books_at_once_for_a_guide_who_confirms_automatically(guide: Member, hours: Any):
        assert book_tour(guide=guide, starts_at=FOUR, visitor=_visitor(), now=NOW).status == TourBooking.Status.BOOKED


def describe_answering_a_request():
    def it_confirms_without_a_word_to_the_visitor_who_already_holds_it_booked(
        first: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        mail.outbox.clear()
        heard: list[str] = []

        def receiver(sender: Any, *, change: str, **kwargs: Any) -> None:
            heard.append(change)

        signals.tour_booking_changed.connect(receiver, weak=False)
        try:
            with django_capture_on_commit_callbacks(execute=True):
                confirmed = confirm_tour_request(booking, actor=first.user, now=NOW)
        finally:
            signals.tour_booking_changed.disconnect(receiver)
        assert confirmed.status == TourBooking.Status.BOOKED and confirmed.sequence == booking.sequence
        assert mail.outbox == []
        # The guide's Google Calendar still hears of it: the seam fires.
        assert heard == [signals.CONFIRMED]

    def it_declines_with_the_note_and_frees_the_seats_when_no_guide_can_take_it(
        first: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(4), now=NOW)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            declined = decline_tour_request(booking, actor=first.user, message="  Away that day.  ", now=NOW)
        assert (declined.status, declined.cancelled_by) == (TourBooking.Status.CANCELLED, first.user)
        assert declined.sequence == booking.sequence + 1
        tour = open_tour_at(first, FOUR, now=NOW, guide_notice=False)
        assert tour is not None and tour.seats_left == 4
        (email,) = _to("sam@example.com")
        assert email.subject.startswith("Your Past Lives tour on") and email.subject.endswith("is cancelled")
        assert "your tour guide had to cancel" in email.body and "Please book another time" in email.body
        assert "A note from your tour guide:\nAway that day." in email.body
        assert "Gina" not in email.body and "request" not in email.body.lower()
        (cancel,) = email.attachments
        assert "METHOD:CANCEL" in cancel.get_content() and f"SEQUENCE:{declined.sequence}" in cancel.get_content()
        assert "The attached calendar update takes it off your calendar." in email.body
        assert _to(first.user.email) == []

    def it_refuses_an_answered_cancelled_or_started_request(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        confirm_tour_request(booking, actor=first.user, now=NOW)
        with pytest.raises(TourLockedError) as answered:
            decline_tour_request(booking, actor=first.user, now=NOW)
        assert answered.value.reason == "answered"
        cancelled = TourBookingFactory(guide=first, starts_at=FIVE, status=TourBooking.Status.CANCELLED)
        with pytest.raises(TourLockedError) as gone:
            confirm_tour_request(cancelled, actor=first.user, now=NOW)
        assert gone.value.reason == "cancelled"
        late = TourBookingFactory(guide=first, starts_at=FIVE, status=TourBooking.Status.PENDING)
        with pytest.raises(TourLockedError) as started:
            confirm_tour_request(late, actor=first.user, now=FIVE)
        assert started.value.reason == "past"


def describe_a_request_meanwhile():
    def it_can_be_cancelled_by_the_visitor_with_the_calendar_cancel(
        first: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            cancelled = cancel_tour_by_visitor(booking, now=NOW - timedelta(days=3))
        (email,) = _to("sam@example.com")
        (cancel,) = email.attachments
        assert "METHOD:CANCEL" in cancel.get_content() and f"SEQUENCE:{cancelled.sequence}" in cancel.get_content()
        assert "The attached calendar update takes it off your calendar." in email.body
        assert "as your guide" not in email.body

    def it_waits_for_the_guide_before_staff_move_or_cancel_it(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        with pytest.raises(TourLockedError) as staff_move:
            propose_tour_time(booking, guide=first, starts_at=FIVE, actor=first.user, now=NOW)
        with pytest.raises(TourLockedError) as staff_cancel:
            cancel_tour_by_staff(booking, actor=first.user, now=NOW)
        assert {staff_move.value.reason, staff_cancel.value.reason} == {"request"}

    def it_lets_the_visitor_move_it_as_a_booked_tour(first: Member, django_capture_on_commit_callbacks: Any):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        mail.outbox.clear()
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(booking, guide=first, starts_at=FIVE, now=NOW - timedelta(days=3))
        # Still the Confirm First guide's, so still waiting on them, asked anew from the move.
        assert (moved.starts_at, moved.status, moved.sequence) == (FIVE, TourBooking.Status.PENDING, 1)
        assert moved.requested_at == NOW - timedelta(days=3)
        (email,) = _to("sam@example.com")
        assert email.subject.startswith("Your Past Lives tour moved to")
        (invite,) = email.attachments
        assert "METHOD:REQUEST" in invite.get_content() and "SEQUENCE:1" in invite.get_content()
        assert "as your guide" not in email.body
        (guide_email,) = _to(first.user.email)
        assert guide_email.subject.startswith("Tour request to confirm:")

    def it_books_a_move_onto_a_guide_who_confirms_automatically(first: Member, django_capture_on_commit_callbacks: Any):
        alex = make_guide(full_legal_name="Alex Auto")
        signed_in(alex)
        alex.refresh_from_db()
        TourHoursFactory(guide=alex, weekday=TUESDAY.weekday(), start_time=time(18), end_time=time(19), seats=4)
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        mail.outbox.clear()
        six = local(TUESDAY, 18)
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(booking, guide=alex, starts_at=six, now=NOW - timedelta(days=3))
        assert (moved.guide, moved.status) == (alex, TourBooking.Status.BOOKED)
        (email,) = _to("sam@example.com")
        assert email.subject.startswith("Your Past Lives tour moved to") and "with Alex as your guide" in email.body
        assert _to(alex.user.email)[0].subject.startswith("New tour booked:")
        assert _to(first.user.email)[0].subject.startswith("Tour moved:")
        # Its queued hand off finds a booked tour and does nothing.
        assert lapse_request(moved.pk, now=moved.confirm_by) is None

    def it_lists_on_upcoming_never_on_past_and_gets_no_reminder(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        assert list(TourBooking.objects.upcoming(NOW)) == [booking]
        assert list(TourBooking.objects.past(FIVE)) == []
        assert list(tour_reminder_occurrences(*daily_batch(FOUR - timedelta(hours=24)))) == []


def describe_the_tours_page():
    def it_offers_confirm_and_decline_on_upcoming(guide: Member, request_: TourBooking):
        page = signed_in(guide).get(UPCOMING).content.decode()
        assert f'id="tour-booking-{request_.pk}"' in page
        assert f'data-tour-confirm="{request_.pk}"' in page and f'data-tour-decline="{request_.pk}"' in page
        assert f'data-tour-reschedule="{request_.pk}"' not in page

    def it_confirms_from_the_row(guide: Member, request_: TourBooking):
        response = signed_in(guide).post(reverse("tours:booking_confirm", args=[request_.pk]), **HTMX)
        assert (response.status_code, response["HX-Redirect"]) == (204, UPCOMING)
        assert _flashes(response)[0].endswith("is confirmed.")
        request_.refresh_from_db()
        assert request_.status == TourBooking.Status.BOOKED
        again = signed_in(guide).post(reverse("tours:booking_confirm", args=[request_.pk]), **HTMX)
        assert _flashes(again) == ["This request was already answered."]

    def it_declines_from_the_confirm_with_a_message(guide: Member, request_: TourBooking):
        url = reverse("tours:booking_decline", args=[request_.pk])
        too_long = signed_in(guide).post(url, {"message": "x" * 2001}, **HTMX)
        assert _flashes(too_long)[0].startswith("Ensure this value has at most")
        response = signed_in(guide).post(url, {"message": "Away."}, **HTMX)
        assert _flashes(response)[0].endswith("is declined. We emailed them.")
        request_.refresh_from_db()
        assert request_.status == TourBooking.Status.CANCELLED
        again = signed_in(guide).post(url, **HTMX)
        assert _flashes(again) == ["This tour was already cancelled."]

    def it_keeps_other_guides_off(request_: TourBooking):
        other = signed_in(make_guide(full_legal_name="Olive Other"))
        assert other.post(reverse("tours:booking_confirm", args=[request_.pk])).status_code == 403
        assert other.post(reverse("tours:booking_decline", args=[request_.pk])).status_code == 403

    def it_shows_an_admin_the_request_but_never_its_answer(admin: Member, request_: TourBooking):
        client = signed_in(admin)
        page = client.get(UPCOMING).content.decode()
        assert f'id="tour-booking-{request_.pk}"' in page and 'data-tour-booking-status="pending"' in page
        assert "Only Gina Guide can confirm or decline it" in page
        assert f'data-tour-confirm="{request_.pk}"' not in page and f'data-tour-decline="{request_.pk}"' not in page
        assert f'data-tour-reschedule="{request_.pk}"' not in page and f'data-tour-cancel="{request_.pk}"' not in page
        assert client.post(reverse("tours:booking_confirm", args=[request_.pk])).status_code == 403
        assert client.post(reverse("tours:booking_decline", args=[request_.pk])).status_code == 403
        request_.refresh_from_db()
        assert request_.is_request

    def it_shows_the_guide_when_to_confirm_by(guide: Member, request_: TourBooking):
        page = signed_in(guide).get(UPCOMING).content.decode()
        by = timezone.localtime(request_.starts_at - timedelta(hours=24))
        assert f"Confirm by {by:%a, %b} {by.day}, {by:%-I:%M %p}" in page


def describe_the_visitors_page():
    def it_shows_a_booked_tour_naming_no_guide_with_reschedule_and_cancel(request_: TourBooking):
        client = Client(HTTP_HOST=HOST)
        token = request_.self_serve_token
        page = client.get(f"{reverse('tours_public:manage', args=[token])}?booked=1").content.decode()
        assert "You're Booked" in page and '<div class="dc-cat">Booked</div>' in page
        assert "data-tour-confirmed" in page
        assert "data-tour-requested" not in page and "data-tour-confirm-by" not in page
        assert "data-tour-reschedule" in page and "data-tour-cancel" in page and "Cancel My Tour" in page
        assert "Gina" not in page
        assert "Request Sent" not in page and "Your Tour Request" not in page and "Cancel My Request" not in page
        later = client.get(reverse("tours_public:manage", args=[token])).content.decode()
        assert "Your Tour</h1>" in later and "Gina" not in later
        reschedule = client.get(reverse("tours_public:reschedule", args=[token])).content.decode()
        assert 'data-tour-page="refused"' not in reschedule and "Gina" not in reschedule
        cancel = client.get(reverse("tours_public:cancel", args=[token])).content.decode()
        assert "Yes, Cancel My Tour" in cancel and "Gina" not in cancel

    def it_names_the_guide_once_confirmed(request_: TourBooking):
        confirm_tour_request(request_, actor=request_.guide.user)
        page = Client(HTTP_HOST=HOST).get(reverse("tours_public:manage", args=[request_.self_serve_token]))
        assert "with Gina" in page.content.decode()


def describe_two_visitors_racing_for_a_confirm_first_guides_last_seats():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lets_one_request_and_tells_the_other_it_filled_up():
        guide = make_guide(full_legal_name="Gina Guide")
        TourHoursFactory(guide=guide, seats=2)
        _confirms_first(guide)
        FacilityTourSettings.load()
        real_open_tour_at = booking_service.tour_at
        start = threading.Barrier(4)
        outcomes: list[str] = []

        def slow_open_tour_at(*args: Any, **kwargs: Any) -> Any:
            tour = real_open_tour_at(*args, **kwargs)
            clock.sleep(0.3)
            return tour

        def visitor(number: int) -> None:
            try:
                start.wait()
                book_tour(guide=guide, starts_at=FOUR, visitor=_visitor(2, f"v{number}@example.com"), now=NOW)
                outcomes.append("requested")
            except TourFullError:
                outcomes.append("filled")
            finally:
                connection.close()

        with patch.object(booking_service, "tour_at", slow_open_tour_at):
            threads = [threading.Thread(target=visitor, args=(number,)) for number in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        assert sorted(outcomes) == ["filled", "filled", "filled", "requested"]
        assert TourBooking.objects.filter(status=TourBooking.Status.PENDING).count() == 1
        assert TourBooking.objects.seats_taken(guide, FOUR) == 2


def describe_the_guides_own_notice():
    def it_offers_visitors_only_tours_that_far_ahead_but_never_binds_the_kiosk(first: Member):
        _confirms_first(first, notice=60)
        assert open_tour_at(first, FOUR, now=NOW) is None
        assert open_tours(TUESDAY, TUESDAY, now=NOW) == []
        assert [tour.starts_at for tour in open_tours(TUESDAY, TUESDAY, now=NOW, guide_notice=False)] == [FOUR, FIVE]
        walk_in = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), source=TourBooking.Source.KIOSK, now=NOW)
        assert walk_in.status == TourBooking.Status.BOOKED

    def it_may_go_below_the_house_notice(first: Member):
        """#1312: Tour Settings' notice is a default, never a floor."""
        house = FacilityTourSettings.load()
        house.min_notice_hours = 60
        house.save()
        assert TourGuideSettings.notice_minutes_by_guide([first.pk], house) == {first.pk: 25 * 60}
        assert open_tour_at(first, FOUR, now=NOW) is not None


def describe_the_confirm_by_time():
    def it_is_24_hours_before_the_tour_in_utc_across_a_clock_change():
        # Clocks fall back early on Sunday 2030-11-03: 24 real hours before 4:00 PM that Sunday is 5:00 PM Saturday.
        sunday = local(date(2030, 11, 3), 16)
        booking = TourBookingFactory.build(starts_at=sunday)
        assert booking.confirm_by == sunday.astimezone(UTC) - timedelta(hours=24)
        by = timezone.localtime(booking.confirm_by)
        assert (by.date(), by.hour) == (date(2030, 11, 2), 17)

    def it_refuses_an_answer_after_it(first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        with pytest.raises(TourLockedError) as late:
            confirm_tour_request(booking, actor=first.user, now=booking.confirm_by)
        assert late.value.reason == "lapsed"

    def it_queues_the_lapse_for_the_confirm_by_time(
        first: Member, settings: Any, django_capture_on_commit_callbacks: Any
    ):
        settings.TASKS = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}
        lapse_tour_request.get_backend().clear()
        with django_capture_on_commit_callbacks(execute=True):
            booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        # The request's activity log line (#1410) is queued too; one lapse is.
        (queued,) = [
            result for result in lapse_tour_request.get_backend().results if result.task.func is lapse_tour_request.func
        ]
        assert (queued.task.run_after, queued.args) == (booking.confirm_by, [booking.pk])

    def it_queues_nothing_for_a_booking_confirmed_at_once(
        guide: Member, hours: Any, settings: Any, django_capture_on_commit_callbacks: Any
    ):
        settings.TASKS = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}
        lapse_tour_request.get_backend().clear()
        with django_capture_on_commit_callbacks(execute=True):
            book_tour(guide=guide, starts_at=FOUR, visitor=_visitor(), now=NOW)
        # The booking's Mailchimp tags sync (#1396) is queued too; no lapse is.
        queued = [result.task.func for result in lapse_tour_request.get_backend().results]
        assert lapse_tour_request.func not in queued


def describe_the_lapse():
    def it_cancels_an_unanswered_request_and_tells_both(first: Member, django_capture_on_commit_callbacks: Any):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(4), now=NOW)
        assert lapse_request(booking.pk, now=booking.confirm_by - timedelta(minutes=1)) is None
        with django_capture_on_commit_callbacks(execute=True):
            lapsed = lapse_request(booking.pk, now=booking.confirm_by)
        assert lapsed is not None and (lapsed.status, lapsed.cancelled_by) == (TourBooking.Status.CANCELLED, None)
        tour = open_tour_at(first, FOUR, now=NOW)
        assert tour is not None and tour.seats_left == 4
        (visitor,) = _to("sam@example.com")
        assert visitor.subject.startswith("Your Past Lives tour on") and visitor.subject.endswith("is cancelled")
        assert "Book another time" in visitor.body and "request" not in visitor.body.lower()
        (cancel,) = visitor.attachments
        assert "METHOD:CANCEL" in cancel.get_content() and f"SEQUENCE:{lapsed.sequence}" in cancel.get_content()
        (guide_email,) = _to(first.user.email)
        assert guide_email.subject.startswith("Tour request lapsed:")
        assert Notification.objects.filter(user=first.user, title="Tour request lapsed").exists()

    def it_is_safe_to_run_twice_and_leaves_an_answered_request_alone(
        first: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=NOW)
        confirm_tour_request(booking, actor=first.user, now=NOW)
        with django_capture_on_commit_callbacks(execute=True):
            lapse_tour_request.call(booking.pk)
            lapse_tour_request.call(booking.pk)
            assert lapse_request(999999) is None
        booking.refresh_from_db()
        assert booking.status == TourBooking.Status.BOOKED and mail.outbox == []


def describe_enqueue_at_on_commit():
    def it_refuses_a_naive_time():
        from datetime import datetime

        from core.tasks import enqueue_at_on_commit

        with pytest.raises(ValueError, match="aware"):
            enqueue_at_on_commit(lapse_tour_request, datetime(2030, 1, 7, 16), 1)  # noqa: DTZ001
