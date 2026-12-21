"""Production errors post to the leadership errors channel on Discord (#1693).

``LOGGING`` imports this module before the app registry is ready, so anything that reaches the
models (``core.events``, ``core.models``) is imported inside the function that needs it.

:class:`ErrorAlertHandler` is a ``logging.Handler`` installed at ERROR on the root logger and on
the loggers that do not propagate (``plfog/settings.py`` ``LOGGING``), so an unhandled 500 (logged
by ``django.request``) and every caught ``logger.error`` on the web service and both crons reach it.

What it does with a record, in order:

1. Nothing when ``ERROR_ALERTS_WEBHOOK_URL`` is blank (local dev, tests), for
   ``django.security.DisallowedHost``, and for records from this module, the Discord helper and
   the HTTP client, so a failed post can never alert about itself.
2. On the calling thread, builds the message: error type, the message cut to 300 characters
   with email addresses replaced by ``[email]``,
   method and path, the user pk when the user was already loaded, the innermost frame in our own
   code, and the environment. Never a request body, POST data, cookies, headers or locals.
3. Off the calling thread, asks :class:`core.models.ErrorAlertFingerprint` whether this kind of
   error has posted in the last 6 hours (an in-memory window per process when the database is
   down), and posts through :func:`core.events.discord.post_text`, which never raises and logs a
   failure at warning.

The fingerprint groups recurring errors: logger name, the message template (``record.msg``, not
the formatted arguments), exception type and the innermost app frame's file and function (not
its line, so a deploy that shifts lines does not regroup).

A request that runs past gunicorn's worker timeout never reaches the handler: the worker is
stopped with ``SystemExit``, which Django does not log, and gunicorn logs it on a logger that does
not propagate. ``gunicorn.conf.py``'s ``worker_abort`` hook calls :func:`alert_worker_timeout`
instead, which posts before the worker exits, through the same message, throttle and post.

A path segment that looks like a secret (a review link's token) is posted as ``[token]``.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import traceback
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from django.conf import settings
from django.db import DatabaseError, connections
from django.utils import timezone

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

    from core.events.discord import PostOutcome

logger = logging.getLogger(__name__)

#: The quiet time after an alert posts: the same error posts again at most this often.
WINDOW = timedelta(hours=6)
#: The longest message or exception text an alert carries.
TEXT_LIMIT = 300
#: The longest path an alert carries.
PATH_LIMIT = 200
#: Discord refuses a message over 2000 characters.
ALERT_LIMIT = 1900
#: At most this many alerts post at once per process; more are counted toward the next one.
MAX_IN_FLIGHT = 8

#: Loggers that never alert: a bad Host header is a scanner, not a bug.
SKIPPED_LOGGERS = ("django.security.DisallowedHost",)
#: Loggers that never alert because a failed post logs through them: alerting would loop.
OWN_LOGGERS = ("core.error_alerts", "core.events.discord", "httpx", "httpcore")

#: How long a timed-out worker waits for its alert. Gunicorn's arbiter sends SIGKILL at its next
#: check, about a second after SIGABRT, so a longer wait would only be cut short.
TIMEOUT_POST_SECONDS = 0.8
#: Files whose frames are the alert's own machinery, never where a timed-out request was stuck.
TIMEOUT_HOOK_FILES = ("core/error_alerts.py", "gunicorn.conf.py")

#: Anything shaped like an email address, scrubbed out of the message and exception text.
_EMAIL_RE = re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)+")
#: The path segments a long segment may be and still be posted: lowercase words, or a slug of short parts.
_PLAIN_SEGMENT_RE = re.compile(r"[a-z]+|[a-z0-9]{1,15}(?:-[a-z0-9]{1,15})*")
#: A path segment at least this long that is not plain is posted as ``[token]``.
SECRET_SEGMENT_LENGTH = 16

_current_request: ContextVar[HttpRequest | None] = ContextVar("error_alert_request", default=None)
_lock = threading.Lock()
_in_flight = threading.BoundedSemaphore(MAX_IN_FLIGHT)
#: Occurrences dropped while ``MAX_IN_FLIGHT`` alerts were posting, by fingerprint.
_overflow: Counter[str] = Counter()
#: The fallback throttle when the database is down: fingerprint -> (last posted, seen since).
_memory: dict[str, tuple[datetime, int]] = {}
#: Set while this thread is sending an alert, so anything it logs is not alerted again.
_sending = threading.local()


class AppFrame(NamedTuple):
    """Where in our own code an error happened."""

    path: str
    line: int
    function: str


@dataclass(frozen=True)
class Alert:
    """One error, ready to post: everything but the "seen N more times" line."""

    fingerprint: str
    label: str
    body: str
    occurred_at: datetime

    def text(self, seen: int) -> str:
        """The message to post, saying how many more times it happened since the last alert."""
        if not seen:
            return self.body
        times = "time" if seen == 1 else "times"
        return _cut(f"{self.body}\nSeen {seen} more {times} since the last alert.", ALERT_LIMIT)


class ErrorAlertRequestMiddleware:
    """Remember the request being served, so a caught ``logger.error`` can name its method and path."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        token = _current_request.set(request)
        try:
            return self.get_response(request)
        finally:
            _current_request.reset(token)


class ErrorAlertHandler(logging.Handler):
    """Post ERROR records to ``ERROR_ALERTS_WEBHOOK_URL``, grouped and throttled. Never raises."""

    def emit(self, record: logging.LogRecord) -> None:
        """Build the alert here and post it from a background thread."""
        try:
            if not settings.ERROR_ALERTS_WEBHOOK_URL or _is_skipped(record.name):
                return
            if getattr(_sending, "active", False):
                return
            alert = build_alert(record, _current_request.get())
            if not _in_flight.acquire(blocking=False):
                with _lock:
                    _overflow[alert.fingerprint] += 1
                return
            try:
                run_in_background(lambda: _deliver_and_release(alert))
            except Exception:
                _in_flight.release()
                raise
        except Exception:
            self.handleError(record)

    def send_now(self, record: logging.LogRecord) -> PostOutcome | None:
        """Build and post ``record`` on this thread (``send_test_error_alert``), and say what Discord answered."""
        return deliver(build_alert(record, _current_request.get()))


def installed_handler() -> ErrorAlertHandler | None:
    """The handler ``LOGGING`` put on the root logger, or ``None`` when it is not installed."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, ErrorAlertHandler):
            return handler
    return None


def run_in_background(job: Callable[[], None]) -> threading.Thread:
    """Run ``job`` on a new thread that closes its own database connection when done.

    Not a daemon thread: a cron that logs an error and exits at once still waits for its
    alert, which is bounded by the post's 5 second timeout. Specs replace this function to
    run the job inline.
    """

    def run() -> None:
        try:
            job()
        finally:
            connections.close_all()

    thread = threading.Thread(target=run, name="error-alert")
    thread.start()
    return thread


def _deliver_and_release(alert: Alert) -> None:
    """Post ``alert`` and free its in-flight slot, logging (at warning) anything that goes wrong."""
    try:
        deliver(alert)
    except Exception:
        logger.warning("Error alert %s could not be sent", alert.label, exc_info=True)
    finally:
        _in_flight.release()


def deliver(alert: Alert) -> PostOutcome | None:
    """Post ``alert`` unless the same error posted in the last :data:`WINDOW`.

    Returns:
        What Discord answered, or ``None`` when the throttle kept it quiet.
    """
    from core.events.discord import post_text

    _sending.active = True
    try:
        seen = _claim(alert)
        if seen is None:
            return None
        with _lock:
            seen += _overflow.pop(alert.fingerprint, 0)
        return post_text(settings.ERROR_ALERTS_WEBHOOK_URL, alert.text(seen))
    finally:
        _sending.active = False


def _claim(alert: Alert) -> int | None:
    """The table's answer, or the in-memory window's when the database cannot answer."""
    from core.models import ErrorAlertFingerprint

    try:
        return ErrorAlertFingerprint.objects.claim(alert.fingerprint, alert.label, alert.occurred_at, WINDOW)
    except DatabaseError:
        return _claim_in_memory(alert.fingerprint, alert.occurred_at)


def _claim_in_memory(fingerprint: str, now: datetime) -> int | None:
    """:meth:`ErrorAlertFingerprintManager.claim` for one process, when the database is down."""
    with _lock:
        entry = _memory.get(fingerprint)
        if entry is not None and now - entry[0] < WINDOW:
            _memory[fingerprint] = (entry[0], entry[1] + 1)
            return None
        _memory[fingerprint] = (now, 0)
        return 0 if entry is None else entry[1]


def alert_worker_timeout(timeout: int) -> None:
    """Post the request a timed-out gunicorn worker was serving, before the worker exits. Never raises.

    Called from ``gunicorn.conf.py``'s ``worker_abort`` hook, which runs in the SIGABRT handler on
    the thread that was serving the request, so the request middleware's record of it is still
    set and the stack below this call is where the request was stuck. The post runs on its own
    thread with its own database connection (the request's may be mid query) and is waited for
    at most :data:`TIMEOUT_POST_SECONDS`, so a hung Discord call cannot keep a dead worker alive.

    Args:
        timeout: Gunicorn's worker timeout in seconds, for the message.
    """
    try:
        if not settings.ERROR_ALERTS_WEBHOOK_URL:
            return
        alert = build_alert(timeout_record(timeout, traceback.extract_stack()), _current_request.get())
        run_and_wait(lambda: _deliver_quietly(alert), TIMEOUT_POST_SECONDS)
    except Exception:
        logger.warning("Worker timeout alert could not be sent", exc_info=True)


def timeout_record(timeout: int, stack: traceback.StackSummary) -> logging.LogRecord:
    """The ERROR record a worker timeout alerts as, placed at the innermost frame of ours in ``stack``.

    Its logger is ``gunicorn.error``, where gunicorn logs the timeout itself, and its frame is the
    one the request was stuck in, so the fingerprint groups timeouts by where they happen.
    """
    base = Path(settings.BASE_DIR)
    pathname, lineno, function = "", 0, ""
    for summary in reversed(stack):
        frame = _own_frame(base, summary.filename, summary.lineno or 0, summary.name)
        if frame is not None and frame.path not in TIMEOUT_HOOK_FILES:
            pathname, lineno, function = summary.filename, frame.line, frame.function
            break
    return logging.LogRecord(
        "gunicorn.error",
        logging.ERROR,
        pathname,
        lineno,
        "Worker timeout: the request ran past %s seconds and the worker was stopped",
        (timeout,),
        None,
        func=function,
    )


def run_and_wait(job: Callable[[], None], seconds: float) -> None:
    """Run ``job`` on a daemon thread and wait for it at most ``seconds``.

    A daemon thread, so a job still running when the process exits does not hold the exit up.
    It closes its own database connection when done. Specs replace this function to run the job
    inline.
    """

    def run() -> None:
        try:
            job()
        finally:
            connections.close_all()

    thread = threading.Thread(target=run, name="error-alert-timeout", daemon=True)
    thread.start()
    thread.join(seconds)


def _deliver_quietly(alert: Alert) -> None:
    """:func:`deliver`, logging (at warning) anything that goes wrong instead of raising."""
    try:
        deliver(alert)
    except Exception:
        logger.warning("Error alert %s could not be sent", alert.label, exc_info=True)


def build_alert(record: logging.LogRecord, request: HttpRequest | None) -> Alert:
    """Turn a log record into an :class:`Alert`, scrubbed: no body, POST data, cookies, headers or locals.

    Args:
        record: The ERROR record.
        request: The request being served, if any; ``django.request`` records carry their own.
    """
    from core.events.discord import escape_discord_markdown

    exc = _exception(record)
    error_type = type(exc).__qualname__ if exc is not None else ""
    frame = app_frame(record, exc)
    label = f"{error_type or record.levelname} in {record.name}"

    lines = [f"**{escape_discord_markdown(label)}** ({settings.ENVIRONMENT})"]
    request = getattr(record, "request", None) or request
    if request is not None:
        lines.append(escape_discord_markdown(_describe_request(request)))
    lines.append(escape_discord_markdown(_cut(_scrub(record.getMessage()), TEXT_LIMIT)))
    if exc is not None:
        lines.append(escape_discord_markdown(_cut(_scrub(f"{error_type}: {exc}"), TEXT_LIMIT)))
    if frame is not None:
        lines.append(escape_discord_markdown(f"{frame.path}, line {frame.line}, in {frame.function}"))

    return Alert(
        fingerprint=fingerprint(record, error_type, frame),
        label=label,
        body=_cut("\n".join(lines), ALERT_LIMIT),
        occurred_at=timezone.now(),
    )


def fingerprint(record: logging.LogRecord, error_type: str, frame: AppFrame | None) -> str:
    """The SHA-256 that groups one kind of error: logger, message template, type and app function."""
    where = f"{frame.path}:{frame.function}" if frame is not None else ""
    raw = "|".join((record.name, str(record.msg), error_type, where))
    return hashlib.sha256(raw.encode()).hexdigest()


def app_frame(record: logging.LogRecord, exc: BaseException | None) -> AppFrame | None:
    """The innermost frame in our own code: of the traceback, or else where the record was logged."""
    base = Path(settings.BASE_DIR)
    if exc is not None:
        for summary in reversed(traceback.extract_tb(exc.__traceback__)):
            frame = _own_frame(base, summary.filename, summary.lineno or 0, summary.name)
            if frame is not None:
                return frame
    return _own_frame(base, record.pathname, record.lineno, record.funcName)


def _own_frame(base: Path, filename: str, line: int, function: str) -> AppFrame | None:
    """``filename`` as a repo path when it is our code, not an installed package."""
    path = Path(filename)
    if not path.is_relative_to(base) or "site-packages" in path.parts:
        return None
    return AppFrame(path.relative_to(base).as_posix(), line, function)


def _exception(record: logging.LogRecord) -> BaseException | None:
    """The record's exception, if it carries one."""
    return record.exc_info[1] if record.exc_info else None


def _describe_request(request: HttpRequest) -> str:
    """Method, path (no query string) and the user pk, read only when the user was already loaded.

    ``_cached_user`` is where ``AuthenticationMiddleware`` keeps a loaded user: reading it never
    queries, which matters when the error is that the database is down.
    """
    described = f"{request.method} {_cut(redact_path(request.path), PATH_LIMIT)}"
    user = request.__dict__.get("_cached_user")
    pk = getattr(user, "pk", None)
    if pk is not None:
        described += f", user {pk}"
    return described


def redact_path(path: str) -> str:
    """``path`` with every secret-looking segment replaced by ``[token]``.

    A link that is its own credential (``/classes/review/<token>/``) must not reach Discord. A
    segment is secret-looking when it is :data:`SECRET_SEGMENT_LENGTH` characters or longer and is
    not plain lowercase words or a slug of short parts: ``secrets.token_urlsafe`` and signed
    values carry capitals, underscores or colons, and class slugs do not.
    """
    return "/".join(
        "[token]" if len(segment) >= SECRET_SEGMENT_LENGTH and not _PLAIN_SEGMENT_RE.fullmatch(segment) else segment
        for segment in path.split("/")
    )


def _is_skipped(name: str) -> bool:
    """Whether records from logger ``name`` never alert."""
    return any(name == prefix or name.startswith(f"{prefix}.") for prefix in (*SKIPPED_LOGGERS, *OWN_LOGGERS))


def _scrub(text: str) -> str:
    """``text`` with every email address replaced by ``[email]``.

    A caught error often names the member it failed for (``logger.exception("... for %s", user.email)``),
    and a PostgreSQL ``IntegrityError`` carries the duplicate key's value; neither belongs in Discord.
    """
    return _EMAIL_RE.sub("[email]", text)


def _cut(text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters, ending in an ellipsis when it was longer."""
    return text if len(text) <= limit else f"{text[: limit - 1]}…"
