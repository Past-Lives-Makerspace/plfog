"""A Confirm First guide's tour that already has a confirmed party books at once, and a request always
leaves its guide a day to answer (#1592).

A party Booked or Attended on a guide's tour means the guide said they can make it: a new website
visitor on that tour is booked, never asked. A tour with no such party is offered on the website only
48 hours or more ahead, so the request it makes leaves the guide at least 24 hours before its confirm
by time. Confirming one request confirms every other request waiting on the same tour.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pytest
from django.core import mail

from core.models import SiteActivity
from membership.models import Member
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory, TourHoursFactory, local
from tours import signals
from tours.availability import open_tour_at, open_tours
from tours.booking import (
    TourUnavailableError,
    Visitor,
    book_tour,
    confirm_tour_request,
    lapse_request,
    reschedule_tour,
)
from tours.models import TourBooking, TourGuideSettings
from tours.tasks import lapse_tour_request

pytestmark = pytest.mark.django_db

# 2030-01-07 is a Monday. Gina's tours run Tuesday the 8th and Wednesday the 9th, 4:00 to 6:00 PM.
TUESDAY = date(2030, 1, 8)
WEDNESDAY = date(2030, 1, 9)
FOUR = local(TUESDAY, 16)
FIVE = local(TUESDAY, 17)
#: 31 hours before Tuesday 4:00 PM: under 48, over the 24 before the tour.
LATE = local(date(2030, 1, 7), 9)
#: 55 hours before Tuesday 4:00 PM.
EARLY = local(date(2030, 1, 6), 9)
SAM = "sam@example.com"


def _visitor(email: str = SAM, party: int = 1) -> Visitor:
    return Visitor(name="Sam Rivera", email=email, phone="", party_size=party)


def _to(address: str) -> list[Any]:
    return [message for message in mail.outbox if message.to == [address]]


def _with_account(member: Member) -> Member:
    signed_in(member)
    member.refresh_from_db()
    return member


@pytest.fixture
def first(guide: Member) -> Member:
    """Gina confirms first, with no notice of her own, and gives tours Tuesday and Wednesday."""
    TourGuideSettings.objects.create(
        guide=guide, confirm_mode=TourGuideSettings.ConfirmMode.FIRST, min_notice_minutes=0
    )
    for day in (TUESDAY, WEDNESDAY):
        TourHoursFactory(guide=guide, weekday=day.weekday(), seats=6)
    return _with_account(guide)


@pytest.fixture
def queued(settings: Any) -> list[Any]:
    """The lapse tasks queued, on the dummy backend (the immediate one cannot wait)."""
    settings.TASKS = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}
    backend = lapse_tour_request.get_backend()
    backend.clear()
    return backend.results


def _lapses(results: list[Any]) -> list[Any]:
    return [result for result in results if result.task.func is lapse_tour_request.func]


def _confirmed_party(guide: Member, starts_at: Any = FOUR, status: str = TourBooking.Status.BOOKED) -> TourBooking:
    return TourBookingFactory(guide=guide, starts_at=starts_at, party_size=3, status=status, visitor_email="lee@x.org")


def describe_a_website_booking_on_a_tour_with_a_confirmed_party():
    """AC1."""

    @pytest.mark.parametrize("status", [TourBooking.Status.BOOKED, TourBooking.Status.ATTENDED])
    def it_books_at_once_with_the_booked_emails_and_no_lapse(
        status: str, first: Member, queued: list[Any], django_capture_on_commit_callbacks: Any
    ):
        _confirmed_party(first, status=status)
        with django_capture_on_commit_callbacks(execute=True):
            booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=EARLY)
        assert (booking.status, booking.guide, booking.requested_at) == (TourBooking.Status.BOOKED, first, None)
        (visitor,) = _to(SAM)
        assert visitor.subject.startswith("Your Past Lives tour is booked:")
        (guide_email,) = _to(first.user.email)
        assert guide_email.subject.startswith("New tour booked:")
        assert _lapses(queued) == []
        kinds = SiteActivity.objects.filter(target_id=booking.pk).values_list("kind", flat=True)
        assert list(kinds) == [SiteActivity.Kind.TOUR_CONFIRMED]

    def it_still_asks_when_the_only_party_there_is_a_request(
        first: Member, queued: list[Any], django_capture_on_commit_callbacks: Any
    ):
        with django_capture_on_commit_callbacks(execute=True):
            book_tour(guide=first, starts_at=FOUR, visitor=_visitor("pat@example.com"), now=EARLY)
            booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=EARLY)
        assert booking.is_request and booking.requested_at == EARLY
        assert len(_lapses(queued)) == 2

    def it_never_counts_a_cancelled_party(first: Member):
        _confirmed_party(first, status=TourBooking.Status.CANCELLED)
        assert book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=EARLY).is_request


def describe_a_visitors_move_onto_a_tour_with_a_confirmed_party():
    """AC2."""

    @pytest.fixture
    def mine(first: Member) -> TourBooking:
        return TourBookingFactory(guide=first, starts_at=local(WEDNESDAY, 16), visitor_email=SAM, party_size=1)

    def it_books_the_move_at_once_with_no_lapse(
        mine: TourBooking, first: Member, queued: list[Any], django_capture_on_commit_callbacks: Any
    ):
        _confirmed_party(first)
        with django_capture_on_commit_callbacks(execute=True):
            moved = reschedule_tour(mine, guide=first, starts_at=FOUR, now=LATE)
        moved.refresh_from_db()
        assert (moved.status, moved.starts_at, moved.requested_at) == (TourBooking.Status.BOOKED, FOUR, None)
        assert _lapses(queued) == []
        assert _to(SAM)[0].subject.startswith("Your Past Lives tour moved to")

    def it_books_a_waiting_request_moved_there(mine: TourBooking, first: Member):
        TourBooking.objects.filter(pk=mine.pk).update(status=TourBooking.Status.PENDING, requested_at=EARLY)
        mine.refresh_from_db()
        _confirmed_party(first)
        moved = reschedule_tour(mine, guide=first, starts_at=FOUR, now=LATE)
        assert moved.status == TourBooking.Status.BOOKED

    def it_asks_anew_on_a_tour_with_no_confirmed_party(mine: TourBooking, first: Member):
        moved = reschedule_tour(mine, guide=first, starts_at=FOUR, now=EARLY)
        assert (moved.status, moved.requested_at) == (TourBooking.Status.PENDING, EARLY)


def describe_confirming_one_request_of_several_on_a_tour():
    """AC3."""

    def it_confirms_every_request_waiting_on_that_tour_each_as_its_own_confirm(
        first: Member, django_capture_on_commit_callbacks: Any
    ):
        sam = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=EARLY)
        pat = book_tour(guide=first, starts_at=FOUR, visitor=_visitor("pat@example.com"), now=EARLY)
        later = book_tour(guide=first, starts_at=FIVE, visitor=_visitor("kim@example.com"), now=EARLY)
        mail.outbox.clear()
        heard: list[tuple[int, str]] = []

        def receiver(sender: Any, *, booking: TourBooking, change: str, **kwargs: Any) -> None:
            heard.append((booking.pk, change))

        signals.tour_booking_changed.connect(receiver, weak=False)
        try:
            with django_capture_on_commit_callbacks(execute=True):
                confirm_tour_request(sam, actor=first.user, now=EARLY)
        finally:
            signals.tour_booking_changed.disconnect(receiver)
        for row in (sam, pat, later):
            row.refresh_from_db()
        assert (sam.status, pat.status) == (TourBooking.Status.BOOKED, TourBooking.Status.BOOKED)
        assert later.is_request  # another start is another tour
        # Each heard exactly what a confirm of it alone sends: the Google seam, and the visitor, who
        # already holds it booked (#1510), nothing new.
        assert sorted(heard) == sorted([(sam.pk, signals.CONFIRMED), (pat.pk, signals.CONFIRMED)])
        assert mail.outbox == []
        rows = SiteActivity.objects.filter(kind=SiteActivity.Kind.TOUR_CONFIRMED)
        assert sorted(rows.values_list("target_id", flat=True)) == sorted([sam.pk, pat.pk])
        assert set(rows.values_list("actor_id", flat=True)) == {first.user.pk}

    def it_confirms_one_past_its_own_confirm_by_so_its_lapse_finds_nothing(first: Member):
        sam = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=EARLY)
        pat = book_tour(guide=first, starts_at=FOUR, visitor=_visitor("pat@example.com"), now=EARLY)
        TourBooking.objects.filter(pk=pat.pk).update(requested_at=EARLY - timedelta(days=3))
        pat.refresh_from_db()
        confirm_tour_request(sam, actor=first.user, now=EARLY)
        pat.refresh_from_db()
        assert pat.status == TourBooking.Status.BOOKED
        assert lapse_request(pat.pk, now=pat.confirm_by) is None

    def it_leaves_another_guides_request_at_that_start_alone(first: Member):
        other = _with_account(make_guide(full_legal_name="Mel Other"))
        theirs = TourBookingFactory(
            guide=other, starts_at=FOUR, status=TourBooking.Status.PENDING, requested_at=EARLY, visitor_email=SAM
        )
        # Built directly: the website would never offer Gina's tour at a start Mel's request claims (#1312).
        mine = TourBookingFactory(
            guide=first, starts_at=FOUR, status=TourBooking.Status.PENDING, requested_at=EARLY, visitor_email="p@x.org"
        )
        confirm_tour_request(mine, actor=first.user, now=EARLY)
        mine.refresh_from_db()
        theirs.refresh_from_db()
        assert mine.status == TourBooking.Status.BOOKED and theirs.is_request


def describe_what_the_website_offers():
    """AC4."""

    def it_hides_a_confirm_first_tour_nobody_confirmed_under_48_hours_away(first: Member):
        assert open_tour_at(first, FOUR, now=LATE) is None
        with pytest.raises(TourUnavailableError):
            book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=LATE)

    def it_offers_it_from_exactly_48_hours_away(first: Member):
        assert open_tour_at(first, FOUR, now=FOUR - timedelta(hours=48)) is not None
        assert open_tour_at(first, FOUR, now=FOUR - timedelta(hours=48, seconds=-1)) is None

    def it_counts_a_request_there_as_no_confirmed_party(first: Member):
        TourBookingFactory(guide=first, starts_at=FOUR, status=TourBooking.Status.PENDING, requested_at=EARLY)
        assert open_tour_at(first, FOUR, now=LATE) is None

    def it_offers_a_tour_with_a_confirmed_party_under_its_guides_notice_only(first: Member):
        _confirmed_party(first)
        tour = open_tour_at(first, FOUR, now=LATE)
        assert tour is not None and tour.has_confirmed_party
        assert book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=LATE).status == TourBooking.Status.BOOKED
        TourGuideSettings.objects.filter(guide=first).update(min_notice_minutes=32 * 60)
        assert open_tour_at(first, FOUR, now=LATE) is None

    def it_refuses_a_visitors_move_onto_such_a_tour(first: Member):
        mine = TourBookingFactory(guide=first, starts_at=local(WEDNESDAY, 16), visitor_email=SAM, party_size=1)
        with pytest.raises(TourUnavailableError):
            reschedule_tour(mine, guide=first, starts_at=FOUR, now=LATE)

    def it_leaves_an_automatic_guide_and_staff_as_they_were(first: Member):
        automatic = make_guide(full_legal_name="Alex Auto")
        TourHoursFactory(guide=automatic, seats=4)
        TourGuideSettings.objects.create(guide=automatic, min_notice_minutes=0)
        assert [tour.guide for tour in open_tours(TUESDAY, TUESDAY, now=LATE)] == [automatic, automatic]
        staff = open_tours(TUESDAY, TUESDAY, now=LATE, staff=True)
        assert {tour.guide for tour in staff} == {first, automatic}


def describe_the_time_to_answer():
    """AC5."""

    @pytest.mark.parametrize("hours_ahead", [48, 49, 55, 71, 72, 73, 100])
    def it_leaves_at_least_24_hours_to_answer_any_request_the_website_makes(hours_ahead: int, first: Member):
        booking = book_tour(guide=first, starts_at=FOUR, visitor=_visitor(), now=FOUR - timedelta(hours=hours_ahead))
        assert booking.is_request and booking.requested_at is not None
        assert booking.confirm_by - booking.requested_at >= timedelta(hours=24)

    def it_leaves_24_hours_from_a_move_too(first: Member):
        mine = TourBookingFactory(guide=first, starts_at=local(WEDNESDAY, 17), visitor_email=SAM, party_size=1)
        moved = reschedule_tour(mine, guide=first, starts_at=FOUR, now=FOUR - timedelta(hours=48))
        assert moved.is_request and moved.requested_at is not None
        assert moved.confirm_by - moved.requested_at == timedelta(hours=24)
