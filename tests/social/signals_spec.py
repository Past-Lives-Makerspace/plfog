"""social.signals and social.tasks: the guards that keep a refresh from running when it has nothing to do."""

from __future__ import annotations

import pytest

from classes.models import ClassSession
from social import signals
from social.tasks import refresh_class_posts


@pytest.mark.django_db
def describe_refreshing_class_posts():
    def it_ignores_a_session_whose_run_is_already_gone(monkeypatch):
        queued: list[int | None] = []
        monkeypatch.setattr(signals, "_queue", queued.append)
        signals.class_session_changed(sender=ClassSession, instance=ClassSession(class_offering_id=999_999))
        assert queued == []

    def it_does_nothing_while_the_social_bucket_is_not_set_up(monkeypatch):
        from social import class_posts

        monkeypatch.setattr(class_posts, "months_for", lambda record_id: pytest.fail("should not look"))
        refresh_class_posts.call(1)
