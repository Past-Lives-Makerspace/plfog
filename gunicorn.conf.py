"""Gunicorn settings for the web service, loaded by the Dockerfile's ``gunicorn -c gunicorn.conf.py``.

Only the hook lives here; the bind address and worker count stay on the Dockerfile's command line.
"""

from __future__ import annotations

from typing import Any


def worker_abort(worker: Any) -> None:
    """Post a worker timeout to the leadership errors channel before the worker exits (core/error_alerts.py).

    Gunicorn calls this in the worker's SIGABRT handler when a request runs past ``timeout``,
    then exits the worker. Nothing here may raise: an exception would surface inside the request
    that timed out instead of letting the worker exit.
    """
    try:
        from core.error_alerts import alert_worker_timeout

        alert_worker_timeout(worker.cfg.timeout)
    except Exception:  # noqa: BLE001 - the worker must exit whatever happens here
        pass
