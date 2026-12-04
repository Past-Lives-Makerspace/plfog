"""#512 part 6, step 1: membership 0297 moves CommunityEvent.event_type "community" to "event", both ways.

Each spec steps membership back to 0296 with the real migration executor and forward again, so the
rename runs against the schema it was written for, with the guild/type constraint in place.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

BEFORE = ("membership", "0296_space_open")
AFTER = ("membership", "0297_event_type_event")

pytestmark = pytest.mark.django_db(transaction=True)


def _migrate(target: tuple[str, str]) -> Any:
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    executor.loader.build_graph()
    return executor.loader.project_state([target]).apps


def _head() -> None:
    """Every app back at its latest migration, so later specs see the real schema.

    The spec's rows go first: a "community" row left at the old step would stop 0298 going forward.
    """
    _migrate(AFTER).get_model("membership", "CommunityEvent").objects.all().delete()
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.fixture
def old_apps() -> Iterator[Any]:
    """The app registry at 0296; membership goes forward to the latest again after."""
    try:
        yield _migrate(BEFORE)
    finally:
        _head()


def _event(apps: Any, title: str, event_type: str, guild: Any = None) -> Any:
    start = timezone.now() + timedelta(days=3)
    return apps.get_model("membership", "CommunityEvent").objects.create(
        title=title, event_type=event_type, guild=guild, starts_at=start, ends_at=start + timedelta(hours=2)
    )


def describe_0297():
    def it_moves_every_community_event_and_draft_to_event_and_back(old_apps: Any):
        guild = old_apps.get_model("membership", "Guild").objects.create(name="Zq Print Guild", slug="zq-print")
        general = _event(old_apps, "Zq Potluck", "community")
        hosted = _event(old_apps, "Zq Open Print", "community", guild=guild)
        meeting = _event(old_apps, "Zq Guild Meeting", "guild_meeting", guild=guild)
        author = old_apps.get_model("auth", "User").objects.create(username="zq-author", email="zq@example.com")
        draft = old_apps.get_model("membership", "CommunityEventDraft").objects.create(
            author=author,
            title="Zq Draft",
            starts_at=general.starts_at,
            ends_at=general.ends_at,
            event_type="community",
        )

        new_apps = _migrate(AFTER)
        events = new_apps.get_model("membership", "CommunityEvent").objects
        assert set(events.filter(pk__in=[general.pk, hosted.pk]).values_list("event_type", flat=True)) == {"event"}
        assert events.get(pk=meeting.pk).event_type == "guild_meeting"
        assert not events.filter(event_type="community").exists()
        assert new_apps.get_model("membership", "CommunityEventDraft").objects.get(pk=draft.pk).event_type == "event"

        back = _migrate(BEFORE)
        old_events = back.get_model("membership", "CommunityEvent").objects
        assert set(old_events.filter(pk__in=[general.pk, hosted.pk]).values_list("event_type", flat=True)) == {
            "community"
        }
        assert old_events.get(pk=meeting.pk).event_type == "guild_meeting"

    def it_still_takes_a_community_row_written_by_the_release_serving_mid_deploy(old_apps: Any):
        new_apps = _migrate(AFTER)
        late = _event(new_apps, "Zq Written Mid Deploy", "community")
        assert new_apps.get_model("membership", "CommunityEvent").objects.get(pk=late.pk).event_type == "community"
