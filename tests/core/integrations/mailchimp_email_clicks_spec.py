"""BDD specs for MailchimpClient.email_clicks: a contact's clicks on our campaigns, read-only.

``requests.get`` is patched; nothing reaches Mailchimp. Every failure reads as "no click", because the lookup runs
while a sign-up's emails go out and must never stop them (Morlock, 2026-12-15).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
import requests

from core.integrations.mailchimp import (
    CLICK_LOOKUP_TIMEOUT_SECONDS,
    EmailClick,
    MailchimpClient,
    MailchimpConfig,
)

GET = "core.integrations.mailchimp.requests.get"


def _response(status: int, activity: list[dict] | None = None) -> MagicMock:
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status_code = status
    response.text = "body"
    response.json.return_value = {"activity": activity or []}
    return response


@pytest.fixture
def client() -> MailchimpClient:
    return MailchimpClient(config=MailchimpConfig(api_key="abc-us17", list_id="LISTID"))


def describe_email_clicks():
    def it_reads_the_contacts_activity_feed_by_the_hash_of_the_lowercased_address(client):
        with patch(GET, return_value=_response(200)) as get:
            assert client.email_clicks("Ana@Example.com") == []
        url = get.call_args.args[0]
        assert url.startswith("https://us17.api.mailchimp.com/3.0/lists/LISTID/members/")
        assert url.endswith(hashlib.md5(b"ana@example.com").hexdigest() + "/activity-feed")  # noqa: S324
        assert get.call_args.kwargs["timeout"] == CLICK_LOOKUP_TIMEOUT_SECONDS

    def it_keeps_only_clicks_newest_first(client):
        activity = [
            {
                "activity_type": "click",
                "created_at_timestamp": "2026-12-06T18:41:00+00:00",
                "campaign_id": "c1",
                "campaign_title": "December catalog",
            },
            {"activity_type": "open", "created_at_timestamp": "2026-12-07T17:54:00+00:00", "campaign_id": "c1"},
            {"activity_type": "click", "created_at_timestamp": "2026-12-07T17:54:00Z", "campaign_id": "c2"},
            {"activity_type": "click"},
            {"activity_type": "click", "created_at_timestamp": "not a time"},
        ]
        with patch(GET, return_value=_response(200, activity)):
            clicks = client.email_clicks("ana@example.com")
        assert clicks == [
            EmailClick("c2", "", datetime(2026, 12, 7, 17, 54, tzinfo=UTC)),
            EmailClick("c1", "December catalog", datetime(2026, 12, 6, 18, 41, tzinfo=UTC)),
        ]

    def it_finds_nothing_for_an_address_not_in_the_audience(client):
        with patch(GET, return_value=_response(404)):
            assert client.email_clicks("nobody@example.com") == []

    def it_reads_a_failed_call_as_no_click(client):
        with patch(GET, return_value=_response(500)):
            assert client.email_clicks("ana@example.com") == []

    def it_reads_a_reply_that_is_not_json_as_no_click(client):
        response = _response(200)
        response.json.side_effect = ValueError("not json")
        with patch(GET, return_value=response):
            assert client.email_clicks("ana@example.com") == []

    def it_reads_a_network_error_as_no_click(client):
        with patch(GET, side_effect=requests.Timeout("slow")):
            assert client.email_clicks("ana@example.com") == []

    def it_asks_nothing_without_credentials():
        with patch(GET) as get:
            assert MailchimpClient(config=None).email_clicks("ana@example.com") == []
        get.assert_not_called()

    def it_asks_nothing_with_a_malformed_key():
        with patch(GET) as get:
            bad = MailchimpClient(config=MailchimpConfig(api_key="nodatacenter", list_id="L"))
            assert bad.email_clicks("ana@example.com") == []
        get.assert_not_called()
