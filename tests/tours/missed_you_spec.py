"""Sorry we missed you! (#1596): a visitor marked No show is emailed once, 24 hours after the tour."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core import mail

from core.models import TransactionalEmailLog
from membership.models import Member
from tests.tours.factories import TourBookingFactory
from tours.booking import mark_tour_outcome
from tours.models import MISSED_YOU_SINCE, TourBooking
from tours.notify import MISSED_YOU_TRIGGER, MissedYouNotSentError, send_missed_you, tours_url
from tours.tasks import send_missed_you_email

pytestmark = pytest.mark.django_db

PACIFIC = ZoneInfo("America/Los_Angeles")
#: A tour well after the cutoff, so the spec passes on every day it runs.
STARTS = datetime(2027, 3, 2, 16, tzinfo=PACIFIC)
ENDS = STARTS + timedelta(hours=1)
DUE = ENDS + timedelta(hours=24)
DUMMY = {"default": {"BACKEND": "django.tasks.backends.dummy.DummyBackend"}}


def _tour(guide: Member, **fields: Any) -> TourBooking:
    fields.setdefault("visitor_name", "Sam Rivera")
    fields.setdefault("visitor_email", "sam@example.com")
    return TourBookingFactory(guide=guide, starts_at=fields.pop("starts_at", STARTS), **fields)


def _queued() -> list[Any]:
    backend = send_missed_you_email.get_backend()
    return [result for result in backend.results if result.task.func is send_missed_you_email.func]


@pytest.fixture
def dummy(settings: Any) -> None:
    settings.TASKS = DUMMY
    send_missed_you_email.get_backend().clear()


def describe_marking_a_no_show():
    def it_queues_one_send_for_the_tours_end_plus_24_hours(
        guide: Member, dummy: None, django_capture_on_commit_callbacks: Any
    ):
        booking = _tour(guide)
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=ENDS + timedelta(hours=1))
        (queued,) = _queued()
        assert (queued.task.run_after, queued.args) == (DUE, [booking.pk])
        assert mail.outbox == []

    def it_queues_nothing_more_when_marked_no_show_again(
        guide: Member, dummy: None, django_capture_on_commit_callbacks: Any
    ):
        booking = _tour(guide)
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=ENDS)
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=ENDS + timedelta(hours=2))
        assert len(_queued()) == 1

    def it_queues_nothing_for_attended(guide: Member, dummy: None, django_capture_on_commit_callbacks: Any):
        booking = _tour(guide)
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.ATTENDED, now=ENDS)
        assert _queued() == []

    def it_queues_nothing_for_a_walk_in_with_no_email(
        guide: Member, dummy: None, django_capture_on_commit_callbacks: Any
    ):
        booking = _tour(guide, visitor_email="", source=TourBooking.Source.WALK_IN)
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=ENDS)
        assert _queued() == []

    def it_queues_nothing_for_a_tour_that_ended_before_it_shipped(
        guide: Member, dummy: None, django_capture_on_commit_callbacks: Any
    ):
        # The two No shows of Nov 22, 2026.
        booking = _tour(guide, starts_at=datetime(2026, 11, 22, 14, tzinfo=PACIFIC))
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=DUE)
        assert _queued() == []
        assert send_missed_you(booking.pk) is False
        assert mail.outbox == []

    def it_sends_at_once_when_marked_more_than_24_hours_after_the_tour(
        guide: Member, django_capture_on_commit_callbacks: Any
    ):
        booking = _tour(guide)
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=DUE + timedelta(minutes=1))
        (email,) = mail.outbox
        assert (email.subject, email.to) == ("Sorry we missed you!", ["sam@example.com"])
        booking.refresh_from_db()
        assert booking.missed_you_sent_at is not None
        log = TransactionalEmailLog.objects.get(trigger_kind=MISSED_YOU_TRIGGER)
        assert (log.trigger_kind, log.status, log.to_email) == (
            "tour.missed_you",
            TransactionalEmailLog.Status.SENT,
            "sam@example.com",
        )


def describe_the_send():
    @pytest.fixture
    def no_show(guide: Member) -> TourBooking:
        return _tour(guide, status=TourBooking.Status.NO_SHOW)

    def it_is_felixs_words_in_the_tour_layout_with_book_another_time(no_show: TourBooking):
        assert send_missed_you(no_show.pk, now=DUE) is True
        (email,) = mail.outbox
        body = email.body
        assert body.startswith("Hi Sam,\n\nSorry we missed you!\n\n")
        assert (
            "We were looking forward to showing you around Past Lives Makerspace on Tuesday, March 2 at 4:00 PM. "
            "If something came up, no worries. Tours are free and we would love to have you visit another time."
        ) in body
        assert f"Book Another Time: {tours_url('/')}" in body
        html = email.alternatives[0][0]
        assert "Sorry we missed you!" in html and ">Book Another Time</a>" in html
        assert f'href="{tours_url("/")}"' in html
        assert "You're getting this email because you booked a tour of Past Lives Makerspace." in html
        no_show.refresh_from_db()
        assert no_show.missed_you_sent_at == DUE

    def it_sends_once_however_often_the_task_runs(no_show: TourBooking):
        send_missed_you_email.call(no_show.pk)
        send_missed_you_email.call(no_show.pk)
        assert len(mail.outbox) == 1
        assert TransactionalEmailLog.objects.filter(trigger_kind=MISSED_YOU_TRIGGER).count() == 1

    def it_sends_nothing_once_switched_back_to_attended(
        guide: Member, dummy: None, django_capture_on_commit_callbacks: Any
    ):
        booking = _tour(guide)
        with django_capture_on_commit_callbacks(execute=True):
            mark_tour_outcome(booking, TourBooking.Status.NO_SHOW, now=ENDS)
            mark_tour_outcome(booking, TourBooking.Status.ATTENDED, now=ENDS + timedelta(hours=1))
        (queued,) = _queued()
        send_missed_you_email.call(*queued.args)
        assert mail.outbox == []
        booking.refresh_from_db()
        assert booking.missed_you_sent_at is None

    def it_sends_nothing_to_a_no_show_with_no_email(guide: Member):
        booking = _tour(guide, visitor_email="", status=TourBooking.Status.NO_SHOW)
        assert send_missed_you(booking.pk) is False
        assert mail.outbox == []

    def it_sends_nothing_for_a_booking_that_is_gone():
        assert send_missed_you(999999) is False

    def it_hands_the_claim_back_and_raises_when_the_send_fails(no_show: TourBooking):
        with patch("core.email._deliver", side_effect=OSError("smtp down")):
            with pytest.raises(MissedYouNotSentError):
                send_missed_you(no_show.pk, now=DUE)
        no_show.refresh_from_db()
        assert no_show.missed_you_sent_at is None
        assert TransactionalEmailLog.objects.get().status == TransactionalEmailLog.Status.FAILED

    def it_hands_the_claim_back_when_rendering_raises(no_show: TourBooking):
        with patch("tours.notify.email_shell_message", side_effect=RuntimeError("broken template")):
            with pytest.raises(RuntimeError):
                send_missed_you(no_show.pk, now=DUE)
        no_show.refresh_from_db()
        assert no_show.missed_you_sent_at is None


def describe_the_booking():
    def it_owes_it_only_while_a_new_enough_no_show_with_an_email_is_unsent(guide: Member):
        booking = _tour(guide, status=TourBooking.Status.NO_SHOW)
        assert booking.owes_missed_you and booking.missed_you_at == DUE
        assert booking.claim_missed_you(DUE) and not booking.owes_missed_you
        assert booking.claim_missed_you(DUE) is False
        booking.release_missed_you(DUE)
        assert booking.owes_missed_you

    def it_starts_with_the_tours_that_end_on_the_day_it_shipped(guide: Member):
        assert MISSED_YOU_SINCE == datetime(2026, 12, 10, tzinfo=PACIFIC)
        on_the_day = _tour(
            guide,
            starts_at=MISSED_YOU_SINCE - timedelta(minutes=30),
            ends_at=MISSED_YOU_SINCE,
            status=TourBooking.Status.NO_SHOW,
        )
        assert on_the_day.owes_missed_you
