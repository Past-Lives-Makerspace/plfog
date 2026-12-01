"""#512 part 6, step 2: membership 0298 renames any "community" straggler and holds the type to "event".

The spec steps membership back to 0297 (step 1's schema, which still accepts "community") with the real
migration executor and forward again.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

BEFORE = ("membership", "0297_event_type_event")
AFTER = ("membership", "0298_event_type_event_only")

pytestmark = pytest.mark.django_db(transaction=True)


def _migrate(target: tuple[str, str]) -> Any:
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    executor.loader.build_graph()
    return executor.loader.project_state([target]).apps


@pytest.fixture
def step_one_apps() -> Iterator[Any]:
    """The app registry at 0297; membership goes forward to the latest again after."""
    try:
        yield _migrate(BEFORE)
    finally:
        _migrate(AFTER)


def _event(apps: Any, title: str, event_type: str) -> Any:
    start = timezone.now() + timedelta(days=3)
    return apps.get_model("membership", "CommunityEvent").objects.create(
        title=title, event_type=event_type, starts_at=start, ends_at=start + timedelta(hours=2)
    )


def describe_0298():
    def it_renames_a_row_written_mid_deploy_and_refuses_the_old_value_after(step_one_apps: Any):
        straggler = _event(step_one_apps, "Zq Written Mid Deploy", "community")
        new_apps = _migrate(AFTER)
        events = new_apps.get_model("membership", "CommunityEvent").objects
        assert events.get(pk=straggler.pk).event_type == "event"
        with pytest.raises(IntegrityError), transaction.atomic():
            _event(new_apps, "Zq Old Value", "community")

    def it_goes_back_to_step_one_with_every_row_still_event(step_one_apps: Any):
        _migrate(AFTER)
        back = _migrate(BEFORE)
        event = _event(back, "Zq After Rollback", "event")
        late = _event(back, "Zq Old Release Again", "community")
        events = back.get_model("membership", "CommunityEvent").objects
        assert events.get(pk=event.pk).event_type == "event"
        assert events.get(pk=late.pk).event_type == "community"
