"""BDD specs for the Mailchimp series tags (#1396): core.mailchimp_tags and the saves that queue it.

Mailchimp HTTP is patched (``requests.post``); nothing reaches the real API. The clock is frozen
and the launch migration's applied time is pinned before it, so every spec passes on every day it runs.
"""

from __future__ import annotations

import hashlib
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
from classes.models import ClassOffering, Registration
from core.integrations.mailchimp import TagWrite
from core.mailchimp_tags import (
    LAUNCH_MIGRATION,
    MAX_ATTEMPTS,
    ContactHistory,
    MailchimpTagWriteError,
    member_emails,
    queue_tag_sync,
    start_due_series,
    sync_contact,
    sync_mailchimp_tags,
    sync_member_mailchimp_tags,
)
from core.models import MailchimpSeriesEntry, SiteConfiguration
from membership.models import Member
from tests.membership.factories import MemberEmailFactory, MemberFactory
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking

pytestmark = pytest.mark.django_db

TODAY = date(2027, 3, 10)
POST = "core.integrations.mailchimp.requests.post"


def _local(day: date, hour: int = 18) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(hour)))


@pytest.fixture(autouse=True)
def frozen_today() -> Iterator[None]:
    with patch("django.utils.timezone.now", return_value=_local(TODAY, 12)):
        yield


def _launch_migration() -> MigrationRecorder.Migration:
    app, name = LAUNCH_MIGRATION
    return MigrationRecorder.Migration.objects.get(app=app, name=name)


def _launched(at: datetime) -> None:
    row = _launch_migration()
    row.applied = at
    row.save()


@pytest.fixture(autouse=True)
def launched_last_month() -> None:
    _launched(_local(TODAY - timedelta(days=30), 9))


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


def _class_on(day: date) -> ClassOffering:
    offering = cast("ClassOffering", ClassOfferingFactory())
    ClassSessionFactory(class_offering=offering, starts_at=_local(day))
    return offering


def _book(email: str, day: date, status: str = Registration.Status.CONFIRMED) -> Registration:
    return cast("Registration", RegistrationFactory(email=email, class_offering=_class_on(day), status=status))


def _changes(email: str, today: date = TODAY) -> tuple[set[str], set[str]]:
    changes = ContactHistory.load(email).tag_changes(today)
    return set(changes.active), set(changes.inactive)


def _sent_tags(post: MagicMock) -> dict[str, str]:
    return {row["name"]: row["status"] for row in post.call_args.kwargs["json"]["tags"]}


YESTERDAY = TODAY - timedelta(days=1)


def describe_tag_changes():
    def describe_the_class_takers_start_tag():
        def it_adds_no_start_tag_before_or_on_the_class_day():
            _book("ana@example.com", TODAY)
            active, inactive = _changes("ana@example.com")
            assert "first-time-student" not in active | inactive

        def it_adds_first_time_student_the_day_after_the_class():
            _book("ana@example.com", YESTERDAY)
            active, _ = _changes("ana@example.com")
            assert "first-time-student" in active

        def it_catches_up_for_three_days_and_no_longer():
            _book("ana@example.com", TODAY - timedelta(days=3))
            _book("bo@example.com", TODAY - timedelta(days=4))
            assert "first-time-student" in _changes("ana@example.com")[0]
            assert "first-time-student" not in _changes("bo@example.com")[0]

        def it_never_starts_a_series_for_a_class_held_before_the_deploy():
            _book("ana@example.com", YESTERDAY)
            _launched(_local(YESTERDAY, 20))
            assert "first-time-student" not in _changes("ana@example.com")[0]

        def it_starts_a_series_for_a_class_held_after_the_deploy_that_day():
            _book("ana@example.com", YESTERDAY)
            _launched(_local(YESTERDAY, 9))
            assert "first-time-student" in _changes("ana@example.com")[0]

        def it_starts_nothing_without_a_launch_record():
            _book("ana@example.com", YESTERDAY)
            _launch_migration().delete()
            assert "first-time-student" not in _changes("ana@example.com")[0]

        def it_adds_nothing_for_a_class_the_instructor_cancelled():
            registration = _book("ana@example.com", YESTERDAY)
            ClassOffering.objects.filter(pk=registration.class_offering_id).update(
                status=ClassOffering.Status.CANCELLED
            )
            active, inactive = _changes("ana@example.com")
            assert "first-time-student" not in active | inactive

        def it_adds_nothing_for_a_cancelled_first_class():
            _book("ana@example.com", YESTERDAY, status=Registration.Status.CANCELLED)
            active, inactive = _changes("ana@example.com")
            assert "first-time-student" not in active | inactive

        def it_uses_the_new_date_for_a_moved_booking():
            registration = _book("ana@example.com", YESTERDAY)
            registration.class_offering = _class_on(TODAY + timedelta(days=5))
            registration.save()
            assert "first-time-student" not in _changes("ana@example.com")[0]
            assert "first-time-student" in _changes("ana@example.com", today=TODAY + timedelta(days=6))[0]

        def it_never_starts_for_a_class_with_no_session_date():
            RegistrationFactory(email="ana@example.com", status=Registration.Status.CONFIRMED)
            assert "first-time-student" not in _changes("ana@example.com")[0]

        def it_never_sends_the_start_tag_again_once_entered():
            _book("ana@example.com", YESTERDAY)
            MailchimpSeriesEntry.objects.create(
                email="ana@example.com", series=MailchimpSeriesEntry.Series.CLASS_TAKERS
            )
            active, inactive = _changes("ana@example.com")
            assert "first-time-student" not in active | inactive

        def it_matches_bookings_whatever_the_case_of_the_email():
            _book("Ana@Example.com", YESTERDAY)
            assert "first-time-student" in _changes("ana@EXAMPLE.com")[0]

    def describe_when_a_second_class_is_booked():
        def it_removes_first_time_student_and_adds_second_time_student():
            _book("ana@example.com", YESTERDAY)
            _book("ana@example.com", TODAY + timedelta(days=7))
            active, inactive = _changes("ana@example.com")
            assert "second-time-student" in active
            assert "first-time-student" in inactive

        def it_does_not_count_a_class_the_instructor_cancelled():
            _book("ana@example.com", YESTERDAY)
            cancelled = _book("ana@example.com", TODAY + timedelta(days=7))
            ClassOffering.objects.filter(pk=cancelled.class_offering_id).update(status=ClassOffering.Status.CANCELLED)
            active, inactive = _changes("ana@example.com")
            assert "first-time-student" in active
            assert "second-time-student" in inactive

        def it_takes_second_time_student_off_after_a_cancel():
            _book("ana@example.com", YESTERDAY)
            _book("ana@example.com", TODAY + timedelta(days=7), status=Registration.Status.CANCELLED)
            assert "second-time-student" in _changes("ana@example.com")[1]

    def describe_when_a_tour_is_booked():
        def it_removes_first_time_student_and_adds_has_booked_tour():
            _book("ana@example.com", YESTERDAY)
            TourBookingFactory(visitor_email="ana@example.com", status=TourBooking.Status.BOOKED)
            active, inactive = _changes("ana@example.com")
            assert "has-booked-tour" in active
            assert "first-time-student" in inactive

        def it_ignores_pending_and_cancelled_tours():
            TourBookingFactory(visitor_email="ana@example.com", status=TourBooking.Status.PENDING)
            TourBookingFactory(visitor_email="ana@example.com", status=TourBooking.Status.CANCELLED)
            active, inactive = _changes("ana@example.com")
            assert {"has-booked-tour", "start-tour-series"} <= inactive

    def describe_membership():
        def it_adds_member_and_removes_both_start_tags_when_active():
            _book("ana@example.com", YESTERDAY)
            MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.ACTIVE)
            active, inactive = _changes("ana@example.com")
            assert "member" in active
            assert {"former-member", "first-time-student", "start-tour-series"} <= inactive

        def it_swaps_member_for_former_member_when_former():
            MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.FORMER)
            active, inactive = _changes("ana@example.com")
            assert "former-member" in active
            assert "member" in inactive

        def it_prefers_member_when_an_active_and_a_former_row_share_the_address():
            MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.FORMER)
            MemberEmailFactory(email="ana@example.com", member=MemberFactory(status=Member.Status.ACTIVE))
            active, inactive = _changes("ana@example.com")
            assert "member" in active
            assert "former-member" in inactive

        def it_counts_a_suspended_member_as_having_been_a_member():
            _book("ana@example.com", YESTERDAY)
            MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.SUSPENDED)
            active, inactive = _changes("ana@example.com")
            assert "first-time-student" in inactive
            assert "member" not in active

        def it_never_counts_a_guest_account_as_a_member():
            _book("ana@example.com", YESTERDAY)
            MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.GUEST)
            assert "first-time-student" in _changes("ana@example.com")[0]

        def it_finds_a_member_by_a_verified_sign_in_address(django_user_model):
            user = django_user_model.objects.create_user(username="ana", email="ana@example.com", password="x")
            member = Member.objects.get(user=user)
            member._pre_signup_email = "other@example.com"
            member.status = Member.Status.ACTIVE
            member.save()
            assert "member" in _changes("ana@example.com")[0]


def describe_sync_contact():
    def it_does_nothing_when_mailchimp_is_not_set_up():
        _book("ana@example.com", YESTERDAY)
        with patch(POST) as post:
            assert sync_contact("ana@example.com") is TagWrite.DISABLED
        post.assert_not_called()

    def it_writes_every_managed_tag_in_one_call_and_records_the_entry(mailchimp_on):
        _book("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(204)) as post:
            assert sync_contact("Ana@example.com") is TagWrite.OK
        post.assert_called_once()
        assert post.call_args.args[0].endswith(f"/members/{hashlib.md5(b'ana@example.com').hexdigest()}/tags")
        assert _sent_tags(post) == {
            "first-time-student": "active",
            "second-time-student": "inactive",
            "has-booked-tour": "inactive",
            "start-tour-series": "inactive",
            "member": "inactive",
            "former-member": "inactive",
        }
        assert MailchimpSeriesEntry.objects.entered("ana@example.com") == {MailchimpSeriesEntry.Series.CLASS_TAKERS}

    def it_sends_the_start_tag_once_across_reruns_cancels_and_rebooks(mailchimp_on):
        registration = _book("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(204)):
            sync_contact("ana@example.com")
        registration.status = Registration.Status.CANCELLED
        registration.save()
        _book("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(204)) as post:
            sync_contact("ana@example.com")
            sync_contact("ana@example.com")
        assert all("first-time-student" not in _sent_tags_of(call) for call in post.call_args_list)
        assert MailchimpSeriesEntry.objects.count() == 1

    def it_never_creates_or_resubscribes_a_contact_not_in_the_audience(mailchimp_on):
        _book("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(404)), patch("core.integrations.mailchimp.requests.put") as put:
            assert sync_contact("ana@example.com") is TagWrite.NOT_IN_AUDIENCE
        put.assert_not_called()
        assert not MailchimpSeriesEntry.objects.exists()

    def it_records_no_entry_when_the_write_fails(mailchimp_on):
        _book("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(500)):
            assert sync_contact("ana@example.com") is TagWrite.FAILED
        assert not MailchimpSeriesEntry.objects.exists()


def _sent_tags_of(call: object) -> dict[str, str]:
    return {row["name"]: row["status"] for row in call.kwargs["json"]["tags"]}  # type: ignore[attr-defined]


def describe_sync_mailchimp_tags():
    def it_queues_a_later_retry_when_the_write_fails(mailchimp_on):
        with (
            patch(POST, return_value=_response(503)),
            patch("core.mailchimp_tags.enqueue_at_on_commit") as later,
        ):
            sync_mailchimp_tags.call("ana@example.com", 2)
        task, run_after, email, attempt = later.call_args.args
        assert (task, email, attempt) == (sync_mailchimp_tags, "ana@example.com", 3)
        assert run_after == timezone.now() + timedelta(minutes=20)

    def it_fails_the_task_on_the_last_attempt(mailchimp_on):
        with patch(POST, return_value=_response(503)), pytest.raises(MailchimpTagWriteError):
            sync_mailchimp_tags.call("ana@example.com", MAX_ATTEMPTS)

    def it_does_not_retry_a_contact_not_in_the_audience(mailchimp_on):
        with patch(POST, return_value=_response(404)), patch("core.mailchimp_tags.enqueue_at_on_commit") as later:
            sync_mailchimp_tags.call("ana@example.com")
        later.assert_not_called()


def describe_saves_that_queue_a_sync():
    def it_writes_at_once_when_a_booking_is_confirmed(mailchimp_on, django_capture_on_commit_callbacks):
        registration = _book("ana@example.com", TODAY + timedelta(days=3), status=Registration.Status.PENDING)
        _book("ana@example.com", TODAY + timedelta(days=9))
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            registration.status = Registration.Status.CONFIRMED
            registration.save()
        assert _sent_tags(post)["second-time-student"] == "active"

    def it_writes_at_once_when_a_booking_is_cancelled(mailchimp_on, django_capture_on_commit_callbacks):
        registration = _book("ana@example.com", TODAY + timedelta(days=3))
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            registration.status = Registration.Status.CANCELLED
            registration.save()
        post.assert_called_once()

    def it_writes_nothing_for_a_save_that_changes_no_booking(mailchimp_on, django_capture_on_commit_callbacks):
        registration = _book("ana@example.com", TODAY + timedelta(days=3))
        with patch(POST) as post, django_capture_on_commit_callbacks(execute=True):
            registration.first_name = "Ana"
            registration.save()
        post.assert_not_called()

    def it_never_blocks_a_cancel_when_mailchimp_is_down(mailchimp_on, django_capture_on_commit_callbacks):
        registration = _book("ana@example.com", TODAY + timedelta(days=3))
        with (
            patch(POST, side_effect=requests.ConnectionError("down")),
            django_capture_on_commit_callbacks(execute=True),
        ):
            registration.status = Registration.Status.CANCELLED
            registration.save()
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED

    def it_writes_every_address_of_a_member_whose_status_changed(mailchimp_on, django_capture_on_commit_callbacks):
        member = MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.ACTIVE)
        MemberEmailFactory(member=member, email="Ana.Alias@example.com")
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            member.status = Member.Status.FORMER
            member.save()
        hashes = {call.args[0].split("/members/")[1].split("/")[0] for call in post.call_args_list}
        assert hashes == {
            hashlib.md5(b"ana@example.com").hexdigest(),
            hashlib.md5(b"ana.alias@example.com").hexdigest(),
        }
        assert all(_sent_tags_of(call)["former-member"] == "active" for call in post.call_args_list)

    def it_writes_member_again_when_a_former_member_comes_back(mailchimp_on, django_capture_on_commit_callbacks):
        member = MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.FORMER)
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            member.status = Member.Status.ACTIVE
            member.save()
        assert _sent_tags(post)["member"] == "active"
        assert _sent_tags(post)["former-member"] == "inactive"

    def it_writes_for_each_confirmed_registrant_when_a_class_is_cancelled(
        mailchimp_on, django_capture_on_commit_callbacks
    ):
        offering = _class_on(TODAY + timedelta(days=5))
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
        offering.refresh_from_db()
        RegistrationFactory(email="Ana@example.com", class_offering=offering, status=Registration.Status.CONFIRMED)
        RegistrationFactory(email="gone@example.com", class_offering=offering, status=Registration.Status.CANCELLED)
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            offering.cancel(actor=None, reason="The kiln is broken.")
        assert [call.args[0] for call in queued.call_args_list] == ["ana@example.com"]

    def it_writes_nothing_when_a_guest_account_is_made(mailchimp_on, django_capture_on_commit_callbacks):
        with patch(POST) as post, django_capture_on_commit_callbacks(execute=True):
            MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.GUEST)
        post.assert_not_called()

    def it_writes_nothing_for_a_member_save_that_keeps_the_status(mailchimp_on, django_capture_on_commit_callbacks):
        member = MemberFactory(_pre_signup_email="ana@example.com", status=Member.Status.ACTIVE)
        with patch(POST) as post, django_capture_on_commit_callbacks(execute=True):
            member.full_legal_name = "Ana Renamed"
            member.save()
        post.assert_not_called()


def describe_member_emails():
    def it_includes_verified_sign_in_addresses_of_a_linked_member(django_user_model):
        user = django_user_model.objects.create_user(username="ana", email="Ana@Example.com", password="x")
        member = Member.objects.get(user=user)
        assert "ana@example.com" in member_emails(member)

    def it_skips_a_member_deleted_before_the_task_ran():
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            sync_member_mailchimp_tags.call(999999)
        queued.assert_not_called()


def describe_queue_tag_sync():
    def it_queues_nothing_for_a_blank_address():
        with patch("core.mailchimp_tags.enqueue_on_commit") as enqueue:
            queue_tag_sync("")
        enqueue.assert_not_called()


def describe_start_due_series():
    def it_queues_each_contact_whose_class_date_is_in_the_window_once():
        _book("Ana@example.com", YESTERDAY)
        _book("ana@example.com", TODAY - timedelta(days=2))
        _book("bo@example.com", TODAY - timedelta(days=3))
        _book("today@example.com", TODAY)
        _book("old@example.com", TODAY - timedelta(days=4))
        _book("pending@example.com", YESTERDAY, status=Registration.Status.PENDING)
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 2
        assert [call.args[0] for call in queued.call_args_list] == ["ana@example.com", "bo@example.com"]

    def it_never_reaches_back_before_the_deploy():
        _book("held-before@example.com", TODAY - timedelta(days=2))
        _book("held-after@example.com", YESTERDAY)
        _launched(_local(TODAY - timedelta(days=2), 20))
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 1
        assert [call.args[0] for call in queued.call_args_list] == ["held-after@example.com"]

    def it_skips_a_class_the_instructor_cancelled():
        registration = _book("ana@example.com", YESTERDAY)
        ClassOffering.objects.filter(pk=registration.class_offering_id).update(status=ClassOffering.Status.CANCELLED)
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 0
        queued.assert_not_called()

    def it_queues_nothing_without_a_launch_record():
        _book("ana@example.com", YESTERDAY)
        _launch_migration().delete()
        with patch("core.mailchimp_tags.queue_tag_sync") as queued:
            assert start_due_series(TODAY) == 0
        queued.assert_not_called()

    def it_runs_as_the_daily_command(mailchimp_on, capsys, django_capture_on_commit_callbacks):
        _book("ana@example.com", YESTERDAY)
        with patch(POST, return_value=_response(204)) as post, django_capture_on_commit_callbacks(execute=True):
            call_command("start_mailchimp_series")
        assert _sent_tags(post)["first-time-student"] == "active"
        assert "1 contact(s)" in capsys.readouterr().out
