"""BDD specs for the public classes API at ``/api/v1/classes/`` (#1756).

pastlives.space reads these from the visitor's browser with no token, so every endpoint answers
anonymously, sends the homepage feed's cross origin and cache headers, reads only, and shows
nothing the public class, Class Type and instructor pages do not already show.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from classes.factories import (
    CategoryFactory,
    ClassImageFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    daytime,
)
from classes.feed import FEED_ORIGINS
from classes.models import ClassOffering, ClassRecord, RegistrationStatus
from core.models import SiteConfiguration
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

LIST = "/api/v1/classes/"
CATEGORIES = "/api/v1/classes/categories/"
INSTRUCTORS = "/api/v1/classes/instructors/"
ALLOWED = "https://www.pastlives.space"
FOREIGN = "https://evil.example.com"

CARD_KEYS = {
    "slug",
    "title",
    "subtitle",
    "url",
    "image",
    "category",
    "instructors",
    "price_cents",
    "sale_price_cents",
    "has_price_options",
    "flexible",
    "flexible_window",
    "starts_at",
    "ends_at",
    "sessions",
    "spots_left",
    "sold_out",
    "open_runs",
}
DETAIL_KEYS = {
    "slug",
    "title",
    "subtitle",
    "url",
    "description_html",
    "image",
    "gallery",
    "category",
    "guild",
    "instructors",
    "prerequisites",
    "materials_included",
    "materials_to_bring",
    "safety_requirements",
    "age_minimum",
    "age_note",
    "flexible",
    "flexible_booking",
    "flexible_note",
    "runs",
}
RUN_KEYS = {
    "id",
    "starts_at",
    "ends_at",
    "sessions",
    "series",
    "flexible",
    "flexible_window",
    "price_cents",
    "sale_price_cents",
    "price_options",
    "sale_label",
    "capacity",
    "people_per_signup",
    "spots_left",
    "sold_out",
    "waitlist_open",
    "registration_closes_at",
    "minimum_signups",
    "register_url",
}
PHOTO_KEYS = {"url", "alt", "position"}
CATEGORY_KEYS = {"name", "slug", "url", "guild", "image", "open_classes"}
INSTRUCTOR_KEYS = {"name", "slug", "url", "photo", "bio", "classes"}


def _published(title: str, days: float | None, **kwargs: Any) -> ClassOffering:
    """A published public class with one session ``days`` out (at 10 AM), or none when ``days`` is None.

    Registration closes 48 hours before the first session by default, so ``days`` of 3 or more is open
    at any time of day and 1 is always closed; 2 is open only before 10 AM.
    """
    run = ClassOfferingFactory(title=title, status=ClassOffering.Status.PUBLISHED, **kwargs)
    if days is not None:
        start = daytime(timezone.now() + timedelta(days=days))
        ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=3))
    return run


def _another_run(of: ClassOffering, days: float, **kwargs: Any) -> ClassOffering:
    """A second published run of the same class, ``days`` out."""
    return _published(of.title, days, slug=f"{of.slug}-{days}", class_record=of.class_record, **kwargs)


def _flexible(title: str, **kwargs: Any) -> ClassOffering:
    return _published(title, None, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE, **kwargs)


def _fill(run: ClassOffering) -> None:
    RegistrationFactory.create_batch(run.capacity, class_offering=run, status=RegistrationStatus.CONFIRMED)


def _results(client: Client, url: str = LIST, **params: str) -> list[dict[str, Any]]:
    response = client.get(url, params)
    assert response.status_code == 200
    return response.json()["results"]


def _titles(client: Client, **params: str) -> list[str]:
    return [entry["title"] for entry in _results(client, **params)]


def _detail(client: Client, run: ClassOffering) -> dict[str, Any]:
    response = client.get(f"{LIST}{run.class_record.slug}/")
    assert response.status_code == 200
    return response.json()


def _iso(moment) -> str:
    return timezone.localtime(moment).isoformat()


def describe_open_classes_list():
    def it_answers_a_visitor_with_no_login(client: Client):
        _published("Sooner Pottery", 3)

        assert _titles(client) == ["Sooner Pottery"]

    def it_ignores_a_stray_token_rather_than_refusing_the_read(client: Client):
        _published("Sooner Pottery", 3)

        response = client.get(LIST, HTTP_AUTHORIZATION="Token not-a-real-token")

        assert response.status_code == 200
        assert [entry["title"] for entry in response.json()["results"]] == ["Sooner Pottery"]

    def it_lists_dated_classes_soonest_first_then_book_any_time(client: Client):
        _flexible("Any Time Lathe")
        _published("Later Welding", 20)
        _published("Sooner Pottery", 3)

        assert _titles(client) == ["Sooner Pottery", "Later Welding", "Any Time Lathe"]

    def it_lists_a_class_with_several_open_runs_once_at_its_soonest(client: Client):
        later = _published("Forge Basics", 30)
        sooner = _another_run(later, 4)

        entries = _results(client)

        assert [entry["title"] for entry in entries] == ["Forge Basics"]
        assert entries[0]["starts_at"] == _iso(sooner.sessions.get().starts_at)
        assert entries[0]["open_runs"] == 2

    def it_leaves_out_every_class_not_open_for_sign_up(client: Client):
        _published("Closed Tomorrow", 1, registration_cutoff_hours=48)
        started = _published("Already Started", None)
        ClassSessionFactory(class_offering=started, starts_at=timezone.now() - timedelta(hours=1))
        _published("Private Lesson", 5, is_private=True)
        ClassOfferingFactory(title="Draft Class", status=ClassOffering.Status.DRAFT)
        _published("Demo Class", 5, slug="demo-class")
        retired = _published("Retired Class", 5)
        retired.class_record.mark_no_longer_offered(None)
        _published("Open Class", 5)

        assert _titles(client) == ["Open Class"]

    def it_lists_a_demo_class_while_demo_classes_show(client: Client):
        SiteConfiguration.objects.filter(pk=SiteConfiguration.load().pk).update(display_demo_classes=True)
        _published("Demo Class", 5, slug="demo-class")

        assert _titles(client) == ["Demo Class"]

    def it_has_no_cap_and_pages_past_50(client: Client):
        # From 3 days out: 10 AM two days out is under the default 48 hour cutoff after 10 AM, and closed.
        for n in range(52):
            _published(f"Class Number {n:02d}", 3 + n, image="", gallery=0)

        first = client.get(LIST).json()
        second = client.get(first["next"]).json()

        assert first["count"] == 52
        assert len(first["results"]) == 50
        assert [entry["title"] for entry in second["results"]] == ["Class Number 50", "Class Number 51"]
        assert second["next"] is None

    def describe_the_category_filter():
        def it_lists_only_classes_under_that_class_type_or_also_listed_there(client: Client):
            wood = CategoryFactory(name="Woodworking", slug="woodworking")
            _published("Bowl Turning", 3, category=wood)
            joint = _published("Framed Prints", 4)
            joint.also_listed_under.set([wood])
            _published("Glaze Lab", 5)

            assert _titles(client, category="woodworking") == ["Bowl Turning", "Framed Prints"]

        def it_lists_nothing_for_a_slug_no_class_type_has(client: Client):
            _published("Glaze Lab", 5)

            assert _titles(client, category="no-such-type") == []

    def describe_an_entry():
        def it_carries_exactly_the_card_fields(client: Client):
            run = _published("Intro to Woodturning", 9, subtitle="Turn a bowl", price_cents=9500)

            entry = _results(client)[0]

            assert set(entry) == CARD_KEYS
            assert set(entry["image"]) == PHOTO_KEYS
            start = run.sessions.get().starts_at
            assert entry == {
                **entry,
                "slug": run.class_record.slug,
                "title": "Intro to Woodturning",
                "subtitle": "Turn a bowl",
                "url": run.public_url,
                "category": {"name": run.category.name, "slug": run.category.slug},
                "instructors": [run.instructor.public_name],
                "price_cents": 9500,
                "sale_price_cents": 9500,
                "flexible": False,
                "flexible_window": "",
                "starts_at": _iso(start),
                "ends_at": _iso(start + timedelta(hours=3)),
                "sessions": 1,
                "spots_left": run.capacity,
                "sold_out": False,
            }
            assert entry["image"]["url"] == "http://testserver" + run.hero_image_url

        def it_falls_back_to_the_class_types_photo_and_then_to_none(client: Client):
            with_type_photo = CategoryFactory(name="Ceramics", slug="ceramics")
            with_type_photo.hero_image = ClassImageFactory.build().image
            with_type_photo.save()
            _published("Glaze Lab", 3, image="", category=with_type_photo)
            _published("No Photo", 4, image="")

            first, second = _results(client)

            assert first["image"]["alt"] == "Ceramics"
            assert first["image"]["url"].startswith("http://testserver/")
            assert second["image"] is None

        def it_reads_sold_out_only_when_every_open_run_is_full(client: Client):
            full = _published("Cutting Board", 4, capacity=1)
            _fill(full)
            _another_run(full, 30)
            alone = _published("Sushi Set", 6, capacity=1)
            _fill(alone)

            entries = {entry["title"]: entry for entry in _results(client)}

            assert (entries["Cutting Board"]["spots_left"], entries["Cutting Board"]["sold_out"]) == (0, False)
            assert (entries["Sushi Set"]["spots_left"], entries["Sushi Set"]["sold_out"]) == (0, True)

        def it_gives_a_book_any_time_class_no_date_and_no_seat_count(client: Client):
            _flexible("Any Time Lathe")

            entry = _results(client)[0]

            assert (entry["flexible"], entry["starts_at"], entry["ends_at"]) == (True, None, None)
            assert (entry["sessions"], entry["spots_left"], entry["sold_out"]) == (1, None, False)

    def describe_its_query_count():
        def it_does_not_grow_with_the_number_of_classes(client: Client):
            def queries() -> int:
                with CaptureQueriesContext(connection) as captured:
                    assert client.get(LIST).status_code == 200
                return len(captured)

            for n in range(2):
                _another_run(_published(f"Small {n}", 3 + n), 20 + n)
            few = queries()
            for n in range(8):
                _another_run(_published(f"Large {n}", 5 + n, gallery=2), 40 + n)

            assert queries() == few

        def it_stays_under_a_fixed_bound(client: Client, django_assert_max_num_queries):
            for n in range(10):
                _published(f"Class {n}", 3 + n)

            with django_assert_max_num_queries(8):
                client.get(LIST)


def describe_one_class():
    def it_carries_exactly_the_class_page_fields(client: Client):
        guild = GuildFactory(name="Example Wood Guild", about="The wood shop's guild.")
        category = CategoryFactory(name="Woodworking", slug="woodworking", guild=guild)
        run = _published(
            "Intro to Woodturning",
            9,
            category=category,
            description="<p>Learn the <strong>lathe</strong>.</p><script>alert(1)</script>",
            prerequisites="None.",
            materials_included="A blank.",
            materials_to_bring="Closed toe shoes.",
            safety_requirements="Glasses provided.",
            age_minimum=16,
            age_guardian_note="Under 18 with a guardian.",
        )
        ClassImageFactory(class_offering=run, alt_text="Finished bowls", sort_order=5)

        body = _detail(client, run)

        assert set(body) == DETAIL_KEYS
        assert body == {
            **body,
            "slug": run.class_record.slug,
            "title": "Intro to Woodturning",
            "url": run.public_url,
            "category": {"name": "Woodworking", "slug": "woodworking"},
            "guild": {"name": "Example Wood Guild", "slug": guild.slug, "about": "The wood shop's guild."},
            "prerequisites": "None.",
            "materials_included": "A blank.",
            "materials_to_bring": "Closed toe shoes.",
            "safety_requirements": "Glasses provided.",
            "age_minimum": 16,
            "age_note": "Under 18 with a guardian.",
            "flexible": False,
            "flexible_booking": "",
            "flexible_note": "",
        }
        assert "<strong>lathe</strong>" in body["description_html"]
        assert "<script>" not in body["description_html"]
        assert [set(shot) for shot in body["gallery"]] == [PHOTO_KEYS, PHOTO_KEYS]
        assert body["gallery"][1]["alt"] == "Finished bowls"
        assert all(shot["url"].startswith("http://testserver/") for shot in body["gallery"])
        assert [set(entry) for entry in body["runs"]] == [RUN_KEYS]

    def it_names_instructors_by_public_name_with_their_page_only_when_they_have_one(client: Client):
        with_page = InstructorFactory(preferred_name="Sam Example", full_legal_name="Samuel Legalname")
        without_page = MemberFactory(preferred_name="Robin Example", instructor_slug="")
        run = _published("Two Hands Pottery", 5)
        run.set_instructors([with_page, without_page])

        body = _detail(client, run)

        assert body["instructors"] == [
            {
                "name": "Sam Example",
                "photo": None,
                "bio": with_page.instructor_bio,
                "profile_url": f"{settings.BOOK_BASE_URL}/classes/instructors/{with_page.instructor_slug}/",
            },
            {"name": "Robin Example", "photo": None, "bio": "", "profile_url": None},
        ]
        assert "Samuel Legalname" not in str(body)

    def it_lists_every_open_run_with_its_seats_price_and_register_link(client: Client):
        first = _published(
            "Forge Basics", 4, capacity=2, sale_enabled=True, sale_kind="percent", sale_percent=20, price_cents=10000
        )
        _fill(first)
        second = _another_run(first, 30, registration_cutoff_hours=24, minimum_signups=3, people_per_signup=2)
        RegistrationFactory(class_offering=second, status=RegistrationStatus.CONFIRMED)

        runs = _detail(client, first)["runs"]

        start = second.sessions.get().starts_at
        assert [run["id"] for run in runs] == [first.pk, second.pk]
        assert runs[0] == {
            **runs[0],
            "price_cents": 10000,
            "sale_price_cents": 8000,
            "sale_label": "20% off",
            "capacity": 2,
            "spots_left": 0,
            "sold_out": True,
            "people_per_signup": 1,
            "price_options": [],
            "waitlist_open": True,
            "register_url": f"{settings.BOOK_BASE_URL}{first.register_path}?waitlist=1",
        }
        assert runs[1] == {
            **runs[1],
            "starts_at": _iso(start),
            "ends_at": _iso(start + timedelta(hours=3)),
            "sessions": [{"starts_at": _iso(start), "ends_at": _iso(start + timedelta(hours=3))}],
            "series": False,
            "spots_left": second.capacity - 1,
            "sold_out": False,
            "waitlist_open": False,
            "registration_closes_at": _iso(start - timedelta(hours=24)),
            "minimum_signups": 3,
            "people_per_signup": 2,
            "register_url": f"{settings.BOOK_BASE_URL}{second.register_path}",
        }

    def it_gives_every_session_of_a_series_with_its_pacific_offset(client: Client):
        run = ClassOfferingFactory(
            title="Weekly Wheel",
            status=ClassOffering.Status.PUBLISHED,
            scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE,
        )
        start = daytime(timezone.now() + timedelta(days=7))
        for week in range(3):
            ClassSessionFactory(
                class_offering=run,
                starts_at=start + timedelta(weeks=week),
                ends_at=start + timedelta(weeks=week, hours=2),
            )

        entry = _detail(client, run)["runs"][0]

        assert entry["series"] is True
        assert [session["starts_at"] for session in entry["sessions"]] == [
            _iso(start + timedelta(weeks=week)) for week in range(3)
        ]
        assert entry["ends_at"] == _iso(start + timedelta(weeks=2, hours=2))
        assert entry["starts_at"][-6:] in ("-08:00", "-07:00")

    def it_describes_a_book_any_time_class(client: Client):
        run = _flexible("Any Time Lathe", flexible_note="Evenings work best.")

        body = _detail(client, run)

        assert (body["flexible"], body["flexible_note"]) == (True, "Evenings work best.")
        assert body["flexible_booking"] == run.flexible_booking_line
        assert body["runs"][0] == {
            **body["runs"][0],
            "starts_at": None,
            "sessions": [],
            "capacity": None,
            "spots_left": None,
            "sold_out": False,
            "register_url": f"{settings.BOOK_BASE_URL}{run.register_path}",
        }

    def it_gives_no_register_link_while_class_registration_is_off(client: Client):
        SiteConfiguration.objects.filter(pk=SiteConfiguration.load().pk).update(class_registration_enabled=False)
        run = _published("Forge Basics", 4)

        assert _detail(client, run)["runs"][0]["register_url"] is None

    def it_still_answers_a_class_with_no_open_run_with_no_runs(client: Client):
        run = _published("Between Runs", None)
        ClassSessionFactory(class_offering=run, starts_at=timezone.now() - timedelta(days=10))
        assert ClassRecord.objects.get(pk=run.class_record_id).state == ClassRecord.State.BETWEEN_RUNS

        body = _detail(client, run)

        assert (body["title"], body["runs"]) == ("Between Runs", [])

    def it_shows_nothing_of_a_signup_or_an_instructors_contact(client: Client):
        run = _published("Forge Basics", 4)
        RegistrationFactory(
            class_offering=run,
            status=RegistrationStatus.CONFIRMED,
            first_name="Zebulon",
            last_name="Quixotic",
            email="zebulon@example.com",
        )

        response = client.get(f"{LIST}{run.class_record.slug}/")

        for private in ("Zebulon", "Quixotic", "zebulon@example.com", run.instructor.primary_email):
            assert private.encode() not in response.content

    @pytest.mark.parametrize(
        "make",
        [
            pytest.param(lambda: ClassOfferingFactory(title="Draft Class"), id="draft"),
            pytest.param(lambda: _published("Private Lesson", 5, is_private=True), id="private"),
            pytest.param(lambda: _published("Demo Class", 5, slug="demo-class"), id="demo"),
        ],
    )
    def it_404s_a_class_no_public_page_shows(client: Client, make):
        run = make()

        assert client.get(f"{LIST}{run.class_record.slug}/").status_code == 404

    def it_404s_a_retired_class(client: Client):
        run = _published("Retired Class", 5)
        run.class_record.mark_no_longer_offered(None)

        assert client.get(f"{LIST}{run.class_record.slug}/").status_code == 404

    def it_404s_a_slug_no_class_has(client: Client):
        response = client.get(f"{LIST}no-such-class/")

        assert response.status_code == 404
        assert response.json() == {"detail": "No public class has this slug."}


def describe_categories():
    def it_lists_every_class_type_with_its_open_classes(client: Client):
        guild = GuildFactory(name="Example Wood Guild")
        wood = CategoryFactory(name="Woodworking", slug="woodworking", guild=guild, sort_order=1)
        empty = CategoryFactory(name="Weaving", slug="weaving", sort_order=2)
        run = _published("Bowl Turning", 3, category=wood)
        _another_run(run, 20, category=wood)
        joint = _published("Framed Prints", 4)
        joint.also_listed_under.set([wood])

        rows = {row["slug"]: row for row in _results(client, CATEGORIES)}

        assert all(set(row) == CATEGORY_KEYS for row in rows.values())
        assert rows["woodworking"] == {
            "name": "Woodworking",
            "slug": "woodworking",
            "url": f"{settings.BOOK_BASE_URL}/classes/category/woodworking/",
            "guild": {"name": "Example Wood Guild", "slug": guild.slug, "about": guild.about},
            "image": None,
            "open_classes": 2,
        }
        assert rows[empty.slug]["open_classes"] == 0
        assert rows[joint.category.slug]["open_classes"] == 1

    def it_leaves_out_demo_class_types_while_demo_classes_are_hidden(client: Client):
        CategoryFactory(name="[DEMO] Glass", slug="demo-glass")
        CategoryFactory(name="Glass", slug="glass")

        assert [row["slug"] for row in _results(client, CATEGORIES)] == ["glass"]


def describe_instructors():
    def it_lists_instructors_with_a_public_page_who_teach_an_open_class(client: Client):
        teacher = InstructorFactory(preferred_name="Sam Example", instructor_bio="Turns bowls.")
        _published("Bowl Turning", 3, instructor=teacher)
        _another_run(teacher.taught_classes.get(), 20, instructor=teacher)
        _published("Spoon Carving", 6, instructor=teacher)
        _published("Pageless Class", 5, instructor=MemberFactory(preferred_name="Robin Example", instructor_slug=""))
        idle = InstructorFactory(preferred_name="Idle Example")
        _published("Closed Class", 1, instructor=idle, registration_cutoff_hours=48)

        rows = _results(client, INSTRUCTORS)

        assert [set(row) for row in rows] == [INSTRUCTOR_KEYS]
        assert rows[0] == {
            "name": "Sam Example",
            "slug": teacher.instructor_slug,
            "url": f"{settings.BOOK_BASE_URL}/classes/instructors/{teacher.instructor_slug}/",
            "photo": None,
            "bio": "Turns bowls.",
            "classes": [
                {"slug": "bowl-turning", "title": "Bowl Turning", "url": rows[0]["classes"][0]["url"]},
                {"slug": "spoon-carving", "title": "Spoon Carving", "url": rows[0]["classes"][1]["url"]},
            ],
        }

    def it_leaves_out_a_former_member_whose_page_is_gone(client: Client):
        former = InstructorFactory(preferred_name="Gone Example", status="former")
        _published("Old Class", 3, instructor=former)

        assert _results(client, INSTRUCTORS) == []

    def it_gives_a_photo_as_an_absolute_address(client: Client):
        teacher = InstructorFactory(preferred_name="Sam Example", profile_photo=ClassImageFactory.build().image)
        _published("Bowl Turning", 3, instructor=teacher)

        assert _results(client, INSTRUCTORS)[0]["photo"].startswith("http://testserver/")
        assert _detail(client, teacher.taught_classes.get())["instructors"][0]["photo"].startswith("http://testserver/")

    def it_gives_the_square_the_instructor_framed_when_there_is_one(client: Client):
        """The cut copy from the photo crop (#1814), in both the list and a class's detail."""
        teacher = InstructorFactory(
            preferred_name="Sam Example",
            profile_photo="members/profile/sam.png",
            profile_photo_cropped="members/profile-crops/sam-crop.jpg",
        )
        _published("Bowl Turning", 3, instructor=teacher)

        assert _results(client, INSTRUCTORS)[0]["photo"].endswith("members/profile-crops/sam-crop.jpg")
        assert _detail(client, teacher.taught_classes.get())["instructors"][0]["photo"].endswith(
            "members/profile-crops/sam-crop.jpg"
        )


def _every_url() -> list[str]:
    run = _published("Forge Basics", 4)
    return [LIST, f"{LIST}{run.class_record.slug}/", CATEGORIES, INSTRUCTORS]


def describe_every_endpoint():
    @pytest.mark.parametrize("index", range(4))
    def it_allows_pastlives_space_and_varies_on_origin(client: Client, index: int):
        url = _every_url()[index]

        for origin in sorted(FEED_ORIGINS):
            response = client.get(url, HTTP_ORIGIN=origin)
            assert response["Access-Control-Allow-Origin"] == origin
            assert "Origin" in response["Vary"]

    @pytest.mark.parametrize("index", range(4))
    def it_sends_no_cross_origin_header_to_another_site(client: Client, index: int):
        response = client.get(_every_url()[index], HTTP_ORIGIN=FOREIGN)

        assert response.status_code == 200
        assert "Access-Control-Allow-Origin" not in response
        assert "Origin" in response["Vary"]

    @pytest.mark.parametrize("index", range(4))
    def it_is_publicly_cached_for_five_minutes(client: Client, index: int):
        cache = client.get(_every_url()[index])["Cache-Control"]

        assert set(cache.replace(" ", "").split(",")) == {"public", "max-age=300"}

    @pytest.mark.parametrize("index", range(4))
    def it_answers_head(client: Client, index: int):
        assert client.head(_every_url()[index]).status_code == 200

    @pytest.mark.parametrize("index", range(4))
    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete", "options"])
    def it_refuses_anything_but_a_read(client: Client, index: int, method: str):
        response = getattr(client, method)(_every_url()[index])

        assert response.status_code == 405

    def it_lets_a_website_read_a_404(client: Client):
        response = client.get(f"{LIST}no-such-class/", HTTP_ORIGIN=ALLOWED)

        assert response.status_code == 404
        assert response["Access-Control-Allow-Origin"] == ALLOWED


def describe_surfaces():
    CLASSES_HOST = "classes.pastlives.space"

    @pytest.fixture(autouse=True)
    def _hosts(settings) -> None:
        settings.ALLOWED_HOSTS = [CLASSES_HOST, "tours.pastlives.space", "testserver"]
        settings.PUBLIC_HOSTS = [CLASSES_HOST]
        settings.TOURS_HOSTS = ["tours.pastlives.space"]

    def it_answers_on_the_classes_host(client: Client):
        _published("Forge Basics", 4)

        response = client.get(LIST, HTTP_HOST=CLASSES_HOST)

        assert response.status_code == 200
        assert [entry["title"] for entry in response.json()["results"]] == ["Forge Basics"]

    def it_404s_on_the_tours_host(client: Client):
        assert client.get(LIST, HTTP_HOST="tours.pastlives.space").status_code == 404


def describe_a_register_link_from_the_website():
    def it_records_pastlives_space_as_where_the_visitor_came_from(client: Client):
        run = _published("Forge Basics", 4)
        register_url = _detail(client, run)["runs"][0]["register_url"]

        client.get(
            register_url.removeprefix(settings.BOOK_BASE_URL), HTTP_REFERER="https://www.pastlives.space/classes"
        )

        assert client.session["visit_source"]["site"] == "pastlives.space"


def describe_the_json_suffix():
    @pytest.mark.parametrize("index", range(4))
    def it_answers_like_the_plain_route_with_the_same_headers(client: Client, index: int):
        url = _every_url()[index]
        suffixed = f"{url.rstrip('/')}.json"

        plain = client.get(url, HTTP_ORIGIN=ALLOWED)
        response = client.get(suffixed, HTTP_ORIGIN=ALLOWED)

        assert response.status_code == 200
        assert response.json() == plain.json()
        assert response["Access-Control-Allow-Origin"] == ALLOWED
        assert response["Cache-Control"] == plain["Cache-Control"]
        assert client.head(suffixed).status_code == 200

    def it_404s_an_unknown_slug(client: Client):
        response = client.get(f"{LIST}no-such-class.json", HTTP_ORIGIN=ALLOWED)

        assert response.status_code == 404
        assert response["Access-Control-Allow-Origin"] == ALLOWED


def describe_the_reserved_names():
    @pytest.mark.parametrize(("slug", "keys"), [("categories", CATEGORY_KEYS), ("instructors", INSTRUCTOR_KEYS)])
    def it_answers_the_list_not_a_class_holding_that_slug(client: Client, slug: str, keys: set[str]):
        run = _published("Bowl Turning", 3)
        ClassRecord.objects.filter(pk=run.class_record_id).update(slug=slug)

        rows = _results(client, f"{LIST}{slug}/")

        assert rows
        assert all(set(row) == keys for row in rows)
