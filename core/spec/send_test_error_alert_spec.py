"""Specs for ``manage.py send_test_error_alert`` (#1693): proves error alert delivery on production."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from io import StringIO

import httpx
import pytest
import respx
from django.core.management import CommandError, call_command


pytestmark = pytest.mark.django_db

WEBHOOK = "https://discord.example/api/webhooks/1/alerts"


@pytest.fixture()
def webhook(settings) -> Iterator[respx.Route]:
    settings.ERROR_ALERTS_WEBHOOK_URL = WEBHOOK
    with respx.mock(assert_all_called=False) as mock:
        yield mock.post(WEBHOOK).mock(return_value=httpx.Response(204))


def describe_send_test_error_alert():
    def it_posts_a_test_alert_through_the_installed_handler(webhook: respx.Route):
        out = StringIO()

        call_command("send_test_error_alert", stdout=out)

        [call] = webhook.calls
        content = json.loads(call.request.content)["content"].replace("\\", "")
        assert "Test error alert from send_test_error_alert at" in content
        assert "RuntimeError: This is a test; nothing is broken." in content
        assert "Sent a test alert" in out.getvalue()

    def it_is_never_held_back_by_the_throttle(webhook: respx.Route, monkeypatch: pytest.MonkeyPatch):
        for minute in (0, 1):
            run_at = datetime(2026, 12, 13, 18, minute, tzinfo=UTC)
            monkeypatch.setattr("django.utils.timezone.now", lambda run_at=run_at: run_at)

            call_command("send_test_error_alert", stdout=StringIO())

        assert webhook.call_count == 2

    def it_refuses_while_the_webhook_is_blank(settings):
        settings.ERROR_ALERTS_WEBHOOK_URL = ""

        with pytest.raises(CommandError, match="ERROR_ALERTS_WEBHOOK_URL is blank"):
            call_command("send_test_error_alert")

    def it_refuses_when_logging_has_no_handler(webhook: respx.Route, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("core.management.commands.send_test_error_alert.installed_handler", lambda: None)

        with pytest.raises(CommandError, match="not on the root logger"):
            call_command("send_test_error_alert")

    def it_fails_when_discord_refuses(webhook: respx.Route):
        webhook.mock(return_value=httpx.Response(404, text="Unknown Webhook"))

        with pytest.raises(CommandError, match="not sent: refused"):
            call_command("send_test_error_alert")
