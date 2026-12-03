"""BDD specs for Eventbrite orders of a linked calendar event arriving as guest list rows (#832 part 2a).

The Eventbrite client is :class:`FakeEventbrite`; no spec reaches Eventbrite. A webhook delivery
mirrors the whole listing, so each spec puts its orders on the listing (``sell``) as Eventbrite
would list them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import CommandError, call_command

from classes.eventbrite_orders import apply_order, pull_event_orders
from classes.models import Registration
from core.integrations.eventbrite import EventbriteClient, EventbriteError, EventbriteSync
from core.models import Notification
from membership.event_tasks import refresh_event_announcement
from membership.models import CommunityEvent, EventRSVP, Member
from tests.classes.eventbrite_fakes import FakeEventbrite, attendee, listed_class, order
from tests.membership.factories import CommunityEventFactory, EventRSVPFactory

pytestmark = pytest.mark.django_db

Source = EventRSVP.Source


@pytest.fixture
def eventbrite() -> Iterator[FakeEventbrite]:
    fake = FakeEventbrite()
    fake.event_orders["ev-9"] = []
    with patch.object(EventbriteClient, "from_settings", return_value=fake):
        yield fake


@pytest.fixture
def refresh() -> Iterator[MagicMock]:
    with patch.object(CommunityEvent, "refresh_discord_announcement") as refreshed:
        yield refreshed


def linked_event(**kwargs: Any) -> CommunityEvent:
    """A published community event an admin linked to listing ``ev-9`` in Django admin."""
    return CommunityEventFactory(community=True, eventbrite_event_id="ev-9", **kwargs)


def sell(eventbrite: FakeEventbrite, *orders: dict[str, Any]) -> None:
    """Put each order on listing ``ev-9`` (replacing one with the same id) and make it fetchable."""
    listing = eventbrite.event_orders["ev-9"]
    for placed in orders:
        eventbrite.orders[placed["id"]] = placed
        listing[:] = [o for o in listing if o["id"] != placed["id"]] + [placed]


def deliver(eventbrite: FakeEventbrite, placed: dict[str, Any]) -> None:
    """Eventbrite lists the order as it now stands, then delivers its webhook."""
    sell(eventbrite, placed)
    apply_order(placed["id"])


def rows(event: CommunityEvent) -> list[tuple[str, str, int, str, str]]:
    return [(r.email, r.name, r.party_size, r.source, r.eventbrite_order_id) for r in event.rsvps.order_by("email")]


def describe_an_order_for_a_linked_event():
    def it_makes_one_guest_list_row_per_email_with_its_ticket_count(eventbrite: FakeEventbrite):
        event = linked_event()

        deliver(
            eventbrite,
            order(
                "o-1",
                attendee("a-1", first="Ada", last="Lovelace", email="Ada@Example.com"),
                attendee("a-2", first="Ada", last="Lovelace", email="ada@example.com"),
                attendee("a-3", first="Grace", last="Hopper", email="grace@example.com"),
            ),
        )

        assert rows(event) == [
            ("ada@example.com", "Ada Lovelace", 2, Source.EVENTBRITE, "o-1"),
            ("grace@example.com", "Grace Hopper", 1, Source.EVENTBRITE, "o-1"),
        ]
        assert all(r.member_id is None for r in event.rsvps.all())
        assert event.rsvp_people_count() == 3
        assert eventbrite.args("list_event_orders") == ("ev-9",)

    def it_mirrors_every_order_of_the_listing_not_only_the_one_delivered(eventbrite: FakeEventbrite):
        event = linked_event()
        sell(eventbrite, order("o-1", attendee("a-1", first="Grace", last="Hopper", email="grace@example.com")))

        deliver(eventbrite, order("o-2", attendee("a-2")))

        assert rows(event) == [
            ("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-2"),
            ("grace@example.com", "Grace Hopper", 1, Source.EVENTBRITE, "o-1"),
        ]

    def it_counts_the_delivered_order_when_the_listing_has_not_caught_up(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))

        apply_order("o-1")

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    def it_creates_nothing_new_when_the_same_order_is_delivered_again(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1"), attendee("a-2")))
        before = list(event.rsvps.values_list("pk", "party_size"))

        apply_order("o-1")

        assert list(event.rsvps.values_list("pk", "party_size")) == before == [(before[0][0], 2)]

    def it_creates_no_registration_account_email_or_notification(
        eventbrite: FakeEventbrite, refresh: MagicMock, django_capture_on_commit_callbacks: Callable[..., Any]
    ):
        event = linked_event()
        users, members = User.objects.count(), Member.objects.count()

        with django_capture_on_commit_callbacks(execute=True):
            deliver(eventbrite, order("o-1", attendee("a-1", email="new@example.com"), attendee("a-2")))

        assert event.rsvps.count() == 2
        assert mail.outbox == []
        assert not Registration.objects.exists()
        assert (User.objects.count(), Member.objects.count()) == (users, members)
        assert not Notification.objects.exists()

    def it_names_the_row_from_a_live_ticket_when_an_earlier_one_was_refunded(eventbrite: FakeEventbrite):
        event = linked_event()

        deliver(
            eventbrite,
            order("o-1", attendee("a-1", first="Old", last="Name", refunded=True), attendee("a-2", first="  Ada")),
        )

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    def it_adds_no_row_for_an_email_whose_tickets_are_all_refunded_or_cancelled(eventbrite: FakeEventbrite):
        event = linked_event()

        deliver(
            eventbrite,
            order("o-1", attendee("a-1", refunded=True), attendee("a-2", email="b@example.com", cancelled=True)),
        )

        assert not event.rsvps.exists()

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def it_skips_a_ticket_with_no_email_and_says_so_without_an_address(
        eventbrite: FakeEventbrite, caplog: Any, blank: str | None
    ):
        event = linked_event()
        nameless = attendee("a-1", email="x")
        nameless["profile"]["email"] = blank

        with caplog.at_level(logging.WARNING, logger="membership.models"):
            deliver(eventbrite, order("o-1", nameless, attendee("a-2", email="grace@example.com")))

        assert [r.email for r in event.rsvps.all()] == ["grace@example.com"]
        assert "Eventbrite order o-1 has a ticket with no email; skipped." in caplog.text
        assert "@" not in caplog.text

    def it_skips_a_ticket_whose_profile_has_no_email_key(eventbrite: FakeEventbrite):
        event = linked_event()
        nameless = attendee("a-1")
        del nameless["profile"]["email"]

        deliver(eventbrite, order("o-1", nameless))

        assert not event.rsvps.exists()


def describe_several_orders_under_one_email():
    def it_sums_the_live_tickets_of_every_order(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1")))

        deliver(eventbrite, order("o-2", attendee("a-2"), attendee("a-3")))

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 3, Source.EVENTBRITE, "o-1")]

    def it_keeps_the_other_orders_people_when_one_order_is_refunded(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1")))
        deliver(eventbrite, order("o-2", attendee("a-2"), attendee("a-3")))

        deliver(eventbrite, order("o-1", attendee("a-1", refunded=True)))

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 2, Source.EVENTBRITE, "o-2")]


def describe_a_listing_that_lags():
    def it_keeps_a_row_from_an_order_the_listing_does_not_show_yet(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-2"] = order(
            "o-2",
            attendee("a-2", first="Bob", last="B", email="bob@example.com"),
            attendee("a-3", email="bob@example.com"),
        )
        apply_order("o-2")
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))

        apply_order("o-1")

        assert rows(event) == [
            ("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1"),
            ("bob@example.com", "Bob B", 2, Source.EVENTBRITE, "o-2"),
        ]

    def it_still_removes_a_row_whose_fetched_order_now_names_another_email(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))
        apply_order("o-1")
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1", email="grace@example.com"))

        apply_order("o-1")

        assert [r.email for r in event.rsvps.all()] == ["grace@example.com"]


def describe_the_event_lock():
    @pytest.mark.postgres_only
    def it_locks_the_event_row_before_reading_its_rows(eventbrite: FakeEventbrite):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))

        with CaptureQueriesContext(connection) as queries:
            apply_order("o-1")

        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        assert '"membership_communityevent"' in locks[0]
        assert '"membership_eventrsvp"' in locks[1]


def describe_a_refund_or_a_change():
    def it_removes_the_row_once_every_ticket_of_that_email_is_refunded(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1"), attendee("a-2", email="grace@example.com")))

        deliver(eventbrite, order("o-1", attendee("a-1", refunded=True), attendee("a-2", email="grace@example.com")))

        assert rows(event) == [("grace@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    def it_lowers_the_party_size_when_one_of_an_emails_tickets_is_cancelled(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1"), attendee("a-2")))

        deliver(eventbrite, order("o-1", attendee("a-1"), attendee("a-2", cancelled=True)))

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    def it_moves_the_row_when_an_updated_order_changes_the_email(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1")))

        deliver(eventbrite, order("o-1", attendee("a-1", first="Grace", last="Hopper", email="grace@example.com")))

        assert rows(event) == [("grace@example.com", "Grace Hopper", 1, Source.EVENTBRITE, "o-1")]

    def it_renames_the_row_when_the_ticket_holders_name_changes(eventbrite: FakeEventbrite):
        event = linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1")))
        pk = event.rsvps.get().pk

        deliver(eventbrite, order("o-1", attendee("a-1", first="Augusta")))

        assert rows(event) == [("ada@example.com", "Augusta Lovelace", 1, Source.EVENTBRITE, "o-1")]
        assert event.rsvps.get().pk == pk

    @pytest.mark.parametrize("source", [Source.BUTTON, Source.HUB, Source.STAFF, Source.SITE])
    def it_never_touches_a_row_that_came_through_another_door(eventbrite: FakeEventbrite, source: str):
        event = linked_event()
        mine = EventRSVPFactory(
            event=event, guest=True, email="ada@example.com", name="Ada", party_size=3, source=source
        )
        deliver(eventbrite, order("o-1", attendee("a-1")))
        deliver(eventbrite, order("o-1", attendee("a-1", refunded=True)))

        assert list(event.rsvps.values_list("pk", "name", "party_size", "source", "eventbrite_order_id")) == [
            (mine.pk, "Ada", 3, source, "")
        ]

    def it_never_touches_a_member_rsvp(eventbrite: FakeEventbrite):
        event = linked_event()
        member_row = EventRSVPFactory(event=event, source=Source.BUTTON)

        deliver(eventbrite, order("o-1", attendee("a-1", refunded=True)))

        assert list(event.rsvps.all()) == [member_row]

    def it_never_touches_another_events_eventbrite_rows(eventbrite: FakeEventbrite):
        other = CommunityEventFactory(community=True, eventbrite_event_id="ev-other")
        theirs = EventRSVPFactory(
            event=other, guest=True, email="ada@example.com", source=Source.EVENTBRITE, eventbrite_order_id="o-7"
        )
        linked_event()

        deliver(eventbrite, order("o-1", attendee("a-1", email="grace@example.com")))

        assert EventRSVP.objects.filter(pk=theirs.pk).exists()


def describe_the_announcement_count():
    def it_refreshes_the_embed_once_after_the_rows_change(
        eventbrite: FakeEventbrite, refresh: MagicMock, django_capture_on_commit_callbacks: Callable[..., Any]
    ):
        linked_event()

        with django_capture_on_commit_callbacks(execute=True):
            deliver(eventbrite, order("o-1", attendee("a-1"), attendee("a-2", email="grace@example.com")))

        refresh.assert_called_once_with()

    def it_does_not_refresh_on_a_redelivery_that_changes_nothing(
        eventbrite: FakeEventbrite, refresh: MagicMock, django_capture_on_commit_callbacks: Callable[..., Any]
    ):
        linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1")))

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            apply_order("o-1")

        assert callbacks == []
        refresh.assert_not_called()

    def it_refreshes_when_a_refund_only_removes_a_row(
        eventbrite: FakeEventbrite, refresh: MagicMock, django_capture_on_commit_callbacks: Callable[..., Any]
    ):
        linked_event()
        deliver(eventbrite, order("o-1", attendee("a-1")))

        with django_capture_on_commit_callbacks(execute=True):
            deliver(eventbrite, order("o-1", attendee("a-1", refunded=True)))

        refresh.assert_called_once_with()

    def it_skips_an_event_deleted_before_the_task_ran(refresh: MagicMock):
        refresh_event_announcement.call(999999)

        refresh.assert_not_called()


def describe_rsvp_guest_on_an_eventbrite_email():
    @pytest.mark.parametrize(
        "extra", [{}, {"source": Source.STAFF, "note": "Comp"}], ids=["public page", "staff add a guest"]
    )
    def it_hands_back_the_eventbrite_row_unchanged(extra: dict[str, Any]):
        event = linked_event()
        held = EventRSVPFactory(
            event=event,
            guest=True,
            name="Ada Lovelace",
            email="ada@example.com",
            party_size=2,
            source=Source.EVENTBRITE,
            eventbrite_order_id="o-1",
        )

        rsvp = event.rsvp_guest(name="Someone Else", email=" ADA@example.com ", party_size=5, **extra)

        assert rsvp.pk == held.pk
        assert rows(event) == [("ada@example.com", "Ada Lovelace", 2, Source.EVENTBRITE, "o-1")]
        assert event.rsvps.get().note == ""

    def it_updates_an_eventbrite_row_once_the_event_is_unlinked():
        event = CommunityEventFactory(community=True)
        held = EventRSVPFactory(
            event=event,
            guest=True,
            email="ada@example.com",
            party_size=2,
            source=Source.EVENTBRITE,
            eventbrite_order_id="o-1",
        )

        rsvp = event.rsvp_guest(name="Ada Lovelace", email="ada@example.com", party_size=4)

        assert rsvp.pk == held.pk
        assert rows(event) == [("ada@example.com", "Ada Lovelace", 4, Source.EVENTBRITE, "o-1")]


def describe_orders_that_are_not_for_a_linked_event():
    def it_does_nothing_for_an_id_no_class_or_event_lists(eventbrite: FakeEventbrite, caplog: Any):
        event = CommunityEventFactory(community=True, eventbrite_event_id="ev-other")
        CommunityEventFactory(community=True)
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))

        with caplog.at_level(logging.INFO, logger="classes.eventbrite_orders"):
            apply_order("o-1")

        assert not event.rsvps.exists()
        assert not EventRSVP.objects.exists()
        assert "which no plfog class lists" in caplog.text
        assert "list_event_orders" not in eventbrite.names()

    def it_still_seats_a_class_order_when_an_event_carries_the_same_id(eventbrite: FakeEventbrite):
        offering = listed_class()
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))

        with patch("classes.eventbrite_orders.send_finish_email"):
            apply_order("o-1")

        assert offering.registrations.filter(eventbrite_attendee_id="a-1").exists()
        assert not event.rsvps.exists()
        assert "list_event_orders" not in eventbrite.names()


def describe_pull_event_orders():
    def it_applies_every_order_and_counts_the_rows_it_added(eventbrite: FakeEventbrite):
        event = linked_event()
        sell(
            eventbrite,
            order("o-1", attendee("a-1"), attendee("a-2")),
            order("o-2", attendee("a-3", email="grace@example.com")),
            order("o-3", attendee("a-4", email="gone@example.com", refunded=True)),
        )

        assert pull_event_orders(event) == (3, 2)

        assert rows(event) == [
            ("ada@example.com", "Ada Lovelace", 2, Source.EVENTBRITE, "o-1"),
            ("grace@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-2"),
        ]
        assert eventbrite.args("list_event_orders") == ("ev-9",)

    def it_adds_nothing_when_run_twice(eventbrite: FakeEventbrite):
        event = linked_event()
        sell(eventbrite, order("o-1", attendee("a-1")))

        pull_event_orders(event)

        assert pull_event_orders(event) == (1, 0)
        assert event.rsvps.count() == 1

    def it_refuses_an_event_with_no_eventbrite_id(eventbrite: FakeEventbrite):
        event = CommunityEventFactory(community=True)

        with pytest.raises(EventbriteError, match="has no Eventbrite event id"):
            pull_event_orders(event)

        assert eventbrite.calls == []

    def it_refuses_while_sync_is_off(eventbrite: FakeEventbrite):
        eventbrite.enabled = False

        with pytest.raises(EventbriteError, match=EventbriteSync.SYNC_OFF):
            pull_event_orders(linked_event())


def describe_pull_eventbrite_orders_command():
    def it_reports_the_orders_applied_and_the_rows_added(eventbrite: FakeEventbrite):
        event = linked_event(title="Winter Market")
        sell(eventbrite, order("o-1", attendee("a-1")), order("o-2", attendee("a-2")))
        out = StringIO()

        call_command("pull_eventbrite_orders", str(event.pk), stdout=out)

        assert "Applied 2 Eventbrite order(s) to Winter Market; added 1 guest list row(s)." in out.getvalue()

    def it_fails_for_an_unknown_event(eventbrite: FakeEventbrite):
        with pytest.raises(CommandError, match="No calendar event 999999"):
            call_command("pull_eventbrite_orders", "999999")

    def it_fails_with_eventbrites_reason(eventbrite: FakeEventbrite):
        event = CommunityEventFactory(community=True)

        with pytest.raises(CommandError, match="has no Eventbrite event id"):
            call_command("pull_eventbrite_orders", str(event.pk))
