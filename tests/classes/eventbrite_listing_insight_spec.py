"""BDD specs for the daily Eventbrite listing check (#1438): the reads, the stored counts, the takedown alert.

Every Eventbrite call is mocked with respx at the HTTP layer, so a request the specs did not
expect fails, and ``_writes`` proves the job never sent anything but a GET.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest
import respx
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from core.events.registry import AUTOMATION_FAILED
from core.integrations.eventbrite import (
    API_BASE,
    EventbriteClient,
    EventbriteError,
    ListingInsight,
    read_listing_insight,
)
from core.models import Notification, ScheduledTaskRun
from core.scheduled_jobs import JOBS_BY_KEY, Cadence, Trigger, record_run
from membership.models import AdminCapability
from tests.membership.factories import UserFactory

pytestmark = pytest.mark.django_db

State = ClassOffering.EventbriteSyncState


def _order(created: str, *attendees: dict[str, bool]) -> dict[str, Any]:
    return {"id": created, "created": created, "attendees": list(attendees)}


_SEAT = {"refunded": False, "cancelled": False}


class FakeEventbriteApi:
    """The three reads the check makes, answered per event; anything else is a 404."""

    def __init__(self) -> None:
        self.status: dict[str, str] = {}
        self.active: dict[str, list[list[dict[str, Any]]]] = {}  # event id -> pages
        self.inactive: dict[str, list[dict[str, Any]]] = {}
        self.broken: set[str] = set()
        self.deleted: set[str] = set()
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        parts = request.url.path.strip("/").split("/")  # v3, events, <id>, [orders]
        event_id = parts[2]
        if event_id in self.broken:
            return httpx.Response(500, text="Eventbrite is down")
        if event_id in self.deleted:
            return httpx.Response(404, json={"error": "NOT_FOUND"})
        if len(parts) == 3:
            return httpx.Response(200, json={"id": event_id, "status": self.status[event_id]})
        status = request.url.params["status"]
        if status == "inactive":
            assert "expand" not in request.url.params
            return httpx.Response(200, json=_page(self.inactive.get(event_id, []), more=False))
        assert status == "active"
        assert request.url.params["expand"] == "attendees"
        pages = self.active.get(event_id, [[]])
        index = int(request.url.params.get("continuation", "0"))
        return httpx.Response(200, json=_page(pages[index], more=index + 1 < len(pages), next_token=index + 1))

    def writes(self) -> list[httpx.Request]:
        return [request for request in self.requests if request.method != "GET"]


def _page(orders: list[dict[str, Any]], *, more: bool, next_token: int = 0) -> dict[str, Any]:
    pagination: dict[str, Any] = {"has_more_items": more}
    if more:
        pagination["continuation"] = str(next_token)
    return {"orders": orders, "pagination": pagination}


@pytest.fixture
def api() -> Iterator[FakeEventbriteApi]:
    fake = FakeEventbriteApi()
    with respx.mock(assert_all_called=False) as router:
        router.route(url__startswith=API_BASE).mock(side_effect=fake.handle)
        yield fake


def _client() -> EventbriteClient:
    return EventbriteClient(token="tok", organization_id="org", venue_id="venue", organizer_id="organizer")


@pytest.fixture
def enabled() -> Iterator[EventbriteClient]:
    client = _client()
    with patch.object(EventbriteClient, "from_settings", return_value=client):
        yield client


def _listed(event_id: str, **kwargs: Any) -> ClassOffering:
    return cast(
        "ClassOffering",
        ClassOfferingFactory(
            **{
                "status": ClassOffering.Status.PUBLISHED,
                "eventbrite_enabled": True,
                "eventbrite_event_id": event_id,
                "eventbrite_sync_state": State.LISTED,
                "eventbrite_published": True,
                **kwargs,
            }
        ),
    )


def _webmaster() -> User:
    user = cast("User", UserFactory(username="eb-webmaster", email="eb-webmaster@example.com"))
    user.member.admin_capabilities.create(capability=AdminCapability.Capability.WEBMASTER)  # type: ignore[attr-defined]
    return user


def _check() -> str:
    out = StringIO()
    call_command("check_eventbrite_listings", stdout=out)
    return out.getvalue()


def describe_read_listing_insight():
    def it_counts_placed_orders_their_live_attendees_and_refunded_or_cancelled_orders(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.active["ev-1"] = [
            [_order("2026-12-01T18:00:00Z", _SEAT, _SEAT)],
            [_order("2026-12-02T18:00:00Z", _SEAT, {"refunded": True, "cancelled": False})],
            [_order("2026-11-30T18:00:00Z", {"refunded": False, "cancelled": True})],
        ]
        api.inactive["ev-1"] = [_order("2026-12-03T09:30:00Z"), _order("2026-11-29T09:30:00Z")]

        insight = read_listing_insight(_client(), "ev-1")

        assert insight == ListingInsight(
            status="live",
            placed_orders=3,
            attendees=3,
            cancelled_orders=2,
            newest_order_at=datetime(2026, 12, 2, 18, 0, tzinfo=UTC),
        )
        assert api.writes() == []

    def it_reads_no_orders_as_zero_with_no_newest_order(api: FakeEventbriteApi):
        api.status["ev-1"] = "draft"

        insight = read_listing_insight(_client(), "ev-1")

        assert insight == ListingInsight("draft", 0, 0, 0, None)

    def it_dates_the_newest_order_from_placed_orders_only(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.active["ev-1"] = [[_order("2026-12-01T01:00:00Z", _SEAT)]]
        api.inactive["ev-1"] = [_order("2026-12-04T01:00:00Z")]

        assert read_listing_insight(_client(), "ev-1").newest_order_at == datetime(2026, 12, 1, 1, 0, tzinfo=UTC)

    def it_has_no_newest_order_when_every_order_was_refunded_or_cancelled(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.inactive["ev-1"] = [_order("2026-12-04T01:00:00Z")]

        assert read_listing_insight(_client(), "ev-1") == ListingInsight("live", 0, 0, 1, None)

    def it_reads_a_404_as_deleted_on_eventbrite_without_reading_orders(api: FakeEventbriteApi):
        api.deleted.add("ev-1")

        assert read_listing_insight(_client(), "ev-1") == ListingInsight("deleted", 0, 0, 0, None)
        assert [request.url.path for request in api.requests] == ["/v3/events/ev-1/"]

    def it_raises_on_any_other_error(api: FakeEventbriteApi):
        api.broken.add("ev-1")

        with pytest.raises(EventbriteError) as raised:
            read_listing_insight(_client(), "ev-1")
        assert raised.value.status == 500

    def it_refuses_an_order_time_it_cannot_read(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.active["ev-1"] = [[_order("yesterday")]]

        with pytest.raises(EventbriteError, match="Unreadable order time"):
            read_listing_insight(_client(), "ev-1")

    def it_refuses_an_order_time_with_no_zone(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.active["ev-1"] = [[_order("2026-12-01T01:00:00")]]

        with pytest.raises(EventbriteError, match="Unreadable order time"):
            read_listing_insight(_client(), "ev-1")


def describe_record_eventbrite_insight():
    def it_stores_the_counts_without_touching_the_class_or_its_sync_fields():
        offering = _listed("ev-1", eventbrite_sync_error="kept")
        stamped = ClassOffering.objects.values_list("updated_at", flat=True).get(pk=offering.pk)
        insight = ListingInsight("live", 2, 3, 1, datetime(2026, 12, 3, 9, 30, tzinfo=UTC))

        assert offering.record_eventbrite_insight(insight) is False

        offering.refresh_from_db()
        assert (
            offering.eventbrite_status,
            offering.eventbrite_placed_orders,
            offering.eventbrite_attendees,
            offering.eventbrite_cancelled_orders,
            offering.eventbrite_newest_order_at,
        ) == ("live", 2, 3, 1, datetime(2026, 12, 3, 9, 30, tzinfo=UTC))
        assert offering.eventbrite_checked_at is not None
        assert offering.updated_at == stamped
        assert (offering.eventbrite_sync_state, offering.eventbrite_sync_error) == (State.LISTED, "kept")

    def it_alerts_when_a_published_listing_turns_to_a_draft():
        offering = _listed("ev-1", eventbrite_status="live")

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert offering.record_eventbrite_insight(ListingInsight("draft", 0, 0, 0, None)) is True

        alert.assert_called_once_with(offering)

    def it_does_not_alert_again_while_it_stays_a_draft():
        offering = _listed("ev-1", eventbrite_status="draft")

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert offering.record_eventbrite_insight(ListingInsight("draft", 0, 0, 0, None)) is False

        alert.assert_not_called()

    def it_does_not_alert_on_a_draft_plfog_never_published():
        offering = _listed("ev-1", eventbrite_published=False)

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert offering.record_eventbrite_insight(ListingInsight("draft", 0, 0, 0, None)) is False

        alert.assert_not_called()

    def it_alerts_once_when_a_published_listing_is_deleted_and_keeps_its_last_counts():
        offering = _listed(
            "ev-1",
            eventbrite_status="live",
            eventbrite_placed_orders=2,
            eventbrite_attendees=3,
            eventbrite_cancelled_orders=1,
        )

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert offering.record_eventbrite_insight(ListingInsight.deleted()) is True
            assert offering.record_eventbrite_insight(ListingInsight.deleted()) is False

        alert.assert_called_once_with(offering)
        offering.refresh_from_db()
        assert (
            offering.eventbrite_status,
            offering.eventbrite_placed_orders,
            offering.eventbrite_attendees,
            offering.eventbrite_cancelled_orders,
        ) == ("deleted", 2, 3, 1)
        assert offering.eventbrite_status_label == "Deleted on Eventbrite"

    def it_alerts_again_when_a_draft_listing_is_then_deleted():
        offering = _listed("ev-1", eventbrite_status="draft")

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert offering.record_eventbrite_insight(ListingInsight.deleted()) is True

        alert.assert_called_once_with(offering)

    def it_does_not_alert_on_a_deleted_listing_plfog_never_published():
        offering = _listed("ev-1", eventbrite_published=False, eventbrite_status="live")

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert offering.record_eventbrite_insight(ListingInsight.deleted()) is False

        alert.assert_not_called()

    def it_keeps_the_old_status_when_the_alert_fails_so_the_next_read_tries_again():
        offering = _listed("ev-1", eventbrite_status="live")

        with (
            patch("classes.emails.send_eventbrite_listing_down_alert", side_effect=RuntimeError("mail down")),
            pytest.raises(RuntimeError),
        ):
            offering.record_eventbrite_insight(ListingInsight("draft", 0, 0, 0, None))

        offering.refresh_from_db()
        assert offering.eventbrite_status == "live"


def describe_send_eventbrite_listing_down_alert():
    def it_tells_the_webmasters_once_by_bell_and_email(settings: Any):
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        webmaster = _webmaster()
        offering = _listed("ev-1", title="Intro to Welding")
        from classes.emails import send_eventbrite_listing_down_alert

        send_eventbrite_listing_down_alert(offering)
        send_eventbrite_listing_down_alert(offering)

        [bell] = Notification.objects.filter(user=webmaster, trigger=AUTOMATION_FAILED)
        assert bell.title == "Intro to Welding is no longer live on Eventbrite"
        assert f"/classes/teach/classes/{offering.pk}/eventbrite/" in bell.url
        [message] = [m for m in mail.outbox if webmaster.email in m.to]
        assert "draft" in message.body
        assert f"/classes/teach/classes/{offering.pk}/eventbrite/" in message.body

    def it_says_a_deleted_listing_was_deleted(settings: Any):
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        webmaster = _webmaster()
        offering = _listed("ev-1", eventbrite_status="deleted")
        from classes.emails import send_eventbrite_listing_down_alert

        send_eventbrite_listing_down_alert(offering)

        [message] = [m for m in mail.outbox if webmaster.email in m.to]
        assert "It was deleted on Eventbrite." in message.body


def describe_check_eventbrite_listings():
    def it_is_a_daily_job():
        assert JOBS_BY_KEY["check_eventbrite_listings"].cadence == Cadence.DAILY

    def it_does_nothing_while_eventbrite_sync_is_off(api: FakeEventbriteApi):
        _listed("ev-1")

        assert "nothing to check" in _check()

        assert api.requests == []

    def it_stores_placed_cancelled_and_empty_listings_and_skips_the_rest(
        api: FakeEventbriteApi, enabled: EventbriteClient
    ):
        placed = _listed("ev-placed")
        cancelled = _listed("ev-cancelled")
        empty = _listed("ev-empty")
        ended = _listed("ev-ended", eventbrite_sync_state=State.ENDED)
        never = cast("ClassOffering", ClassOfferingFactory())
        api.status.update({"ev-placed": "live", "ev-cancelled": "live", "ev-empty": "live"})
        api.active["ev-placed"] = [[_order("2026-12-01T18:00:00Z", _SEAT, _SEAT)]]
        api.inactive["ev-cancelled"] = [_order("2026-12-02T18:00:00Z")]

        assert "Checked 3 Eventbrite listing(s); 0 newly down" in _check()

        counts = {
            row.pk: (
                row.eventbrite_status,
                row.eventbrite_placed_orders,
                row.eventbrite_attendees,
                row.eventbrite_cancelled_orders,
            )
            for row in ClassOffering.objects.all()
        }
        assert counts[placed.pk] == ("live", 1, 2, 0)
        assert counts[cancelled.pk] == ("live", 0, 0, 1)
        assert counts[empty.pk] == ("live", 0, 0, 0)
        assert counts[ended.pk] == ("", 0, 0, 0)
        assert counts[never.pk] == ("", 0, 0, 0)
        assert {request.url.path.split("/")[3] for request in api.requests} == {
            "ev-placed",
            "ev-cancelled",
            "ev-empty",
        }
        assert api.writes() == []

    def it_alerts_once_when_a_listing_turns_to_a_draft_not_every_run(api: FakeEventbriteApi, enabled: EventbriteClient):
        _listed("ev-1", eventbrite_status="live")
        api.status["ev-1"] = "draft"

        with patch("classes.emails.send_eventbrite_listing_down_alert") as alert:
            assert "1 newly down" in _check()
            assert "0 newly down" in _check()

        assert alert.call_count == 1
        assert api.writes() == []

    def it_reads_the_other_listings_then_fails_the_run_and_alerts(api: FakeEventbriteApi, enabled: EventbriteClient):
        broken = _listed("ev-broken")
        fine = _listed("ev-fine")
        api.broken.add("ev-broken")
        api.status["ev-fine"] = "live"

        with (
            patch("core.scheduled_jobs.alert_webmasters") as alert,
            pytest.raises(CommandError, match=f"class {broken.pk}"),
            record_run("check_eventbrite_listings", trigger=Trigger.MANUAL),
        ):
            _check()

        fine.refresh_from_db()
        assert fine.eventbrite_status == "live"
        run = ScheduledTaskRun.objects.get(task_key="check_eventbrite_listings")
        assert run.status == ScheduledTaskRun.Status.FAILED
        alert.assert_called_once()

    def it_marks_a_404_deleted_alerts_once_and_never_reads_it_again(api: FakeEventbriteApi, enabled: EventbriteClient):
        offering = _listed("ev-1", eventbrite_status="live")
        api.deleted.add("ev-1")

        with (
            patch("classes.emails.send_eventbrite_listing_down_alert") as alert,
            record_run("check_eventbrite_listings", trigger=Trigger.MANUAL),
        ):
            assert "Checked 1 Eventbrite listing(s); 1 newly down" in _check()
            assert "Checked 0 Eventbrite listing(s)" in _check()

        alert.assert_called_once()
        offering.refresh_from_db()
        assert offering.eventbrite_status == "deleted"
        assert ScheduledTaskRun.objects.get(task_key="check_eventbrite_listings").status == ScheduledTaskRun.Status.OK
        assert len(api.requests) == 1

    def it_keeps_reading_after_an_alert_fails_then_fails_the_run(api: FakeEventbriteApi, enabled: EventbriteClient):
        first = _listed("ev-1", eventbrite_status="live")
        second = _listed("ev-2")
        api.status.update({"ev-1": "draft", "ev-2": "live"})

        with (
            patch("classes.emails.send_eventbrite_listing_down_alert", side_effect=RuntimeError("mail down")),
            patch("core.scheduled_jobs.alert_webmasters"),
            pytest.raises(CommandError, match=f"class {first.pk}: mail down"),
            record_run("check_eventbrite_listings", trigger=Trigger.MANUAL),
        ):
            _check()

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.eventbrite_status == "live"
        assert second.eventbrite_status == "live"
        assert (
            ScheduledTaskRun.objects.get(task_key="check_eventbrite_listings").status == ScheduledTaskRun.Status.FAILED
        )

    def it_records_a_clean_run(api: FakeEventbriteApi, enabled: EventbriteClient):
        with record_run("check_eventbrite_listings", trigger=Trigger.MANUAL):
            _check()

        assert ScheduledTaskRun.objects.get(task_key="check_eventbrite_listings").status == ScheduledTaskRun.Status.OK


def describe_eventbrite_listings_to_check():
    @pytest.mark.parametrize("status", ["canceled", "deleted"])
    def it_stops_reading_a_listing_eventbrite_canceled_or_deleted(status: str):
        _listed("ev-1", eventbrite_status=status)

        assert not ClassOffering.objects.eventbrite_listings_to_check().exists()

    @pytest.mark.parametrize("status", ["", "live", "started", "draft", "completed", "ended"])
    def it_keeps_reading_a_listing_that_can_go_live_again(status: str):
        offering = _listed("ev-1", eventbrite_status=status)

        assert list(ClassOffering.objects.eventbrite_listings_to_check()) == [offering]

    def it_stops_a_week_after_the_last_session_ends():
        now = timezone.now()
        recent = _listed("ev-recent")
        ClassSessionFactory(class_offering=recent, starts_at=now - timedelta(days=30))
        ClassSessionFactory(class_offering=recent, starts_at=now - timedelta(days=6, hours=23))
        stale = _listed("ev-stale")
        ClassSessionFactory(class_offering=stale, starts_at=now - timedelta(days=8))
        unscheduled = _listed("ev-unscheduled")

        found = set(ClassOffering.objects.eventbrite_listings_to_check(now=now).values_list("pk", flat=True))

        assert found == {recent.pk, unscheduled.pk}


def describe_needs_eventbrite_push():
    @pytest.mark.parametrize("state", [State.PENDING, State.FAILED])
    def it_lets_a_class_go_a_week_after_its_last_session_ends(state: str):
        # Class 604 failed on Nov 3 and class 675 sat pending from Oct 8; both had run by late November
        # and the hourly retry still pushed them on Dec 11, because nothing let a finished class out.
        now = timezone.now()
        recent = _listed("ev-recent", eventbrite_sync_state=state)
        ClassSessionFactory(class_offering=recent, starts_at=now - timedelta(days=30))
        ClassSessionFactory(class_offering=recent, starts_at=now - timedelta(days=6, hours=23))
        stale = _listed("ev-stale", eventbrite_sync_state=state)
        ClassSessionFactory(class_offering=stale, starts_at=now - timedelta(days=8))
        upcoming = _listed("ev-upcoming", eventbrite_sync_state=state)
        ClassSessionFactory(class_offering=upcoming, starts_at=now + timedelta(days=3))
        unscheduled = _listed("", eventbrite_sync_state=state)

        found = set(ClassOffering.objects.needs_eventbrite_push(now=now).values_list("pk", flat=True))

        assert found == {recent.pk, upcoming.pk, unscheduled.pk}

    def it_takes_a_finished_class_back_when_it_gets_new_dates():
        now = timezone.now()
        offering = _listed("ev-1", eventbrite_sync_state=State.PENDING)
        ClassSessionFactory(class_offering=offering, starts_at=now - timedelta(days=60))
        assert not ClassOffering.objects.needs_eventbrite_push(now=now).exists()

        ClassSessionFactory(class_offering=offering, starts_at=now + timedelta(days=10))

        assert list(ClassOffering.objects.needs_eventbrite_push(now=now)) == [offering]

    def it_still_leaves_out_listed_and_ended_classes():
        _listed("ev-listed")
        _listed("ev-ended", eventbrite_sync_state=State.ENDED)

        assert not ClassOffering.objects.needs_eventbrite_push().exists()
