"""BDD specs for the Google Calendar push service.

All mocked — these NEVER hit Google. The client is either patched at
``GoogleCalendarClient.from_settings`` or constructed with an injected fake ``service``.
"""

from __future__ import annotations

import base64
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from googleapiclient.errors import HttpError

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering, ClassSession
from core.integrations import google_calendar as gc
from core.models import SiteConfiguration
from membership.models import CommunityEvent
from tests.membership.factories import CommunityEventFactory, GuildFactory

CALENDAR_ID = "storedcal@group.calendar.google.com"  # a previously-stored calendar id (remove/delete cases)
MEMBER_CALENDAR_ID = "member@group.calendar.google.com"
PUBLIC_CALENDAR_ID = "public@group.calendar.google.com"


def _enable_config() -> SiteConfiguration:
    """Turn the admin runtime toggle on (the second sync gate) and set both target calendars."""
    config = SiteConfiguration.load()
    config.google_calendar_sync_enabled = True
    config.member_google_calendar_id = MEMBER_CALENDAR_ID
    config.public_google_calendar_id = PUBLIC_CALENDAR_ID
    config.save(
        update_fields=[
            "google_calendar_sync_enabled",
            "member_google_calendar_id",
            "public_google_calendar_id",
        ]
    )
    return config


def _fake_client(*, enabled: bool = True, **methods: MagicMock) -> MagicMock:
    client = MagicMock(spec=gc.GoogleCalendarClient)
    client.enabled = enabled
    client.insert_event = methods.get(
        "insert_event", MagicMock(return_value={"id": "gid", "iCalUID": "gid@google.com"})
    )
    client.update_event = methods.get(
        "update_event", MagicMock(return_value={"id": "gid", "iCalUID": "gid@google.com"})
    )
    client.delete_event = methods.get("delete_event", MagicMock(return_value=None))
    return client


def _http_error(status: int = 500) -> HttpError:
    resp = MagicMock(status=status, reason="Error")
    return HttpError(resp=resp, content=b'{"error": {"message": "boom"}}')


@pytest.mark.django_db
def describe_push_community_event():
    def describe_when_sync_is_disabled():
        def it_marks_pending_with_a_reason_and_makes_no_api_call():
            # Config toggle off (default) → disabled regardless of a valid target.
            event = CommunityEventFactory()
            client = _fake_client(enabled=False)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            assert event.sync_state == CommunityEvent.SyncState.PENDING
            assert event.sync_error == gc.GoogleCalendarConfig.SYNC_OFF
            client.insert_event.assert_not_called()
            client.update_event.assert_not_called()

    def describe_when_no_target_calendar():
        def it_marks_pending_when_the_member_calendar_is_unset():
            config = SiteConfiguration.load()
            config.google_calendar_sync_enabled = True
            config.member_google_calendar_id = ""
            config.save(update_fields=["google_calendar_sync_enabled", "member_google_calendar_id"])
            event = CommunityEventFactory(google_calendar_target=CommunityEvent.GoogleCalendarTarget.MEMBER)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=_fake_client()):
                gc.push_community_event(event)
            assert event.sync_state == CommunityEvent.SyncState.PENDING
            assert event.sync_error == gc.GoogleCalendarConfig.NO_CALENDAR

        def it_marks_pending_when_the_public_calendar_is_unset():
            config = SiteConfiguration.load()
            config.google_calendar_sync_enabled = True
            config.public_google_calendar_id = ""
            config.save(update_fields=["google_calendar_sync_enabled", "public_google_calendar_id"])
            event = CommunityEventFactory(google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=_fake_client()):
                gc.push_community_event(event)
            assert event.sync_state == CommunityEvent.SyncState.PENDING
            assert event.sync_error == gc.GoogleCalendarConfig.NO_CALENDAR

    def describe_target_calendar():
        def it_routes_a_member_event_to_the_member_calendar():
            _enable_config()
            event = CommunityEventFactory(google_calendar_target=CommunityEvent.GoogleCalendarTarget.MEMBER)
            insert = MagicMock(return_value={"id": "m1", "iCalUID": "m1@google.com"})
            client = _fake_client(insert_event=insert)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            assert insert.call_args.args[0] == MEMBER_CALENDAR_ID
            assert event.google_calendar_id == MEMBER_CALENDAR_ID

        def it_routes_a_public_event_to_the_public_calendar():
            _enable_config()
            event = CommunityEventFactory(google_calendar_target=CommunityEvent.GoogleCalendarTarget.PUBLIC)
            insert = MagicMock(return_value={"id": "p1", "iCalUID": "p1@google.com"})
            client = _fake_client(insert_event=insert)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            assert insert.call_args.args[0] == PUBLIC_CALENDAR_ID
            assert event.google_calendar_id == PUBLIC_CALENDAR_ID

        def it_routes_a_guild_event_by_target_not_by_guild():
            # Retired per-guild calendars: a guild event follows its target like any other event.
            _enable_config()
            event = CommunityEventFactory(
                guild=GuildFactory(), google_calendar_target=CommunityEvent.GoogleCalendarTarget.MEMBER
            )
            insert = MagicMock(return_value={"id": "g1", "iCalUID": "g1@google.com"})
            client = _fake_client(insert_event=insert)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            assert insert.call_args.args[0] == MEMBER_CALENDAR_ID

    def describe_insert():
        def it_inserts_and_stores_the_returned_ids():
            _enable_config()
            event = CommunityEventFactory()  # rides the model default target = PUBLIC
            insert = MagicMock(return_value={"id": "new123", "iCalUID": "new123@google.com"})
            client = _fake_client(insert_event=insert)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            insert.assert_called_once()
            assert insert.call_args.args[0] == PUBLIC_CALENDAR_ID
            assert event.google_event_id == "new123"
            assert event.google_ical_uid == "new123@google.com"
            assert event.google_calendar_id == PUBLIC_CALENDAR_ID
            assert event.sync_state == CommunityEvent.SyncState.SYNCED
            assert event.synced_at is not None
            assert event.sync_error == ""
            client.update_event.assert_not_called()

        def it_synthesizes_an_ical_uid_when_google_omits_it():
            _enable_config()
            event = CommunityEventFactory()
            client = _fake_client(insert_event=MagicMock(return_value={"id": "onlyid"}))
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            assert event.google_ical_uid == "onlyid@google.com"

    def describe_update():
        def it_updates_an_already_pushed_event_instead_of_inserting():
            _enable_config()
            event = CommunityEventFactory(google_event_id="existing1", google_calendar_id=PUBLIC_CALENDAR_ID)
            update = MagicMock(return_value={"id": "existing1", "iCalUID": "existing1@google.com"})
            client = _fake_client(update_event=update)
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)
            update.assert_called_once()
            assert update.call_args.args[:2] == (PUBLIC_CALENDAR_ID, "existing1")
            client.insert_event.assert_not_called()
            client.delete_event.assert_not_called()
            assert event.sync_state == CommunityEvent.SyncState.SYNCED

    def describe_target_change_after_push():
        """The event changes calendar: the same one, never a second, and no members-only word on the public calendar."""

        class Calendars:
            """Two Google calendars as the client sees them; ``refuse`` holds the next answers that are errors."""

            enabled = True

            def __init__(self, held_on: str) -> None:
                self.where: dict[str, str] = {"oldid": held_on}
                self.text: dict[str, str] = {"oldid": "before"}
                self.calls: list[tuple[str, str]] = []
                self.public_read: list[str] = []
                self.refuse: dict[str, list[int]] = {}
                self.loses_answer = False

            def _answer(self, verb: str, calendar_id: str, event_id: str | None = None) -> None:
                self.calls.append((verb, calendar_id))
                status = self.refuse.get(verb, [0]).pop(0) if self.refuse.get(verb) else 0
                if not status and event_id is not None and self.where.get(event_id) != calendar_id:
                    status = 404
                if status:
                    error = gc.GoogleCalendarError(f"status {status}")
                    error.__cause__ = _http_error(status)
                    raise error

            def _resource(self, event_id: str) -> dict:
                if self.where[event_id] == PUBLIC_CALENDAR_ID:
                    self.public_read.append(self.text[event_id])
                return {"id": event_id, "iCalUID": f"{event_id}@google.com"}

            def update_event(self, calendar_id: str, event_id: str, body: dict) -> dict:
                self._answer("update", calendar_id, event_id)
                self.text[event_id] = body["summary"]
                return self._resource(event_id)

            def move_event(self, calendar_id: str, event_id: str, destination: str) -> dict:
                self._answer("move", calendar_id, event_id)
                self.where[event_id] = destination
                if self.loses_answer:
                    self.loses_answer = False
                    raise gc.GoogleCalendarError("timed out")
                return self._resource(event_id)

            def get_event(self, calendar_id: str, event_id: str) -> dict:
                self._answer("get", calendar_id, event_id)
                return self._resource(event_id)

            def insert_event(self, calendar_id: str, body: dict) -> dict:
                self._answer("insert", calendar_id)
                self.where["newid"], self.text["newid"] = calendar_id, body["summary"]
                return self._resource("newid")

        def _gone() -> gc.GoogleCalendarError:
            gone = gc.GoogleCalendarError("not found")
            gone.__cause__ = _http_error(404)
            return gone

        def _going(target: str) -> tuple[CommunityEvent, Calendars]:
            _enable_config()
            member = target == "member"
            held_on = PUBLIC_CALENDAR_ID if member else MEMBER_CALENDAR_ID
            event = CommunityEventFactory(
                title="after",
                google_calendar_target=target,
                google_event_id="oldid",
                google_ical_uid="oldid@google.com",
                google_calendar_id=held_on,
            )
            return event, Calendars(held_on)

        def _push(event: CommunityEvent, calendars: Calendars) -> tuple[bool, list[str]]:
            """Push and save, and say what Google was asked for."""
            calendars.calls.clear()
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=calendars):
                took = event.push_to_google()
            event.refresh_from_db()
            return took, [verb for verb, _calendar in calendars.calls]

        def _finished(event: CommunityEvent, calendars: Calendars, calendar_id: str) -> None:
            assert (event.sync_state, event.google_event_id, event.google_calendar_id) == (
                "synced",
                "oldid",
                calendar_id,
            )
            assert calendars.where == {"oldid": calendar_id}  # one event, no second copy
            assert calendars.text == {"oldid": "after"}

        def it_moves_before_it_updates_when_going_to_members():
            event, calendars = _going("member")
            assert _push(event, calendars) == (True, ["move", "update"])
            _finished(event, calendars, MEMBER_CALENDAR_ID)
            assert "after" not in calendars.public_read  # members-only words never reached the public calendar

        def it_updates_before_it_moves_when_going_public():
            event, calendars = _going("public")
            assert _push(event, calendars) == (True, ["update", "move"])
            _finished(event, calendars, PUBLIC_CALENDAR_ID)
            assert "before" not in calendars.public_read

        @pytest.mark.parametrize(
            ("target", "verb", "first", "took", "held_on", "retry"),
            [
                ("member", "move", ["move"], False, PUBLIC_CALENDAR_ID, ["move", "update"]),
                ("member", "update", ["move", "update"], True, MEMBER_CALENDAR_ID, ["update"]),
                ("public", "update", ["update"], False, MEMBER_CALENDAR_ID, ["update", "move"]),
                ("public", "move", ["update", "move"], True, MEMBER_CALENDAR_ID, ["update", "move"]),
            ],
        )
        def it_marks_a_refused_step_failed_and_the_retry_finishes_it(target, verb, first, took, held_on, retry):
            event, calendars = _going(target)
            calendars.refuse = {verb: [500]}
            assert _push(event, calendars) == (took, first)
            assert (event.sync_state, event.google_calendar_id) == ("failed", held_on)
            assert calendars.where == {"oldid": held_on}
            if target == "member":
                assert "after" not in calendars.public_read
            assert _push(event, calendars) == (True, retry)
            _finished(event, calendars, MEMBER_CALENDAR_ID if target == "member" else PUBLIC_CALENDAR_ID)

        @pytest.mark.parametrize(
            ("target", "retry"),
            [("member", ["move", "get", "update"]), ("public", ["update", "move", "get", "update"])],
        )
        def it_finds_an_event_whose_move_was_never_answered(target, retry):
            event, calendars = _going(target)
            calendars.loses_answer = True
            _push(event, calendars)
            assert event.sync_state == "failed"
            assert _push(event, calendars) == (True, retry)
            _finished(event, calendars, MEMBER_CALENDAR_ID if target == "member" else PUBLIC_CALENDAR_ID)

        def it_follows_an_event_whose_lost_move_is_taken_back():
            # Sent public, the answer lost, and set back to members before the retry.
            event, calendars = _going("public")
            calendars.loses_answer = True
            _push(event, calendars)
            assert calendars.where == {"oldid": PUBLIC_CALENDAR_ID}
            event.google_calendar_target = CommunityEvent.GoogleCalendarTarget.MEMBER
            event.title = "private again"
            event.save()
            calendars.public_read.clear()
            assert _push(event, calendars) == (True, ["update", "get", "move", "update"])
            assert calendars.where == {"oldid": MEMBER_CALENDAR_ID}
            assert (event.sync_state, event.google_calendar_id) == ("synced", MEMBER_CALENDAR_ID)
            assert "private again" not in calendars.public_read

        def it_follows_a_lost_move_however_the_row_was_marked_since():
            # A worker killed after the move, or the sync switched off in between, leaves no FAILED to go by.
            event, calendars = _going("public")
            calendars.where["oldid"] = PUBLIC_CALENDAR_ID
            event.google_calendar_target, event.sync_state = "member", CommunityEvent.SyncState.SYNCED
            event.save()
            assert _push(event, calendars) == (True, ["update", "get", "move", "update"])
            assert calendars.where == {"oldid": MEMBER_CALENDAR_ID}

        def it_deletes_an_event_whose_move_was_never_answered():
            event, calendars = _going("public")
            calendars.loses_answer = True
            _push(event, calendars)
            deleted = []

            def delete_event(calendar_id: str, event_id: str) -> None:
                calendars._answer("delete", calendar_id, event_id)
                deleted.append(calendar_id)

            calendars.delete_event = delete_event
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=calendars):
                event.remove_from_google()
            assert deleted == [PUBLIC_CALENDAR_ID]

        def it_counts_a_copy_on_neither_calendar_as_deleted():
            event, _calendars = _going("public")
            client = _fake_client(delete_event=MagicMock(side_effect=_gone()))
            gc.delete_event_copy(client, event)
            # Both calendars, because a lost move may have taken it there; neither has it.
            assert [call.args[0] for call in client.delete_event.call_args_list] == [
                MEMBER_CALENDAR_ID,
                PUBLIC_CALENDAR_ID,
            ]

        def it_pushes_what_is_stored_now_not_what_a_job_read_earlier():
            # A retry job reads the row as public; before it pushes, an editor takes it back to members.
            event, calendars = _going("public")
            event.sync_state = CommunityEvent.SyncState.FAILED
            event.save()
            read_by_the_job = CommunityEvent.objects.get(pk=event.pk)
            event.google_calendar_target = CommunityEvent.GoogleCalendarTarget.MEMBER
            event.title = "for members"
            event.save()
            _push(event, calendars)
            _push(read_by_the_job, calendars)
            assert calendars.where == {"oldid": MEMBER_CALENDAR_ID}
            assert calendars.text == {"oldid": "for members"}
            assert calendars.public_read == []

        def it_keeps_the_copy_a_job_made_while_the_event_was_open_for_editing():
            _enable_config()
            event = CommunityEventFactory(title="before", sync_state=CommunityEvent.SyncState.PENDING)
            open_in_the_composer = CommunityEvent.objects.get(pk=event.pk)
            client = _fake_client()
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                event.push_to_google()
                open_in_the_composer.title = "after"
                open_in_the_composer.save_edit()
                open_in_the_composer.push_to_google()
            client.insert_event.assert_called_once()
            assert client.update_event.call_args.args[1] == "gid"
            event.refresh_from_db()
            assert (event.title, event.google_event_id) == ("after", "gid")

        def it_makes_an_event_deleted_by_hand_on_its_own_calendar_again():
            _enable_config()
            event = CommunityEventFactory(
                google_event_id="oldid", google_calendar_id=PUBLIC_CALENDAR_ID, sync_state="synced"
            )
            client = _fake_client(update_event=MagicMock(side_effect=gc.GoogleCalendarGone("deleted")))
            client.get_event = MagicMock(side_effect=gc.GoogleCalendarGone("deleted"))
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                assert event.push_to_google() is True
            assert (event.google_event_id, event.sync_state) == ("gid", "synced")

        def it_pushes_nothing_for_an_event_taken_down_or_deleted_meanwhile():
            event, calendars = _going("public")
            CommunityEvent.objects.filter(pk=event.pk).update(moderation_state="draft")
            assert _push(event, calendars) == (False, [])
            stale = CommunityEvent.objects.get(pk=event.pk)
            CommunityEvent.objects.all().delete()
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=calendars):
                assert stale.push_to_google() is False

        @pytest.mark.postgres_only
        def it_holds_the_row_while_google_answers():
            event, calendars = _going("public")
            with CaptureQueriesContext(connection) as ran:
                _push(event, calendars)
            assert any("FOR UPDATE" in query["sql"] for query in ran.captured_queries)

        def it_makes_no_second_copy_when_a_refused_move_reads_as_not_found():
            event, calendars = _going("member")
            calendars.refuse = {"move": [404]}
            assert _push(event, calendars) == (False, ["move", "get", "get"])
            assert (event.sync_state, calendars.where) == ("failed", {"oldid": PUBLIC_CALENDAR_ID})

        def it_waits_when_google_cannot_say_where_the_event_is():
            event, calendars = _going("member")
            calendars.refuse = {"move": [404], "get": [500]}
            assert _push(event, calendars) == (False, ["move", "get"])
            assert calendars.where == {"oldid": PUBLIC_CALENDAR_ID}

        @pytest.mark.parametrize("target", ["member", "public"])
        def it_makes_an_event_deleted_by_hand_again(target):
            event, calendars = _going(target)
            calendars.where.clear()
            assert _push(event, calendars)[0] is True
            assert calendars.calls[-1][0] == "insert"
            assert (event.google_event_id, event.sync_state) == ("newid", "synced")

        def it_counts_a_cancelled_copy_as_deleted():
            client = _fake_client()
            client.get_event = MagicMock(return_value={"id": "x", "status": "cancelled"})
            assert gc._copy_on(client, "cal", "x") is None

    def describe_failure():
        def it_marks_failed_with_a_truncated_error_and_never_raises():
            _enable_config()
            event = CommunityEventFactory()
            long_error = gc.GoogleCalendarError("x" * 900)
            client = _fake_client(insert_event=MagicMock(side_effect=long_error))
            with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
                gc.push_community_event(event)  # must not raise
            assert event.sync_state == CommunityEvent.SyncState.FAILED
            assert len(event.sync_error) == 500
            assert event.google_event_id == ""


@pytest.mark.django_db
def describe_remove_community_event():
    def it_deletes_when_ids_are_present():
        _enable_config()
        event = CommunityEventFactory(google_event_id="gid1", google_calendar_id=CALENDAR_ID)
        delete = MagicMock()
        client = _fake_client(delete_event=delete)
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            gc.remove_community_event(event)
        delete.assert_called_once_with(CALENDAR_ID, "gid1")

    def it_swallows_a_delete_error():
        _enable_config()
        event = CommunityEventFactory(google_event_id="gid1", google_calendar_id=CALENDAR_ID)
        client = _fake_client(delete_event=MagicMock(side_effect=gc.GoogleCalendarError("gone")))
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            gc.remove_community_event(event)  # must not raise

    def it_is_a_noop_when_disabled():
        event = CommunityEventFactory(google_event_id="gid1", google_calendar_id=CALENDAR_ID)
        client = _fake_client(enabled=False)
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            gc.remove_community_event(event)
        client.delete_event.assert_not_called()

    def it_is_a_noop_when_the_event_was_never_pushed():
        _enable_config()
        event = CommunityEventFactory()  # blank google_event_id
        client = _fake_client()
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            gc.remove_community_event(event)
        client.delete_event.assert_not_called()


@pytest.mark.django_db
def describe__build_event_body():
    def _event(**kwargs) -> CommunityEvent:
        defaults = dict(
            title="Forge Night",
            location="Bay 3",
            description="Bring a project.",
            starts_at=timezone.now() + timedelta(days=3),
            ends_at=timezone.now() + timedelta(days=3, hours=2),
        )
        defaults.update(kwargs)
        return CommunityEventFactory(**defaults)

    def it_appends_the_attribution_from_created_by():
        from django.contrib.auth.models import User

        creator = User.objects.create_user(username="ada", first_name="Ada", last_name="Lovelace", password="x")
        body = gc._build_event_body(_event(created_by=creator), actor=None)
        assert body["description"].endswith("Added by Ada Lovelace via FOG")
        assert body["description"].startswith("Bring a project.")

    def it_falls_back_to_the_submitter_then_the_actor_then_a_generic_name():
        from django.contrib.auth.models import User

        submitter = User.objects.create_user(username="grace", first_name="Grace", last_name="Hopper", password="x")
        by_submitter = gc._build_event_body(_event(created_by=None, submitted_by=submitter), actor=None)
        assert by_submitter["description"].endswith("Added by Grace Hopper via FOG")

        actor = User.objects.create_user(username="alan", first_name="Alan", last_name="Turing", password="x")
        by_actor = gc._build_event_body(_event(created_by=None, submitted_by=None), actor=actor)
        assert by_actor["description"].endswith("Added by Alan Turing via FOG")

        generic = gc._build_event_body(_event(created_by=None, submitted_by=None), actor=None)
        assert generic["description"].endswith("Added by a Past Lives member via FOG")

    def it_falls_back_to_the_username_when_a_user_has_no_name():
        from django.contrib.auth.models import User

        nameless = User.objects.create_user(username="just_username", password="x")
        body = gc._build_event_body(_event(created_by=nameless), actor=None)
        assert body["description"].endswith("Added by just_username via FOG")

    def it_falls_back_to_the_members_display_name_before_the_username():
        from django.contrib.auth.models import User

        from tests.membership.factories import MembershipPlanFactory

        MembershipPlanFactory()  # so the signal links a Member to the new user
        user = User.objects.create_user(username="prefonly", password="x")
        user.member.preferred_name = "Preferred Name"
        user.member.save(update_fields=["preferred_name"])
        body = gc._build_event_body(_event(created_by=user), actor=None)
        assert body["description"].endswith("Added by Preferred Name via FOG")

    def it_never_puts_a_legal_name_behind_a_preferred_one_on_the_public_calendar():
        from django.contrib.auth.models import User

        from tests.membership.factories import MembershipPlanFactory

        MembershipPlanFactory()  # so the signal links a Member to the new user
        user = User.objects.create_user(username="wren", first_name="Quinn", last_name="Ashdown", password="x")
        user.member.full_legal_name = "Quinn Ashdown"
        user.member.preferred_name = "Wren"
        user.member.name_shown_to_members = "full"
        user.member.save(update_fields=["full_legal_name", "preferred_name", "name_shown_to_members"])
        body = gc._build_event_body(_event(created_by=user), actor=None)
        assert body["description"].endswith("Added by Wren via FOG")
        assert "Ashdown" not in body["description"]

    def it_uses_the_username_when_the_user_has_no_linked_member():
        # A user with no Member row (getattr returns None) → the login name is the attribution.
        user = MagicMock()
        user.get_full_name.return_value = ""
        user.member = None
        user.get_username.return_value = "bare_login"
        assert gc._display_name(user) == "bare_login"

    def it_uses_timed_datetimes_in_the_portland_timezone():
        body = gc._build_event_body(_event(), actor=None)
        assert body["start"]["timeZone"] == "America/Los_Angeles"
        assert body["end"]["timeZone"] == "America/Los_Angeles"
        assert "dateTime" in body["start"]
        assert "date" not in body["start"]

    def it_omits_recurrence_for_a_one_off_event():
        body = gc._build_event_body(_event(recurrence=CommunityEvent.Recurrence.NONE), actor=None)
        assert "recurrence" not in body

    def it_prepends_a_join_online_line_when_video_url_is_set():
        body = gc._build_event_body(_event(video_url="https://meet.google.com/abc-defg-hij"), actor=None)
        assert body["description"].startswith("Join online: https://meet.google.com/abc-defg-hij")

    def it_omits_the_join_online_line_when_video_url_is_blank():
        body = gc._build_event_body(_event(video_url=""), actor=None)
        assert "Join online:" not in body["description"]

    @pytest.mark.parametrize(
        "recurrence",
        [
            CommunityEvent.Recurrence.MONTHLY,
            CommunityEvent.Recurrence.SEMI_MONTHLY,
            CommunityEvent.Recurrence.EVERY_2_MONTHS,
            CommunityEvent.Recurrence.EVERY_3_MONTHS,
            CommunityEvent.Recurrence.EVERY_6_MONTHS,
            CommunityEvent.Recurrence.YEARLY,
        ],
    )
    def it_round_trips_every_recurrence_flavor_through_ical_rrule(recurrence):
        event = _event(recurrence=recurrence)
        body = gc._build_event_body(event, actor=None)
        assert body["recurrence"] == [f"RRULE:{event.ical_rrule()}"]


@pytest.mark.django_db
def describe_CommunityEvent_push_to_google():
    def it_persists_the_sync_fields_after_a_successful_push():
        _enable_config()
        event = CommunityEventFactory()
        client = _fake_client(insert_event=MagicMock(return_value={"id": "saved1", "iCalUID": "saved1@google.com"}))
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            event.push_to_google()
        event.refresh_from_db()
        assert event.google_event_id == "saved1"
        assert event.sync_state == CommunityEvent.SyncState.SYNCED

    def it_persists_a_failed_state_without_raising():
        _enable_config()
        event = CommunityEventFactory()
        client = _fake_client(insert_event=MagicMock(side_effect=gc.GoogleCalendarError("nope")))
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            event.push_to_google()
        event.refresh_from_db()
        assert event.sync_state == CommunityEvent.SyncState.FAILED

    def it_delegates_removal_to_the_service():
        _enable_config()
        event = CommunityEventFactory(google_event_id="gid9", google_calendar_id=CALENDAR_ID)
        delete = MagicMock()
        client = _fake_client(delete_event=delete)
        with patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client):
            event.remove_from_google()
        delete.assert_called_once_with(CALENDAR_ID, "gid9")


def describe_GoogleCalendarClient():
    def describe_from_settings():
        def it_is_disabled_when_the_flag_is_off(settings):
            settings.GOOGLE_CALENDAR_SYNC_ENABLED = False
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = '{"type": "service_account"}'
            assert gc.GoogleCalendarClient.from_settings().enabled is False

        def it_is_disabled_when_the_creds_are_blank(settings):
            settings.GOOGLE_CALENDAR_SYNC_ENABLED = True
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = ""
            assert gc.GoogleCalendarClient.from_settings().enabled is False

        def it_is_disabled_when_the_creds_are_unparseable(settings):
            settings.GOOGLE_CALENDAR_SYNC_ENABLED = True
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = "not json {"
            assert gc.GoogleCalendarClient.from_settings().enabled is False

        def it_builds_a_service_from_raw_json(settings):
            settings.GOOGLE_CALENDAR_SYNC_ENABLED = True
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = '{"type": "service_account", "project_id": "p"}'
            with (
                patch("core.integrations.google_calendar.service_account") as sa,
                patch("core.integrations.google_calendar.build", return_value=MagicMock()) as build,
            ):
                client = gc.GoogleCalendarClient.from_settings()
            assert client.enabled is True
            sa.Credentials.from_service_account_info.assert_called_once()
            assert build.call_args.kwargs["cache_discovery"] is False
            assert build.call_args.kwargs["http"].http.timeout == 8

        def it_accepts_base64_encoded_creds(settings):
            settings.GOOGLE_CALENDAR_SYNC_ENABLED = True
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = base64.b64encode(b'{"type": "service_account"}').decode()
            with (
                patch("core.integrations.google_calendar.service_account"),
                patch("core.integrations.google_calendar.build", return_value=MagicMock()),
            ):
                assert gc.GoogleCalendarClient.from_settings().enabled is True

        def it_stays_disabled_when_credential_construction_raises(settings):
            settings.GOOGLE_CALENDAR_SYNC_ENABLED = True
            settings.GOOGLE_SERVICE_ACCOUNT_JSON = '{"type": "service_account"}'
            with patch("core.integrations.google_calendar.service_account") as sa:
                sa.Credentials.from_service_account_info.side_effect = ValueError("bad key")
                assert gc.GoogleCalendarClient.from_settings().enabled is False

    def describe_api_methods():
        def it_returns_the_resource_on_insert():
            service = MagicMock()
            service.events.return_value.insert.return_value.execute.return_value = {"id": "abc"}
            client = gc.GoogleCalendarClient(service=service)
            assert client.insert_event("cal", {"summary": "x"}) == {"id": "abc"}
            assert service.events.return_value.insert.call_args.kwargs["sendUpdates"] == "none"

        def it_returns_the_resource_on_update():
            service = MagicMock()
            service.events.return_value.patch.return_value.execute.return_value = {"id": "abc"}
            client = gc.GoogleCalendarClient(service=service)
            body = {"summary": "x", "location": "", "start": {"dateTime": "2027-01-07T18:00:00-08:00"}}
            assert client.update_event("cal", "abc", body) == {"id": "abc"}
            service.events.return_value.update.assert_not_called()
            service.events.return_value.patch.assert_called_once_with(
                calendarId="cal",
                eventId="abc",
                body={"summary": "x", "location": None, "start": {"date": None, **body["start"]}},
                sendUpdates="none",
                supportsAttachments=True,
            )

        def it_refuses_to_call_a_deleted_event_updated():
            service = MagicMock()
            service.events.return_value.patch.return_value.execute.return_value = {"id": "abc", "status": "cancelled"}
            with pytest.raises(gc.GoogleCalendarGone) as caught:
                gc.GoogleCalendarClient(service=service).update_event("cal", "abc", {"summary": "x"})
            assert gc._is_gone(caught.value)

        def it_deletes_without_returning():
            service = MagicMock()
            service.events.return_value.delete.return_value.execute.return_value = ""
            client = gc.GoogleCalendarClient(service=service)
            assert client.delete_event("cal", "abc") is None
            assert service.events.return_value.delete.call_args.kwargs["sendUpdates"] == "none"

        def it_wraps_httperror_as_googlecalendarerror():
            service = MagicMock()
            service.events.return_value.insert.return_value.execute.side_effect = _http_error()
            client = gc.GoogleCalendarClient(service=service)
            with pytest.raises(gc.GoogleCalendarError):
                client.insert_event("cal", {})

    def describe__parse_service_account_info():
        def it_rejects_json_that_is_not_an_object():
            # Valid JSON, but a list/number is not a service-account dict → None.
            assert gc._parse_service_account_info("[1, 2, 3]") is None


@pytest.mark.django_db
def describe__build_event_body_with_editor_html():
    def it_sends_the_description_as_plain_text():
        event = CommunityEventFactory(
            community=True, description="<p>Bring <strong>paper</strong>.</p><p>Second line</p>"
        )
        body = gc._build_event_body(event, actor=None)
        assert body["description"].startswith("Bring paper.\n\nSecond line\n\nAdded by")
        assert "<p>" not in body["description"]


# ---------------------------------------------------------------------------
# Class dates (#1512)
# ---------------------------------------------------------------------------


def _class_date(**offering_kwargs):
    """A published class with one date four days out."""
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, **offering_kwargs)
    start = timezone.now() + timedelta(days=4)
    return ClassSessionFactory(class_offering=offering, starts_at=start, ends_at=start + timedelta(hours=2))


def _pushed_date(**fields):
    """A date already on Google, as a successful push leaves it."""
    session = _class_date()
    values = {
        "google_event_id": "e1",
        "google_calendar_id": PUBLIC_CALENDAR_ID,
        "google_ical_uid": "u1",
        "sync_state": ClassSession.SyncState.SYNCED,
        **fields,
    }
    ClassSession.objects.filter(pk=session.pk).update(**values)
    session.refresh_from_db()
    return session


def _wrapped(status: int) -> gc.GoogleCalendarError:
    """A wrapped failure carrying an HTTP status, as ``GoogleCalendarClient._execute`` raises it."""
    error = gc.GoogleCalendarError(f"HTTP {status}")
    error.__cause__ = _http_error(status)
    return error


def _pushing(client):
    return patch.object(gc.GoogleCalendarClient, "from_settings", return_value=client)


@pytest.mark.django_db
def describe_build_session_body():
    def it_carries_the_stripped_title_the_description_cut_the_link_the_place_and_portland_times():
        session = _class_date(title="Intro to Welding - 6/5/26", description="A" * 600)

        body = gc.build_session_body(session)

        assert body["summary"] == "Intro to Welding"
        assert body["description"] == "A" * 500 + "\n\n" + session.class_offering.public_url
        assert body["location"] == "Past Lives Makerspace"
        assert body["start"] == {"dateTime": session.starts_at.isoformat(), "timeZone": "America/Los_Angeles"}
        assert body["end"] == {"dateTime": session.ends_at.isoformat(), "timeZone": "America/Los_Angeles"}
        assert "recurrence" not in body
        assert "iCalUID" not in body  # the insert adds it; an update never resends it

    def it_is_the_link_alone_when_the_class_has_no_description():
        session = _class_date(description="")
        assert gc.build_session_body(session)["description"] == session.class_offering.public_url


def describe_google_body_fingerprint():
    def it_is_the_same_whatever_the_key_order():
        assert gc.google_body_fingerprint({"a": 1, "b": [2]}) == gc.google_body_fingerprint({"b": [2], "a": 1})

    def it_changes_with_the_body():
        first = gc.google_body_fingerprint({"a": 1})
        assert first != gc.google_body_fingerprint({"a": 2})
        assert len(first) == 64


def describe_find_event():
    def it_returns_the_event_carrying_the_uid_cancelled_ones_included():
        service = MagicMock()
        service.events.return_value.list.return_value.execute.return_value = {"items": [{"id": "e1"}]}

        assert gc.GoogleCalendarClient(service).find_event("cal", "uid") == {"id": "e1"}

        service.events.return_value.list.assert_called_once_with(
            calendarId="cal", iCalUID="uid", maxResults=1, showDeleted=True
        )

    def it_returns_none_when_nothing_matches():
        service = MagicMock()
        service.events.return_value.list.return_value.execute.return_value = {}
        assert gc.GoogleCalendarClient(service).find_event("cal", "uid") is None


def describe_find_master():
    def it_picks_the_series_over_its_changed_dates():
        service = MagicMock()
        listed = {"items": [{"id": "e1_2", "recurringEventId": "e1"}, {"id": "e1"}]}
        service.events.return_value.list.return_value.execute.return_value = listed
        assert gc.GoogleCalendarClient(service).find_master("cal", "uid") == {"id": "e1"}
        service.events.return_value.list.assert_called_once_with(calendarId="cal", iCalUID="uid", maxResults=250)

    def it_returns_none_when_nothing_matches():
        service = MagicMock()
        service.events.return_value.list.return_value.execute.return_value = {}
        assert gc.GoogleCalendarClient(service).find_master("cal", "uid") is None


def describe_list_instances():
    def it_reads_every_page_up_to_the_moment_asked_for():
        service = MagicMock()
        pages = [{"items": [{"id": "a"}], "nextPageToken": "p2"}, {"items": [{"id": "b"}]}]
        service.events.return_value.instances.return_value.execute.side_effect = pages
        until = timezone.now()
        assert gc.GoogleCalendarClient(service).list_instances("cal", "e1", until=until) == [{"id": "a"}, {"id": "b"}]
        calls = [call.kwargs for call in service.events.return_value.instances.call_args_list]
        asked = {"calendarId": "cal", "eventId": "e1", "timeMax": until.isoformat(), "maxResults": 2500}
        assert calls == [{**asked, "pageToken": None}, {**asked, "pageToken": "p2"}]


@pytest.mark.django_db
def describe_push_class_session():
    def describe_the_gates():
        def it_is_pending_sync_off_while_the_admin_switch_is_off():
            session = _class_date()
            client = _fake_client()
            with _pushing(client):
                gc.push_class_session(session)
            assert (session.sync_state, session.sync_error) == ("pending", gc.GoogleCalendarConfig.SYNC_OFF)
            client.insert_event.assert_not_called()

        def it_is_pending_sync_off_when_the_client_is_disabled():
            _enable_config()
            session = _class_date()
            with _pushing(_fake_client(enabled=False)):
                gc.push_class_session(session)
            assert (session.sync_state, session.sync_error) == ("pending", gc.GoogleCalendarConfig.SYNC_OFF)

        def it_is_pending_no_calendar_without_a_public_calendar_id():
            config = _enable_config()
            config.public_google_calendar_id = ""
            config.save(update_fields=["public_google_calendar_id"])
            session = _class_date()
            client = _fake_client()
            with _pushing(client):
                gc.push_class_session(session)
            assert (session.sync_state, session.sync_error) == ("pending", gc.GoogleCalendarConfig.NO_CALENDAR)
            client.insert_event.assert_not_called()

    def describe_insert():
        def it_writes_plfogs_uid_to_the_row_before_the_call_and_stores_what_google_answered():
            _enable_config()
            session = _class_date()
            seen: dict[str, str] = {}

            def insert(calendar_id, body):
                seen["calendar"] = calendar_id
                seen["uid_on_row"] = ClassSession.objects.get(pk=session.pk).google_ical_uid
                seen["uid_sent"] = body["iCalUID"]
                return {"id": "new1", "iCalUID": body["iCalUID"]}

            with _pushing(_fake_client(insert_event=MagicMock(side_effect=insert))):
                gc.push_class_session(session)

            uid = f"plfog-session-{session.pk}@pastlives.space"
            assert seen == {"calendar": PUBLIC_CALENDAR_ID, "uid_on_row": uid, "uid_sent": uid}
            assert (session.google_event_id, session.google_ical_uid, session.google_calendar_id) == (
                "new1",
                uid,
                PUBLIC_CALENDAR_ID,
            )
            assert (session.sync_state, session.sync_error) == ("synced", "")
            assert session.synced_at is not None
            assert session.google_payload_hash == gc.google_body_fingerprint(gc.build_session_body(session))

        def it_uses_the_client_it_is_handed_without_building_one():
            _enable_config()
            session = _class_date()
            client = _fake_client()
            with patch.object(gc.GoogleCalendarClient, "from_settings", side_effect=AssertionError("built one")):
                gc.push_class_session(session, client=client)
            client.insert_event.assert_called_once()

        def it_adopts_the_live_copy_when_google_refuses_a_repeat_of_the_uid():
            _enable_config()
            session = _class_date()
            client = _fake_client(
                insert_event=MagicMock(side_effect=_wrapped(409)),
                update_event=MagicMock(return_value={"id": "live9"}),
            )
            client.find_event = MagicMock(return_value={"id": "live9"})

            with _pushing(client):
                gc.push_class_session(session)

            client.find_event.assert_called_once_with(PUBLIC_CALENDAR_ID, f"plfog-session-{session.pk}@pastlives.space")
            calendar_id, event_id, body = client.update_event.call_args.args
            assert (calendar_id, event_id) == (PUBLIC_CALENDAR_ID, "live9")
            assert body == {**gc.build_session_body(session), "status": "confirmed"}
            assert (session.google_event_id, session.sync_state) == ("live9", "synced")
            assert session.google_ical_uid == f"plfog-session-{session.pk}@pastlives.space"

        def it_revives_a_cancelled_copy_that_still_holds_plfogs_uid():
            # A copy deleted by hand on Google keeps its UID, so the repeat insert 409s: the copy
            # itself is brought back under its own id, never a second one made.
            _enable_config()
            session = _class_date()
            insert = MagicMock(side_effect=_wrapped(409))
            client = _fake_client(insert_event=insert, update_event=MagicMock(return_value={"id": "gone1"}))
            client.find_event = MagicMock(return_value={"id": "gone1", "status": "cancelled"})

            with _pushing(client):
                gc.push_class_session(session)

            insert.assert_called_once()
            calendar_id, event_id, body = client.update_event.call_args.args
            assert (calendar_id, event_id, body["status"]) == (PUBLIC_CALENDAR_ID, "gone1", "confirmed")
            assert (session.google_event_id, session.sync_state) == ("gone1", "synced")
            assert session.google_ical_uid == f"plfog-session-{session.pk}@pastlives.space"

        def it_fails_with_the_409_when_nothing_holds_plfogs_uid():
            # Never an insert under a UID the row does not hold: a crash before the save would
            # leave a copy nothing names. The date reads FAILED with Google's answer instead.
            _enable_config()
            session = _class_date()
            insert = MagicMock(side_effect=_wrapped(409))
            client = _fake_client(insert_event=insert)
            client.find_event = MagicMock(return_value=None)

            with _pushing(client):
                gc.push_class_session(session)

            insert.assert_called_once()
            client.update_event.assert_not_called()
            assert (session.sync_state, session.sync_error, session.google_event_id) == ("failed", "HTTP 409", "")
            assert session.google_ical_uid == f"plfog-session-{session.pk}@pastlives.space"

        def it_fails_on_any_other_refusal_of_the_insert():
            _enable_config()
            session = _class_date()
            with _pushing(_fake_client(insert_event=MagicMock(side_effect=gc.GoogleCalendarError("quota")))):
                gc.push_class_session(session)
            assert (session.sync_state, session.sync_error, session.google_event_id) == ("failed", "quota", "")

    def describe_update():
        def it_updates_the_stored_copy_on_the_public_calendar():
            _enable_config()
            session = _pushed_date(google_payload_hash="old")
            client = _fake_client(update_event=MagicMock(return_value={"id": "e1"}))

            with _pushing(client):
                gc.push_class_session(session)

            calendar_id, event_id, body = client.update_event.call_args.args
            assert (calendar_id, event_id) == (PUBLIC_CALENDAR_ID, "e1")
            assert body == gc.build_session_body(session)
            client.insert_event.assert_not_called()
            assert (session.google_event_id, session.google_ical_uid, session.sync_state) == ("e1", "u1", "synced")
            assert session.google_payload_hash == gc.google_body_fingerprint(body)

        def it_inserts_again_when_the_copy_was_deleted_on_google():
            _enable_config()
            session = _pushed_date()
            client = _fake_client(
                update_event=MagicMock(side_effect=_wrapped(404)),
                insert_event=MagicMock(return_value={"id": "again"}),
            )

            with _pushing(client):
                gc.push_class_session(session)

            assert (session.google_event_id, session.sync_state) == ("again", "synced")
            assert session.google_ical_uid == f"plfog-session-{session.pk}@pastlives.space"

        def it_fails_and_keeps_the_ids_when_the_update_is_refused():
            _enable_config()
            session = _pushed_date()
            with _pushing(_fake_client(update_event=MagicMock(side_effect=_wrapped(500)))):
                gc.push_class_session(session)
            assert (session.google_event_id, session.sync_state, session.sync_error) == ("e1", "failed", "HTTP 500")

        def it_treats_a_transport_failure_as_a_failure_not_as_gone():
            _enable_config()
            session = _pushed_date()
            client = _fake_client(update_event=MagicMock(side_effect=gc.GoogleCalendarError("socket closed")))
            with _pushing(client):
                gc.push_class_session(session)
            client.insert_event.assert_not_called()
            assert (session.sync_state, session.sync_error) == ("failed", "socket closed")

        def it_moves_the_copy_when_the_public_calendar_id_changed():
            _enable_config()
            session = _pushed_date(google_calendar_id="old@group.calendar.google.com")
            client = _fake_client(insert_event=MagicMock(return_value={"id": "moved", "iCalUID": "moved@google.com"}))

            with _pushing(client):
                gc.push_class_session(session)

            client.delete_event.assert_called_once_with("old@group.calendar.google.com", "e1")
            client.update_event.assert_not_called()
            assert (session.google_event_id, session.google_calendar_id) == ("moved", PUBLIC_CALENDAR_ID)

        def it_fails_the_move_when_the_old_copy_cannot_be_deleted():
            _enable_config()
            session = _pushed_date(google_calendar_id="old@group.calendar.google.com")
            client = _fake_client(delete_event=MagicMock(side_effect=_wrapped(500)))

            with _pushing(client):
                gc.push_class_session(session)

            client.insert_event.assert_not_called()
            assert (session.google_event_id, session.google_calendar_id, session.sync_state) == (
                "e1",
                "old@group.calendar.google.com",
                "failed",
            )


@pytest.mark.django_db
def describe_remove_class_session_copy():
    def it_is_true_for_a_date_never_pushed():
        with patch.object(gc.GoogleCalendarClient, "from_settings", side_effect=AssertionError("built one")):
            assert gc.remove_class_session_copy(_class_date()) is True

    def it_is_false_and_records_nothing_while_sync_is_off():
        session = _pushed_date()
        with _pushing(_fake_client(enabled=False)):
            assert gc.remove_class_session_copy(session) is False
        assert (session.sync_state, session.google_event_id) == ("synced", "e1")

    def it_deletes_the_copy():
        session = _pushed_date()
        client = _fake_client()
        with _pushing(client):
            assert gc.remove_class_session_copy(session) is True
        client.delete_event.assert_called_once_with(PUBLIC_CALENDAR_ID, "e1")

    def it_counts_a_copy_already_gone_as_removed():
        session = _pushed_date()
        with _pushing(_fake_client(delete_event=MagicMock(side_effect=_wrapped(410)))):
            assert gc.remove_class_session_copy(session) is True

    def it_records_failed_when_google_refuses():
        session = _pushed_date()
        with _pushing(_fake_client(delete_event=MagicMock(side_effect=_wrapped(500)))):
            assert gc.remove_class_session_copy(session) is False
        assert session.sync_state == "failed"
        assert session.sync_error == "Could not remove it from Google Calendar: HTTP 500"
