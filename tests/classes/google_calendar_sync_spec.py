"""BDD specs for the Public Google Calendar copies of a class's dates (#1512).

What queues the reconcile, the two tasks, the daily reconcile and the queryset rules. All
mocked: nothing here reaches Google. The client is patched at ``GoogleCalendarClient.from_settings``;
the body itself and the push service's own branches are ``tests/core/integrations/google_calendar_spec.py``.
"""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone
from googleapiclient.errors import HttpError

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import GOOGLE_CALENDAR_HORIZON, ClassOffering, ClassSession
from classes.tasks import (
    GOOGLE_REMOVE_ATTEMPTS,
    GOOGLE_REMOVE_RETRY_AFTER,
    reconcile_class_google_events,
    remove_class_google_copies,
    sync_class_google_events,
)
from core.integrations.google_calendar import (
    GoogleCalendarClient,
    GoogleCalendarConfig,
    GoogleCalendarError,
    build_session_body,
    google_body_fingerprint,
)
from core.models import SiteConfiguration

pytestmark = pytest.mark.django_db

PUBLIC = "public@group.calendar.google.com"


def _enable(calendar_id: str = PUBLIC) -> None:
    """Turn the admin switch on and link the Public calendar (the two gates a push needs)."""
    config = SiteConfiguration.load()
    config.google_calendar_sync_enabled = True
    config.public_google_calendar_id = calendar_id
    config.save(update_fields=["google_calendar_sync_enabled", "public_google_calendar_id"])


def _google(**methods: Any) -> MagicMock:
    """A fake client: each insert mints its own id and echoes the UID it was given."""
    client = MagicMock(spec=GoogleCalendarClient)
    client.enabled = True
    minted = itertools.count(1)

    def insert(calendar_id: str, body: dict[str, Any]) -> dict[str, Any]:
        number = next(minted)
        return {"id": f"g{number}", "iCalUID": body.get("iCalUID", f"g{number}@google.com")}

    client.insert_event = methods.get("insert_event", MagicMock(side_effect=insert))
    client.update_event = methods.get(
        "update_event", MagicMock(side_effect=lambda calendar_id, event_id, body: {"id": event_id})
    )
    client.delete_event = methods.get("delete_event", MagicMock(return_value=None))
    client.find_event = methods.get("find_event", MagicMock(return_value=None))
    return client


def _with(client: MagicMock) -> Any:
    return patch.object(GoogleCalendarClient, "from_settings", return_value=client)


def _api_error(status: int) -> GoogleCalendarError:
    """A wrapped Google failure carrying an HTTP status, as ``GoogleCalendarClient._execute`` raises it."""
    error = GoogleCalendarError(f"HTTP {status}")
    error.__cause__ = HttpError(resp=MagicMock(status=status, reason="Error"), content=b"{}")
    return error


def _live_class(**kwargs: Any) -> ClassOffering:
    return ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, **kwargs)


def _date(offering: ClassOffering, days: float, hours: float = 2) -> ClassSession:
    start = timezone.now() + timedelta(days=days)
    return ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=hours))


def _pushed(offering: ClassOffering, days: float = 5, **fields: Any) -> ClassSession:
    """A date already on Google, as a successful push leaves it."""
    session = _date(offering, days)
    values = {
        "google_event_id": f"g-{session.pk}",
        "google_calendar_id": PUBLIC,
        "google_ical_uid": session.own_google_uid,
        "sync_state": ClassSession.SyncState.SYNCED,
        **fields,
    }
    ClassSession.objects.filter(pk=session.pk).update(**values)
    session.refresh_from_db()
    return session


def _syncs_queued(enqueue: MagicMock, offering_pk: int) -> int:
    return sum(1 for call in enqueue.call_args_list if call.args[:2] == (sync_class_google_events, offering_pk))


def _removes_queued(enqueue: MagicMock) -> list[list[list[str]]]:
    return [call.args[1] for call in enqueue.call_args_list if call.args[0] is remove_class_google_copies]


def describe_what_queues_the_google_reconcile():
    """Every change to what the Public calendar shows queues one task once the save commits."""

    @pytest.fixture
    def queued() -> Any:
        with patch("core.tasks.enqueue_on_commit") as enqueue:
            yield enqueue

    def it_queues_on_publish(queued: MagicMock) -> None:
        offering = ClassOfferingFactory(ready=True)
        offering.publish(actor=None)
        assert _syncs_queued(queued, offering.pk) == 1

    def it_queues_on_unpublish(queued: MagicMock) -> None:
        offering = _live_class()
        _date(offering, 5)
        queued.reset_mock()
        offering.unpublish()
        assert _syncs_queued(queued, offering.pk) == 1

    def it_queues_on_cancel(queued: MagicMock) -> None:
        offering = _live_class()
        _date(offering, 5)
        queued.reset_mock()
        offering.cancel(actor=None, reason="The kiln is down.")
        assert _syncs_queued(queued, offering.pk) == 1

    def it_queues_on_archive_and_restore(queued: MagicMock) -> None:
        offering = _live_class()
        offering.archive()
        assert _syncs_queued(queued, offering.pk) == 1
        offering.restore()
        assert _syncs_queued(queued, offering.pk) == 2

    def it_queues_when_a_class_turns_private(queued: MagicMock) -> None:
        offering = _live_class()
        offering.is_private = True
        offering.save()
        assert _syncs_queued(queued, offering.pk) == 1

    def it_queues_when_a_live_class_changes_its_title_or_description(queued: MagicMock) -> None:
        offering = _live_class()
        offering.title = "Renamed"
        offering.save()
        offering.description = "A different plan."
        offering.save()
        assert _syncs_queued(queued, offering.pk) == 2

    def it_queues_nothing_for_a_drafts_title_or_a_save_that_changes_nothing_google_shows(queued: MagicMock) -> None:
        draft = ClassOfferingFactory()
        draft.title = "Renamed"
        draft.save()
        live = _live_class()
        live.capacity = 12
        live.save()
        assert _syncs_queued(queued, draft.pk) == 0
        assert _syncs_queued(queued, live.pk) == 0

    def it_queues_nothing_when_the_changed_column_was_not_written(queued: MagicMock) -> None:
        offering = _live_class()
        offering.status = ClassOffering.Status.DRAFT  # in memory only
        offering.save(update_fields=["capacity"])
        assert _syncs_queued(queued, offering.pk) == 0

    def it_queues_when_a_date_is_added_to_or_moved_on_a_live_class(queued: MagicMock) -> None:
        offering = _live_class()
        session = _date(offering, 5)
        session.starts_at += timedelta(days=1)
        session.ends_at += timedelta(days=1)
        session.save()
        assert _syncs_queued(queued, offering.pk) == 2

    def it_queues_nothing_when_a_date_is_saved_with_its_dates_unchanged(queued: MagicMock) -> None:
        # The live edit page saves every date row it was handed; only a new or moved one changes Google.
        offering = _live_class()
        session = _date(offering, 5)
        session.save()
        ClassSession.objects.get(pk=session.pk).save()
        session.starts_at += timedelta(hours=1)  # in memory only: the save below leaves the dates out
        session.save(update_fields=["sort_order"])
        assert _syncs_queued(queued, offering.pk) == 1

    def it_queues_nothing_for_a_drafts_date(queued: MagicMock) -> None:
        draft = ClassOfferingFactory()
        _date(draft, 5)
        assert _syncs_queued(queued, draft.pk) == 0

    def it_queues_the_delete_of_a_gone_dates_copy_with_its_ids(queued: MagicMock) -> None:
        offering = _live_class()
        session = _pushed(offering)
        ids = [[PUBLIC, session.google_event_id]]
        session.delete()
        assert _removes_queued(queued) == [ids]

    def it_queues_no_delete_for_a_date_never_pushed(queued: MagicMock) -> None:
        offering = _live_class()
        _date(offering, 5).delete()
        assert _removes_queued(queued) == []

    def it_queues_the_deletes_when_the_class_itself_is_deleted(queued: MagicMock) -> None:
        offering = _live_class()
        first, second = _pushed(offering, 3), _pushed(offering, 10)
        offering.delete()
        removed = sorted(copy for batch in _removes_queued(queued) for copy in batch)
        assert removed == sorted([[PUBLIC, first.google_event_id], [PUBLIC, second.google_event_id]])

    def it_reaches_google_once_the_save_commits(django_capture_on_commit_callbacks: Any) -> None:
        _enable()
        offering = _live_class()
        client = _google()
        with _with(client), django_capture_on_commit_callbacks(execute=True):
            session = _date(offering, 5)
        client.insert_event.assert_called_once()
        session.refresh_from_db()
        assert session.sync_state == ClassSession.SyncState.SYNCED

    def it_records_failed_and_the_publish_still_lands(django_capture_on_commit_callbacks: Any) -> None:
        _enable()
        offering = ClassOfferingFactory(ready=True)
        client = _google(insert_event=MagicMock(side_effect=GoogleCalendarError("boom")))
        with _with(client), django_capture_on_commit_callbacks(execute=True):
            offering.publish(actor=None)
        offering.refresh_from_db()
        assert offering.status == ClassOffering.Status.PUBLISHED
        session = offering.sessions.get()
        assert (session.sync_state, session.sync_error) == (ClassSession.SyncState.FAILED, "boom")


def describe_sync_class_google_events():
    def it_inserts_one_event_per_date_and_stores_what_google_answered() -> None:
        _enable()
        offering = _live_class(title="Intro to Welding - 6/5/26")
        first, second = _date(offering, 3), _date(offering, 10)
        client = _google()
        with _with(client):
            sync_class_google_events.call(offering.pk)

        assert client.insert_event.call_count == 2
        calendar_id, body = client.insert_event.call_args_list[0].args
        assert calendar_id == PUBLIC
        assert body["summary"] == "Intro to Welding"
        assert body["iCalUID"] == first.own_google_uid
        assert "recurrence" not in body
        for session in (first, second):
            session.refresh_from_db()
            assert session.google_event_id.startswith("g")
            assert session.google_ical_uid == session.own_google_uid
            assert session.google_calendar_id == PUBLIC
            assert session.sync_state == ClassSession.SyncState.SYNCED
            assert session.synced_at is not None
            assert len(session.google_payload_hash) == 64

    def it_does_nothing_for_a_class_deleted_before_it_ran() -> None:
        client = _google()
        with _with(client):
            sync_class_google_events.call(987654321)
        client.insert_event.assert_not_called()

    def it_pushes_a_draft_pending_unpublished_or_private_class_never() -> None:
        _enable()
        for status in (ClassOffering.Status.DRAFT, ClassOffering.Status.PENDING, ClassOffering.Status.CANCELLED):
            _date(ClassOfferingFactory(status=status), 5)
        private = _live_class(is_private=True)
        _date(private, 5)
        client = _google()
        with _with(client):
            for offering in ClassOffering.objects.all():
                sync_class_google_events.call(offering.pk)
        client.insert_event.assert_not_called()
        assert set(ClassSession.objects.values_list("sync_state", flat=True)) == {ClassSession.SyncState.IDLE}

    def it_never_pushes_a_demo_class_even_while_demo_classes_show() -> None:
        _enable()
        config = SiteConfiguration.load()
        config.display_demo_classes = True
        config.save(update_fields=["display_demo_classes"])
        demo = _live_class(slug="demo-welding", title="Demo Welding")
        _date(demo, 5)
        client = _google()
        with _with(client):
            sync_class_google_events.call(demo.pk)
        client.insert_event.assert_not_called()

    def it_removes_the_copies_once_the_class_stops_qualifying() -> None:
        _enable()
        offering = _live_class()
        session = _pushed(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.DRAFT)
        client = _google()
        with _with(client):
            sync_class_google_events.call(offering.pk)
        client.delete_event.assert_called_once_with(PUBLIC, f"g-{session.pk}")
        session.refresh_from_db()
        assert (session.google_event_id, session.google_ical_uid, session.sync_state) == (
            "",
            "",
            ClassSession.SyncState.IDLE,
        )


def describe_reconcile_class_google_events():
    def it_inserts_the_missing_updates_the_changed_and_leaves_the_rest_alone() -> None:
        _enable()
        offering = _live_class(title="Spoon Carving")
        missing = _date(offering, 3)
        changed = _pushed(offering, 10, google_payload_hash="stale")
        current = _pushed(offering, 17)
        client = _google()
        with _with(client):
            # The current one needs the fingerprint of the body it would send now.
            current.push_to_google(client=client)
            client.update_event.reset_mock()

            pushed, unchanged, removed = reconcile_class_google_events(timezone.now())

        assert (pushed, unchanged, removed) == (2, 1, 0)
        client.insert_event.assert_called_once()
        assert client.insert_event.call_args.args[1]["iCalUID"] == missing.own_google_uid
        client.update_event.assert_called_once()
        assert client.update_event.call_args.args[1] == f"g-{changed.pk}"

    def it_makes_no_call_on_a_quiet_day() -> None:
        _enable()
        offering = _live_class()
        _date(offering, 3)
        _date(offering, 10)
        client = _google()
        with _with(client):
            reconcile_class_google_events(timezone.now())
            client.insert_event.reset_mock()
            assert reconcile_class_google_events(timezone.now()) == (0, 2, 0)
        client.insert_event.assert_not_called()
        client.update_event.assert_not_called()

    def it_updates_a_copy_when_the_title_changed_since() -> None:
        _enable()
        offering = _live_class(title="Before")
        session = _date(offering, 3)
        client = _google()
        with _with(client):
            reconcile_class_google_events(timezone.now())
            ClassOffering.objects.filter(pk=offering.pk).update(title="After")
            assert reconcile_class_google_events(timezone.now()) == (1, 0, 0)
        client.update_event.assert_called_once()
        assert client.update_event.call_args.args[2]["summary"] == "After"
        session.refresh_from_db()
        assert session.sync_state == ClassSession.SyncState.SYNCED

    def it_deletes_the_copies_of_dates_that_no_longer_qualify() -> None:
        _enable()
        unpublished = _live_class()
        gone = _pushed(unpublished)
        ClassOffering.objects.filter(pk=unpublished.pk).update(status=ClassOffering.Status.CANCELLED)
        turned_private = _live_class()
        hidden = _pushed(turned_private)
        ClassOffering.objects.filter(pk=turned_private.pk).update(is_private=True)
        far = _pushed(_live_class())
        ClassSession.objects.filter(pk=far.pk).update(
            starts_at=timezone.now() + GOOGLE_CALENDAR_HORIZON + timedelta(days=20),
            ends_at=timezone.now() + GOOGLE_CALENDAR_HORIZON + timedelta(days=20, hours=2),
        )
        client = _google()
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (0, 0, 3)
        deleted = {call.args[1] for call in client.delete_event.call_args_list}
        assert deleted == {f"g-{gone.pk}", f"g-{hidden.pk}", f"g-{far.pk}"}
        assert not ClassSession.objects.pushed().exists()

    def it_keeps_the_copy_of_an_ended_date_of_a_class_still_listed() -> None:
        _enable()
        offering = _live_class()
        ended = _date(offering, 3)
        client = _google()
        with _with(client):
            # On Google with the fingerprint of its body, as a push leaves it; then it ends.
            ended.push_to_google(client=client)
            client.insert_event.reset_mock()
            ClassSession.objects.filter(pk=ended.pk).update(
                starts_at=timezone.now() - timedelta(days=2), ends_at=timezone.now() - timedelta(days=2, hours=-2)
            )
            ended.refresh_from_db()
            ClassSession.objects.filter(pk=ended.pk).update(
                google_payload_hash=google_body_fingerprint(build_session_body(ended))
            )
            assert reconcile_class_google_events(timezone.now()) == (0, 1, 0)
        client.delete_event.assert_not_called()
        client.update_event.assert_not_called()
        client.insert_event.assert_not_called()
        ended.refresh_from_db()
        assert ended.google_event_id == f"g{1}"

    def it_updates_the_copy_of_a_date_corrected_into_the_past() -> None:
        """#1524: an eleven month typo pushed to Google, then corrected to a two hour date already over."""
        _enable()
        offering = _live_class()
        typo = _date(offering, -330, hours=24 * 337)
        client = _google()
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (1, 0, 0)
            client.insert_event.assert_called_once()
            ClassSession.objects.filter(pk=typo.pk).update(ends_at=typo.starts_at + timedelta(hours=2))
            assert reconcile_class_google_events(timezone.now()) == (1, 0, 0)
        client.update_event.assert_called_once()
        assert client.update_event.call_args.args[1] == "g1"
        typo.refresh_from_db()
        assert client.update_event.call_args.args[2]["end"]["dateTime"] == typo.ends_at.isoformat()
        assert typo.sync_state == ClassSession.SyncState.SYNCED

    def it_never_inserts_an_ended_date_that_was_never_pushed() -> None:
        _enable()
        offering = _live_class()
        _date(offering, -2)
        client = _google()
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (0, 0, 0)
        client.insert_event.assert_not_called()
        client.update_event.assert_not_called()

    def it_leaves_every_wanted_date_pending_with_the_reason_while_sync_is_off() -> None:
        offering = _live_class()
        session = _date(offering, 3)
        client = _google()
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (1, 0, 0)
        client.insert_event.assert_not_called()
        session.refresh_from_db()
        assert (session.sync_state, session.sync_error) == (
            ClassSession.SyncState.PENDING,
            GoogleCalendarConfig.SYNC_OFF,
        )

    def it_leaves_every_wanted_date_pending_without_a_public_calendar_id() -> None:
        _enable(calendar_id="")
        session = _date(_live_class(), 3)
        client = _google()
        with _with(client):
            reconcile_class_google_events(timezone.now())
        client.insert_event.assert_not_called()
        session.refresh_from_db()
        assert (session.sync_state, session.sync_error) == (
            ClassSession.SyncState.PENDING,
            GoogleCalendarConfig.NO_CALENDAR,
        )

    def it_keeps_the_ids_of_a_copy_it_cannot_delete_while_sync_is_off() -> None:
        offering = _live_class()
        session = _pushed(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.DRAFT)
        client = _google()
        client.enabled = False
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (0, 0, 0)
        session.refresh_from_db()
        assert session.google_event_id == f"g-{session.pk}"

    def it_records_failed_and_keeps_the_ids_when_google_refuses_the_delete() -> None:
        _enable()
        offering = _live_class()
        session = _pushed(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.DRAFT)
        client = _google(delete_event=MagicMock(side_effect=_api_error(500)))
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (0, 0, 0)
        session.refresh_from_db()
        assert session.google_event_id == f"g-{session.pk}"
        assert session.sync_state == ClassSession.SyncState.FAILED
        assert session.sync_error.startswith("Could not remove it from Google Calendar")

    def it_counts_a_copy_already_gone_as_removed() -> None:
        _enable()
        offering = _live_class()
        _pushed(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.DRAFT)
        client = _google(delete_event=MagicMock(side_effect=_api_error(404)))
        with _with(client):
            assert reconcile_class_google_events(timezone.now()) == (0, 0, 1)
        assert not ClassSession.objects.pushed().exists()


def describe_remove_class_google_copies():
    def it_deletes_each_copy() -> None:
        client = _google()
        with _with(client):
            remove_class_google_copies.call([[PUBLIC, "a"], [PUBLIC, "b"]])
        assert [call.args for call in client.delete_event.call_args_list] == [(PUBLIC, "a"), (PUBLIC, "b")]

    def it_counts_a_copy_already_gone_as_deleted() -> None:
        client = _google(delete_event=MagicMock(side_effect=_api_error(410)))
        with _with(client), patch("core.tasks.enqueue_at_on_commit") as later:
            remove_class_google_copies.call([[PUBLIC, "a"]])
        later.assert_not_called()

    def it_queues_the_copies_left_for_another_try_when_google_refuses() -> None:
        client = _google(delete_event=MagicMock(side_effect=[None, GoogleCalendarError("boom")]))
        before = timezone.now()
        with _with(client), patch("core.tasks.enqueue_at_on_commit") as later:
            remove_class_google_copies.call([[PUBLIC, "a"], [PUBLIC, "b"]])
        later.assert_called_once()
        task, run_after, left, attempt = later.call_args.args
        assert task is remove_class_google_copies
        assert before + GOOGLE_REMOVE_RETRY_AFTER <= run_after <= timezone.now() + GOOGLE_REMOVE_RETRY_AFTER
        assert (left, attempt) == ([[PUBLIC, "b"]], 2)

    def it_fails_and_names_the_copies_on_the_last_try() -> None:
        client = _google(delete_event=MagicMock(side_effect=GoogleCalendarError("boom")))
        with (
            _with(client),
            patch("core.tasks.enqueue_at_on_commit") as later,
            pytest.raises(GoogleCalendarError, match=r"1 class date copies .* 4 tries: \[\['public@.*', 'a'\]\]"),
        ):
            remove_class_google_copies.call([[PUBLIC, "a"]], GOOGLE_REMOVE_ATTEMPTS)
        later.assert_not_called()

    def it_queues_every_copy_again_while_there_is_no_client_to_delete_with() -> None:
        # Sync off, or credentials unreadable at that moment: the ids are the last thing that names
        # the copies, so they are kept for the next try instead of dropped.
        client = _google()
        client.enabled = False
        with _with(client), patch("core.tasks.enqueue_at_on_commit") as later:
            remove_class_google_copies.call([[PUBLIC, "a"], [PUBLIC, "b"]])
        client.delete_event.assert_not_called()
        later.assert_called_once()
        task, _run_after, left, attempt = later.call_args.args
        assert (task, left, attempt) == (remove_class_google_copies, [[PUBLIC, "a"], [PUBLIC, "b"]], 2)

    def it_fails_and_names_the_copies_on_the_last_try_while_there_is_no_client() -> None:
        client = _google()
        client.enabled = False
        with (
            _with(client),
            patch("core.tasks.enqueue_at_on_commit") as later,
            pytest.raises(
                GoogleCalendarError,
                match=r"after 4 tries: \[\['public@.*', 'a'\]\]\. Last error: Google Calendar sync is turned off\.",
            ),
        ):
            remove_class_google_copies.call([[PUBLIC, "a"]], GOOGLE_REMOVE_ATTEMPTS)
        later.assert_not_called()


def describe_the_google_calendar_querysets():
    def it_lists_the_dates_that_are_an_event_right_now() -> None:
        now = timezone.now()
        offering = _live_class()
        in_progress = _date(offering, -0.02, hours=2)  # started half an hour ago, still running
        soon = _date(offering, 3)
        _date(offering, -2)  # over
        _date(offering, 200)  # past the horizon
        _date(ClassOfferingFactory(), 3)  # a draft's
        assert set(ClassSession.objects.on_google_calendar(now)) == {in_progress, soon}

    def it_keeps_the_copy_of_an_ended_date_but_not_one_past_the_horizon() -> None:
        now = timezone.now()
        offering = _live_class()
        ended = _date(offering, -2)
        _date(offering, 200)
        kept = ClassSession.objects.keeps_google_copy(now)
        assert set(kept) == {ended}

    def it_knows_the_pushed_dates_by_their_stored_uid() -> None:
        offering = _live_class()
        pushed = _pushed(offering)
        _date(offering, 9)
        assert list(ClassSession.objects.pushed()) == [pushed]
