"""The open classes feed the pastlives.space homepage carousel reads (plm-website specs/classes-feed.md)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory, daytime
from classes.feed import FEED_LIMIT
from classes.models import ClassOffering, RegistrationStatus
from tests.membership.factories import MemberFactory

pytestmark = pytest.mark.django_db

FEED = reverse("classes:open_classes_feed")


def _published(title: str, days: float | None, **kwargs) -> ClassOffering:
    """A published public class with one session ``days`` out, or none when ``days`` is None."""
    run = ClassOfferingFactory(title=title, status=ClassOffering.Status.PUBLISHED, **kwargs)
    if days is not None:
        start = timezone.now() + timedelta(days=days)
        ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=2))
    return run


def _flexible(title: str) -> ClassOffering:
    return _published(title, None, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)


def _titles(client, **headers) -> list[str]:
    return [entry["title"] for entry in client.get(FEED, **headers).json()["classes"]]


def describe_open_classes_feed():
    def it_lists_dated_classes_soonest_first_then_book_any_time(client):
        _flexible("Any Time Lathe")
        _published("Later Welding", 20)
        _published("Sooner Pottery", 3)

        assert _titles(client) == ["Sooner Pottery", "Later Welding", "Any Time Lathe"]

    def it_leaves_out_a_class_past_its_registration_cutoff(client):
        _published("Closed Tomorrow", 1, registration_cutoff_hours=48)
        _published("Open Tomorrow", 1, registration_cutoff_hours=12)

        assert _titles(client) == ["Open Tomorrow"]

    def it_leaves_out_a_class_that_has_started(client):
        run = _published("Already Started", None)
        start = timezone.now() - timedelta(hours=1)
        ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=3))

        assert _titles(client) == []

    def it_leaves_out_private_and_unpublished_classes(client):
        _published("Private Lesson", 5, is_private=True)
        ClassOfferingFactory(title="Draft Class", status=ClassOffering.Status.DRAFT)
        _published("Public Class", 5)

        assert _titles(client) == ["Public Class"]

    def it_shows_a_class_with_several_open_runs_once_at_its_soonest(client):
        later = _published("Forge Basics", 30)
        sooner = _published("Forge Basics", 4, slug="forge-basics-2", class_record=later.class_record)

        entries = client.get(FEED).json()["classes"]

        assert [e["title"] for e in entries] == ["Forge Basics"]
        assert entries[0]["starts_at"] == timezone.localtime(sooner.sessions.get().starts_at).isoformat()

    def it_dates_a_class_by_its_soonest_run_with_a_seat_left(client):
        # A card reading "Starts Dec 19" for a full run sends people to a waitlist (WEBSITE, 2026-12-18).
        full = _published("Cutting Board", 4, capacity=2)
        RegistrationFactory.create_batch(2, class_offering=full, status=RegistrationStatus.CONFIRMED)
        open_run = _published("Cutting Board", 30, slug="cutting-board-2", class_record=full.class_record)

        entries = client.get(FEED).json()["classes"]

        assert [e["title"] for e in entries] == ["Cutting Board"]
        assert entries[0]["starts_at"] == timezone.localtime(open_run.sessions.get().starts_at).isoformat()
        assert entries[0]["url"] == open_run.public_url

    def it_leaves_out_a_class_whose_every_run_is_full(client):
        full = _published("Sushi Set", 4, capacity=1)
        RegistrationFactory(class_offering=full, status=RegistrationStatus.PENDING)
        _published("Open Pottery", 6)

        assert _titles(client) == ["Open Pottery"]

    def it_stops_at_the_limit(client):
        for n in range(FEED_LIMIT + 2):
            _published(f"Class Number {n}", 2 + n)

        assert len(_titles(client)) == FEED_LIMIT

    def describe_an_entry():
        def it_carries_the_public_fields_and_nothing_else(client):
            start = daytime(timezone.now() + timedelta(days=9))
            run = ClassOfferingFactory(title="Intro to Woodturning", status=ClassOffering.Status.PUBLISHED)
            for week in range(3):
                ClassSessionFactory(
                    class_offering=run,
                    starts_at=start + timedelta(weeks=week),
                    ends_at=start + timedelta(weeks=week, hours=2),
                )

            entry = client.get(FEED).json()["classes"][0]

            assert entry == {
                "title": "Intro to Woodturning",
                "url": run.public_url,
                "image": "http://testserver" + run.hero_image_url,
                "image_alt": "",
                "image_position": run.hero_object_position,
                "starts_at": timezone.localtime(start).isoformat(),
                # A series gives its first session's end, so a card can read "10:00 to 12:00".
                "ends_at": timezone.localtime(start + timedelta(hours=2)).isoformat(),
                "sessions": 3,
                "flexible": False,
                "category": run.category.name,
                "instructors": [run.instructor.public_name],
            }

        def it_names_every_instructor_in_the_order_added(client):
            run = _published("Two Hands Pottery", 5)
            first, second = MemberFactory(), MemberFactory()
            run.set_instructors([first, second])

            entry = client.get(FEED).json()["classes"][0]

            assert entry["instructors"] == [first.public_name, second.public_name]

        def it_gives_book_any_time_no_date(client):
            _flexible("Any Time Lathe")

            entry = client.get(FEED).json()["classes"][0]

            assert (entry["starts_at"], entry["ends_at"], entry["sessions"], entry["flexible"]) == (None, None, 1, True)

        def it_gives_the_end_of_the_run_it_dates_the_class_by(client):
            # A card for a single session class reads "6:30 to 8:30 PM", and a time moved on the
            # same date reaches the website without a new snapshot (WEBSITE QC, 2026-12-18).
            run = _published("Make a Sushi Set", None)
            start = daytime(timezone.now() + timedelta(days=6)).replace(hour=18, minute=30)
            ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=2))

            entry = client.get(FEED).json()["classes"][0]

            assert (entry["starts_at"], entry["ends_at"]) == (
                timezone.localtime(start).isoformat(),
                timezone.localtime(start + timedelta(hours=2)).isoformat(),
            )

        def it_gives_an_empty_image_when_the_class_has_no_photo(client):
            _published("No Photo Class", 5, image="")

            assert client.get(FEED).json()["classes"][0]["image"] == ""

        def it_drops_a_typed_date_from_the_title(client):
            _published("Glass Beads - 1/10/27", 5, slug="glass-beads")

            assert _titles(client) == ["Glass Beads"]

    def describe_the_response():
        def it_is_cached_publicly_for_five_minutes(client):
            response = client.get(FEED)

            assert "public" in response["Cache-Control"]
            assert "max-age=300" in response["Cache-Control"]
            assert "Origin" in response["Vary"]
            assert response.json()["generated_at"]

        @pytest.mark.parametrize(
            "origin",
            [
                "https://www.pastlives.space",
                "https://pastlives.space",
                "https://pastlives-site-design-edit.squarespace.com",
            ],
        )
        def it_lets_the_homepage_origins_read_it(client, origin):
            response = client.get(FEED, HTTP_ORIGIN=origin)

            assert response["Access-Control-Allow-Origin"] == origin
            assert "Access-Control-Allow-Credentials" not in response

        def it_gives_any_other_origin_no_cors_header(client):
            response = client.get(FEED, HTTP_ORIGIN="https://evil.example")

            assert "Access-Control-Allow-Origin" not in response

        def it_refuses_a_post(client):
            assert client.post(FEED).status_code == 405
