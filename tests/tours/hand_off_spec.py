"""An unanswered tour request hands off to another free guide, or is cancelled (#1409).

A request's hand off moment is the earlier of 48 hours after it was made and 24 hours before the
tour. Then it goes, booked, to the guide a fresh booking would get among those free at its start;
with nobody free it is cancelled. Either way the guide who let it lapse is skipped for that
visitor's email for 30 days. The Confirm First mode is set on the row directly, as in
``confirm_first_spec``.
"""

from __future__ import annotations

import threading
import time as clock
from datetime import UTC, date, time, timedelta
from typing import Any
from uuid import uuid4
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.db import connection, transaction
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import Notification, SiteActivity
from membership.models import Member
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourDayOffFactory, TourHoursFactory, local
from tours import booking as booking_service
from tours import signals
from tours.availability import hand_off_tour, open_tours
from tours.booking import (
    STAFF_LOCKED_MESSAGES,
    TourLockedError,
    TourUnavailableError,
    Visitor,
    book_tour,
    cancel_tour_by_visitor,
    confirm_tour_request,
    decline_tour_request,
    lapse_request,
    reschedule_tour,
)
from tours.tasks import lapse_tour_request
from tours.models import FacilityTourSettings, TourBooking, TourGuideSettings, TourHours, TourLapse, TourPriorityHours

pytestmark = pytest.mark.django_db

# NOW is Sunday 2030-01-06 (2030-01-07 is a Monday), 55 hours before Tuesday 4:00 PM: past the 48 hours a
# Confirm First guide's tour needs on the website (#1592). Tours run 4:00 to 6:00 PM on the days below.
NOW = local(date(2030, 1, 6), 9)
TUESDAY = date(2030, 1, 8)
WEDNESDAY = date(2030, 1, 9)
SATURDAY = date(2030, 1, 12)
FOUR = local(TUESDAY, 16)
HOST = "tours.pastlives.space"
SAM = "sam@example.com"


def _visitor(party: int = 2, email: str = SAM) -> Visitor:
    return Visitor(name="Sam Rivera", email=email, phone="", party_size=party)


def _to(address: str) -> list[Any]:
    return [message for message in mail.outbox if message.to == [address]]


def _hours(guide: Member, day: date, seats: int = 4) -> TourHours:
    return TourHoursFactory(guide=guide, weekday=day.weekday(), seats=seats)


@pytest.fixture
def first(guide: Member) -> Member:
    """Gina, who confirms first with no notice, and gives tours Tuesday, Wednesday and Saturday."""
    TourGuideSettings.objects.create(
        guide=guide, confirm_mode=TourGuideSettings.ConfirmMode.FIRST, min_notice_minutes=0
    )
    for day in (TUESDAY, WEDNESDAY, SATURDAY):
        _hours(guide, day)
    return _with_account(guide)


def _with_account(member: Member) -> Member:
    signed_in(member)
    member.refresh_from_db()
    return member


@pytest.fixture
def alex(db: Any) -> Member:
    return _with_account(make_guide(full_legal_name="Alex Other"))


@pytest.fixture
def cora(db: Any) -> Member:
    return _with_account(make_guide(full_legal_name="Cora Third"))


def _request(first: Member, starts_at: Any = FOUR, now: Any = NOW, party: int = 2) -> TourBooking:
    booking = book_tour(guide=first, starts_at=starts_at, visitor=_visitor(party), now=now)
    assert booking.is_request and booking.guide == first
    return booking


def _hand_off(booking: TourBooking, capture: Any) -> TourBooking | None:
    with capture(execute=True):
        return lapse_request(booking.pk, now=booking.confirm_by)


def describe_the_hand_off_moment():
    def it_is_48_hours_after_a_request_made_5_days_ahead(first: Member):
        booking = _request(first, starts_at=local(SATURDAY, 16))
        assert booking.requested_at == NOW
        assert booking.confirm_by == NOW.astimezone(UTC) + timedelta(hours=48)

    def it_is_24_hours_before_the_tour_for_a_request_made_2_days_ahead(first: Member):
        booking = _request(first, starts_at=FOUR)
        assert booking.confirm_by == FOUR.astimezone(UTC) - timedelta(hours=24)

    def it_is_at_once_for_a_request_made_6_hours_ahead():
        """The website never makes one (Felix, below); a row made another way is handled at once."""
        made = local(TUESDAY, 10)
        booking = TourBookingFactory.build(starts_at=FOUR, status=TourBooking.Status.PENDING, requested_at=made)
        assert booking.confirm_by == made.astimezone(UTC)

    def it_stays_24_hours_before_the_tour_for_a_request_with_no_stamp():
        booking = TourBookingFactory.build(starts_at=FOUR, status=TourBooking.Status.PENDING)
        assert booking.requested_at is None
        assert booking.confirm_by == FOUR.astimezone(UTC) - timedelta(hours=24)

    def it_drops_from_the_guides_home_list_once_48_hours_pass(first: Member):
        booking = _request(first, starts_at=local(SATURDAY, 16))
        before = NOW + timedelta(hours=47)
        assert list(TourBooking.objects.awaiting_guide(first, before)) == [booking]
        assert list(TourBooking.objects.awaiting_guide(first, NOW + timedelta(hours=48))) == []


def describe_answering_around_the_moment():
    def it_confirms_until_the_moment(first: Member):
        booking = _request(first, starts_at=local(SATURDAY, 16))
        confirmed = confirm_tour_request(booking, actor=first.user, now=booking.confirm_by - timedelta(minutes=1))
        assert confirmed.status == TourBooking.Status.BOOKED

    def it_declines_until_the_moment(first: Member):
        booking = _request(first, starts_at=local(SATURDAY, 16))
        declined = decline_tour_request(booking, actor=first.user, now=booking.confirm_by - timedelta(minutes=1))
        assert declined.status == TourBooking.Status.CANCELLED

    def it_refuses_both_from_the_moment_with_a_readable_message(first: Member):
        booking = _request(first, starts_at=local(SATURDAY, 16))
        for answer in (confirm_tour_request, decline_tour_request):
            with pytest.raises(TourLockedError) as late:
                answer(booking, actor=first.user, now=booking.confirm_by)
            assert late.value.reason == "lapsed"
        assert STAFF_LOCKED_MESSAGES["lapsed"] == (
            "The confirm by time has passed, so this request went to another guide or was cancelled."
        )


def describe_handing_off_to_a_free_guide():
    def it_books_the_same_row_with_the_free_guide_and_tells_everyone(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        booking = _request(first)
        token = booking.self_serve_token
        handed = _hand_off(booking, django_capture_on_commit_callbacks)
        assert handed is not None and handed.pk == booking.pk
        handed.refresh_from_db()
        assert (handed.status, handed.guide, handed.self_serve_token) == (TourBooking.Status.BOOKED, alex, token)
        assert handed.sequence == 1
        assert list(TourBooking.objects.upcoming(NOW).filter(guide=alex)) == [handed]
        # The visitor already held it as booked (#1510): they hear who their guide is now.
        (visitor,) = _to(SAM)
        assert visitor.subject == "Your Past Lives tour guide is now Alex"
        assert "Your guide is now Alex." in visitor.body and "with Alex as your guide" in visitor.body
        assert "We attached an updated calendar invite." in visitor.body
        (invite,) = visitor.attachments
        assert invite.get_param("method") == "REQUEST" and "SEQUENCE:1" in invite.get_content()
        (new_guide,) = _to(alex.user.email)
        assert new_guide.subject.startswith("New tour booked:")
        (old_guide,) = _to(first.user.email)
        assert old_guide.subject.startswith("Tour request handed off:")
        assert "so it went to Alex, who was free then" in old_guide.body
        bell = Notification.objects.get(user=first.user, title="Tour request handed off")
        assert "went to Alex" in bell.body

    def it_shows_the_visitor_the_booked_tour_with_the_new_guide(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        booking = _request(first)
        _hand_off(booking, django_capture_on_commit_callbacks)
        page = Client(HTTP_HOST=HOST).get(reverse("tours_public:manage", args=[booking.self_serve_token]))
        html = page.content.decode()
        assert 'data-tour-status="booked"' in html and "Alex" in html
        assert "data-tour-requested" not in html

    def it_logs_one_handed_off_line(first: Member, alex: Member, django_capture_on_commit_callbacks: Any):
        _hours(alex, TUESDAY)
        booking = _request(first)
        _hand_off(booking, django_capture_on_commit_callbacks)
        (row,) = SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_HANDED_OFF)
        assert row.target_id == booking.pk and row.actor_id is None and row.payload == {"automatic": True}
        assert not SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_LAPSED).exists()

    def it_gives_it_to_a_guide_whose_priority_hours_hold_it(
        first: Member, alex: Member, cora: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = _request(first)
        _hours(alex, TUESDAY)
        _hours(cora, TUESDAY)
        TourBookingFactory(guide=cora, starts_at=local(WEDNESDAY, 10))  # Cora has more tours, but priority wins.
        TourPriorityHours.objects.create(guide=cora, weekday=TUESDAY.weekday(), start_time=time(16), end_time=time(18))
        handed = _hand_off(booking, django_capture_on_commit_callbacks)
        assert handed is not None and handed.guide == cora

    def it_gives_it_to_the_guide_with_fewer_upcoming_tours(
        first: Member, alex: Member, cora: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)  # posted first, so Alex would win a tie
        _hours(cora, TUESDAY)
        TourBookingFactory(guide=alex, starts_at=local(WEDNESDAY, 10))
        handed = _hand_off(_request(first), django_capture_on_commit_callbacks)
        assert handed is not None and handed.guide == cora

    def it_passes_over_a_guide_whose_tour_is_too_small_for_the_party(
        first: Member, alex: Member, cora: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY, seats=1)  # posted first, so picked first
        _hours(cora, TUESDAY)
        handed = _hand_off(_request(first, party=3), django_capture_on_commit_callbacks)
        assert handed is not None and handed.guide == cora


def describe_when_no_other_guide_is_free():
    @pytest.fixture(
        params=["no_other_guide", "day_off", "no_hours_then", "another_tour_then", "tour_too_small"],
    )
    def nobody_free(request: Any, first: Member, alex: Member) -> TourBooking:
        """Sam's request on Gina's Tuesday 4:00 PM tour, then whatever keeps Alex from taking it."""
        booking = _request(first)
        if request.param == "day_off":
            _hours(alex, TUESDAY)
            TourDayOffFactory(guide=alex, starts_on=TUESDAY)
        elif request.param == "no_hours_then":
            _hours(alex, WEDNESDAY)
        elif request.param == "another_tour_then":
            _hours(alex, TUESDAY)
            TourBookingFactory(guide=alex, starts_at=FOUR)
        elif request.param == "tour_too_small":
            _hours(alex, TUESDAY, seats=1)
        return booking

    def it_cancels_the_request_and_tells_the_visitor_and_guide(
        first: Member, nobody_free: TourBooking, django_capture_on_commit_callbacks: Any
    ):
        booking = nobody_free
        lapsed = _hand_off(booking, django_capture_on_commit_callbacks)
        assert lapsed is not None
        assert (lapsed.status, lapsed.guide, lapsed.cancelled_by) == (TourBooking.Status.CANCELLED, first, None)
        (visitor,) = _to(SAM)
        assert visitor.subject.endswith("is cancelled") and "request" not in visitor.subject.lower()
        assert "that time is no longer available" in visitor.body and "request" not in visitor.body.lower()
        assert "Please book another time." in visitor.body and "Book another time: https://" in visitor.body
        (cancel,) = visitor.attachments
        assert cancel.get_param("method") == "CANCEL" and f"SEQUENCE:{lapsed.sequence}" in cancel.get_content()
        assert lapsed.sequence == booking.sequence + 1
        assert "Who: 2 people\n" in visitor.body and "as your guide" not in visitor.body
        (html, _type) = visitor.alternatives[0]
        assert "2 people</span>" in html and "as your guide" not in html
        (guide_email,) = _to(first.user.email)
        assert guide_email.subject.startswith("Tour request lapsed:")
        assert "no other guide was free then" in guide_email.body
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_LAPSED, target_id=booking.pk).count() == 1

    def it_never_picks_a_guide_with_a_booked_tour_at_that_time(first: Member, alex: Member):
        booking = _request(first)
        _hours(alex, TUESDAY)
        TourBookingFactory(guide=alex, starts_at=FOUR)
        with transaction.atomic():
            assert hand_off_tour(booking, now=booking.confirm_by) is None


def describe_running_it_again():
    def it_does_nothing_the_second_time(first: Member, alex: Member, django_capture_on_commit_callbacks: Any):
        _hours(alex, TUESDAY)
        booking = _request(first)
        _hand_off(booking, django_capture_on_commit_callbacks)
        sent = len(mail.outbox)
        assert _hand_off(booking, django_capture_on_commit_callbacks) is None
        assert len(mail.outbox) == sent
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_HANDED_OFF).count() == 1

    def it_leaves_a_confirmed_declined_or_cancelled_request_alone(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        answers = [
            lambda booking: confirm_tour_request(booking, actor=first.user, now=NOW),
            lambda booking: decline_tour_request(booking, actor=first.user, now=NOW),
            lambda booking: cancel_tour_by_visitor(booking, now=NOW),
        ]
        # One tour each: after the confirm, a later visitor on that tour is booked at once (#1592).
        starts = [FOUR, local(WEDNESDAY, 16), local(SATURDAY, 16)]
        for index, answer in enumerate(answers):
            visitor = _visitor(1, f"v{index}@example.com")
            booking = book_tour(guide=first, starts_at=starts[index], visitor=visitor, now=NOW)
            assert booking.is_request
            answer(booking)
            booking.refresh_from_db()
            # A decline with Alex free hands it to him (#1510); either way the lapse leaves it be.
            answered = (booking.status, booking.guide)
            mail.outbox.clear()
            assert _hand_off(booking, django_capture_on_commit_callbacks) is None
            booking.refresh_from_db()
            assert (booking.status, booking.guide) == answered and mail.outbox == []
        # The lapse records nothing. The decline did: Alex gives no Wednesday tour, so nothing is handed off
        # and the declined party is cancelled (#1510, Felix).
        assert list(TourLapse.objects.values_list("visitor_email", flat=True)) == ["v1@example.com"]

    def it_does_nothing_before_the_moment(first: Member, alex: Member):
        _hours(alex, TUESDAY)
        booking = _request(first)
        assert lapse_request(booking.pk, now=booking.confirm_by - timedelta(minutes=1)) is None


def describe_the_30_day_skip():
    @pytest.fixture
    def lapsed(first: Member, alex: Member, django_capture_on_commit_callbacks: Any) -> TourBooking:
        """Sam's request on Tuesday went to Alex; Gina let it lapse at its moment, Monday 4:00 PM."""
        _hours(alex, TUESDAY)
        booking = _request(first)
        _hand_off(booking, django_capture_on_commit_callbacks)
        return booking

    def it_records_who_let_it_lapse(lapsed: TourBooking, first: Member):
        (row,) = TourLapse.objects.all()
        assert (row.visitor_email, row.guide, row.lapsed_at) == (SAM, first, lapsed.confirm_by)
        assert str(row).startswith(f"{SAM} skips")

    def it_refuses_a_time_only_that_guide_gives(lapsed: TourBooking, first: Member):
        with pytest.raises(TourUnavailableError):
            book_tour(guide=first, starts_at=local(SATURDAY, 16), visitor=_visitor(email=" SAM@Example.com "), now=NOW)

    def it_refuses_it_at_the_kiosk_too(lapsed: TourBooking, first: Member):
        with pytest.raises(TourUnavailableError):
            book_tour(
                guide=first,
                starts_at=local(SATURDAY, 16),
                visitor=_visitor(),
                source=TourBooking.Source.KIOSK,
                now=NOW,
            )

    def it_gives_a_shared_time_to_the_other_guide(lapsed: TourBooking, first: Member, cora: Member):
        _hours(cora, SATURDAY)  # posted after Gina's, so Gina would win a tie
        sam = book_tour(guide=first, starts_at=local(SATURDAY, 17), visitor=_visitor(), now=NOW)
        assert sam.guide == cora

    def it_never_moves_a_visitors_tour_onto_that_guide(lapsed: TourBooking, first: Member):
        with pytest.raises(TourUnavailableError):
            reschedule_tour(lapsed, guide=first, starts_at=local(SATURDAY, 16), now=NOW)

    def it_changes_nothing_for_another_email(lapsed: TourBooking, first: Member):
        other = book_tour(
            guide=first, starts_at=local(SATURDAY, 16), visitor=_visitor(email="pat@example.com"), now=NOW
        )
        assert other.guide == first

    def it_ends_after_30_days(first: Member):
        TourLapse.objects.create(visitor_email=SAM, guide=first, lapsed_at=NOW - timedelta(days=30, minutes=1))
        assert TourLapse.objects.guides_to_skip(SAM, NOW) == frozenset()
        assert book_tour(guide=first, starts_at=local(SATURDAY, 16), visitor=_visitor(), now=NOW).guide == first

    def it_still_skips_inside_30_days(first: Member):
        TourLapse.objects.create(visitor_email=SAM, guide=first, lapsed_at=NOW - timedelta(days=29))
        assert TourLapse.objects.guides_to_skip(SAM, NOW) == frozenset({first.pk})

    def it_skips_nothing_for_a_blank_email(first: Member):
        TourLapse.objects.create(visitor_email="", guide=first, lapsed_at=NOW)
        assert TourLapse.objects.guides_to_skip("  ", NOW) == frozenset()

    def it_moves_the_record_on_for_a_second_lapse(lapsed: TourBooking, first: Member):
        later = lapsed.confirm_by + timedelta(days=3)
        TourLapse.record(lapsed, later)
        (row,) = TourLapse.objects.all()
        assert row.lapsed_at == later

    def it_records_nothing_for_a_request_with_no_guide():
        TourLapse.record(TourBookingFactory.build(guide=None), NOW)
        assert not TourLapse.objects.exists()


def describe_a_confirm_racing_the_hand_off():
    @pytest.mark.postgres_only
    @pytest.mark.django_db(transaction=True)
    def it_lets_exactly_one_win():
        gina = make_guide(full_legal_name="Gina Guide")
        TourGuideSettings.objects.create(
            guide=gina, confirm_mode=TourGuideSettings.ConfirmMode.FIRST, min_notice_minutes=0
        )
        _hours(gina, TUESDAY)
        alex = make_guide(full_legal_name="Alex Other")
        _hours(alex, TUESDAY)
        _with_account(gina)
        booking = _request(gina)
        real_hand_off_tour = booking_service.hand_off_tour
        start = threading.Barrier(2)
        outcomes: list[str] = []

        def slow_hand_off_tour(*args: Any, **kwargs: Any) -> Any:
            tour = real_hand_off_tour(*args, **kwargs)
            clock.sleep(0.3)
            return tour

        def hand_off() -> None:
            try:
                start.wait()
                outcomes.append("handed off" if lapse_request(booking.pk, now=booking.confirm_by) else "left alone")
            finally:
                connection.close()

        def confirm() -> None:
            try:
                start.wait()
                clock.sleep(0.1)
                confirm_tour_request(booking, actor=gina.user, now=booking.confirm_by - timedelta(minutes=1))
                outcomes.append("confirmed")
            except TourLockedError as refused:
                outcomes.append(refused.reason)
            finally:
                connection.close()

        with patch.object(booking_service, "hand_off_tour", slow_hand_off_tour):
            threads = [threading.Thread(target=hand_off), threading.Thread(target=confirm)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        booking.refresh_from_db()
        assert sorted(outcomes) in (["handed off", "lapsed"], ["confirmed", "left alone"])
        assert booking.status == TourBooking.Status.BOOKED
        assert booking.guide_id == (alex.pk if "handed off" in outcomes else gina.pk)
        assert SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_HANDED_OFF).count() == outcomes.count(
            "handed off"
        )


def describe_a_confirm_first_tour_under_48_hours_away():
    """#1592 (after Felix, 2026-12-02): the website never offers a Confirm First guide's time nobody confirmed
    that would leave the guide under 24 hours to answer before its confirm by time."""

    LATE = local(TUESDAY, 10)

    def it_is_not_offered_on_the_website(first: Member):
        assert open_tours(TUESDAY, TUESDAY, now=LATE) == []
        with pytest.raises(TourUnavailableError):
            book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=LATE)

    def it_is_offered_until_it_is_under_48_hours_away(first: Member):
        at_48 = FOUR - timedelta(hours=48)
        assert FOUR in [tour.starts_at for tour in open_tours(TUESDAY, TUESDAY, now=at_48)]
        just_after = at_48 + timedelta(minutes=1)
        assert FOUR not in [tour.starts_at for tour in open_tours(TUESDAY, TUESDAY, now=just_after)]

    def it_goes_to_an_automatic_guide_who_gives_that_time(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)  # posted after Gina's, so Gina would win a tie
        TourGuideSettings.objects.create(guide=alex, min_notice_minutes=0)  # automatic, no notice
        with django_capture_on_commit_callbacks(execute=True):
            booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=LATE)
        assert (booking.status, booking.guide, booking.requested_at) == (TourBooking.Status.BOOKED, alex, None)
        assert _to(first.user.email) == []
        assert _to(alex.user.email)[0].subject.startswith("New tour booked:")

    def it_is_never_a_visitors_move_target(first: Member, alex: Member):
        _hours(alex, WEDNESDAY)
        mine = TourBookingFactory(guide=alex, starts_at=local(WEDNESDAY, 16), visitor_email=SAM)
        with pytest.raises(TourUnavailableError):
            reschedule_tour(mine, guide=first, starts_at=FOUR, now=LATE)

    def it_books_at_once_at_the_kiosk(first: Member):
        walk_in = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), source=TourBooking.Source.KIOSK, now=LATE)
        assert (walk_in.status, walk_in.guide) == (TourBooking.Status.BOOKED, first)

    def it_stays_open_to_staff(first: Member):
        assert FOUR in [tour.starts_at for tour in open_tours(TUESDAY, TUESDAY, now=LATE, staff=True)]

    def describe_a_request_with_no_time_to_answer_that_got_made_anyway():
        """Defensive: should one ever exist, it is handled at once and no guide is held to it."""

        @pytest.fixture
        def late_request(first: Member) -> TourBooking:
            return TourBookingFactory(
                guide=first,
                starts_at=FOUR,
                status=TourBooking.Status.PENDING,
                requested_at=LATE,
                visitor_name="Sam Rivera",
                visitor_email=SAM,
            )

        def it_cancels_with_nobody_else_free_and_records_no_lapse(
            late_request: TourBooking, django_capture_on_commit_callbacks: Any
        ):
            lapsed = _hand_off(late_request, django_capture_on_commit_callbacks)
            assert lapsed is not None and lapsed.status == TourBooking.Status.CANCELLED
            assert not TourLapse.objects.exists()

        def it_hands_off_to_a_free_guide_and_records_no_lapse(
            late_request: TourBooking, alex: Member, django_capture_on_commit_callbacks: Any
        ):
            _hours(alex, TUESDAY)
            handed = _hand_off(late_request, django_capture_on_commit_callbacks)
            assert handed is not None and (handed.status, handed.guide) == (TourBooking.Status.BOOKED, alex)
            assert not TourLapse.objects.exists()


def describe_the_hand_off_and_the_visitors_skips():
    def it_never_places_the_visitor_with_a_guide_they_skip(
        first: Member, alex: Member, cora: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = _request(first)
        _hours(alex, TUESDAY)  # posted first, so Alex would win a tie
        _hours(cora, TUESDAY)
        TourLapse.objects.create(visitor_email=SAM, guide=alex, lapsed_at=NOW)
        handed = _hand_off(booking, django_capture_on_commit_callbacks)
        assert handed is not None and handed.guide == cora


def describe_a_late_answer():
    def it_tells_the_guide_the_request_went_to_another_guide(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        booking = _request(first)
        _hand_off(booking, django_capture_on_commit_callbacks)
        with pytest.raises(TourLockedError) as late:
            confirm_tour_request(booking, actor=first.user, now=booking.confirm_by - timedelta(minutes=1))
        assert late.value.reason == "lapsed"

    def it_still_says_answered_for_a_request_already_confirmed(first: Member):
        booking = _request(first)
        confirm_tour_request(booking, actor=first.user, now=NOW)
        with pytest.raises(TourLockedError) as again:
            confirm_tour_request(booking, actor=first.user, now=NOW)
        assert again.value.reason == "answered"


def describe_pruning():
    def it_deletes_rows_past_30_days_when_a_lapse_is_recorded(first: Member, alex: Member):
        TourLapse.objects.create(visitor_email="old@example.com", guide=alex, lapsed_at=NOW - timedelta(days=30))
        TourLapse.objects.create(visitor_email="recent@example.com", guide=alex, lapsed_at=NOW - timedelta(days=29))
        TourLapse.record(TourBookingFactory(guide=first, visitor_email=SAM), NOW)
        assert sorted(TourLapse.objects.values_list("visitor_email", flat=True)) == ["recent@example.com", SAM]


def describe_the_visitor_pages():
    """The reschedule page and a refused booking re-render leave out the guides the email skips (#1422 review)."""

    @pytest.fixture(autouse=True)
    def _fresh_rate_limits() -> None:
        cache.clear()

    def _day() -> date:
        return timezone.localdate() + timedelta(days=4)

    def _key(guide: Member, hour: int) -> str:
        return f'data-tour-time="{guide.pk}-{local(_day(), hour).astimezone(UTC):%Y%m%dT%H%MZ}"'

    @pytest.fixture
    def gina(guide: Member) -> Member:
        _hours(guide, _day())
        return guide

    @pytest.fixture
    def other(gina: Member) -> Member:
        other = make_guide(full_legal_name="Alex Other")
        _hours(other, _day())  # posted after Gina's, so a tie is Gina's
        TourLapse.objects.create(visitor_email=SAM, guide=gina, lapsed_at=timezone.now())
        return other

    def it_offers_a_refused_booking_the_other_guides_times(gina: Member, other: Member):
        date_query = f"?date={_day():%Y-%m-%d}"
        page = Client(HTTP_HOST=HOST).get(f"/{date_query}").content.decode()
        assert _key(gina, 16) in page
        posted = {
            "tour": f"{gina.pk}-{local(_day(), 16).astimezone(UTC):%Y%m%dT%H%MZ}",
            "name": "Sam Rivera",
            "email": SAM,
            "phone": "503 555 0142",
            "party_size": "5",
        }
        refused = Client(HTTP_HOST=HOST).post(f"/{date_query}", posted).content.decode()
        assert _key(other, 16) in refused and _key(gina, 16) not in refused

    def it_offers_the_reschedule_page_the_other_guides_times(gina: Member, other: Member):
        mine = TourBookingFactory(guide=other, starts_at=local(_day(), 16), visitor_email=SAM)
        theirs = TourBookingFactory(guide=other, starts_at=local(_day(), 16), visitor_email="pat@example.com")
        path = f"?date={_day():%Y-%m-%d}"
        page = Client(HTTP_HOST=HOST).get(reverse("tours_public:reschedule", args=[mine.self_serve_token]) + path)
        html = page.content.decode()
        assert _key(other, 17) in html and _key(gina, 17) not in html
        control = Client(HTTP_HOST=HOST).get(reverse("tours_public:reschedule", args=[theirs.self_serve_token]) + path)
        assert _key(gina, 17) in control.content.decode()


def describe_a_visitors_move_onto_a_confirm_first_guide():
    """#1414 made such a move a request; its clock starts at the move (#1409)."""

    @pytest.fixture
    def mine(first: Member, alex: Member) -> TourBooking:
        _hours(alex, WEDNESDAY)
        return TourBookingFactory(guide=alex, starts_at=local(WEDNESDAY, 16), visitor_email=SAM, visitor_name="Sam R")

    def _queued(booking: TourBooking) -> list[Any]:
        return [
            result
            for result in lapse_tour_request.get_backend().results
            if result.task.func is lapse_tour_request.func and result.args == [booking.pk]
        ]

    def it_gives_the_guide_48_hours_from_the_move(
        mine: TourBooking, first: Member, settings: Any, django_capture_on_commit_callbacks: Any
    ):
        settings.TASKS = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}
        lapse_tour_request.get_backend().clear()
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(mine, guide=first, starts_at=local(SATURDAY, 16), now=NOW)
        moved.refresh_from_db()
        assert (moved.status, moved.guide, moved.requested_at) == (TourBooking.Status.PENDING, first, NOW)
        assert moved.confirm_by == NOW.astimezone(UTC) + timedelta(hours=48)
        (queued,) = _queued(moved)
        assert queued.task.run_after == moved.confirm_by

    def it_stops_24_hours_before_a_tour_sooner_than_that(
        mine: TourBooking, first: Member, settings: Any, django_capture_on_commit_callbacks: Any
    ):
        settings.TASKS = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}
        lapse_tour_request.get_backend().clear()
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(mine, guide=first, starts_at=local(TUESDAY, 17), now=NOW)
        moved.refresh_from_db()
        assert moved.requested_at == NOW
        assert moved.confirm_by == local(TUESDAY, 17).astimezone(UTC) - timedelta(hours=24)
        (queued,) = _queued(moved)
        assert queued.task.run_after == moved.confirm_by


def describe_a_decline():
    """#1510: to the visitor a Confirm First booking was booked, so a decline first looks for another guide."""

    def _decline(booking: TourBooking, guide: Member, capture: Any, message: str = "Away.") -> TourBooking:
        with capture(execute=True):
            return decline_tour_request(booking, actor=guide.user, message=message, now=NOW)

    def it_hands_it_to_a_free_automatic_guide_and_tells_only_them(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)  # no settings row: Confirm Automatically, the house notice of 24 hours
        booking = _request(first)
        heard: list[tuple[str, Any]] = []

        def receiver(sender: Any, *, change: str, **kwargs: Any) -> None:
            heard.append((change, kwargs["previous_guide"]))

        signals.tour_booking_changed.connect(receiver, weak=False)
        try:
            handed = _decline(booking, first, django_capture_on_commit_callbacks)
        finally:
            signals.tour_booking_changed.disconnect(receiver)
        handed.refresh_from_db()
        assert (handed.pk, handed.status, handed.guide) == (booking.pk, TourBooking.Status.BOOKED, alex)
        assert handed.sequence == booking.sequence + 1 and handed.cancelled_by is None
        assert _to(SAM) == [] and _to(first.user.email) == []
        (new_guide,) = _to(alex.user.email)
        assert new_guide.subject.startswith("New tour booked:")
        assert Notification.objects.get(user=alex.user).title == "New tour booked"
        assert not Notification.objects.filter(user=first.user).exists()
        # The Google sync hears it moved from Gina to Alex.
        assert heard == [(signals.HANDED_OFF, first)]
        # No skip after a hand off: Gina may give Sam a tour again.
        assert not TourLapse.objects.exists()
        (row,) = SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_HANDED_OFF)
        assert (row.actor_id, row.payload) == (first.user.pk, {})
        assert not SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_DECLINED).exists()

    def it_says_where_it_went_on_the_tours_page(first: Member, alex: Member):
        _hours(alex, TUESDAY)
        booking = _request(first)
        with patch("django.utils.timezone.now", return_value=NOW):
            response = signed_in(first).post(
                reverse("tours:booking_decline", args=[booking.pk]), {"message": ""}, HTTP_HX_REQUEST="true"
            )
        flashes = [str(message) for message in get_messages(response.wsgi_request)]
        assert flashes[0].endswith("went to Alex.")

    def it_still_reads_answered_after_the_hand_off_though_an_earlier_decline_skips_the_guide(
        first: Member, alex: Member
    ):
        _hours(alex, TUESDAY)
        saturday = _request(first, starts_at=local(SATURDAY, 16))
        decline_tour_request(saturday, actor=first.user, now=NOW)  # nobody else gives Saturday: Gina is skipped
        assert TourLapse.objects.guides_to_skip(SAM, NOW) == frozenset({first.pk})
        tuesday = TourBookingFactory(
            guide=first,
            starts_at=FOUR,
            status=TourBooking.Status.PENDING,
            requested_at=NOW,
            visitor_name="Sam Rivera",
            visitor_email=SAM,
        )
        assert decline_tour_request(tuesday, actor=first.user, now=NOW).guide == alex
        with pytest.raises(TourLockedError) as again:
            confirm_tour_request(tuesday, actor=first.user, now=NOW)
        assert again.value.reason == "answered"

    @pytest.fixture(
        params=["no_other_guide", "confirm_first", "another_tour_then", "skipped", "own_notice", "house_notice"],
    )
    def nobody_fits(request: Any, first: Member, alex: Member) -> TourBooking:
        """Sam's booking with Gina on Tuesday at 4:00 PM, 55 hours from NOW, then what keeps Alex from it."""
        booking = _request(first)
        if request.param != "no_other_guide":
            _hours(alex, TUESDAY)
        if request.param == "confirm_first":
            TourGuideSettings.objects.create(
                guide=alex, confirm_mode=TourGuideSettings.ConfirmMode.FIRST, min_notice_minutes=0
            )
        elif request.param == "another_tour_then":
            TourBookingFactory(guide=alex, starts_at=FOUR)
        elif request.param == "skipped":
            TourLapse.objects.create(visitor_email=SAM, guide=alex, lapsed_at=NOW - timedelta(days=1))
        elif request.param == "own_notice":
            TourGuideSettings.objects.create(guide=alex, min_notice_minutes=56 * 60)
        elif request.param == "house_notice":
            house = FacilityTourSettings.load()
            house.min_notice_hours = 56
            house.save()
        return booking

    def it_cancels_when_no_guide_fits_and_skips_the_declining_guide(
        first: Member, nobody_fits: TourBooking, django_capture_on_commit_callbacks: Any
    ):
        booking = nobody_fits
        declined = _decline(booking, first, django_capture_on_commit_callbacks, message="Sorry, I am away.")
        assert (declined.status, declined.guide, declined.cancelled_by) == (
            TourBooking.Status.CANCELLED,
            first,
            first.user,
        )
        (visitor,) = _to(SAM)
        assert visitor.subject.endswith("is cancelled")
        assert "your tour guide had to cancel" in visitor.body and "Please book another time." in visitor.body
        assert "Sorry, I am away." in visitor.body and "Gina" not in visitor.body
        (cancel,) = visitor.attachments
        assert cancel.get_param("method") == "CANCEL" and f"SEQUENCE:{declined.sequence}" in cancel.get_content()
        row = TourLapse.objects.get(guide=first)
        assert (row.visitor_email, row.lapsed_at) == (SAM, NOW)
        with pytest.raises(TourUnavailableError):
            book_tour(guide=first, starts_at=local(SATURDAY, 16), visitor=_visitor(), now=NOW)

    def it_fits_a_guide_whose_own_notice_is_shorter_than_the_house_default(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        house = FacilityTourSettings.load()
        house.min_notice_hours = 60
        house.save()
        _hours(alex, TUESDAY)
        TourGuideSettings.objects.create(guide=alex, min_notice_minutes=50 * 60)
        handed = _decline(_request(first), first, django_capture_on_commit_callbacks)
        assert (handed.status, handed.guide) == (TourBooking.Status.BOOKED, alex)

    def it_picks_the_next_guide_when_the_first_pick_confirms_first(
        first: Member, alex: Member, cora: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)  # posted first, so Alex would win a tie
        _hours(cora, TUESDAY)
        TourGuideSettings.objects.create(guide=alex, confirm_mode=TourGuideSettings.ConfirmMode.FIRST)
        handed = _decline(_request(first), first, django_capture_on_commit_callbacks)
        assert handed.guide == cora


def describe_the_lapse_keeps_its_rule():
    """#1510 leaves the lapse as #1409 made it: any free guide, Confirm First or not, no notice."""

    def it_still_hands_off_to_a_confirm_first_guide_inside_their_notice(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        TourGuideSettings.objects.create(
            guide=alex, confirm_mode=TourGuideSettings.ConfirmMode.FIRST, min_notice_minutes=14 * 24 * 60
        )
        handed = _hand_off(_request(first), django_capture_on_commit_callbacks)
        assert handed is not None and (handed.status, handed.guide) == (TourBooking.Status.BOOKED, alex)


def describe_an_answer_the_visitors_move_overtook():
    """Review of #1510: the guide answers the request as they saw it; a visitor's move that lands first wins."""

    @pytest.fixture
    def cora_first(cora: Member) -> Member:
        """Cora confirms first with no notice and gives tours Thursday, a day Gina does not."""
        TourGuideSettings.objects.create(
            guide=cora, confirm_mode=TourGuideSettings.ConfirmMode.FIRST, min_notice_minutes=0
        )
        _hours(cora, date(2030, 1, 10))
        return cora

    def _moved_first(first: Member, guide: Member, starts_at: Any) -> tuple[TourBooking, TourBooking]:
        """Gina's view of Sam's request, read before Sam's move, and the row after it."""
        booking = _request(first)
        seen = TourBooking.objects.get(pk=booking.pk)
        moved = reschedule_tour(booking, guide=guide, starts_at=starts_at, now=NOW)
        assert moved.is_request
        return seen, moved

    @pytest.mark.parametrize("answer", ["confirm", "decline"])
    def it_refuses_a_stale_answer_after_a_move_to_another_guide(first: Member, cora_first: Member, answer: str):
        seen, moved = _moved_first(first, cora_first, local(date(2030, 1, 10), 16))
        assert moved.guide == cora_first
        act = confirm_tour_request if answer == "confirm" else decline_tour_request
        with pytest.raises(TourLockedError) as stale:
            act(seen, actor=first.user, now=NOW)
        assert stale.value.reason == "moved"
        assert STAFF_LOCKED_MESSAGES["moved"] == (
            "The visitor moved this tour to another time, so your answer was not applied."
        )
        moved.refresh_from_db()
        assert (moved.status, moved.guide) == (TourBooking.Status.PENDING, cora_first)
        assert not TourLapse.objects.exists()

    @pytest.mark.parametrize("answer", ["confirm", "decline"])
    def it_refuses_a_stale_answer_after_a_move_within_the_guides_own_times(first: Member, answer: str):
        seen, moved = _moved_first(first, first, local(SATURDAY, 16))
        assert (moved.guide, moved.starts_at) == (first, local(SATURDAY, 16))
        act = confirm_tour_request if answer == "confirm" else decline_tour_request
        with pytest.raises(TourLockedError) as stale:
            act(seen, actor=first.user, now=NOW)
        assert stale.value.reason == "moved"
        moved.refresh_from_db()
        assert moved.status == TourBooking.Status.PENDING
        # Answered against the row as it is now, it goes through.
        assert confirm_tour_request(moved, actor=first.user, now=NOW).status == TourBooking.Status.BOOKED

    def it_tells_the_guide_on_the_tours_page(first: Member, cora_first: Member):
        seen, _moved = _moved_first(first, cora_first, local(date(2030, 1, 10), 16))
        with (
            patch("tours.views._request_for_its_guide", return_value=seen),
            patch("django.utils.timezone.now", return_value=NOW),
        ):
            response = signed_in(first).post(
                reverse("tours:booking_decline", args=[seen.pk]), {"message": ""}, HTTP_HX_REQUEST="true"
            )
        assert [str(message) for message in get_messages(response.wsgi_request)] == [STAFF_LOCKED_MESSAGES["moved"]]


def describe_a_no_preference_request_and_the_visitors_reschedule():
    def it_still_waits_for_a_guide_before_it_moves(first: Member):
        shared = TourBookingFactory(
            guide=first,
            starts_at=local(SATURDAY, 16),
            status=TourBooking.Status.PENDING,
            request_group=uuid4(),
            visitor_email=SAM,
        )
        with pytest.raises(TourLockedError) as refused:
            reschedule_tour(shared, guide=first, starts_at=local(SATURDAY, 17), now=NOW)
        assert refused.value.reason == "request"
        shared.refresh_from_db()
        assert shared.starts_at == local(SATURDAY, 16)


def describe_declining_one_of_several_parties_on_a_tour():
    """Felix (#1510): a decline moves every party waiting on that guide's tour together, or none of them."""

    def _two_parties(first: Member) -> tuple[TourBooking, TourBooking]:
        sam = _request(first, party=2)
        pat = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(1, "pat@example.com"), now=NOW)
        assert pat.is_request and pat.guide == first
        mail.outbox.clear()
        return sam, pat

    def _decline(sam: TourBooking, first: Member, capture: Any) -> TourBooking:
        with capture(execute=True):
            return decline_tour_request(sam, actor=first.user, message="Away.", now=NOW)

    def it_moves_both_parties_to_one_free_guide_and_tells_only_them(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY, seats=3)  # room for both parties together, exactly
        sam, pat = _two_parties(first)
        _decline(sam, first, django_capture_on_commit_callbacks)
        for row, before in ((sam, sam.sequence), (pat, pat.sequence)):
            row.refresh_from_db()
            assert (row.status, row.guide, row.sequence) == (TourBooking.Status.BOOKED, alex, before + 1)
        assert _to(SAM) == [] and _to("pat@example.com") == [] and _to(first.user.email) == []
        to_alex = _to(alex.user.email)
        assert len(to_alex) == 2 and all(m.subject.startswith("New tour booked:") for m in to_alex)
        rows = SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_HANDED_OFF)
        assert sorted(rows.values_list("target_id", flat=True)) == sorted([sam.pk, pat.pk])
        assert set(rows.values_list("actor_id", flat=True)) == {first.user.pk}
        assert not TourLapse.objects.exists()

    def it_cancels_only_the_declined_party_when_both_do_not_fit(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY, seats=2)  # Sam's 2 alone would fit; Sam's and Pat's 3 do not
        sam, pat = _two_parties(first)
        declined = _decline(sam, first, django_capture_on_commit_callbacks)
        assert (declined.status, declined.guide) == (TourBooking.Status.CANCELLED, first)
        pat.refresh_from_db()
        assert (pat.status, pat.guide) == (TourBooking.Status.PENDING, first)
        (visitor,) = _to(SAM)
        assert "your tour guide had to cancel" in visitor.body
        assert _to("pat@example.com") == [] and _to(alex.user.email) == []
        assert list(TourLapse.objects.values_list("visitor_email", "guide_id")) == [(SAM, first.pk)]

    def it_moves_nobody_when_the_other_party_skips_the_free_guide(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        sam, pat = _two_parties(first)
        TourLapse.objects.create(visitor_email="pat@example.com", guide=alex, lapsed_at=NOW - timedelta(days=1))
        declined = _decline(sam, first, django_capture_on_commit_callbacks)
        assert declined.status == TourBooking.Status.CANCELLED
        pat.refresh_from_db()
        assert (pat.status, pat.guide) == (TourBooking.Status.PENDING, first)
        assert _to(alex.user.email) == []

    def it_leaves_a_party_past_its_confirm_by_to_its_lapse(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        sam, pat = _two_parties(first)
        TourBooking.objects.filter(pk=pat.pk).update(requested_at=NOW - timedelta(days=3))
        declined = _decline(sam, first, django_capture_on_commit_callbacks)
        assert (declined.status, declined.guide) == (TourBooking.Status.CANCELLED, first)
        pat.refresh_from_db()
        assert (pat.status, pat.guide) == (TourBooking.Status.PENDING, first)
        assert _to(alex.user.email) == []

    def it_hands_nothing_off_while_a_party_is_already_booked_on_that_tour(
        first: Member, alex: Member, django_capture_on_commit_callbacks: Any
    ):
        _hours(alex, TUESDAY)
        sam = _request(first)
        # Booked after Sam's request (at the front desk, say): a website visitor now would be booked at once (#1592).
        booked = TourBookingFactory(guide=first, starts_at=FOUR, party_size=1, visitor_email="lee@example.com")
        mail.outbox.clear()
        declined = _decline(sam, first, django_capture_on_commit_callbacks)
        assert (declined.status, declined.guide) == (TourBooking.Status.CANCELLED, first)
        booked.refresh_from_db()
        assert (booked.status, booked.guide) == (TourBooking.Status.BOOKED, first)
        assert "your tour guide had to cancel" in _to(SAM)[0].body and _to(alex.user.email) == []
