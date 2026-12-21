"""Specs for the worker timeout alert: gunicorn's ``worker_abort`` hook posts to the errors channel."""

from __future__ import annotations

import logging
import runpy
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx
from django.conf import settings as django_settings
from django.http import HttpRequest

from core import error_alerts
from core.error_alerts import _current_request, alert_worker_timeout, redact_path, run_and_wait, timeout_record
from core.models import ErrorAlertFingerprint

pytestmark = pytest.mark.django_db

WEBHOOK = "https://discord.example/api/webhooks/1/alerts"
# Shaped like secrets.token_urlsafe(32); not a real token.
TOKEN = "Zk3_q9XfakeReviewToken0aB1cD2eF3gH4iJ5kL6m"
CONF = Path(django_settings.BASE_DIR) / "gunicorn.conf.py"


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    error_alerts._memory.clear()
    error_alerts._overflow.clear()
    yield
    error_alerts._memory.clear()
    error_alerts._overflow.clear()


@pytest.fixture()
def waited(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Run the bounded post inline, so a spec sees it before it asserts, and record the bound."""
    bounds: list[float] = []

    def inline(job: Callable[[], None], seconds: float) -> None:
        bounds.append(seconds)
        job()

    monkeypatch.setattr(error_alerts, "run_and_wait", inline)
    return bounds


@pytest.fixture()
def webhook(settings, waited: list[float]) -> Iterator[respx.Route]:
    settings.ERROR_ALERTS_WEBHOOK_URL = WEBHOOK
    with respx.mock(assert_all_called=False) as mock:
        yield mock.post(WEBHOOK).mock(return_value=httpx.Response(204))


@pytest.fixture()
def serving() -> Iterator[None]:
    """The request the timed-out worker was serving: a POST to a class review link."""
    request = HttpRequest()
    request.method = "POST"
    request.path = f"/classes/review/{TOKEN}/"
    token = _current_request.set(request)
    yield
    _current_request.reset(token)


def _posted(route: respx.Route) -> str:
    import json

    return str(json.loads(route.calls.last.request.content)["content"])


def describe_alert_worker_timeout():
    def it_posts_the_timed_out_request_once(webhook: respx.Route, serving: None, waited: list[float]):
        alert_worker_timeout(30)

        assert webhook.call_count == 1
        content = _posted(webhook)
        assert "Worker timeout: the request ran past 30 seconds and the worker was stopped" in content
        assert "POST /classes/review/[token]/" in content
        assert "tests/core/worker\\_timeout\\_alert\\_spec.py" in content
        assert waited == [error_alerts.TIMEOUT_POST_SECONDS]

    def it_never_posts_the_review_token(webhook: respx.Route, serving: None):
        alert_worker_timeout(30)

        assert TOKEN not in _posted(webhook)
        assert TOKEN.replace("_", "\\_") not in _posted(webhook)

    def it_posts_without_a_request_line_when_none_was_being_served(webhook: respx.Route):
        alert_worker_timeout(30)

        assert webhook.call_count == 1
        assert "POST" not in _posted(webhook)

    def it_sends_nothing_when_the_webhook_is_blank(settings, waited: list[float], serving: None):
        settings.ERROR_ALERTS_WEBHOOK_URL = ""

        with respx.mock(assert_all_called=False) as mock:
            route = mock.route().mock(return_value=httpx.Response(204))
            alert_worker_timeout(30)

        assert not route.called
        assert waited == []
        assert not ErrorAlertFingerprint.objects.exists()

    def it_stays_quiet_for_the_same_timeout_within_the_window(webhook: respx.Route, serving: None):
        for _ in range(3):
            alert_worker_timeout(30)

        assert webhook.call_count == 1
        row = ErrorAlertFingerprint.objects.get()
        assert row.label == "ERROR in gunicorn.error"
        assert row.seen_since_post == 2

    def it_never_raises_when_building_the_alert_fails(
        webhook: respx.Route, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        def broken(*args: object) -> None:
            raise RuntimeError("no alert")

        monkeypatch.setattr(error_alerts, "build_alert", broken)

        with caplog.at_level(logging.WARNING, logger="core.error_alerts"):
            alert_worker_timeout(30)

        assert not webhook.called
        assert "Worker timeout alert could not be sent" in caplog.text

    def it_never_raises_when_the_post_fails(
        webhook: respx.Route, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ):
        def broken(alert: error_alerts.Alert) -> None:
            raise RuntimeError("discord down")

        monkeypatch.setattr(error_alerts, "deliver", broken)

        with caplog.at_level(logging.WARNING, logger="core.error_alerts"):
            alert_worker_timeout(30)

        assert "could not be sent" in caplog.text


def describe_timeout_record():
    def it_places_the_record_where_the_request_was_stuck_skipping_the_hook():
        base = Path(django_settings.BASE_DIR)
        stack = traceback.StackSummary.from_list(
            [
                (str(base / "classes/views.py"), 120, "class_review", None),
                (str(base / "gunicorn.conf.py"), 20, "worker_abort", None),
                (str(base / "core/error_alerts.py"), 300, "alert_worker_timeout", None),
            ]
        )

        record = timeout_record(30, stack)

        assert (record.pathname, record.lineno, record.funcName) == (
            str(base / "classes/views.py"),
            120,
            "class_review",
        )
        assert record.name == "gunicorn.error"
        assert record.levelno == logging.ERROR

    def it_has_no_frame_when_none_of_the_stack_is_ours():
        stack = traceback.StackSummary.from_list([("/usr/lib/python3/socket.py", 7, "recv", None)])

        record = timeout_record(30, stack)

        assert (record.pathname, record.lineno, record.funcName) == ("", 0, "")


def describe_run_and_wait():
    def it_runs_the_job_on_another_thread():
        ran: list[str] = []

        run_and_wait(lambda: ran.append(threading.current_thread().name), 5)

        assert ran == ["error-alert-timeout"]

    def it_stops_waiting_after_the_bound():
        release = threading.Event()
        started = time.monotonic()

        run_and_wait(lambda: release.wait(5), 0.05)

        assert time.monotonic() - started < 2
        release.set()


def describe_redact_path():
    def it_replaces_a_review_token():
        assert redact_path(f"/classes/review/{TOKEN}/messages/") == "/classes/review/[token]/messages/"

    def it_replaces_a_signed_value():
        assert redact_path("/hub/email/stop/MTIz:1vXyZa:abcDEFghiJKLmnoPQR/") == "/hub/email/stop/[token]/"

    def it_keeps_slugs_ids_and_long_words():
        for path in (
            "/hub/equipment/laser-cutter-2026/manage/",
            "/classes/673/",
            "/" + "p" * 40,
            "/hub/guilds/metalsmithing-and-jewelry/",
        ):
            assert redact_path(path) == path

    def it_redacts_the_path_of_an_ordinary_error_alert():
        request = HttpRequest()
        request.method = "GET"
        request.path = f"/classes/review/{TOKEN}/preview/"
        record = logging.LogRecord("classes.views", logging.ERROR, __file__, 1, "boom", (), None)

        alert = error_alerts.build_alert(record, request)

        assert "GET /classes/review/[token]/preview/" in alert.body
        assert TOKEN not in alert.body


def describe_gunicorn_worker_abort():
    def it_alerts_with_the_worker_timeout(monkeypatch: pytest.MonkeyPatch):
        seen: list[int] = []
        monkeypatch.setattr(error_alerts, "alert_worker_timeout", seen.append)
        hook = runpy.run_path(str(CONF))["worker_abort"]

        hook(SimpleNamespace(cfg=SimpleNamespace(timeout=30)))

        assert seen == [30]

    def it_never_raises(monkeypatch: pytest.MonkeyPatch):
        def broken(timeout: int) -> None:
            raise RuntimeError("no alert")

        monkeypatch.setattr(error_alerts, "alert_worker_timeout", broken)
        hook = runpy.run_path(str(CONF))["worker_abort"]

        hook(SimpleNamespace(cfg=SimpleNamespace(timeout=30)))
