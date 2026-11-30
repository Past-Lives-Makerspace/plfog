"""#512 part 6, step 1: core 0150 copies event.community_published rows to event.event_published, both ways.

The copy functions run against the current registry (the tables have not changed shape since), and one
spec steps core back to 0149 with the real executor and forward again.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from typing import Any

import pytest
from django.apps import apps as live_apps
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from core.models import (
    DiscordWebhookRoute,
    EventDelivery,
    NotificationPreference,
    NotificationTemplate,
    NotificationTemplateVersion,
)

OLD = "event.community_published"
NEW = "event.event_published"
BEFORE = ("core", "0149_permission_activity")
AFTER = ("core", "0150_event_published_key")

migration = importlib.import_module("core.migrations.0150_event_published_key")


def _user(username: str) -> User:
    return User.objects.create_user(username=username, email=f"{username}@example.com", password="x")


def _pref(user: User, channel: str, *, enabled: bool, key: str = OLD) -> NotificationPreference:
    return NotificationPreference.objects.create(user=user, event_key=key, channel=channel, enabled=enabled)


@pytest.mark.django_db
def describe_copying_to_the_new_key():
    def it_keeps_a_member_s_saved_preference_on_both_keys():
        member = _user("zq-optout")
        _pref(member, "email", enabled=False)
        _pref(member, "push", enabled=True)
        migration.forwards(live_apps, None)
        saved = NotificationPreference.objects.filter(user=member)
        assert {(p.event_key, p.channel, p.enabled) for p in saved} == {
            (OLD, "email", False),
            (OLD, "push", True),
            (NEW, "email", False),
            (NEW, "push", True),
        }

    def it_lets_a_row_already_on_the_new_key_win_a_clash():
        member = _user("zq-clash")
        _pref(member, "email", enabled=False)
        _pref(member, "email", enabled=True, key=NEW)
        migration.forwards(live_apps, None)
        assert NotificationPreference.objects.get(user=member, event_key=NEW, channel="email").enabled is True

    def it_is_safe_to_run_twice():
        _pref(_user("zq-twice"), "email", enabled=False)
        migration.forwards(live_apps, None)
        migration.forwards(live_apps, None)
        assert NotificationPreference.objects.filter(event_key=NEW).count() == 1

    def it_copies_admin_copy_and_the_discord_route():
        NotificationTemplate.objects.create(event_key=OLD, channel="email", subject="Zq subject", body_text="Zq body")
        DiscordWebhookRoute.objects.create(event_key=OLD, webhook_url="https://discord.com/api/webhooks/1/zq")
        migration.forwards(live_apps, None)
        assert NotificationTemplate.objects.get(event_key=NEW, channel="email").subject == "Zq subject"
        assert DiscordWebhookRoute.objects.get(event_key=NEW).webhook_url.endswith("/zq")

    def it_copies_what_has_gone_out_but_leaves_a_buffered_digest_row_alone():
        EventDelivery.objects.create(event_key=OLD, target_ref="community_event:7", channel="email", period="")
        EventDelivery.objects.create(
            event_key=OLD, target_ref="user:3", channel="digest", period="2026-11", status=EventDelivery.Status.PENDING
        )
        migration.forwards(live_apps, None)
        assert list(EventDelivery.objects.filter(event_key=NEW).values_list("target_ref", flat=True)) == [
            "community_event:7"
        ]

    def it_removes_only_the_copies_when_reversed():
        member = _user("zq-reverse")
        _pref(member, "email", enabled=False)
        migration.forwards(live_apps, None)
        migration.backwards(live_apps, None)
        assert list(NotificationPreference.objects.filter(user=member).values_list("event_key", flat=True)) == [OLD]

    def it_keeps_an_opt_out_set_only_under_the_new_key_through_a_rollback():
        # A member who opted out on this release has no old key twin; a rollback must not email them again.
        member = _user("zq-new-only")
        _pref(member, "email", enabled=False, key=NEW)
        migration.backwards(live_apps, None)
        saved = NotificationPreference.objects.get(user=member, channel="email")
        assert (saved.event_key, saved.enabled) == (OLD, False)

    def it_lets_the_new_key_win_a_clash_on_the_way_back():
        member = _user("zq-back-clash")
        _pref(member, "push", enabled=True)
        _pref(member, "push", enabled=False, key=NEW)
        migration.backwards(live_apps, None)
        assert list(NotificationPreference.objects.filter(user=member).values_list("event_key", "enabled")) == [
            (OLD, False)
        ]

    def it_carries_a_template_with_its_saved_versions_and_a_route_back():
        template = NotificationTemplate.objects.create(event_key=NEW, channel="email", subject="Zq new subject")
        NotificationTemplateVersion.objects.create(template=template, subject="Zq earlier subject")
        DiscordWebhookRoute.objects.create(event_key=NEW, webhook_url="https://discord.com/api/webhooks/2/zq")
        migration.backwards(live_apps, None)
        carried = NotificationTemplate.objects.get(event_key=OLD, channel="email")
        assert carried.subject == "Zq new subject"
        assert list(carried.versions.values_list("subject", flat=True)) == ["Zq earlier subject"]
        assert DiscordWebhookRoute.objects.get(event_key=OLD).webhook_url.endswith("/2/zq")
        assert not NotificationTemplate.objects.filter(event_key=NEW).exists()


def _migrate(target: tuple[str, str]) -> Any:
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    executor.loader.build_graph()
    return executor.loader.project_state([target]).apps


@pytest.fixture
def old_apps() -> Iterator[Any]:
    """The app registry at 0149; core goes forward to the latest again after."""
    try:
        yield _migrate(BEFORE)
    finally:
        _migrate(AFTER)


@pytest.mark.django_db(transaction=True)
def describe_0150_both_ways():
    def it_copies_forward_and_takes_the_copies_back(old_apps: Any):
        member = old_apps.get_model("auth", "User").objects.create(username="zq-both", email="zq-both@example.com")
        old_apps.get_model("core", "NotificationPreference").objects.create(
            user=member, event_key=OLD, channel="email", enabled=False
        )
        forward = _migrate(AFTER)
        prefs = forward.get_model("core", "NotificationPreference").objects
        assert prefs.get(user_id=member.pk, event_key=NEW, channel="email").enabled is False
        back = _migrate(BEFORE)
        assert list(
            back.get_model("core", "NotificationPreference")
            .objects.filter(user_id=member.pk)
            .values_list("event_key", flat=True)
        ) == [OLD]
