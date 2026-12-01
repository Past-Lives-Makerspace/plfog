"""BDD specs for MailchimpClient.update_member_tags (#1396).

The client wraps ``requests`` directly, so ``requests.post`` is patched; nothing reaches Mailchimp.
"""

from __future__ import annotations

import hashlib
import logging
from unittest.mock import MagicMock, patch

import pytest
import requests

from core.integrations.mailchimp import MailchimpClient, MailchimpConfig, TagWrite

POST = "core.integrations.mailchimp.requests.post"


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status_code = status
    response.text = "body"
    return response


@pytest.fixture
def client() -> MailchimpClient:
    return MailchimpClient(config=MailchimpConfig(api_key="abc-us17", list_id="LISTID"))


def describe_update_member_tags():
    def it_posts_active_and_inactive_tags_in_one_call_to_the_tags_endpoint(client):
        with patch(POST, return_value=_response(204)) as post, patch("core.integrations.mailchimp.requests.put") as put:
            result = client.update_member_tags("A@Example.com", active=["member"], inactive=["former-member"])
        assert result is TagWrite.OK
        put.assert_not_called()
        digest = hashlib.md5(b"a@example.com").hexdigest()
        assert post.call_args.args[0] == f"https://us17.api.mailchimp.com/3.0/lists/LISTID/members/{digest}/tags"
        assert post.call_args.kwargs["json"] == {
            "tags": [{"name": "member", "status": "active"}, {"name": "former-member", "status": "inactive"}]
        }

    def it_reads_a_404_as_not_in_the_audience(client):
        with patch(POST, return_value=_response(404)):
            assert (
                client.update_member_tags("a@example.com", active=["member"], inactive=[]) is TagWrite.NOT_IN_AUDIENCE
            )

    def it_logs_and_fails_on_any_other_error_status(client, caplog):
        with patch(POST, return_value=_response(500)), caplog.at_level(logging.WARNING):
            assert client.update_member_tags("a@example.com", active=[], inactive=["member"]) is TagWrite.FAILED
        assert "tags write failed" in caplog.text

    def it_logs_and_fails_on_a_network_error(client, caplog):
        with patch(POST, side_effect=requests.ConnectionError("down")), caplog.at_level(logging.WARNING):
            assert client.update_member_tags("a@example.com", active=[], inactive=["member"]) is TagWrite.FAILED
        assert "network error" in caplog.text

    def it_fails_without_a_call_on_a_malformed_key():
        broken = MailchimpClient(config=MailchimpConfig(api_key="nodatacenter", list_id="LISTID"))
        with patch(POST) as post:
            assert broken.update_member_tags("a@example.com", active=["member"], inactive=[]) is TagWrite.FAILED
        post.assert_not_called()

    def it_sends_nothing_when_mailchimp_is_not_set_up():
        with patch(POST) as post:
            result = MailchimpClient(config=None).update_member_tags("a@example.com", active=["member"], inactive=[])
        assert result is TagWrite.DISABLED
        post.assert_not_called()
