"""BDD specs for the retry_eventbrite_pushes management command (the push itself is stubbed)."""

from __future__ import annotations

from io import StringIO
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import CommandError, call_command

from classes.factories import ClassOfferingFactory
from classes.models import ClassOffering
from core.integrations.eventbrite import EventbriteClient

pytestmark = pytest.mark.django_db

State = ClassOffering.EventbriteSyncState


def _enabled_client() -> MagicMock:
    client = MagicMock(spec=EventbriteClient)
    client.enabled = True
    return client


def describe_retry_eventbrite_pushes():
    def it_does_nothing_while_eventbrite_sync_is_off():
        ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.PENDING)
        out = StringIO()

        with patch.object(ClassOffering, "sync_eventbrite_listing") as sync:
            call_command("retry_eventbrite_pushes", stdout=out)

        sync.assert_not_called()
        assert "nothing to retry" in out.getvalue()

    def it_retries_pending_and_failed_classes_only():
        pending = ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.PENDING)
        failed = ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.FAILED)
        ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.LISTED)
        ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.ENDED)
        ClassOfferingFactory()
        retried: list[int] = []

        with (
            patch.object(EventbriteClient, "from_settings", return_value=_enabled_client()),
            patch.object(ClassOffering, "sync_eventbrite_listing", lambda self: retried.append(self.pk)),
        ):
            call_command("retry_eventbrite_pushes", stdout=StringIO())

        assert sorted(retried) == sorted([pending.pk, failed.pk])

    def it_stops_at_the_per_run_bound():
        for _ in range(3):
            ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.FAILED)
        retried: list[int] = []

        with (
            patch("core.management.commands.retry_eventbrite_pushes._MAX_PER_RUN", 2),
            patch.object(EventbriteClient, "from_settings", return_value=_enabled_client()),
            patch.object(ClassOffering, "sync_eventbrite_listing", lambda self: retried.append(self.pk)),
        ):
            call_command("retry_eventbrite_pushes", stdout=StringIO())

        assert len(retried) == 2


def describe_what_each_retry_did():
    """SUPERVISOR, 2026-12-11: Glen's runs 742 and 755 stayed pending through every hourly run for a day while the
    log said only "Retried the Eventbrite push for 2 class(es)". A retry that changes nothing must show up."""

    def _run(sync) -> str:
        out = StringIO()
        with (
            patch.object(EventbriteClient, "from_settings", return_value=_enabled_client()),
            patch.object(ClassOffering, "sync_eventbrite_listing", sync),
        ):
            call_command("retry_eventbrite_pushes", stdout=out)
        return out.getvalue()

    def it_names_each_class_with_its_state_and_note_before_and_after():
        run = ClassOfferingFactory(
            eventbrite_enabled=True, eventbrite_sync_state=State.PENDING, eventbrite_sync_error="saved"
        )

        def listed(self):
            ClassOffering.objects.filter(pk=self.pk).update(
                eventbrite_sync_state=State.LISTED, eventbrite_sync_error=""
            )

        out = _run(listed)
        assert f"class {run.pk}" in out
        assert "pending (saved) -> listed" in out
        assert "1 changed, 0 unchanged" in out

    def it_flags_a_retry_that_changed_nothing():
        run = ClassOfferingFactory(
            eventbrite_enabled=True, eventbrite_sync_state=State.PENDING, eventbrite_sync_error="saved"
        )
        out = _run(lambda self: None)
        line = next(line for line in out.splitlines() if f"class {run.pk}" in line)
        assert "UNCHANGED" in line
        assert "0 changed, 1 unchanged" in out

    def it_flags_a_push_whose_result_did_not_reach_the_database():
        run = ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.PENDING)

        def lost(self):
            self.eventbrite_sync_state = State.LISTED  # the push says listed, but nothing is saved

        out = _run(lost)
        line = next(line for line in out.splitlines() if f"class {run.pk}" in line)
        assert "NOT SAVED" in line and "listed" in line

    def it_logs_an_error_carries_on_and_fails_the_job_at_the_end():
        bad = ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.PENDING)
        good = ClassOfferingFactory(eventbrite_enabled=True, eventbrite_sync_state=State.PENDING)
        retried: list[int] = []

        def sync(self):
            retried.append(self.pk)
            if self.pk == bad.pk:
                raise RuntimeError("boom")

        out = StringIO()
        with (
            patch.object(EventbriteClient, "from_settings", return_value=_enabled_client()),
            patch.object(ClassOffering, "sync_eventbrite_listing", sync),
            pytest.raises(CommandError, match="1 Eventbrite push"),
        ):
            call_command("retry_eventbrite_pushes", stdout=out)
        assert sorted(retried) == sorted([bad.pk, good.pk])
        assert f"class {bad.pk}" in out.getvalue() and "RuntimeError: boom" in out.getvalue()
