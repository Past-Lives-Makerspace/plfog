"""Specs for the portal activity log on Discord (#1330): the seam, the line, and the plain post.

A ``SiteActivity`` row whose kind is in ``ACTIVITY_LOG_KINDS`` queues one post on commit to Site
Settings' Activity log webhook; blank or staging posts nothing; a slow or failing Discord never
reaches the caller (AC 1 and 9).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest
import respx
from django.contrib.auth.models import User
from django.db import models
from django.urls import reverse
from django.utils.text import slugify
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering
from core.activity_log import (
    FOLDED_INTO_KEY,
    MAX_ATTEMPTS,
    MESSAGE_ID_KEY,
    OFF_LOG_KEY,
    POSTED_KEY,
    RETRY_DELAYS,
    activity_headline,
    activity_link,
    activity_message,
    activity_name,
    date_label,
    escape_line_text,
    post_activity,
    run_dates,
)
from core.events.discord import PostOutcome, TextPost, edit_text, post_text, send_text
from core.models import ACTIVITY_LOG_KINDS, SiteActivity, SiteConfiguration, TransactionalEmailLog
from membership.models import Member
from tests.membership.factories import EquipmentReservationFactory, OrientationBookingFactory

pytestmark = pytest.mark.django_db

_WEBHOOK = "https://discord.com/api/webhooks/1330/activity"


def _turn_on(url: str = _WEBHOOK) -> None:
    config = SiteConfiguration.load()
    config.discord_activity_webhook_url = url
    config.save()


def _named(username: str, preferred: str) -> User:
    """A user whose member goes by ``preferred``: the only name the Discord line uses."""
    user = User.objects.create_user(username=username, email=f"{username}@example.com")
    Member.objects.filter(user=user).update(preferred_name=preferred)
    return User.objects.get(pk=user.pk)


def _posted(route: respx.Route) -> list[dict[str, object]]:
    return [json.loads(call.request.content) for call in route.calls]


def describe_ACTIVITY_LOG_KINDS():
    def it_lists_the_part_one_happenings_and_leaves_the_quiet_ones_out():
        kinds = SiteActivity.Kind
        assert {
            kinds.ORIENTATION_REQUESTED,
            kinds.ORIENTATION_CONFIRMED,
            kinds.ORIENTATION_DECLINED,
            kinds.ORIENTATION_CANCELLED,
            kinds.ORIENTATION_COMPLETED,
            kinds.RESERVATION_REQUESTED,
            kinds.RESERVATION_CONFIRMED,
            kinds.RESERVATION_DECLINED,
            kinds.RESERVATION_CANCELLED,
            kinds.RESERVATION_HAPPENED,
            kinds.CLASS_SUBMITTED,
            kinds.CLASS_APPROVED,
            kinds.CLASS_PUBLISHED,
            kinds.CLASS_CANCELLED,
            kinds.CLASS_REGISTERED,
            kinds.CLASS_REGISTRATION_CANCELLED,
            kinds.PERMISSION_GRANTED,
            kinds.PERMISSION_REMOVED,
            kinds.TOUR_REQUESTED,
            kinds.TOUR_CONFIRMED,
            kinds.TOUR_DECLINED,
            kinds.TOUR_HANDED_OFF,
            kinds.TOUR_LAPSED,
            kinds.TOUR_CANCELLED,
            kinds.TOUR_MOVED,
            kinds.TOUR_ATTENDED,
            kinds.TOUR_NO_SHOW,
            kinds.FEATURE_SWITCHED,
        } == ACTIVITY_LOG_KINDS
        assert kinds.LOGIN not in ACTIVITY_LOG_KINDS


def describe_the_seam():
    @respx.mock
    def it_posts_an_allowlisted_row_once_its_transaction_commits(django_capture_on_commit_callbacks):
        _turn_on()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED)
            assert not route.called
        for callback in callbacks:
            callback()
        assert route.call_count == 1
        assert _posted(route)[0] == {"content": "Class published", "allowed_mentions": {"parse": []}}

    @respx.mock
    def it_posts_nothing_for_a_kind_off_the_allowlist(django_capture_on_commit_callbacks):
        _turn_on()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        actor = User.objects.create_user(username="quiet")
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            SiteActivity.log(SiteActivity.Kind.LOGIN, actor=actor)
        assert callbacks == []
        assert not route.called

    @respx.mock
    def it_posts_nothing_when_the_webhook_is_blank(django_capture_on_commit_callbacks):
        route = respx.route().mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED)
        assert not route.called

    @respx.mock
    def it_never_posts_on_staging(settings, django_capture_on_commit_callbacks):
        settings.IS_STAGING = True
        _turn_on()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED)
        assert not route.called

    @respx.mock
    def it_never_reaches_the_caller_when_discord_times_out(django_capture_on_commit_callbacks):
        _turn_on()
        route = respx.post(_WEBHOOK).mock(side_effect=httpx.ReadTimeout("slow"))
        with django_capture_on_commit_callbacks(execute=True):
            activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED)
        assert route.called
        assert SiteActivity.objects.filter(pk=activity.pk).exists()

    @respx.mock
    def it_never_reaches_the_caller_when_discord_refuses(django_capture_on_commit_callbacks):
        _turn_on()
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(500, text="down"))
        with django_capture_on_commit_callbacks(execute=True):
            activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED)
        assert activity.pk is not None


def describe_post_activity():
    @respx.mock
    def it_posts_a_row_once_however_often_it_runs():
        _turn_on()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED)
        post_activity.call(activity.pk)
        post_activity.call(activity.pk)
        assert route.call_count == 1
        activity.refresh_from_db()
        assert activity.payload[POSTED_KEY] is True

    @respx.mock
    def it_keeps_the_rows_note_when_it_marks_it_posted():
        _turn_on()
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED, payload={"note": "Lovely"})
        post_activity.call(activity.pk)
        activity.refresh_from_db()
        assert activity.payload == {"note": "Lovely", POSTED_KEY: True}

    @respx.mock
    def it_posts_nothing_for_a_row_deleted_before_it_ran():
        _turn_on()
        route = respx.route().mock(return_value=httpx.Response(204))
        post_activity.call(987654)
        assert not route.called


def describe_retries():
    @pytest.fixture
    def queued(monkeypatch):
        calls: list[tuple[object, int, int]] = []

        def record(task, run_after, activity_id, attempt):
            calls.append((run_after, activity_id, attempt))

        monkeypatch.setattr("core.activity_log.enqueue_at_on_commit", record)
        return calls

    @respx.mock
    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(503, text="down"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(429, text="slow down"),
            httpx.ConnectError("no route"),
            httpx.ConnectTimeout("no answer"),
        ],
        ids=["503", "502", "429", "connect-error", "connect-timeout"],
    )
    def it_releases_the_claim_and_queues_a_retry_with_backoff(answer, queued):
        _turn_on()
        if isinstance(answer, Exception):
            respx.post(_WEBHOOK).mock(side_effect=answer)
        else:
            respx.post(_WEBHOOK).mock(return_value=answer)
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED, payload={"note": "Kept"})
        before = timezone.now()
        post_activity.call(activity.pk)
        activity.refresh_from_db()
        assert activity.payload == {"note": "Kept"}
        [(run_after, activity_id, attempt)] = queued
        assert (activity_id, attempt) == (activity.pk, 2)
        assert run_after >= before + RETRY_DELAYS[0]

    @respx.mock
    def it_waits_longer_on_each_retry(queued):
        _turn_on()
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(502))
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED)
        before = timezone.now()
        post_activity.call(activity.pk, 3)
        [(run_after, _activity_id, attempt)] = queued
        assert attempt == 4
        assert run_after >= before + RETRY_DELAYS[2]

    @respx.mock
    def it_gives_up_loudly_after_the_last_attempt_and_keeps_the_claim(queued, caplog):
        _turn_on()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(503))
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED)
        with caplog.at_level(logging.ERROR, logger="core.activity_log"):
            post_activity.call(activity.pk, MAX_ATTEMPTS)
        assert route.call_count == 1
        assert queued == []
        activity.refresh_from_db()
        assert activity.payload[POSTED_KEY] is True
        assert [record.levelno for record in caplog.records if record.name == "core.activity_log"] == [logging.ERROR]

    @respx.mock
    @pytest.mark.parametrize(
        "answer",
        [httpx.Response(500), httpx.Response(504), httpx.ReadTimeout("slow")],
        ids=["500", "504", "read-timeout"],
    )
    def it_counts_a_post_discord_may_have_stored_as_done(answer, queued, caplog):
        _turn_on()
        if isinstance(answer, Exception):
            route = respx.post(_WEBHOOK).mock(side_effect=answer)
        else:
            route = respx.post(_WEBHOOK).mock(return_value=answer)
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED)
        with caplog.at_level(logging.WARNING):
            post_activity.call(activity.pk)
            post_activity.call(activity.pk)
        assert route.call_count == 1
        assert queued == []
        activity.refresh_from_db()
        assert activity.payload[POSTED_KEY] is True
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    @respx.mock
    def it_never_retries_a_refusal_and_logs_an_error(queued, caplog):
        _turn_on()
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(404, text="Unknown Webhook"))
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED)
        with caplog.at_level(logging.ERROR, logger="core.activity_log"):
            post_activity.call(activity.pk)
        assert route.call_count == 1
        assert queued == []
        assert "gave up" in caplog.text

    @respx.mock
    def it_posts_on_a_retry_once_discord_is_back(queued):
        _turn_on()
        route = respx.post(_WEBHOOK).mock(side_effect=[httpx.Response(503), httpx.Response(204)])
        activity = SiteActivity.objects.create(kind=SiteActivity.Kind.CLASS_APPROVED)
        post_activity.call(activity.pk)
        [(_run_after, activity_id, attempt)] = queued
        post_activity.call(activity_id, attempt)
        assert route.call_count == 2
        activity.refresh_from_db()
        assert activity.payload[POSTED_KEY] is True


def describe_activity_message():
    def it_reads_the_feed_headline_who_and_the_link_in_angle_brackets(settings):
        settings.MEMBER_BASE_URL = "https://members.example"
        booking = OrientationBookingFactory(member=_named("newbie", "Robin").member)
        user = _named("lead_ash", "Ash Lead")
        activity = SiteActivity.log(SiteActivity.Kind.ORIENTATION_CONFIRMED, actor=user, target=booking)
        link = "https://members.example" + reverse("hub_orientation_respond", args=[booking.pk])
        headline = escape_line_text(activity_headline(activity))
        assert headline.startswith("Orientation confirmed: Robin for ")
        assert activity_message(activity) == f"{headline} · Ash Lead · [Link](<{link}>)"

    def it_escapes_discord_markdown_in_names():
        user = _named("star", "*Star* _Bright_")
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, actor=user)
        assert activity_message(activity) == "Class published · \\*Star\\* \\_Bright\\_"

    def it_shows_a_masked_link_in_member_text_as_typed():
        offering = ClassOfferingFactory(title="[Pay here](https://evil.example)")
        user = _named("sneak", "[Click](https://evil.example)")
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, actor=user, target=offering)
        message = activity_message(activity)
        assert "\\[Pay here\\]\\(https://evil.example\\)" in message
        assert "\\[Click\\]\\(https://evil.example\\)" in message
        assert "[Pay here](" not in message
        assert "[Click](" not in message

    def it_has_no_link_when_the_target_has_none():
        target = TransactionalEmailLog.objects.create(to_email="x@example.com", subject="s", trigger_kind="t")
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, target=target)
        assert activity_link(activity) == ""
        assert activity_message(activity) == "Class published"


def describe_activity_name():
    def it_never_names_an_actor_by_email():
        user = User.objects.create_user(username="nameless@example.com", email="nameless@example.com")
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, actor=user)
        assert activity.who == "nameless@example.com"  # the admin feed is unchanged
        assert activity_name(activity) == f"Member #{user.member.pk}"
        assert "@" not in activity_message(activity)

    def it_names_an_account_with_no_member_row_by_its_id():
        user = User.objects.create_user(username="ghost@example.com", email="ghost@example.com")
        Member.objects.filter(user=user).delete()
        user = User.objects.get(pk=user.pk)
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, actor=user)
        assert activity_name(activity) == f"User #{user.pk}"

    def it_names_a_guest_registrant_without_their_email():
        registration = RegistrationFactory(first_name="", last_name="", email="guest@example.com")
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_REGISTRATION_CANCELLED, target=registration)
        assert activity.who == "guest@example.com"
        assert activity_name(activity) == f"Registration #{registration.pk}"

    def it_names_nobody_for_an_old_row_with_no_actor_rather_than_saying_not_recorded():
        booking = OrientationBookingFactory()
        activity = SiteActivity.log(SiteActivity.Kind.ORIENTATION_DECLINED, target=booking)
        assert activity_name(activity) == ""
        assert "Not recorded" not in activity_message(activity)

    def it_names_nobody_for_a_jobs_doing_even_when_the_target_has_a_name():
        registration = RegistrationFactory(first_name="Robin", last_name="Vale")
        activity = SiteActivity.log(
            SiteActivity.Kind.CLASS_REGISTRATION_CANCELLED, target=registration, payload={"automatic": True}
        )
        assert activity_name(activity) == ""

    def it_names_nobody_for_a_jobs_doing_rather_than_saying_system():
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, target=ClassOfferingFactory(title="Raku"))
        assert activity_name(activity) == ""
        assert "System" not in activity_message(activity)


def describe_post_text():
    @respx.mock
    def it_posts_plain_content_that_pings_nobody():
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        assert post_text(_WEBHOOK, "@everyone hello") is PostOutcome.SENT
        assert _posted(route) == [{"content": "@everyone hello", "allowed_mentions": {"parse": []}}]

    @respx.mock
    def it_is_off_for_a_blank_webhook():
        route = respx.route().mock(return_value=httpx.Response(204))
        assert post_text("", "hello") is PostOutcome.OFF
        assert not route.called

    @respx.mock
    def it_is_off_on_staging(settings):
        settings.IS_STAGING = True
        route = respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        assert post_text(_WEBHOOK, "hello") is PostOutcome.OFF
        assert not route.called

    @respx.mock
    @pytest.mark.parametrize("error", [httpx.ConnectError("no route"), httpx.ConnectTimeout("no answer")])
    def it_asks_for_a_retry_when_it_never_connected(error):
        respx.post(_WEBHOOK).mock(side_effect=error)
        assert post_text(_WEBHOOK, "hello") is PostOutcome.RETRY

    @respx.mock
    @pytest.mark.parametrize("status", [429, 502, 503])
    def it_asks_for_a_retry_on_a_status_that_says_discord_did_not_take_it(status):
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(status))
        assert post_text(_WEBHOOK, "hello") is PostOutcome.RETRY

    @respx.mock
    @pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("hung up")])
    def it_is_unsure_when_the_request_may_have_landed(error, caplog):
        respx.post(_WEBHOOK).mock(side_effect=error)
        with caplog.at_level(logging.WARNING, logger="core.events.discord"):
            assert post_text(_WEBHOOK, "hello") is PostOutcome.UNSURE
        assert [record.levelno for record in caplog.records if record.name == "core.events.discord"] == [
            logging.WARNING
        ]

    @respx.mock
    @pytest.mark.parametrize("status", [500, 504])
    def it_is_unsure_on_any_other_5xx(status, caplog):
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(status))
        with caplog.at_level(logging.WARNING, logger="core.events.discord"):
            assert post_text(_WEBHOOK, "hello") is PostOutcome.UNSURE
        assert "failed" in caplog.text

    @respx.mock
    @pytest.mark.parametrize("status", [400, 401, 404])
    def it_reports_any_other_status_as_a_refusal(status):
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(status, text="bad"))
        assert post_text(_WEBHOOK, "hello") is PostOutcome.REFUSED


def describe_site_settings():
    def it_defaults_the_activity_log_webhook_to_blank():
        assert SiteConfiguration.load().discord_activity_webhook_url == ""

    def it_edits_the_activity_log_webhook_on_the_site_settings_form():
        from hub.forms import SiteSettingsForm

        assert "discord_activity_webhook_url" in SiteSettingsForm.base_fields
        assert SiteSettingsForm.base_fields["discord_activity_webhook_url"].label == "Activity log webhook"


def describe_preferred_names_only():
    def _sam() -> Member:
        user = User.objects.create_user(
            username="sam", email="sam@example.com", first_name="Samantha", last_name="Rivera"
        )
        Member.objects.filter(user=user).update(preferred_name="Sam Rivera", full_legal_name="Samantha Rivera")
        return Member.objects.get(user=user)

    def _assert_preferred_only(message: str) -> None:
        assert "Sam Rivera" in message
        assert "Samantha" not in message
        assert "sam@example.com" not in message

    def it_names_the_actor_by_preferred_name_only():
        sam = _sam()
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, actor=sam.user)
        assert activity_message(activity) == "Class published · Sam Rivera"

    def it_names_an_orientations_member_by_preferred_name_only_while_the_feed_keeps_the_staff_label():
        sam = _sam()
        booking = OrientationBookingFactory(member=sam)
        activity = SiteActivity.log(SiteActivity.Kind.ORIENTATION_REQUESTED, actor=sam.user, target=booking)
        _assert_preferred_only(activity_message(activity))
        assert "Samantha Rivera" in activity.line.headline

    def it_names_a_reservations_member_by_preferred_name_only_while_the_feed_keeps_the_staff_label():
        sam = _sam()
        reservation = EquipmentReservationFactory(member=sam)
        activity = SiteActivity.log(SiteActivity.Kind.RESERVATION_CONFIRMED, actor=sam.user, target=reservation)
        _assert_preferred_only(activity_message(activity))
        assert "Samantha Rivera" in activity.line.headline

    def it_names_a_member_registrant_by_preferred_name_only():
        sam = _sam()
        registration = RegistrationFactory(member=sam, first_name="Samantha", last_name="Rivera")
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_REGISTRATION_CANCELLED, target=registration)
        _assert_preferred_only(activity_message(activity))

    def it_names_a_member_with_no_preferred_name_by_the_first_word_of_their_legal_name():
        user = User.objects.create_user(username="legal", email="legal@example.com")
        Member.objects.filter(user=user).update(preferred_name="", full_legal_name="  Quinn Ashdown ")
        member = Member.objects.get(user=user)
        activity = SiteActivity.log(SiteActivity.Kind.CLASS_PUBLISHED, actor=member.user)
        assert activity_message(activity) == "Class published · Quinn"

    def it_names_a_member_with_no_name_on_file_by_number():
        user = User.objects.create_user(username="unnamed", email="unnamed@example.com")
        Member.objects.filter(user=user).update(preferred_name="", full_legal_name="")
        member = Member.objects.get(user=user)
        assert member.activity_log_name == f"Member #{member.pk}"

    def it_never_names_a_member_by_an_invites_email_standing_in_as_their_legal_name():
        user = User.objects.create_user(username="invited", email="invited@example.com")
        Member.objects.filter(user=user).update(preferred_name="", full_legal_name="invited@example.com")
        member = Member.objects.get(user=user)
        assert member.activity_log_name == f"Member #{member.pk}"


# --- Class lines name their dates, and a burst folds into one message (#1379) ---------------

_MESSAGE_URL = f"{_WEBHOOK}/messages/m1"


def _runs(count: int, title: str = "Hand Embroidery 101") -> list[ClassOffering]:
    """``count`` runs of one class, a week apart from a fixed far future date, each with one session."""
    runs = [ClassOfferingFactory(title=title, slug=f"{slugify(title)}-{index}") for index in range(count)]
    first = runs[0]
    ClassOffering.objects.filter(pk__in=[run.pk for run in runs]).update(class_record=first.class_record)
    for index, run in enumerate(runs):
        start = datetime(2026, 12, 19, 18, tzinfo=UTC) + timedelta(weeks=index)
        ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=2))
    return [ClassOffering.objects.get(pk=run.pk) for run in runs]


def _discord() -> tuple[respx.Route, respx.Route]:
    """The webhook: a POST answers a message with id ``m1``, a PATCH of it answers 200."""
    post = respx.post(_WEBHOOK).mock(return_value=httpx.Response(200, json={"id": "m1"}))
    patch = respx.patch(_MESSAGE_URL).mock(return_value=httpx.Response(200, json={"id": "m1"}))
    return post, patch


def _row(kind: str, actor: User | None, run: models.Model, minutes: float = 0) -> SiteActivity:
    """An activity row about ``run``, written ``minutes`` after a fixed moment, not yet posted."""
    activity = SiteActivity.objects.create(kind=kind, actor=actor, target=run)
    SiteActivity.objects.filter(pk=activity.pk).update(created_at=_START + timedelta(minutes=minutes))
    return activity


_START = datetime(2026, 11, 27, 20, 44, tzinfo=UTC)
_NOW = datetime(2026, 11, 27, 21, 0, tzinfo=UTC)


@pytest.fixture
def in_2026():
    with patch("django.utils.timezone.now", return_value=_NOW):
        yield


def describe_date_label():
    def it_names_a_date_this_year_by_month_and_day(in_2026):
        assert date_label(datetime(2026, 12, 19, 18, tzinfo=UTC)) == "Dec 19"

    def it_adds_the_year_outside_the_current_one_with_no_comma(in_2026):
        assert date_label(datetime(2027, 1, 2, 22, tzinfo=UTC)) == "Jan 2 2027"

    def it_reads_the_day_in_pacific_time(in_2026):
        assert date_label(datetime(2027, 1, 13, 2, tzinfo=UTC)) == "Jan 12 2027"


def describe_run_dates():
    def it_lists_dates_in_date_order_whatever_order_the_runs_come_in(in_2026):
        runs = _runs(3)
        assert run_dates([runs[2].pk, runs[0].pk, runs[1].pk]) == "Dec 19, Dec 26, Jan 2 2027"

    def it_names_a_run_with_no_session_yet_after_the_dated_ones(in_2026):
        [run] = _runs(1)
        bare = ClassOfferingFactory()
        assert run_dates([bare.pk, run.pk]) == "Dec 19, no date"

    def it_lists_six_dates_then_says_how_many_more(in_2026):
        runs = _runs(8)
        listed = run_dates([run.pk for run in runs])
        assert listed.endswith(", +2 more")
        assert listed.count(",") == 6


def describe_class_lines():
    @respx.mock
    def it_names_the_runs_date_and_keeps_the_message_id(in_2026, settings):
        settings.MEMBER_BASE_URL = "https://members.example"
        _turn_on()
        post, _patch = _discord()
        [run] = _runs(1)
        activity = _row(SiteActivity.Kind.CLASS_APPROVED, _named("brooke", "Brooke"), run)
        post_activity.call(activity.pk)
        link = "https://members.example" + reverse("classes:teach_class_detail", args=[run.pk])
        assert (
            _posted(post)[0]["content"]
            == f"Class approved and published: Hand Embroidery 101 (Dec 19) · Brooke · [Link](<{link}>)"
        )
        assert post.calls.last.request.url.params["wait"] == "true"
        activity.refresh_from_db()
        assert activity.payload == {POSTED_KEY: True, MESSAGE_ID_KEY: "m1"}

    @respx.mock
    def it_leaves_registration_lines_one_per_seat_with_no_dates(in_2026):
        _turn_on()
        post, patch_route = _discord()
        runs = _runs(2)
        user = _named("juno", "Juno")
        for index, run in enumerate(runs):
            seat = RegistrationFactory(class_offering=run, member=user.member)
            post_activity.call(_row(SiteActivity.Kind.CLASS_REGISTERED, user, seat, minutes=index).pk)
        assert post.call_count == 2
        assert not patch_route.called
        assert all("(" not in str(body["content"]).split(" · ")[0] for body in _posted(post))


def describe_folding():
    @respx.mock
    def it_folds_four_approvals_of_one_class_into_one_edited_message(in_2026):
        _turn_on()
        post, patch_route = _discord()
        runs = _runs(4)
        brooke = _named("brooke", "Brooke")
        rows = [_row(SiteActivity.Kind.CLASS_APPROVED, brooke, run, minutes=index) for index, run in enumerate(runs)]
        for row in rows:
            post_activity.call(row.pk)
        assert post.call_count == 1
        assert patch_route.call_count == 3
        assert _posted(patch_route)[-1]["content"].startswith(
            "Class approved and published: Hand Embroidery 101 (Dec 19, Dec 26, Jan 2 2027, Jan 9 2027) · Brooke · [Link](<"
        )
        assert _posted(patch_route)[-1]["allowed_mentions"] == {"parse": []}
        rows[3].refresh_from_db()
        assert rows[3].payload == {POSTED_KEY: True, FOLDED_INTO_KEY: rows[0].pk}

    @respx.mock
    def it_folds_a_line_exactly_thirty_minutes_after_the_first(in_2026):
        _turn_on()
        post, patch_route = _discord()
        runs = _runs(2)
        sharon = _named("sharon", "Sharon")
        post_activity.call(_row(SiteActivity.Kind.CLASS_SUBMITTED, sharon, runs[0]).pk)
        post_activity.call(_row(SiteActivity.Kind.CLASS_SUBMITTED, sharon, runs[1], minutes=30).pk)
        assert (post.call_count, patch_route.call_count) == (1, 1)

    @respx.mock
    def it_posts_a_new_line_past_the_window(in_2026):
        _turn_on()
        post, patch_route = _discord()
        runs = _runs(2)
        sharon = _named("sharon", "Sharon")
        post_activity.call(_row(SiteActivity.Kind.CLASS_SUBMITTED, sharon, runs[0]).pk)
        post_activity.call(_row(SiteActivity.Kind.CLASS_SUBMITTED, sharon, runs[1], minutes=30 + 1 / 60).pk)
        assert (post.call_count, patch_route.call_count) == (2, 0)
        assert _posted(post)[1]["content"].startswith("Class submitted: Hand Embroidery 101 (Dec 26) · Sharon")

    @respx.mock
    def it_counts_the_window_from_the_first_line_not_the_last_fold(in_2026):
        _turn_on()
        post, patch_route = _discord()
        runs = _runs(3)
        sharon = _named("sharon", "Sharon")
        for index, minutes in enumerate((0, 20, 40)):
            post_activity.call(_row(SiteActivity.Kind.CLASS_SUBMITTED, sharon, runs[index], minutes=minutes).pk)
        assert (post.call_count, patch_route.call_count) == (2, 1)

    @respx.mock
    @pytest.mark.parametrize("what_differs", ["actor", "class", "kind", "no actor"])
    def it_posts_its_own_line_when_anything_but_the_date_differs(what_differs, in_2026):
        _turn_on()
        post, patch_route = _discord()
        runs = _runs(2)
        brooke = _named("brooke", "Brooke")
        first_actor = None if what_differs == "no actor" else brooke
        post_activity.call(_row(SiteActivity.Kind.CLASS_APPROVED, first_actor, runs[0]).pk)
        second = {
            "actor": (SiteActivity.Kind.CLASS_APPROVED, _named("felix", "Felix"), runs[1]),
            "class": (SiteActivity.Kind.CLASS_APPROVED, brooke, _runs(1, title="Raku Firing")[0]),
            "kind": (SiteActivity.Kind.CLASS_CANCELLED, brooke, runs[1]),
            "no actor": (SiteActivity.Kind.CLASS_APPROVED, None, runs[1]),
        }[what_differs]
        post_activity.call(_row(*second, minutes=1).pk)
        assert (post.call_count, patch_route.call_count) == (2, 0)

    @respx.mock
    def it_posts_its_own_line_when_the_first_has_no_message_id(in_2026, caplog):
        _turn_on()
        post = respx.post(_WEBHOOK).mock(return_value=httpx.Response(200, text="not json"))
        runs = _runs(2)
        brooke = _named("brooke", "Brooke")
        with caplog.at_level(logging.WARNING, logger="core.events.discord"):
            post_activity.call(_row(SiteActivity.Kind.CLASS_APPROVED, brooke, runs[0]).pk)
        assert "carried no message id" in caplog.text
        post_activity.call(_row(SiteActivity.Kind.CLASS_APPROVED, brooke, runs[1], minutes=1).pk)
        assert post.call_count == 2

    @respx.mock
    def it_names_every_run_an_approval_split_off_in_the_first_line(in_2026):
        _turn_on()
        post, _patch = _discord()
        runs = _runs(3)
        brooke = _named("brooke", "Brooke")
        approval = _row(SiteActivity.Kind.CLASS_APPROVED, brooke, runs[0])
        for run in runs:
            split = _row(SiteActivity.Kind.CLASS_PUBLISHED, brooke, run)
            SiteActivity.objects.filter(pk=split.pk).update(payload={OFF_LOG_KEY: True})
        post_activity.call(approval.pk)
        assert _posted(post)[0]["content"].startswith(
            "Class approved and published: Hand Embroidery 101 (Dec 19, Dec 26, Jan 2 2027) · Brooke"
        )


def describe_a_failed_edit():
    @pytest.fixture
    def queued(monkeypatch):
        calls: list[tuple[int, int]] = []
        monkeypatch.setattr(
            "core.activity_log.enqueue_at_on_commit",
            lambda task, run_after, activity_id, attempt: calls.append((activity_id, attempt)),
        )
        return calls

    def _two_approvals() -> tuple[SiteActivity, SiteActivity]:
        runs = _runs(2)
        brooke = _named("brooke", "Brooke")
        first = _row(SiteActivity.Kind.CLASS_APPROVED, brooke, runs[0])
        post_activity.call(first.pk)
        return first, _row(SiteActivity.Kind.CLASS_APPROVED, brooke, runs[1], minutes=1)

    @respx.mock
    def it_retries_an_edit_discord_did_not_take_and_posts_nothing_new(in_2026, queued):
        _turn_on()
        post = respx.post(_WEBHOOK).mock(return_value=httpx.Response(200, json={"id": "m1"}))
        patch_route = respx.patch(_MESSAGE_URL).mock(side_effect=[httpx.Response(503), httpx.Response(200)])
        _first, second = _two_approvals()
        post_activity.call(second.pk)
        second.refresh_from_db()
        assert second.payload == {}
        assert queued == [(second.pk, 2)]
        post_activity.call(second.pk, 2)
        assert (post.call_count, patch_route.call_count) == (1, 2)
        second.refresh_from_db()
        assert FOLDED_INTO_KEY in second.payload

    @respx.mock
    @pytest.mark.parametrize(
        "answer",
        [httpx.Response(404, text="Unknown Message"), httpx.ReadTimeout("slow")],
        ids=["refused", "unsure"],
    )
    def it_posts_nothing_more_when_an_edit_fails_otherwise(answer, in_2026, queued):
        _turn_on()
        post = respx.post(_WEBHOOK).mock(return_value=httpx.Response(200, json={"id": "m1"}))
        if isinstance(answer, Exception):
            respx.patch(_MESSAGE_URL).mock(side_effect=answer)
        else:
            respx.patch(_MESSAGE_URL).mock(return_value=answer)
        _first, second = _two_approvals()
        post_activity.call(second.pk)
        post_activity.call(second.pk)
        assert post.call_count == 1
        assert queued == []
        second.refresh_from_db()
        assert second.payload[POSTED_KEY] is True


def describe_edit_text():
    @respx.mock
    def it_patches_the_message_keeping_the_webhooks_thread():
        route = respx.patch(f"{_WEBHOOK}/messages/42").mock(return_value=httpx.Response(200))
        assert edit_text(f"{_WEBHOOK}?thread_id=7", "42", "hello") is PostOutcome.SENT
        assert route.calls.last.request.url.params["thread_id"] == "7"

    def it_sends_nothing_with_a_blank_webhook():
        assert edit_text("", "42", "hello") is PostOutcome.OFF

    @respx.mock
    def it_answers_a_blank_id_when_discord_answers_with_no_body():
        respx.post(_WEBHOOK).mock(return_value=httpx.Response(204))
        assert send_text(_WEBHOOK, "hello") == TextPost(PostOutcome.SENT)
