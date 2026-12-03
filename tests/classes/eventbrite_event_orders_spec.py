"""BDD specs for Eventbrite orders of a linked calendar event arriving as guest list rows (#832 part 2a).

The Eventbrite client is :class:`FakeEventbrite`; no spec reaches Eventbrite.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from io import StringIO
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import CommandError, call_command

from classes.eventbrite_orders import apply_order, pull_event_orders
from classes.models import Registration
from core.integrations.eventbrite import EventbriteClient, EventbriteError, EventbriteSync
from core.models import Notification
from membership.models import CommunityEvent, EventRSVP, Member
from tests.classes.eventbrite_fakes import FakeEventbrite, attendee, listed_class, order
from tests.membership.factories import CommunityEventFactory, EventRSVPFactory

pytestmark = pytest.mark.django_db

Source = EventRSVP.Source


@pytest.fixture
def eventbrite() -> Iterator[FakeEventbrite]:
    fake = FakeEventbrite()
    with patch.object(EventbriteClient, "from_settings", return_value=fake):
        yield fake


def linked_event(**kwargs: Any) -> CommunityEvent:
    """A published community event an admin linked to listing ``ev-9`` in Django admin."""
    return CommunityEventFactory(community=True, eventbrite_event_id="ev-9", **kwargs)


def rows(event: CommunityEvent) -> list[tuple[str, str, int, str, str]]:
    return [(r.email, r.name, r.party_size, r.source, r.eventbrite_order_id) for r in event.rsvps.order_by("email")]


def describe_an_order_for_a_linked_event():
    def it_makes_one_guest_list_row_per_email_with_its_ticket_count(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order(
            "o-1",
            attendee("a-1", first="Ada", last="Lovelace", email="Ada@Example.com"),
            attendee("a-2", first="Ada", last="Lovelace", email="ada@example.com"),
            attendee("a-3", first="Grace", last="Hopper", email="grace@example.com"),
        )

        apply_order("o-1")

        assert rows(event) == [
            ("ada@example.com", "Ada Lovelace", 2, Source.EVENTBRITE, "o-1"),
            ("grace@example.com", "Grace Hopper", 1, Source.EVENTBRITE, "o-1"),
        ]
        assert all(r.member_id is None for r in event.rsvps.all())
        assert event.rsvp_people_count() == 3

    def it_creates_nothing_new_when_the_same_order_is_delivered_again(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"), attendee("a-2"))

        apply_order("o-1")
        before = list(event.rsvps.values_list("pk", "party_size"))
        apply_order("o-1")

        assert list(event.rsvps.values_list("pk", "party_size")) == before == [(before[0][0], 2)]

    def it_creates_no_registration_account_email_push_or_discord_post(
        eventbrite: FakeEventbrite, django_capture_on_commit_callbacks: Callable[..., Any]
    ):
        event = linked_event()
        users, members = User.objects.count(), Member.objects.count()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1", email="new@example.com"), attendee("a-2"))

        with django_capture_on_commit_callbacks() as callbacks:
            apply_order("o-1")

        assert event.rsvps.count() == 2
        assert callbacks == []
        assert mail.outbox == []
        assert not Registration.objects.exists()
        assert (User.objects.count(), Member.objects.count()) == (users, members)
        assert not Notification.objects.exists()

    def it_names_the_row_from_a_live_ticket_when_an_earlier_one_was_refunded(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order(
            "o-1",
            attendee("a-1", first="Old", last="Name", refunded=True),
            attendee("a-2", first="  Ada", last="Lovelace  "),
        )

        apply_order("o-1")

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    def it_adds_no_row_for_an_email_whose_tickets_are_all_refunded_or_cancelled(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order(
            "o-1", attendee("a-1", refunded=True), attendee("a-2", email="b@example.com", cancelled=True)
        )

        apply_order("o-1")

        assert not event.rsvps.exists()


def describe_a_refund():
    def it_removes_the_row_once_every_ticket_of_that_email_is_refunded(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"), attendee("a-2", email="grace@example.com"))
        apply_order("o-1")

        eventbrite.orders["o-1"] = order(
            "o-1", attendee("a-1", refunded=True), attendee("a-2", email="grace@example.com")
        )
        apply_order("o-1")

        assert rows(event) == [("grace@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    def it_lowers_the_party_size_when_one_of_an_emails_tickets_is_cancelled(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"), attendee("a-2"))
        apply_order("o-1")

        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"), attendee("a-2", cancelled=True))
        apply_order("o-1")

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]

    @pytest.mark.parametrize("source", [Source.BUTTON, Source.HUB, Source.STAFF, Source.SITE])
    def it_never_touches_a_row_that_came_through_another_door(eventbrite: FakeEventbrite, source: str):
        event = linked_event()
        mine = EventRSVPFactory(
            event=event, guest=True, email="ada@example.com", name="Ada", party_size=3, source=source
        )
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))
        apply_order("o-1")
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1", refunded=True))
        apply_order("o-1")

        assert list(event.rsvps.values_list("pk", "name", "party_size", "source", "eventbrite_order_id")) == [
            (mine.pk, "Ada", 3, source, "")
        ]

    def it_never_touches_a_member_rsvp(eventbrite: FakeEventbrite):
        event = linked_event()
        member_row = EventRSVPFactory(event=event, source=Source.BUTTON)
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1", refunded=True))

        apply_order("o-1")

        assert list(event.rsvps.all()) == [member_row]

    def it_leaves_another_orders_row_for_the_same_email_alone(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))
        eventbrite.orders["o-2"] = order("o-2", attendee("a-2"), attendee("a-3"))
        apply_order("o-1")

        apply_order("o-2")
        eventbrite.orders["o-2"] = order("o-2", attendee("a-2", refunded=True), attendee("a-3", refunded=True))
        apply_order("o-2")

        assert rows(event) == [("ada@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-1")]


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

    def it_still_seats_a_class_order_when_an_event_carries_the_same_id(eventbrite: FakeEventbrite):
        offering = listed_class()
        event = linked_event()
        eventbrite.orders["o-1"] = order("o-1", attendee("a-1"))

        with patch("classes.eventbrite_orders.send_finish_email"):
            apply_order("o-1")

        assert offering.registrations.filter(eventbrite_attendee_id="a-1").exists()
        assert not event.rsvps.exists()


def describe_pull_event_orders():
    def it_applies_every_order_and_counts_the_rows_it_added(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.event_orders["ev-9"] = [
            order("o-1", attendee("a-1"), attendee("a-2")),
            order("o-2", attendee("a-3", email="grace@example.com")),
            order("o-3", attendee("a-4", email="gone@example.com", refunded=True)),
        ]

        assert pull_event_orders(event) == (3, 2)

        assert rows(event) == [
            ("ada@example.com", "Ada Lovelace", 2, Source.EVENTBRITE, "o-1"),
            ("grace@example.com", "Ada Lovelace", 1, Source.EVENTBRITE, "o-2"),
        ]
        assert eventbrite.args("list_event_orders") == ("ev-9",)

    def it_adds_nothing_when_run_twice(eventbrite: FakeEventbrite):
        event = linked_event()
        eventbrite.event_orders["ev-9"] = [order("o-1", attendee("a-1"))]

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
        eventbrite.event_orders["ev-9"] = [order("o-1", attendee("a-1")), order("o-2", attendee("a-2"))]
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
