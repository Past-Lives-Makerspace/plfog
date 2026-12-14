"""Specs for production error alerts to the leadership errors channel (#1693, core/error_alerts.py)."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import respx
from django.db import OperationalError, connection
from django.http import HttpRequest, HttpResponse
from django.test import Client
from django.urls import include, path

from core import error_alerts
from core.error_alerts import (
    ErrorAlertHandler,
    _current_request,
    _own_frame,
    app_frame,
    build_alert,
    installed_handler,
)
from core.events.discord import PostOutcome
from core.models import ErrorAlertFingerprint
from tests.membership.factories import UserFactory

pytestmark = pytest.mark.django_db

WEBHOOK = "https://discord.example/api/webhooks/1/alerts"
NOW = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
LOG = logging.getLogger("classes.spec_alerts")


def _boom(request: HttpRequest) -> HttpResponse:
    raise ValueError("Kiln 3 has no shelf")


def _caught(request: HttpRequest) -> HttpResponse:
    LOG.error("Eventbrite push failed for class %s", 673)
    return HttpResponse("ok")


urlpatterns = [
    path("spec-boom/", _boom),
    path("spec-caught/", _caught),
    path("", include("plfog.urls")),
]


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    error_alerts._memory.clear()
    error_alerts._overflow.clear()
    yield
    error_alerts._memory.clear()
    error_alerts._overflow.clear()


@pytest.fixture()
def inline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the background post on the calling thread, so a spec sees it before it asserts."""
    monkeypatch.setattr(error_alerts, "run_in_background", lambda job: job())


@pytest.fixture()
def webhook(settings, inline: None) -> Iterator[respx.Route]:
    settings.ERROR_ALERTS_WEBHOOK_URL = WEBHOOK
    with respx.mock(assert_all_called=False) as mock:
        yield mock.post(WEBHOOK).mock(return_value=httpx.Response(204))


@pytest.fixture()
def at(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Set the time an error happens."""

    def set_now(now: datetime) -> None:
        monkeypatch.setattr(error_alerts.timezone, "now", lambda: now)

    set_now(NOW)
    return set_now


def _posted(route: respx.Route) -> list[str]:
    """Each posted message, with Discord's markdown escapes taken out so specs read plainly."""
    return [json.loads(call.request.content)["content"].replace("\\", "") for call in route.calls]


def _record(
    msg: str = "Push failed", *, name: str = "classes.models", exc: BaseException | None = None
) -> logging.LogRecord:
    exc_info = (type(exc), exc, exc.__traceback__) if exc is not None else None
    return logging.LogRecord(name, logging.ERROR, "/elsewhere/lib.py", 10, msg, (), exc_info, func="push")


def describe_wiring():
    def it_puts_the_handler_on_root_and_on_each_logger_that_does_not_propagate():
        assert isinstance(installed_handler(), ErrorAlertHandler)
        for name in ("django", "django.request", "airtable_sync"):
            assert any(isinstance(h, ErrorAlertHandler) for h in logging.getLogger(name).handlers), name

    def it_finds_no_handler_when_root_has_none(monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(logging.getLogger(), "handlers", [])

        assert installed_handler() is None


def describe_an_unhandled_500():
    def it_posts_type_message_method_path_user_pk_app_frame_and_environment(webhook: respx.Route, settings):
        settings.ROOT_URLCONF = __name__
        user = UserFactory(email="private@example.com")
        client = Client(raise_request_exception=False)
        client.force_login(user)

        response = client.get("/spec-boom/")

        assert response.status_code == 500
        [message] = _posted(webhook)
        assert "**ValueError in django.request** (" in message
        assert f"({settings.ENVIRONMENT})" in message
        assert f"GET /spec-boom/, user {user.pk}" in message
        assert "ValueError: Kiln 3 has no shelf" in message
        assert "core/spec/error_alerts_spec.py, line" in message
        assert "in _boom" in message
        assert "private@example.com" not in message
        assert user.username not in message

    def it_never_carries_post_data_cookies_or_headers(webhook: respx.Route, settings):
        settings.ROOT_URLCONF = __name__
        client = Client(raise_request_exception=False, HTTP_X_SECRET_HEADER="hdr-9931")
        client.cookies["sessionid"] = "cookie-4417"

        client.post("/spec-boom/?token=query-5512", {"door_code": "8812"})

        [message] = _posted(webhook)
        assert "POST /spec-boom/" in message
        for secret in ("8812", "door_code", "cookie-4417", "hdr-9931", "query-5512"):
            assert secret not in message


def describe_a_caught_logger_error():
    def it_names_method_and_path_inside_a_request(webhook: respx.Route, settings):
        settings.ROOT_URLCONF = __name__

        Client().get("/spec-caught/")

        [message] = _posted(webhook)
        assert "**ERROR in classes.spec_alerts**" in message
        assert "GET /spec-caught/" in message
        assert "Eventbrite push failed for class 673" in message
        assert ", user" not in message
        assert _current_request.get() is None

    def it_omits_method_and_path_in_a_cron(webhook: respx.Route):
        LOG.error("Eventbrite push failed for class %s", 673)

        [message] = _posted(webhook)
        assert "Eventbrite push failed for class 673" in message
        assert "GET " not in message
        assert "core/spec/error_alerts_spec.py, line" in message

    def it_posts_from_the_airtable_pull_logger_which_does_not_propagate(webhook: respx.Route):
        logging.getLogger("airtable_sync").error("Airtable pull failed: %s", "timeout")

        assert "Airtable pull failed: timeout" in _posted(webhook)[0]

    def it_redacts_an_email_logged_as_an_argument(webhook: respx.Route):
        LOG.error("Mailchimp signup opt-in failed for %s; account stands.", "first.last+tag@example.co.uk")

        [message] = _posted(webhook)
        assert "Mailchimp signup opt-in failed for [email]; account stands." in message
        assert "example.co.uk" not in message
        assert "first.last" not in message

    def it_redacts_an_email_in_the_exception_text(webhook: respx.Route):
        try:
            raise ValueError(
                "duplicate key value violates unique constraint DETAIL: Key (email)=(member@example.com) exists."
            )
        except ValueError:
            LOG.exception("Signup failed")

        [message] = _posted(webhook)
        assert "Key (email)=([email]) exists." in message
        assert "member@example.com" not in message

    def it_cuts_a_long_message_to_300_characters(webhook: respx.Route):
        LOG.error("x" * 400)

        [message] = _posted(webhook)
        assert "x" * 299 + "…" in message
        assert "x" * 300 not in message


def describe_posting_off_the_calling_thread():
    def it_returns_before_the_post_finishes_and_posts_from_its_own_thread(settings, monkeypatch: pytest.MonkeyPatch):
        settings.ERROR_ALERTS_WEBHOOK_URL = WEBHOOK
        release = threading.Event()
        posted_from: list[str] = []
        threads: list[threading.Thread] = []
        real = error_alerts.run_in_background

        def slow_deliver(alert: error_alerts.Alert) -> None:
            posted_from.append(threading.current_thread().name)
            release.wait(5)

        monkeypatch.setattr(error_alerts, "deliver", slow_deliver)
        monkeypatch.setattr(error_alerts, "run_in_background", lambda job: threads.append(real(job)))

        LOG.error("Slow Discord")

        assert threads[0].is_alive()
        release.set()
        threads[0].join(5)
        assert posted_from == ["error-alert"]
        assert not threads[0].daemon

    def it_logs_a_discord_failure_at_warning_and_never_loops(webhook: respx.Route, caplog: pytest.LogCaptureFixture):
        webhook.mock(return_value=httpx.Response(500, text="down"))

        LOG.error("Something broke")

        assert webhook.call_count == 1
        assert any(r.levelno == logging.WARNING and r.name == "core.events.discord" for r in caplog.records)

    def it_never_alerts_on_what_it_logs_while_sending(webhook: respx.Route, monkeypatch: pytest.MonkeyPatch):
        calls: list[str] = []

        def noisy_post(url: str, content: str) -> PostOutcome:
            calls.append(content)
            LOG.error("logged while sending")
            return PostOutcome.SENT

        monkeypatch.setattr("core.events.discord.post_text", noisy_post)

        LOG.error("First")

        assert len(calls) == 1

    def it_logs_an_unexpected_failure_at_warning_and_frees_its_slot(
        settings, inline: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        settings.ERROR_ALERTS_WEBHOOK_URL = WEBHOOK

        def broken(alert: error_alerts.Alert) -> None:
            raise RuntimeError("bug in the alert")

        monkeypatch.setattr(error_alerts, "deliver", broken)

        LOG.error("Original")

        assert any(r.levelno == logging.WARNING and "could not be sent" in r.getMessage() for r in caplog.records)
        _assert_all_slots_free()

    def it_never_raises_into_the_caller(webhook: respx.Route, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(logging, "raiseExceptions", False)

        LOG.error("%s and %s", "only one")

        assert webhook.call_count == 0

    def it_frees_the_slot_when_a_thread_cannot_start(settings, monkeypatch: pytest.MonkeyPatch):
        settings.ERROR_ALERTS_WEBHOOK_URL = WEBHOOK
        monkeypatch.setattr(logging, "raiseExceptions", False)

        def no_threads(job: Callable[[], None]) -> threading.Thread:
            raise RuntimeError("can't create new thread at interpreter shutdown")

        monkeypatch.setattr(error_alerts, "run_in_background", no_threads)

        LOG.error("At shutdown")

        _assert_all_slots_free()

    def it_counts_errors_past_the_in_flight_cap_into_the_next_alert(webhook: respx.Route):
        for _ in range(error_alerts.MAX_IN_FLIGHT):
            assert error_alerts._in_flight.acquire(blocking=False)
        try:
            LOG.error("Storm")
        finally:
            for _ in range(error_alerts.MAX_IN_FLIGHT):
                error_alerts._in_flight.release()
        assert webhook.call_count == 0

        LOG.error("Storm")

        assert "Seen 1 more time since the last alert." in _posted(webhook)[0]


def _assert_all_slots_free() -> None:
    taken = [error_alerts._in_flight.acquire(blocking=False) for _ in range(error_alerts.MAX_IN_FLIGHT)]
    for _ in range(sum(taken)):
        error_alerts._in_flight.release()
    assert all(taken)


def describe_the_six_hour_throttle():
    def it_posts_once_then_counts_the_same_error_with_other_arguments(webhook: respx.Route, at):
        LOG.error("Eventbrite push failed for class %s", 673)
        LOG.error("Eventbrite push failed for class %s", 674)

        assert webhook.call_count == 1
        row = ErrorAlertFingerprint.objects.get()
        assert row.seen_since_post == 1

    def it_posts_again_after_six_hours_with_how_many_more_times(webhook: respx.Route, at):
        LOG.error("Eventbrite push failed for class %s", 673)
        at(NOW + timedelta(hours=1))
        LOG.error("Eventbrite push failed for class %s", 673)
        LOG.error("Eventbrite push failed for class %s", 673)
        at(NOW + timedelta(hours=6))

        LOG.error("Eventbrite push failed for class %s", 673)

        assert webhook.call_count == 2
        assert _posted(webhook)[1].endswith("Seen 2 more times since the last alert.")

    def it_keeps_different_exception_types_apart(webhook: respx.Route):
        for exc in (ValueError("a"), KeyError("b")):
            try:
                raise exc
            except (ValueError, KeyError):
                LOG.exception("Sync failed")

        assert webhook.call_count == 2
        assert ErrorAlertFingerprint.objects.count() == 2


def describe_when_the_database_is_down():
    @pytest.fixture()
    def no_database() -> Iterator[None]:
        """Every query on the fingerprint table fails the way a refused connection does; the real claim runs."""

        def refuse(execute, sql, params, many, context):
            if "core_erroralertfingerprint" in sql:
                raise OperationalError("connection refused")
            return execute(sql, params, many, context)

        with connection.execute_wrapper(refuse):
            yield

    def it_still_posts_and_throttles_in_memory(webhook: respx.Route, no_database: None, at):
        LOG.error("Database unreachable")
        LOG.error("Database unreachable")
        assert webhook.call_count == 1

        at(NOW + timedelta(hours=6))
        LOG.error("Database unreachable")

        assert webhook.call_count == 2
        assert _posted(webhook)[1].endswith("Seen 1 more time since the last alert.")


def describe_what_never_posts():
    @pytest.mark.parametrize(
        "name",
        ["django.security.DisallowedHost", "core.error_alerts", "core.events.discord", "httpx", "httpcore.connection"],
    )
    def it_skips_bad_hosts_and_its_own_loggers(webhook: respx.Route, name: str):
        logging.getLogger(name).error("Invalid HTTP_HOST header")

        assert webhook.call_count == 0

    def it_posts_nothing_while_the_webhook_is_blank(settings, inline: None):
        settings.ERROR_ALERTS_WEBHOOK_URL = ""
        with respx.mock(assert_all_called=False) as mock:
            route = mock.post(WEBHOOK)

            LOG.error("Local dev error")

        assert route.call_count == 0
        assert not ErrorAlertFingerprint.objects.exists()

    def it_skips_warnings(webhook: respx.Route):
        LOG.warning("Discord answered 429")

        assert webhook.call_count == 0


def describe_build_alert():
    def it_falls_back_to_where_the_record_was_logged_when_the_traceback_is_not_ours(settings):
        record = _record(exc=ValueError("never raised"))
        record.pathname = str(Path(settings.BASE_DIR) / "classes" / "eventbrite.py")

        alert = build_alert(record, None)

        assert "classes/eventbrite.py, line 10, in push" in alert.body

    def it_names_no_frame_when_nothing_is_ours():
        alert = build_alert(_record(), None)

        assert "line" not in alert.body
        assert alert.label == "ERROR in classes.models"

    def it_skips_library_frames_for_the_innermost_frame_of_ours():
        try:
            json.loads("{")
        except ValueError as exc:
            frame = app_frame(_record(exc=exc), exc)

        assert frame is not None
        assert frame.path == "core/spec/error_alerts_spec.py"
        assert frame.function == "it_skips_library_frames_for_the_innermost_frame_of_ours"

    def it_treats_an_installed_package_inside_the_repo_as_not_ours():
        base = Path("/app")

        assert _own_frame(base, "/app/.venv/lib/python3.14/site-packages/httpx/_client.py", 1, "send") is None
        assert _own_frame(base, "/app/core/tasks.py", 7, "run") == error_alerts.AppFrame("core/tasks.py", 7, "run")

    def it_cuts_a_long_path():
        request = HttpRequest()
        request.method = "GET"
        request.path = "/" + "p" * 400

        alert = build_alert(_record(), request)

        assert "p" * 198 + "…" in alert.body
        assert "p" * 200 not in alert.body

    def it_leaves_the_count_off_the_first_alert():
        alert = build_alert(_record(), None)

        assert alert.text(0) == alert.body


def describe_send_now():
    def it_posts_on_the_calling_thread_and_says_what_discord_answered(webhook: respx.Route):
        handler = installed_handler()
        assert handler is not None

        assert handler.send_now(_record("Direct")) == PostOutcome.SENT
        assert webhook.call_count == 1

    def it_says_none_when_the_throttle_keeps_it_quiet(webhook: respx.Route):
        handler = ErrorAlertHandler()
        handler.send_now(_record("Direct"))

        assert handler.send_now(_record("Direct")) is None
        assert webhook.call_count == 1
