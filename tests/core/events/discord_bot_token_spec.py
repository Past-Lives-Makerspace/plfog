"""BDD specs for the bot token gate and the webhook resolvers answering from settings."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from core.events import discord, discord_dm

pytestmark = pytest.mark.django_db

_WEBHOOK = "https://discord.com/api/webhooks/123/abc"


def describe_bot_disabled():
    def it_is_true_and_logs_once_with_a_blank_token(settings, caplog):
        settings.DISCORD_BOT_TOKEN = ""
        with caplog.at_level(logging.WARNING, logger="core.events.discord_dm"):
            assert discord_dm.bot_disabled("probe") is True
        assert "Discord probe skipped: the bot token is blank" in caplog.text

    def it_is_false_and_silent_with_a_token(settings, caplog):
        settings.DISCORD_BOT_TOKEN = "bot-token"
        with caplog.at_level(logging.WARNING, logger="core.events.discord_dm"):
            assert discord_dm.bot_disabled("probe") is False
        assert caplog.text == ""


def describe_resolvers():
    def it_answers_from_settings_and_the_guild(settings):
        settings.DISCORD_NOTIFY_WEBHOOK_URL = _WEBHOOK
        settings.DISCORD_BOT_TOKEN = " bot-token "
        guild = SimpleNamespace(discord_post_enabled=True, discord_webhook_url=_WEBHOOK)
        assert discord.global_webhook() == _WEBHOOK
        assert discord.guild_webhook(guild) == _WEBHOOK
        assert discord.webhook_for_event("class_published") == _WEBHOOK
        assert discord_dm.bot_token() == "bot-token"
