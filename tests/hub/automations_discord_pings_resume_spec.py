"""Turning Discord pings back on from Automations skips the backlog (#1426).

The Automations Save writes the job switches through its formset, not ``set_enabled``, so this
proves the skip holds on that path too: every channel cursor moves to the moment it was saved,
and the next run queues only pings posted after it. Messages already waiting stay.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.factories import QueuedDiscordMessageFactory
from core.models import DISCORD_PINGS_JOB, DiscordChannelCursor, QueuedDiscordMessage, ScheduledJobState
from tests.hub.settings_posts import jobstate_formset_post

pytestmark = pytest.mark.django_db

AUTOMATIONS = reverse("hub_admin_automations")
SAVED_AT = datetime(2026, 12, 3, 18, 0, tzinfo=UTC)
# SAVED_AT as a Discord snowflake: milliseconds since the Discord epoch, shifted left 22 bits.
SAVED_AT_SNOWFLAKE = str((int(SAVED_AT.timestamp() * 1000) - 1420070400000) << 22)


def _cursors() -> dict[str, str]:
    return dict(DiscordChannelCursor.objects.values_list("channel_id", "last_message_id"))


def _pings_off_save() -> dict[str, str]:
    """An Automations Save with every switch on but Discord pings."""
    data = jobstate_formset_post()
    pings = ScheduledJobState.objects.get(task_key=DISCORD_PINGS_JOB)
    index = next(key for key, value in data.items() if key.endswith("-id") and value == str(pings.pk))
    del data[index.removesuffix("-id") + "-enabled"]
    return data


@pytest.fixture
def admin(client: Client) -> User:
    user = User.objects.create_superuser(username="pingresume", password="pass", email="pingresume@example.com")
    client.login(username="pingresume", password="pass")
    return user


def describe_an_automations_save():
    def it_skips_every_ping_posted_while_off_when_it_turns_pings_on(client: Client, admin: User):
        ScheduledJobState.objects.set_enabled(DISCORD_PINGS_JOB, False)
        DiscordChannelCursor.objects.create(channel_id="10", last_message_id="50")
        data = jobstate_formset_post()

        with patch("django.utils.timezone.now", return_value=SAVED_AT):
            response = client.post(AUTOMATIONS, data)

        assert response.status_code == 302
        assert ScheduledJobState.objects.is_enabled(DISCORD_PINGS_JOB) is True
        assert _cursors() == {"10": SAVED_AT_SNOWFLAKE}

    def it_leaves_the_cursors_when_pings_were_already_on(client: Client, admin: User):
        DiscordChannelCursor.objects.create(channel_id="10", last_message_id="50")

        response = client.post(AUTOMATIONS, jobstate_formset_post())

        assert response.status_code == 302
        assert _cursors() == {"10": "50"}

    def it_turns_pings_off_and_keeps_what_waits_approvable_and_discardable(client: Client, admin: User):
        DiscordChannelCursor.objects.create(channel_id="10", last_message_id="50")
        keep = QueuedDiscordMessageFactory()
        drop = QueuedDiscordMessageFactory()

        client.post(AUTOMATIONS, _pings_off_save())

        assert ScheduledJobState.objects.is_enabled(DISCORD_PINGS_JOB) is False
        assert _cursors() == {"10": "50"}
        page = client.get(reverse("hub_admin_spotlight")).content.decode()
        assert f'data-ping-row="{keep.pk}"' in page
        assert f'data-ping-row="{drop.pk}"' in page
        client.post(reverse("hub_admin_ping_approve", args=[keep.pk]))
        client.post(reverse("hub_admin_ping_discard", args=[drop.pk]))
        keep.refresh_from_db()
        drop.refresh_from_db()
        assert keep.state == QueuedDiscordMessage.State.APPROVED
        assert drop.state == QueuedDiscordMessage.State.DISCARDED
