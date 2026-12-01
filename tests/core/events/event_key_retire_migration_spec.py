"""#512 part 6, step 2: core 0151 folds event.community_published into event.event_published, both ways.

The fold runs against the current registry (the tables have not changed shape since), and one spec steps
core back to 0150 with the real executor and forward again.
"""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.apps import apps as live_apps
from django.contrib.auth.models import User
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from core.models import (
    DiscordWebhookRoute,
    EventDelivery,
    Notification,
    NotificationPreference,
    NotificationTemplate,
    NotificationTemplateVersion,
    TransactionalEmailLog,
)

OLD = "event.community_published"
NEW = "event.event_published"
BEFORE = ("core", "0150_event_published_key")
AFTER = ("core", "0151_retire_community_published_key")

migration = importlib.import_module("core.migrations.0151_retire_community_published_key")


def _user(username: str) -> User:
    return User.objects.create_user(username=username, email=f"{username}@example.com", password="x")


def _pref(user: User, *, key: str, enabled: bool, changed: Any = None, channel: str = "email") -> Any:
    return NotificationPreference.objects.create(
        user=user, event_key=key, channel=channel, enabled=enabled, changed_at=changed
    )


def _prefs(user: User) -> set[tuple[str, str, bool]]:
    return set(NotificationPreference.objects.filter(user=user).values_list("event_key", "channel", "enabled"))


@pytest.mark.django_db
def describe_folding_in_the_old_key():
    def it_keeps_an_opt_out_made_on_the_old_release_after_the_copy():
        member = _user("zq-late-optout")
        copied_at = timezone.now() - timedelta(days=2)
        _pref(member, key=NEW, enabled=True, changed=copied_at)
        _pref(member, key=OLD, enabled=False, changed=copied_at + timedelta(hours=1))
        migration.forwards(live_apps, None)
        assert _prefs(member) == {(NEW, "email", False)}

    def it_keeps_the_new_key_when_it_changed_last():
        member = _user("zq-new-later")
        then = timezone.now() - timedelta(days=2)
        _pref(member, key=OLD, enabled=False, changed=then)
        _pref(member, key=NEW, enabled=True, changed=then + timedelta(days=1))
        migration.forwards(live_apps, None)
        assert _prefs(member) == {(NEW, "email", True)}

    def it_keeps_the_new_key_when_the_old_row_was_never_flipped():
        member = _user("zq-never-flipped")
        _pref(member, key=OLD, enabled=False)
        _pref(member, key=NEW, enabled=True)
        migration.forwards(live_apps, None)
        assert _prefs(member) == {(NEW, "email", True)}

    def it_lets_an_old_flip_win_over_a_copy_never_flipped():
        member = _user("zq-copy-unflipped")
        _pref(member, key=NEW, enabled=True)
        _pref(member, key=OLD, enabled=False, changed=timezone.now())
        migration.forwards(live_apps, None)
        assert _prefs(member) == {(NEW, "email", False)}

    def it_moves_an_old_row_with_no_twin():
        member = _user("zq-no-twin")
        _pref(member, key=OLD, enabled=False, channel="push")
        migration.forwards(live_apps, None)
        assert _prefs(member) == {(NEW, "push", False)}

    def it_keeps_the_new_template_and_moves_the_old_one_s_versions_onto_it():
        old = NotificationTemplate.objects.create(event_key=OLD, channel="email", subject="Zq old")
        new = NotificationTemplate.objects.create(event_key=NEW, channel="email", subject="Zq kept")
        NotificationTemplateVersion.objects.create(template=old, subject="Zq earlier")
        migration.forwards(live_apps, None)
        assert list(NotificationTemplate.objects.filter(channel="email").values_list("pk", "subject")) == [
            (new.pk, "Zq kept")
        ]
        assert list(new.versions.values_list("subject", flat=True)) == ["Zq earlier"]

    def it_moves_a_route_with_no_twin():
        DiscordWebhookRoute.objects.create(event_key=OLD, webhook_url="https://discord.com/api/webhooks/3/zq")
        migration.forwards(live_apps, None)
        assert list(DiscordWebhookRoute.objects.values_list("event_key", flat=True)) == [NEW]

    def it_drops_a_sent_ledger_duplicate_and_moves_a_buffered_digest_row():
        EventDelivery.objects.create(event_key=OLD, target_ref="community_event:9", channel="email", period="")
        EventDelivery.objects.create(event_key=NEW, target_ref="community_event:9", channel="email", period="")
        EventDelivery.objects.create(
            event_key=OLD, target_ref="user:4", channel="digest", period="2026-12", status=EventDelivery.Status.PENDING
        )
        migration.forwards(live_apps, None)
        assert set(EventDelivery.objects.values_list("event_key", "target_ref", "status")) == {
            (NEW, "community_event:9", "sent"),
            (NEW, "user:4", "pending"),
        }

    def it_renames_the_bell_and_email_log_history():
        member = _user("zq-history")
        Notification.objects.create(user=member, trigger=OLD, title="Zq bell", body="Zq")
        TransactionalEmailLog.objects.create(
            to_email="zq@example.com", subject="Zq", trigger_kind=OLD, status=TransactionalEmailLog.Status.SENT
        )
        migration.forwards(live_apps, None)
        assert Notification.objects.get(title="Zq bell").trigger == NEW
        assert TransactionalEmailLog.objects.get(subject="Zq").trigger_kind == NEW

    def it_retitles_the_bell_under_either_key_and_nothing_else():
        member = _user("zq-titles")
        for trigger, title in (
            (OLD, "New community event: Zq Potluck"),
            (NEW, "New community event: Zq Meetup"),
            (NEW, "New event: Zq Already"),
            ("event.guild_published", "New community event: Zq Other Trigger"),
        ):
            Notification.objects.create(user=member, trigger=trigger, title=title, body="Zq")
        migration.forwards(live_apps, None)
        assert set(Notification.objects.values_list("trigger", "title")) == {
            (NEW, "New event: Zq Potluck"),
            (NEW, "New event: Zq Meetup"),
            (NEW, "New event: Zq Already"),
            ("event.guild_published", "New community event: Zq Other Trigger"),
        }

    def it_leaves_nothing_on_the_old_key():
        member = _user("zq-empty")
        _pref(member, key=OLD, enabled=False)
        _pref(member, key=NEW, enabled=False)
        migration.forwards(live_apps, None)
        assert not NotificationPreference.objects.filter(event_key=OLD).exists()


@pytest.mark.django_db
def describe_going_back_to_step_one():
    def it_restores_old_key_copies_and_the_old_subject():
        member = _user("zq-back")
        _pref(member, key=NEW, enabled=False)
        NotificationTemplate.objects.create(event_key=NEW, channel="email", subject="Zq subject")
        EventDelivery.objects.create(event_key=NEW, target_ref="community_event:2", channel="email", period="")
        migration.backwards(live_apps, None)
        assert _prefs(member) == {(NEW, "email", False), (OLD, "email", False)}
        assert set(NotificationTemplate.objects.values_list("event_key", flat=True)) == {NEW, OLD}
        assert set(EventDelivery.objects.values_list("event_key", flat=True)) == {NEW, OLD}

    def it_does_not_copy_a_row_the_old_key_already_has():
        member = _user("zq-back-twin")
        _pref(member, key=NEW, enabled=False)
        _pref(member, key=OLD, enabled=True)
        migration.backwards(live_apps, None)
        assert NotificationPreference.objects.get(user=member, event_key=OLD).enabled is True


def _migrate(target: tuple[str, str]) -> Any:
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    executor.loader.build_graph()
    return executor.loader.project_state([target]).apps


@pytest.fixture
def step_one_apps() -> Iterator[Any]:
    """The app registry at 0150; core goes forward to the latest again after."""
    try:
        yield _migrate(BEFORE)
    finally:
        _migrate(AFTER)


@pytest.mark.django_db(transaction=True)
def describe_0151_both_ways():
    def it_folds_forward_and_restores_step_one_back(step_one_apps: Any):
        member = step_one_apps.get_model("auth", "User").objects.create(username="zq-exec", email="zq-exec@example.com")
        prefs = step_one_apps.get_model("core", "NotificationPreference").objects
        prefs.create(user=member, event_key=OLD, channel="email", enabled=False)
        prefs.create(user=member, event_key=NEW, channel="email", enabled=False)
        forward = _migrate(AFTER)
        rows = forward.get_model("core", "NotificationPreference").objects.filter(user_id=member.pk)
        assert list(rows.values_list("event_key", "enabled")) == [(NEW, False)]
        back = _migrate(BEFORE)
        rows = back.get_model("core", "NotificationPreference").objects.filter(user_id=member.pk)
        assert set(rows.values_list("event_key", "enabled")) == {(NEW, False), (OLD, False)}

    def it_takes_back_only_the_bell_titles_it_changed(step_one_apps: Any):
        member = step_one_apps.get_model("auth", "User").objects.create(username="zq-bells", email="zq-b@example.com")
        bells = step_one_apps.get_model("core", "Notification").objects
        bells.create(user=member, trigger=NEW, title="New community event: Zq Before", body="Zq")
        forward = _migrate(AFTER)
        forward.get_model("core", "Notification").objects.create(
            user_id=member.pk, trigger=NEW, title="New event: Zq Sent After", body="Zq"
        )
        back = _migrate(BEFORE)
        assert set(back.get_model("core", "Notification").objects.values_list("title", flat=True)) == {
            "New community event: Zq Before",
            "New event: Zq Sent After",
        }
