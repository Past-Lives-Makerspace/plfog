"""BDD specs for the daily Eventbrite listing check (#1438): the reads, the stored counts, the takedown alert.

Every Eventbrite call is mocked with respx at the HTTP layer, so a request the specs did not
expect fails, and ``_writes`` proves the job never sent anything but a GET.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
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

from classes.factories import ClassOfferingFactory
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
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        parts = request.url.path.strip("/").split("/")  # v3, events, <id>, [orders]
        event_id = parts[2]
        if event_id in self.broken:
            return httpx.Response(500, text="Eventbrite is down")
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
    def it_counts_placed_orders_their_live_attendees_and_unfinished_checkouts(api: FakeEventbriteApi):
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
            unfinished_orders=2,
            newest_order_at=datetime(2026, 12, 3, 9, 30, tzinfo=UTC),
        )
        assert api.writes() == []

    def it_reads_no_orders_as_zero_with_no_newest_order(api: FakeEventbriteApi):
        api.status["ev-1"] = "draft"

        insight = read_listing_insight(_client(), "ev-1")

        assert insight == ListingInsight("draft", 0, 0, 0, None)

    def it_dates_the_newest_order_from_a_placed_one_when_it_is_latest(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.active["ev-1"] = [[_order("2026-12-04T01:00:00Z", _SEAT)]]
        api.inactive["ev-1"] = [_order("2026-12-01T01:00:00Z")]

        assert read_listing_insight(_client(), "ev-1").newest_order_at == datetime(2026, 12, 4, 1, 0, tzinfo=UTC)

    def it_refuses_an_order_time_it_cannot_read(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.inactive["ev-1"] = [_order("yesterday")]

        with pytest.raises(EventbriteError, match="Unreadable order time"):
            read_listing_insight(_client(), "ev-1")

    def it_refuses_an_order_time_with_no_zone(api: FakeEventbriteApi):
        api.status["ev-1"] = "live"
        api.inactive["ev-1"] = [_order("2026-12-01T01:00:00")]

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
            offering.eventbrite_unfinished_orders,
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


def describe_check_eventbrite_listings():
    def it_is_a_daily_job():
        assert JOBS_BY_KEY["check_eventbrite_listings"].cadence == Cadence.DAILY

    def it_does_nothing_while_eventbrite_sync_is_off(api: FakeEventbriteApi):
        _listed("ev-1")

        assert "nothing to check" in _check()

        assert api.requests == []

    def it_stores_placed_inactive_and_empty_listings_and_skips_the_rest(
        api: FakeEventbriteApi, enabled: EventbriteClient
    ):
        placed = _listed("ev-placed")
        unfinished = _listed("ev-unfinished")
        empty = _listed("ev-empty")
        ended = _listed("ev-ended", eventbrite_sync_state=State.ENDED)
        never = cast("ClassOffering", ClassOfferingFactory())
        api.status.update({"ev-placed": "live", "ev-unfinished": "live", "ev-empty": "live"})
        api.active["ev-placed"] = [[_order("2026-12-01T18:00:00Z", _SEAT, _SEAT)]]
        api.inactive["ev-unfinished"] = [_order("2026-12-02T18:00:00Z")]

        assert "Checked 3 Eventbrite listing(s); 0 newly down" in _check()

        counts = {
            row.pk: (
                row.eventbrite_status,
                row.eventbrite_placed_orders,
                row.eventbrite_attendees,
                row.eventbrite_unfinished_orders,
            )
            for row in ClassOffering.objects.all()
        }
        assert counts[placed.pk] == ("live", 1, 2, 0)
        assert counts[unfinished.pk] == ("live", 0, 0, 1)
        assert counts[empty.pk] == ("live", 0, 0, 0)
        assert counts[ended.pk] == ("", 0, 0, 0)
        assert counts[never.pk] == ("", 0, 0, 0)
        assert {request.url.path.split("/")[3] for request in api.requests} == {
            "ev-placed",
            "ev-unfinished",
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

    def it_records_a_clean_run(api: FakeEventbriteApi, enabled: EventbriteClient):
        with record_run("check_eventbrite_listings", trigger=Trigger.MANUAL):
            _check()

        assert ScheduledTaskRun.objects.get(task_key="check_eventbrite_listings").status == ScheduledTaskRun.Status.OK
