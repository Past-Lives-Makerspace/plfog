"""One write is one request (#1894), proven against a real HTTP server that does the work and answers late.

Mocking ``get_table`` cannot show this: the repeats came from the retry pyairtable puts under every call.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from decimal import Decimal
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
from pyairtable import Api
from requests import RequestException

from airtable_sync import membership_push
from membership.models import Member
from tests.membership.factories import MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


class SlowAirtable(ThreadingHTTPServer):
    """Keeps every record it is told to create, but answers a create only after the client has given up."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.records: list[dict] = []
        self.writes: list[str] = []
        self.late = threading.Event()
        self.answers_late = True


class _Handler(BaseHTTPRequestHandler):
    server: SlowAirtable

    def _answer(self, body: dict) -> None:
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _fields(self) -> dict:
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))["fields"]

    def do_GET(self) -> None:
        self._answer({"records": self.server.records})

    def do_POST(self) -> None:
        self.server.writes.append("POST")
        number = len(self.server.records) + 1
        record = {"id": f"recSLOW{number}", "createdTime": f"2026-01-0{number}", "fields": self._fields()}
        self.server.records.append(record)
        if self.server.answers_late:
            self.server.late.wait(10)
            return
        self._answer(record)

    def do_PATCH(self) -> None:
        self.server.writes.append("PATCH")
        self._answer({"id": "recSLOW1", "createdTime": "2026-01-01", "fields": self._fields()})

    def log_message(self, *args: object) -> None:
        """Quiet."""


@pytest.fixture()
def slow(settings) -> Iterator[SlowAirtable]:
    settings.AIRTABLE_SYNC_ENABLED = True
    settings.AIRTABLE_API_TOKEN = "token"
    settings.AIRTABLE_BASE_ID = "appBASE"
    server = SlowAirtable()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with (
        patch("airtable_sync.client.Api", partial(Api, endpoint_url=f"http://127.0.0.1:{server.server_port}")),
        patch.object(membership_push, "PUSH_TIMEOUT", (1, 0.3)),
    ):
        yield server
    server.late.set()
    server.shutdown()
    server.server_close()


def it_makes_one_member_record_when_the_answer_is_late_and_the_retry_finds_it(slow):
    plan = MembershipPlanFactory(airtable_record_id="recPLAN")
    member = MemberFactory(membership_plan=plan, airtable_pending={"status": "a"})
    with pytest.raises(RequestException):
        membership_push.push_membership_to_airtable(member.pk)
    assert slow.writes == ["POST"]

    membership_push.push_membership_to_airtable(member.pk)
    member.refresh_from_db()
    assert (len(slow.records), slow.writes) == (1, ["POST", "PATCH"])
    assert (member.airtable_record_id, member.airtable_pending) == ("recSLOW1", {})
    assert member.status == Member.Status.ACTIVE


def it_makes_one_plan_record_when_the_answer_is_late(slow):
    plan = MembershipPlanFactory(name="Night Owl", monthly_price=Decimal(80), airtable_pending={"name": "a"})
    with pytest.raises(RequestException):
        membership_push.push_plan_to_airtable(plan.pk)
    membership_push.push_plan_to_airtable(plan.pk)
    plan.refresh_from_db()
    assert (len(slow.records), plan.airtable_record_id) == (1, "recSLOW1")
