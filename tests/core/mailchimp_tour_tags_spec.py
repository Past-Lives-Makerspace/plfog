"""BDD specs for the Mailchimp tour tags (#1396 part 2): the Tour Takers series, the saves that queue it, the daily job.

Mailchimp HTTP is patched (``requests.post``); nothing reaches the real API. The clock is frozen and
both launch migrations' applied times are pinned before it, so every spec passes on every day it runs.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.core.management import call_command
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from core.mailchimp_tags import (
    LAUNCH_MIGRATION,
    TOUR_LAUNCH_MIGRATION,
    ContactHistory,
    start_due_series,
    sync_contact,
)
from core.models import MailchimpSeriesEntry, SiteConfiguration
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking
from tours.tasks import subscribe_tour_visitor

pytestmark = pytest.mark.django_db

TODAY = date(2027, 3, 10)
YESTERDAY = TODAY - timedelta(days=1)
POST = "core.integrations.mailchimp.requests.post"


def _local(day: date, hour: int = 18) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(hour)))


@pytest.fixture(autouse=True)
def frozen_today() -> Iterator[None]:
    with patch("django.utils.timezone.now", return_value=_local(TODAY, 12)):
        yield


def _migration(migration: tuple[str, str]) -> MigrationRecorder.Migration:
    app, name = migration
    return MigrationRecorder.Migration.objects.get(app=app, name=name)


def _launched(migration: tuple[str, str], at: datetime) -> None:
    row = _migration(migration)
    row.applied = at
    row.save()


@pytest.fixture(autouse=True)
def launched_last_month() -> None:
    _launched(LAUNCH_MIGRATION, _local(TODAY - timedelta(days=30), 9))
    _launched(TOUR_LAUNCH_MIGRATION, _local(TODAY - timedelta(days=20), 9))


@pytest.fixture
def mailchimp_on() -> None:
    site = SiteConfiguration.load()
    site.mailchimp_api_key = "abc-us17"
    site.mailchimp_list_id = "LISTID"
    site.save()


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status_code = status
    response.text = ""
    return response


def _tour(email: str, day: date, status: str = TourBooking.Status.BOOKED) -> TourBooking:
    starts_at = _local(day, 16)
    return cast(
        "TourBooking",
        TourBookingFactory(
            guide=None,
            visitor_email=email,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(hours=1),
            status=status,
        ),
    )


def _class(email: str, day: date) -> Registration:
    offering = ClassOfferingFactory()
    ClassSessionFactory(class_offering=offering, starts_at=_local(day))
    return cast(
        "Registration",
        RegistrationFactory(email=email, class_offering=offering, status=Registration.Status.CONFIRMED),
    )


def _changes(email: str, today: date = TODAY) -> tuple[set[str], set[str]]:
    changes = ContactHistory.load(email).tag_changes(today)
    return set(changes.active), set(changes.inactive)


def _sent_tags(post: MagicMock) -> dict[str, str]:
    return {row["name"]: row["status"] for row in post.call_args.kwargs["json"]["tags"]}


def _enter_tour_series(email: str) -> None:
    MailchimpSeriesEntry.objects.create(email=email, series=MailchimpSeriesEntry.Series.TOUR_TAKERS)


def describe_the_tour_takers_start_tag():
    def it_adds_no_start_tag_before_or_on_the_tour_day():
        _tour("ana@example.com", TODAY)
        active, inactive = _changes("ana@example.com")
        assert "has-booked-tour" in active
        assert "start-tour-series" not in active | inactive

    def it_adds_start_tour_series_the_day_after_the_tour():
        _tour("ana@example.com", YESTERDAY)
        assert {"start-tour-series", "has-booked-tour"} <= _changes("ana@example.com")[0]

    def it_counts_a_no_show_or_an_attended_tour_as_booked():
        _tour("ana@example.com", YESTERDAY, status=TourBooking.Status.NO_SHOW)
        _tour("bo@example.com", YESTERDAY, status=TourBooking.Status.ATTENDED)
        assert "start-tour-series" in _changes("ana@example.com")[0]
        assert "start-tour-series" in _changes("bo@example.com")[0]

    def it_catches_up_for_three_days_and_no_longer():
        _tour("ana@example.com", TODAY - timedelta(days=3))
        _tour("bo@example.com", TODAY - timedelta(days=4))
        assert "start-tour-series" in _changes("ana@example.com")[0]
        assert "start-tour-series" not in _changes("bo@example.com")[0]

    def it_starts_from_the_first_valid_tour_only():
        _tour("ana@example.com", TODAY - timedelta(days=6))
        _tour("ana@example.com", YESTERDAY)
        _tour("bo@example.com", TODAY - timedelta(days=6), status=TourBooking.Status.CANCELLED)
        _tour("bo@example.com", YESTERDAY)
        assert "start-tour-series" not in _changes("ana@example.com")[0]
        assert "start-tour-series" in _changes("bo@example.com")[0]

    def it_never_starts_for_a_tour_held_before_the_deploy():
        _tour("ana@example.com", YESTERDAY)
        _launched(TOUR_LAUNCH_MIGRATION, _local(YESTERDAY, 20))
        assert "start-tour-series" not in _changes("ana@example.com")[0]

    def it_starts_nothing_without_a_launch_record():
        _tour("ana@example.com", YESTERDAY)
        _migration(TOUR_LAUNCH_MIGRATION).delete()
        assert "start-tour-series" not in _changes("ana@example.com")[0]

    def it_ignores_pending_and_cancelled_tours():
        _tour("ana@example.com", YESTERDAY, status=TourBooking.Status.PENDING)
        _tour("ana@example.com", YESTERDAY, status=TourBooking.Status.CANCELLED)
        active, inactive = _changes("ana@example.com")
        assert {"has-booked-tour", "start-tour-series"} <= inactive

    def it_never_starts_for_a_current_or_former_member():
        _tour("ana@example.com", YESTERDAY)
        _tour("bo@example.com", YESTERDAY)
        MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.ACTIVE)
        MemberFactory(_pre_signup_email="bo@example.com", status=Member.Status.FORMER)
        assert "start-tour-series" in _changes("ana@example.com")[1]
        assert "start-tour-series" in _changes("bo@example.com")[1]

    def it_never_sends_the_start_tag_again_once_entered():
        _tour("ana@example.com", YESTERDAY)
        _enter_tour_series("ana@example.com")
        active, inactive = _changes("ana@example.com")
        assert "start-tour-series" not in active | inactive

    def it_takes_it_off_when_every_tour_is_cancelled():
        booking = _tour("ana@example.com", YESTERDAY)
        _enter_tour_series("ana@example.com")
        booking.status = TourBooking.Status.CANCELLED
        booking.save()
        assert {"start-tour-series", "has-booked-tour"} <= _changes("ana@example.com")[1]

    def it_takes_it_off_on_membership():
        _tour("ana@example.com", YESTERDAY)
        _enter_tour_series("ana@example.com")
        MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.ACTIVE)
        assert "start-tour-series" in _changes("ana@example.com")[1]

    def it_uses_the_new_date_for_a_moved_tour():
        booking = _tour("ana@example.com", YESTERDAY)
        booking.starts_at = _local(TODAY + timedelta(days=5), 16)
        booking.ends_at = booking.starts_at + timedelta(hours=1)
        booking.save()
        assert "start-tour-series" not in _changes("ana@example.com")[0]
        assert "start-tour-series" in _changes("ana@example.com", today=TODAY + timedelta(days=6))[0]

    def it_removes_first_time_student_from_a_class_taker_who_books_a_tour():
        _class("ana@example.com", YESTERDAY)
        _tour("ana@example.com", TODAY + timedelta(days=4))
        active, inactive = _changes("ana@example.com")
        assert "first-time-student" in inactive
        assert "has-booked-tour" in active


def describe_sync_contact():
    def it_records_the_tour_takers_entry_and_sends_the_start_tag_once(mailchimp_on):
        _tour("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(204)) as post:
            sync_contact("ana@example.com")
            assert _sent_tags(post)["start-tour-series"] == "active"
            sync_contact("ana@example.com")
            assert "start-tour-series" not in _sent_tags(post)
        assert list(MailchimpSeriesEntry.objects.values_list("email", "series")) == [
            ("ana@example.com", MailchimpSeriesEntry.Series.TOUR_TAKERS)
        ]


def describe_tour_booking_saves():
    def it_writes_has_booked_tour_at_once_when_a_tour_is_booked(mailchimp_on, django_capture_on_commit_callbacks):
        _class("ana@example.com", TODAY + timedelta(days=9))
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            _tour("Ana@example.com", TODAY + timedelta(days=3))
        assert _sent_tags(post)["has-booked-tour"] == "active"
        assert _sent_tags(post)["first-time-student"] == "inactive"

    def it_writes_nothing_for_a_new_request_awaiting_its_guide(mailchimp_on, django_capture_on_commit_callbacks):
        with patch(POST) as post, django_capture_on_commit_callbacks(execute=True):
            _tour("ana@example.com", TODAY + timedelta(days=3), status=TourBooking.Status.PENDING)
        post.assert_not_called()

    def it_writes_at_once_when_a_tour_is_cancelled(mailchimp_on, django_capture_on_commit_callbacks):
        booking = _tour("ana@example.com", TODAY + timedelta(days=3))
        booking = TourBooking.objects.get(pk=booking.pk)
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            booking.status = TourBooking.Status.CANCELLED
            booking.save(update_fields=["status"])
        assert _sent_tags(post)["has-booked-tour"] == "inactive"

    def it_writes_when_a_tour_moves(mailchimp_on, django_capture_on_commit_callbacks):
        booking = TourBooking.objects.get(pk=_tour("ana@example.com", TODAY + timedelta(days=3)).pk)
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            booking.starts_at += timedelta(days=1)
            booking.ends_at += timedelta(days=1)
            booking.save()
        post.assert_called_once()

    def it_writes_nothing_when_a_booked_tour_is_marked_attended(mailchimp_on, django_capture_on_commit_callbacks):
        booking = TourBooking.objects.get(pk=_tour("ana@example.com", YESTERDAY).pk)
        with patch(POST) as post, django_capture_on_commit_callbacks(execute=True):
            booking.status = TourBooking.Status.ATTENDED
            booking.save()
        post.assert_not_called()

    def it_writes_nothing_for_a_save_that_leaves_status_and_time_out(mailchimp_on, django_capture_on_commit_callbacks):
        booking = TourBooking.objects.get(pk=_tour("ana@example.com", TODAY + timedelta(days=3)).pk)
        with patch(POST) as post, django_capture_on_commit_callbacks(execute=True):
            booking.guest_notes = "Welding."
            booking.save(update_fields=["guest_notes"])
            booking.visitor_name = "Ana Renamed"
            booking.save()
        post.assert_not_called()

    def it_writes_after_a_load_that_deferred_the_status(mailchimp_on, django_capture_on_commit_callbacks):
        booking = TourBooking.objects.only("pk", "visitor_email").get(
            pk=_tour("ana@example.com", TODAY + timedelta(days=3)).pk
        )
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            booking.status = TourBooking.Status.CANCELLED
            booking.save(update_fields=["status"])
        post.assert_called_once()

    def it_never_blocks_a_cancel_when_mailchimp_is_down(mailchimp_on, django_capture_on_commit_callbacks):
        booking = TourBooking.objects.get(pk=_tour("ana@example.com", TODAY + timedelta(days=3)).pk)
        with (
            patch(POST, side_effect=requests.ConnectionError("down")),
            django_capture_on_commit_callbacks(execute=True),
        ):
            booking.status = TourBooking.Status.CANCELLED
            booking.save()
        booking.refresh_from_db()
        assert booking.status == TourBooking.Status.CANCELLED


def describe_subscribe_tour_visitor():
    def _opted_in() -> TourBooking:
        return cast(
            "TourBooking", TourBookingFactory(guide=None, visitor_email="Ana@example.com", wants_newsletter=True)
        )

    def it_syncs_the_tags_once_the_visitor_is_on_the_list(mailchimp_on):
        booking = _opted_in()
        with (
            patch("core.integrations.mailchimp.MailchimpClient.subscribe", return_value=True),
            patch("core.mailchimp_tags.queue_tag_sync") as queued,
        ):
            subscribe_tour_visitor.call(booking.pk)
        queued.assert_called_once_with("Ana@example.com")

    def it_syncs_nothing_when_the_subscribe_failed(mailchimp_on):
        booking = _opted_in()
        with (
            patch("core.integrations.mailchimp.MailchimpClient.subscribe", return_value=False),
            patch("core.mailchimp_tags.queue_tag_sync") as queued,
        ):
            subscribe_tour_visitor.call(booking.pk)
        queued.assert_not_called()


def describe_start_due_series():
    def it_queues_each_contact_whose_tour_is_in_the_window_once():
        _tour("Ana@example.com", YESTERDAY)
        _tour("ana@example.com", TODAY - timedelta(days=2))
        _tour("bo@example.com", TODAY - timedelta(days=3), status=TourBooking.Status.NO_SHOW)
        _tour("today@example.com", TODAY)
        _tour("old@example.com", TODAY - timedelta(days=4))
        _tour("cancelled@example.com", YESTERDAY, status=TourBooking.Status.CANCELLED)
        _tour("pending@example.com", YESTERDAY, status=TourBooking.Status.PENDING)
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 2
        assert [call.args[0] for call in queued.call_args_list] == ["ana@example.com", "bo@example.com"]

    def it_queues_a_contact_with_a_class_and_a_tour_once():
        _tour("ana@example.com", YESTERDAY)
        _class("ana@example.com", YESTERDAY)
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 1
        queued.assert_called_once_with("ana@example.com")

    def it_never_reaches_back_before_the_tour_deploy():
        _tour("held-before@example.com", TODAY - timedelta(days=2))
        _tour("held-after@example.com", YESTERDAY)
        _launched(TOUR_LAUNCH_MIGRATION, _local(TODAY - timedelta(days=2), 20))
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 1
        queued.assert_called_once_with("held-after@example.com")

    def it_keeps_each_series_to_its_own_launch_record():
        _tour("toured@example.com", YESTERDAY)
        _class("student@example.com", YESTERDAY)
        _migration(LAUNCH_MIGRATION).delete()
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 1
        queued.assert_called_once_with("toured@example.com")
        _migration(TOUR_LAUNCH_MIGRATION).delete()
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 0

    def it_runs_as_the_daily_command(mailchimp_on, capsys, django_capture_on_commit_callbacks):
        _tour("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            call_command("start_mailchimp_series")
        assert _sent_tags(post)["start-tour-series"] == "active"
        assert "1 contact(s)" in capsys.readouterr().out
