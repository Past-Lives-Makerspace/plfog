"""BDD specs for authoring classes through the API at ``/api/v1/classes/manage/`` (#1793).

An admin token creates and edits classes, their dates, their FAQ and the registration questions,
and every write is the admin composer's save: the same refusals with the same messages, the same
cleaning of the description, the same Google Calendar sync. Nobody else gets in, reads included.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import mute_signals
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from classes.authoring_api import NOT_AN_OBJECT, NOT_WRITABLE, QUESTION_HAS_ANSWERS, REORDER_MISMATCH, WHOLE_CENTS
from classes.factories import (
    CategoryFactory,
    ClassFaqFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    daytime,
)
from classes.feed import FEED_ORIGINS
from classes.forms import (
    AT_LEAST_ONE_INSTRUCTOR,
    FLEXIBLE_WINDOW_ORDER_MESSAGE,
    LOCKED_FAQ_ERROR,
    MINIMUM_SIGNUPS_OVER_CAPACITY_MESSAGE,
    PRICE_FLOOR_MESSAGE,
    close_would_cancel_message,
    no_teaching_access_message,
)
from classes.models import (
    LOCKED_CLASS_FAQS,
    ClassFaq,
    ClassOffering,
    ClassSession,
    RegistrationAnswer,
    RegistrationQuestion,
    RegistrationStatus,
)
from classes.tasks import sync_class_google_events
from core.html_sanitize import clean_rich_body
from core.models import SiteConfiguration
from membership.models import Member
from tests.membership.factories import GuildFactory, LocationFactory, MemberFactory

pytestmark = pytest.mark.django_db

User = get_user_model()

LIST = "/api/v1/classes/manage/"
QUESTIONS = "/api/v1/classes/manage/questions/"
REQUIRED = "This field is required."
#: The composer's refusal of a date ending before it starts, alone: never the database constraint's text too.
SESSION_ORDER = {"non_field_errors": ["Session end time must be after start time."]}


def _one(pk: int) -> str:
    return f"{LIST}{pk}/"


def _client(member: Member) -> APIClient:
    token, _ = Token.objects.get_or_create(user=member.user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


def _with_user(member: Member, suffix: str) -> Member:
    """Link ``member`` to a new user outside the signal path, as ``tests/api/conftest.py`` does."""
    with mute_signals(post_save):
        user = User.objects.create(username=f"{suffix}_{member.pk}", email=f"{suffix}_{member.pk}@test.invalid")
    Member.objects.filter(pk=member.pk).update(user=user)
    member.user = user
    return member


def _at(days: int, hours: int = 0) -> Any:
    """Ten in the morning ``days`` from today, plus ``hours``: never near a cutoff or a clock change."""
    return daytime(timezone.now() + timedelta(days=days)) + timedelta(hours=hours)


def _syncs(enqueue: MagicMock, pk: int) -> int:
    return sum(1 for call in enqueue.call_args_list if call.args[:2] == (sync_class_google_events, pk))


@pytest.fixture
def teacher() -> Member:
    return InstructorFactory()


@pytest.fixture
def woodworking() -> Any:
    return CategoryFactory(name="Woodworking", slug="woodworking")


@pytest.fixture
def body(woodworking: Any, teacher: Member) -> dict[str, Any]:
    """The fewest fields the composer saves a draft with."""
    return {
        "title": "Intro to Woodturning",
        "category": "woodworking",
        "instructors": [teacher.pk],
        "price_cents": 9500,
    }


@pytest.fixture
def draft(teacher: Member) -> ClassOffering:
    return ClassOfferingFactory(title="Bowl Turning", instructor=teacher)


@pytest.fixture
def live(teacher: Member) -> ClassOffering:
    """A published single class with one date five days out."""
    offering = ClassOfferingFactory(title="Spoon Carving", instructor=teacher, status=ClassOffering.Status.PUBLISHED)
    ClassSessionFactory(class_offering=offering, starts_at=_at(5), ends_at=_at(5, 2))
    return offering


@pytest.fixture
def eventbrite_on(settings: Any) -> None:
    settings.EVENTBRITE_PRIVATE_TOKEN = "token"
    settings.EVENTBRITE_ORGANIZATION_ID = "org"
    settings.EVENTBRITE_VENUE_ID = "venue"
    settings.EVENTBRITE_ORGANIZER_ID = "organizer"
    SiteConfiguration.objects.filter(pk=SiteConfiguration.load().pk).update(eventbrite_sync_enabled=True)


def describe_who_may_use_it():
    @pytest.fixture
    def routes(live: ClassOffering) -> list[tuple[str, str]]:
        session = live.sessions.get()
        faq = ClassFaqFactory(class_offering=live)
        question = RegistrationQuestion.objects.create(prompt="Anything else?")
        one = _one(live.pk)
        return [
            ("get", LIST),
            ("post", LIST),
            ("get", one),
            ("patch", one),
            ("post", f"{one}sessions/"),
            ("patch", f"{one}sessions/{session.pk}/"),
            ("delete", f"{one}sessions/{session.pk}/"),
            ("post", f"{one}faqs/"),
            ("patch", f"{one}faqs/{faq.pk}/"),
            ("delete", f"{one}faqs/{faq.pk}/"),
            ("post", f"{one}faqs/reorder/"),
            ("get", QUESTIONS),
            ("post", QUESTIONS),
            ("get", f"{QUESTIONS}{question.pk}/"),
            ("patch", f"{QUESTIONS}{question.pk}/"),
            ("delete", f"{QUESTIONS}{question.pk}/"),
            ("post", f"{QUESTIONS}reorder/"),
        ]

    def it_asks_a_visitor_with_no_token_to_sign_in_on_every_route(routes: list[tuple[str, str]]):
        for method, url in routes:
            assert getattr(APIClient(), method)(url, {}, format="json").status_code == 401, (method, url)

    @pytest.mark.parametrize("role", ["member", "instructor", "guild_lead"])
    def it_refuses_every_token_but_an_admins_on_every_route(role: str, routes: list[tuple[str, str]]):
        member = _with_user(MemberFactory(), role)
        if role == "instructor":
            Member.objects.filter(pk=member.pk).update(instructor_oriented_at=timezone.now())
        if role == "guild_lead":
            GuildFactory(name="Wood Guild", guild_lead=member)
        client = _client(member)

        for method, url in routes:
            assert getattr(client, method)(url, {}, format="json").status_code == 403, (method, url)
        assert ClassOffering.objects.count() == 1
        assert RegistrationQuestion.objects.count() == 1

    def it_lets_a_superuser_in(draft: ClassOffering):
        member = _with_user(MemberFactory(), "root")
        User.objects.filter(pk=member.user.pk).update(is_superuser=True)

        assert _client(member).get(_one(draft.pk)).status_code == 200

    def it_sends_no_cross_origin_header_even_to_the_website(admin_client: APIClient):
        response = admin_client.get(LIST, HTTP_ORIGIN=sorted(FEED_ORIGINS)[0])

        assert response.status_code == 200
        assert "Access-Control-Allow-Origin" not in response
        assert "public" not in response.get("Cache-Control", "")

    def it_reads_manage_as_the_admin_list_never_a_class_slug(admin_client: APIClient):
        ClassOfferingFactory(slug="manage", title="Manage", status=ClassOffering.Status.PUBLISHED)

        assert APIClient().get(LIST).status_code == 401
        assert admin_client.get(LIST).json()["results"][0]["slug"] == "manage"

    def it_leaves_the_public_read_open_with_no_token():
        assert APIClient().get("/api/v1/classes/").status_code == 200

    def it_takes_json_only(admin_client: APIClient, body: dict[str, Any]):
        assert admin_client.post(LIST, body).status_code == 415


def describe_listing():
    def it_lists_every_class_in_every_status_newest_first(admin_client: APIClient):
        made = [ClassOfferingFactory(status=status) for status in ClassOffering.Status.values]

        rows = admin_client.get(LIST).json()["results"]

        assert [row["id"] for row in rows] == [offering.pk for offering in reversed(made)]
        assert {row["status"] for row in rows} == set(ClassOffering.Status.values)

    def it_filters_by_status(admin_client: APIClient, draft: ClassOffering, live: ClassOffering):
        rows = admin_client.get(LIST, {"status": "published"}).json()["results"]

        assert [row["id"] for row in rows] == [live.pk]

    def it_refuses_an_unknown_status(admin_client: APIClient):
        response = admin_client.get(LIST, {"status": "lost"})

        assert response.status_code == 400
        assert "lost" in response.json()["status"][0]

    def it_filters_by_class_type_main_or_also_listed(admin_client: APIClient, woodworking: Any):
        filed = ClassOfferingFactory(category=woodworking)
        listed = ClassOfferingFactory()
        listed.also_listed_under.add(woodworking)
        ClassOfferingFactory()

        rows = admin_client.get(LIST, {"category": "woodworking"}).json()["results"]

        assert {row["id"] for row in rows} == {filed.pk, listed.pk}

    def it_reads_one_class_in_any_status(admin_client: APIClient):
        archived = ClassOfferingFactory(status=ClassOffering.Status.ARCHIVED)

        assert admin_client.get(_one(archived.pk)).json()["status"] == "archived"

    def it_answers_404_for_no_such_class(admin_client: APIClient):
        assert admin_client.get(_one(987654)).status_code == 404


def describe_creating_a_class():
    def it_saves_every_composer_field_and_reads_it_back(admin_client: APIClient, woodworking: Any, teacher: Member):
        partner = InstructorFactory()
        metal = CategoryFactory(name="Metalworking", slug="metalworking")
        area = LocationFactory(name="Wood Shop")
        sent = {
            "title": "Intro to Woodturning",
            "subtitle": "Turn your first bowl",
            "category": "woodworking",
            "also_listed_under": ["metalworking"],
            "instructors": [partner.pk, teacher.pk],
            "area": area.pk,
            "description": "<p>Learn the lathe from mounting a blank to the last cut.</p>",
            "prerequisites": "None.",
            "materials_included": "A blank.",
            "materials_to_bring": "Closed toe shoes.",
            "safety_requirements": "Safety glasses.",
            "age_minimum": 16,
            "age_guardian_note": "Under 18 with a guardian.",
            "price_cents": 9550,
            "capacity": 8,
            "people_per_signup": 2,
            "minimum_signups": 3,
            "scheduling_model": "fixed",
            "scheduling_type": "series_package",
            "flexible_note": "Mornings only.",
            "flexible_booking_text": "Email to book.",
            "flexible_starts_on": None,
            "flexible_ends_on": None,
            "registration_cutoff_hours": 24,
            "space_open": False,
            "space_note": "The lathe area is closed.",
            "is_private": True,
            "private_for_name": "A Book Club",
            "video_url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
            "search_title": "Woodturning class in Portland",
            "search_description": "Turn a bowl on the lathe in one morning.",
        }

        created = admin_client.post(LIST, sent, format="json")

        assert created.status_code == 201, created.json()
        read = admin_client.get(_one(created.json()["id"])).json()
        assert {name: read[name] for name in sent} == sent
        assert read["status"] == "draft"
        assert read["sessions"] == []
        assert read["faqs"] == []
        assert metal.pk in ClassOffering.objects.get(pk=read["id"]).also_listed_under.values_list("pk", flat=True)

    def it_saves_a_draft_and_never_submits_or_publishes_it(admin_client: APIClient, body: dict[str, Any]):
        response = admin_client.post(LIST, body, format="json")

        offering = ClassOffering.objects.get(pk=response.json()["id"])
        assert offering.status == ClassOffering.Status.DRAFT
        assert offering.published_at is None
        assert not offering.approvals.exists()

    def it_fills_what_was_left_out_as_the_composer_starts_a_new_class(admin_client: APIClient, body: dict[str, Any]):
        read = admin_client.post(LIST, body, format="json").json()

        assert read["registration_cutoff_hours"] == 48
        assert read["minimum_signups"] == 1
        assert read["capacity"] == 6
        assert read["people_per_signup"] == 1
        assert read["slug"].startswith("intro-to-woodturning")

    def it_never_puts_a_new_class_on_eventbrite(admin_client: APIClient, body: dict[str, Any], eventbrite_on: None):
        response = admin_client.post(LIST, body, format="json")

        offering = ClassOffering.objects.get(pk=response.json()["id"])
        assert offering.eventbrite_enabled is False
        assert offering.eventbrite_rules_agreed_at is None

    def it_cleans_the_description_as_the_composer_does(admin_client: APIClient, body: dict[str, Any]):
        raw = "<p>Bring <strong>wood</strong>.</p><script>alert(1)</script><img src=x onerror=alert(2)>"

        read = admin_client.post(LIST, {**body, "description": raw}, format="json").json()

        assert read["description"] == clean_rich_body(raw)
        assert "<script" not in read["description"]
        assert "onerror" not in read["description"]
        assert "<strong>wood</strong>" in read["description"]

    def it_keeps_plain_text_as_typed(admin_client: APIClient, body: dict[str, Any]):
        text = "Wear <closed toe shoes> to the shop."

        assert admin_client.post(LIST, {**body, "description": text}, format="json").json()["description"] == text

    def it_turns_the_cutoff_off_with_null(admin_client: APIClient, body: dict[str, Any]):
        read = admin_client.post(
            LIST, {**body, "registration_cutoff_hours": None, "minimum_signups": None}, format="json"
        ).json()

        assert read["registration_cutoff_hours"] is None
        assert read["minimum_signups"] is None

    def it_files_the_class_under_a_class_record(admin_client: APIClient, body: dict[str, Any]):
        read = admin_client.post(LIST, body, format="json").json()

        assert ClassOffering.objects.get(pk=read["id"]).class_record_id is not None

    @pytest.mark.parametrize(
        ("change", "field", "message"),
        [
            ({"title": ""}, "title", REQUIRED),
            ({"instructors": []}, "instructors", AT_LEAST_ONE_INSTRUCTOR),
            ({"price_cents": 50}, "price_cents", PRICE_FLOOR_MESSAGE),
            ({"price_cents": -100}, "price_cents", "Ensure this value is greater than or equal to 0."),
            ({"price_cents": "95.00"}, "price_cents", WHOLE_CENTS),
            ({"price_cents": True}, "price_cents", WHOLE_CENTS),
            ({"category": "no-such-type"}, "category", "Select a valid choice."),
            ({"category": 1}, "category", "Select a valid choice."),
            ({"people_per_signup": 0}, "people_per_signup", "Ensure this value is greater than or equal to 1."),
            ({"capacity": 2, "minimum_signups": 3}, "minimum_signups", MINIMUM_SIGNUPS_OVER_CAPACITY_MESSAGE[:20]),
            (
                {
                    "scheduling_model": "flexible",
                    "flexible_starts_on": "2027-02-10",
                    "flexible_ends_on": "2027-02-01",
                },
                "flexible_ends_on",
                FLEXIBLE_WINDOW_ORDER_MESSAGE,
            ),
            ({"video_url": "https://example.com/a-video"}, "video_url", "Enter a "),
            ({"status": "published"}, "status", NOT_WRITABLE),
            ({"eventbrite_enabled": True}, "eventbrite_enabled", NOT_WRITABLE),
        ],
    )
    def it_refuses_what_the_composer_refuses_with_its_message(
        admin_client: APIClient, body: dict[str, Any], change: dict[str, Any], field: str, message: str
    ):
        response = admin_client.post(LIST, {**body, **change}, format="json")

        assert response.status_code == 400
        assert any(text.startswith(message) for text in response.json()[field]), response.json()
        assert not ClassOffering.objects.exists()

    @pytest.mark.parametrize(
        "change",
        [
            {"instructors": 5},
            {"instructors": None},
            {"instructors": "12"},
            {"instructors": ["x"]},
            {"instructors": [10**30]},
            {"also_listed_under": "woodworking"},
            {"flexible_starts_on": 5},
            {"title": {"a": 1}},
            {"title": ["Two", "titles"]},
            {"capacity": "six"},
            {"is_private": "maybe"},
            {"scheduling_model": "sometimes"},
        ],
    )
    def it_refuses_a_value_of_the_wrong_json_type(
        admin_client: APIClient, body: dict[str, Any], change: dict[str, Any]
    ):
        response = admin_client.post(LIST, {**body, **change}, format="json")

        assert response.status_code == 400
        assert set(response.json()) == set(change)
        assert not ClassOffering.objects.exists()

    def it_refuses_a_wrong_type_on_an_edit_and_keeps_the_class(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.patch(_one(draft.pk), {"title": {"a": 1}, "instructors": "12"}, format="json")

        assert response.status_code == 400
        assert set(response.json()) == {"title", "instructors"}
        draft.refresh_from_db()
        assert draft.title == "Bowl Turning"

    def it_refuses_a_missing_title_category_or_price(admin_client: APIClient, teacher: Member):
        response = admin_client.post(LIST, {"instructors": [teacher.pk]}, format="json")

        assert response.status_code == 400
        assert {"title", "category", "price_cents"} <= response.json().keys()

    def it_refuses_an_instructor_without_teaching_access(admin_client: APIClient, body: dict[str, Any]):
        learner = MemberFactory()

        response = admin_client.post(LIST, {**body, "instructors": [learner.pk]}, format="json")

        assert response.json()["instructors"] == [no_teaching_access_message(learner)]

    def it_refuses_an_unknown_also_listed_slug(admin_client: APIClient, body: dict[str, Any]):
        response = admin_client.post(LIST, {**body, "also_listed_under": ["no-such-type"]}, format="json")

        assert response.status_code == 400
        assert "no-such-type" in response.json()["also_listed_under"][0]

    def it_refuses_a_body_that_is_not_an_object(admin_client: APIClient):
        response = admin_client.post(LIST, ["a list"], format="json")

        assert response.json() == {"non_field_errors": [NOT_AN_OBJECT]}

    def it_refuses_what_the_composer_refuses_word_for_word(admin_client: APIClient, body: dict[str, Any]):
        """The composer page and the API answer the same post with the same message."""
        from classes.forms import ClassOfferingForm

        sent = {**body, "price_cents": 50}
        composer = ClassOfferingForm({"title": "x", "price_cents": "0.50"})
        composer.is_valid()

        assert admin_client.post(LIST, sent, format="json").json()["price_cents"] == composer.errors["price_cents"]


def describe_editing_a_class():
    def it_changes_the_fields_sent_and_keeps_the_rest(admin_client: APIClient, draft: ClassOffering):
        before = admin_client.get(_one(draft.pk)).json()

        response = admin_client.patch(_one(draft.pk), {"title": "Bowl Turning II", "price_cents": 7000}, format="json")

        assert response.status_code == 200, response.json()
        after = response.json()
        assert after["title"] == "Bowl Turning II"
        assert after["price_cents"] == 7000
        unchanged = set(before) - {"title", "price_cents", "slug", "updated_at"}
        assert {name: after[name] for name in unchanged} == {name: before[name] for name in unchanged}

    def it_keeps_the_photo_its_crop_and_card_focus(admin_client: APIClient, draft: ClassOffering):
        ClassOffering.objects.filter(pk=draft.pk).update(
            card_focus_x=20, card_focus_y=70, hero_crop_x=0, hero_crop_y=0, hero_crop_w=4, hero_crop_h=4
        )
        image = draft.image.name

        admin_client.patch(_one(draft.pk), {"subtitle": "New line"}, format="json")

        draft.refresh_from_db()
        assert (draft.image.name, draft.card_focus_x, draft.card_focus_y, draft.hero_crop_w) == (image, 20, 70, 4)

    def it_changes_the_instructors_as_the_composer_does(admin_client: APIClient, draft: ClassOffering, teacher: Member):
        """A member already listed keeps their place (``set_instructors``); a new one is added after."""
        partner = InstructorFactory()

        both = admin_client.patch(_one(draft.pk), {"instructors": [partner.pk, teacher.pk]}, format="json").json()
        swapped = admin_client.patch(_one(draft.pk), {"instructors": [partner.pk]}, format="json").json()

        assert both["instructors"] == [teacher.pk, partner.pk]
        assert swapped["instructors"] == [partner.pk]

    def it_writes_the_search_text_only_when_sent(admin_client: APIClient, draft: ClassOffering):
        admin_client.patch(_one(draft.pk), {"search_title": "Bowls in Portland"}, format="json")

        read = admin_client.patch(_one(draft.pk), {"subtitle": "Again"}, format="json").json()

        assert read["search_title"] == "Bowls in Portland"
        assert read["search_description"] == ""

    def it_refuses_a_price_that_would_break_a_running_sale(admin_client: APIClient, draft: ClassOffering):
        ClassOffering.objects.filter(pk=draft.pk).update(
            sale_enabled=True, sale_kind=ClassOffering.SaleKind.FIXED, sale_amount_cents=4000
        )

        response = admin_client.patch(_one(draft.pk), {"price_cents": 3000}, format="json")

        assert response.status_code == 400
        assert response.json()["price_cents"][0].startswith("This class is on sale for")

    def it_queues_the_google_calendar_sync_when_a_live_class_is_renamed(admin_client: APIClient, live: ClassOffering):
        with patch("core.tasks.enqueue_on_commit") as enqueue:
            response = admin_client.patch(_one(live.pk), {"title": "Spoon Carving Night"}, format="json")

        assert response.status_code == 200, response.json()
        assert _syncs(enqueue, live.pk) == 1

    def it_queues_no_sync_for_a_draft_as_the_composer_queues_none(admin_client: APIClient, draft: ClassOffering):
        with patch("core.tasks.enqueue_on_commit") as enqueue:
            admin_client.patch(_one(draft.pk), {"title": "Renamed"}, format="json")

        assert _syncs(enqueue, draft.pk) == 0

    def it_changes_a_minimum_after_the_close_unless_it_would_cancel_the_class(admin_client: APIClient, teacher: Member):
        # #1827: nothing locks after the close; the composer's guard refuses only a cancel.
        closed = ClassOfferingFactory(
            instructor=teacher,
            status=ClassOffering.Status.PUBLISHED,
            registration_cutoff_hours=120,
            minimum_signups=2,
        )
        ClassSessionFactory(class_offering=closed, starts_at=_at(3), ends_at=_at(3, 2))
        RegistrationFactory.create_batch(2, class_offering=closed, status=RegistrationStatus.CONFIRMED)
        assert closed.minimum_signups_locked

        refused = admin_client.patch(_one(closed.pk), {"minimum_signups": 3}, format="json")
        lowered = admin_client.patch(_one(closed.pk), {"minimum_signups": 1, "subtitle": "Still on"}, format="json")

        assert refused.status_code == 400
        assert refused.json() == {
            "minimum_signups": [close_would_cancel_message(signed_up=2, minimum=3, already_closed=True)]
        }
        assert lowered.status_code == 200
        closed.refresh_from_db()
        assert (closed.minimum_signups, closed.subtitle) == (1, "Still on")

    def it_leaves_a_live_class_on_eventbrite_alone(admin_client: APIClient, live: ClassOffering, eventbrite_on: None):
        response = admin_client.patch(_one(live.pk), {"eventbrite_enabled": False}, format="json")

        assert response.json() == {"eventbrite_enabled": [NOT_WRITABLE]}

    def it_keeps_an_unagreed_draft_on_eventbrite_as_the_composer_does(
        admin_client: APIClient, teacher: Member, eventbrite_on: None
    ):
        legacy = ClassOfferingFactory(instructor=teacher, eventbrite_enabled=True, eventbrite_rules_agreed_at=None)

        response = admin_client.patch(_one(legacy.pk), {"subtitle": "Still listed"}, format="json")

        assert response.status_code == 200, response.json()
        legacy.refresh_from_db()
        assert legacy.eventbrite_enabled is True
        assert legacy.eventbrite_rules_agreed_at is None

    def it_answers_404_for_no_such_class(admin_client: APIClient):
        assert admin_client.patch(_one(987654), {"title": "x"}, format="json").status_code == 404


def describe_dates():
    def it_adds_a_date(admin_client: APIClient, draft: ClassOffering):
        sent = {"starts_at": _at(6).isoformat(), "ends_at": _at(6, 3).isoformat()}

        response = admin_client.post(f"{_one(draft.pk)}sessions/", sent, format="json")

        assert response.status_code == 201, response.json()
        session = draft.sessions.get()
        assert (session.starts_at, session.ends_at) == (_at(6), _at(6, 3))
        assert response.json()["sessions"] == [
            {
                "id": session.pk,
                "starts_at": timezone.localtime(_at(6)).isoformat(),
                "ends_at": timezone.localtime(_at(6, 3)).isoformat(),
            }
        ]

    def it_refuses_a_date_that_ends_before_it_starts(admin_client: APIClient, draft: ClassOffering):
        sent = {"starts_at": _at(6, 3).isoformat(), "ends_at": _at(6).isoformat()}

        response = admin_client.post(f"{_one(draft.pk)}sessions/", sent, format="json")

        assert response.status_code == 400
        assert response.json() == SESSION_ORDER
        assert not draft.sessions.exists()

    def it_refuses_a_date_with_no_end(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}sessions/", {"starts_at": _at(6).isoformat()}, format="json")

        assert response.json() == {"ends_at": [REQUIRED]}

    def it_refuses_an_empty_date_rather_than_skip_it(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}sessions/", {}, format="json")

        assert response.status_code == 400
        assert set(response.json()) == {"starts_at", "ends_at"}

    @pytest.mark.parametrize("sent", [{"starts_at": 5, "ends_at": 6}, {"starts_at": "soon", "ends_at": "later"}])
    def it_refuses_a_date_that_is_not_a_time(admin_client: APIClient, draft: ClassOffering, sent: dict[str, Any]):
        response = admin_client.post(f"{_one(draft.pk)}sessions/", sent, format="json")

        assert response.status_code == 400
        assert set(response.json()) == {"starts_at", "ends_at"}
        assert not draft.sessions.exists()

    def it_reads_a_time_with_no_offset_as_pacific(admin_client: APIClient, draft: ClassOffering):
        day = (timezone.localdate() + timedelta(days=6)).isoformat()

        admin_client.post(
            f"{_one(draft.pk)}sessions/", {"starts_at": f"{day}T10:00:00", "ends_at": f"{day}T12:00:00"}, format="json"
        )

        starts = timezone.localtime(draft.sessions.get().starts_at, ZoneInfo("America/Los_Angeles"))
        assert (starts.date().isoformat(), starts.hour) == (day, 10)

    def it_refuses_a_field_a_date_does_not_have(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}sessions/", {"room": "B"}, format="json")

        assert response.json() == {"room": [NOT_WRITABLE]}

    def it_moves_a_date(admin_client: APIClient, draft: ClassOffering):
        session = ClassSessionFactory(class_offering=draft, starts_at=_at(6), ends_at=_at(6, 2))

        response = admin_client.patch(
            f"{_one(draft.pk)}sessions/{session.pk}/", {"ends_at": _at(6, 4).isoformat()}, format="json"
        )

        assert response.status_code == 200, response.json()
        session.refresh_from_db()
        assert (session.starts_at, session.ends_at) == (_at(6), _at(6, 4))

    def it_refuses_moving_the_end_before_the_start(admin_client: APIClient, draft: ClassOffering):
        session = ClassSessionFactory(class_offering=draft, starts_at=_at(6), ends_at=_at(6, 2))

        response = admin_client.patch(
            f"{_one(draft.pk)}sessions/{session.pk}/", {"ends_at": _at(5).isoformat()}, format="json"
        )

        assert response.json() == SESSION_ORDER
        session.refresh_from_db()
        assert session.ends_at == _at(6, 2)

    def it_removes_a_date(admin_client: APIClient, draft: ClassOffering):
        keep = ClassSessionFactory(class_offering=draft, starts_at=_at(6), ends_at=_at(6, 2))
        gone = ClassSessionFactory(class_offering=draft, starts_at=_at(8), ends_at=_at(8, 2))

        response = admin_client.delete(f"{_one(draft.pk)}sessions/{gone.pk}/")

        assert response.status_code == 204
        assert list(draft.sessions.all()) == [keep]

    def it_answers_404_for_another_classs_date(admin_client: APIClient, draft: ClassOffering, live: ClassOffering):
        other = live.sessions.get()

        assert admin_client.patch(f"{_one(draft.pk)}sessions/{other.pk}/", {}, format="json").status_code == 404
        assert admin_client.delete(f"{_one(draft.pk)}sessions/{other.pk}/").status_code == 404
        assert ClassSession.objects.filter(pk=other.pk).exists()

    def it_sheds_the_dates_of_a_flexible_class_as_the_composer_does(admin_client: APIClient, draft: ClassOffering):
        ClassOffering.objects.filter(pk=draft.pk).update(scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)

        admin_client.post(
            f"{_one(draft.pk)}sessions/",
            {"starts_at": _at(6).isoformat(), "ends_at": _at(6, 2).isoformat()},
            format="json",
        )

        assert not draft.sessions.exists()

    def it_queues_the_google_calendar_sync_for_a_live_classs_new_date(admin_client: APIClient, live: ClassOffering):
        session = live.sessions.get()

        with patch("core.tasks.enqueue_on_commit") as enqueue:
            admin_client.patch(
                f"{_one(live.pk)}sessions/{session.pk}/", {"ends_at": _at(5, 3).isoformat()}, format="json"
            )

        assert _syncs(enqueue, live.pk) == 1

    def it_announces_a_live_classs_moved_date_as_the_composer_does(admin_client: APIClient, live: ClassOffering):
        session = live.sessions.get()
        RegistrationFactory(class_offering=live, status=RegistrationStatus.CONFIRMED)

        admin_client.patch(f"{_one(live.pk)}sessions/{session.pk}/", {"ends_at": _at(5, 3).isoformat()}, format="json")

        live.refresh_from_db()
        assert live.dates_changed_at is not None

    def it_makes_a_live_single_classs_later_date_its_own_run(admin_client: APIClient, live: ClassOffering):
        response = admin_client.post(
            f"{_one(live.pk)}sessions/",
            {"starts_at": _at(9).isoformat(), "ends_at": _at(9, 2).isoformat()},
            format="json",
        )

        assert response.status_code == 201, response.json()
        assert len(response.json()["sessions"]) == 1
        run = ClassOffering.objects.exclude(pk=live.pk).get()
        assert run.status == ClassOffering.Status.PUBLISHED
        assert run.sessions.get().starts_at == _at(9)


def describe_faq():
    def it_adds_a_row_at_the_end(admin_client: APIClient, draft: ClassOffering):
        first = ClassFaqFactory(class_offering=draft, question="First?", sort_order=4)

        response = admin_client.post(
            f"{_one(draft.pk)}faqs/",
            {"question": "Can I bring a friend?", "answer": "With a seat each."},
            format="json",
        )

        assert response.status_code == 201, response.json()
        added = draft.faqs.exclude(pk=first.pk).get()
        assert added.sort_order == 5
        assert response.json()["faqs"] == [
            {"id": first.pk, "question": "First?", "answer": "An answer."},
            {"id": added.pk, "question": "Can I bring a friend?", "answer": "With a seat each."},
        ]

    def it_starts_the_order_at_zero_on_a_class_with_none(admin_client: APIClient, draft: ClassOffering):
        admin_client.post(f"{_one(draft.pk)}faqs/", {"question": "Parking?", "answer": "On the street."}, format="json")

        assert draft.faqs.get().sort_order == 0

    def it_refuses_a_question_past_lives_asks_on_every_class(admin_client: APIClient, draft: ClassOffering):
        locked = LOCKED_CLASS_FAQS[0]["question"]

        response = admin_client.post(f"{_one(draft.pk)}faqs/", {"question": locked, "answer": "Mine."}, format="json")

        assert response.json() == {"question": [LOCKED_FAQ_ERROR]}
        assert not draft.faqs.exists()

    def it_refuses_an_empty_row_rather_than_skip_it(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}faqs/", {"question": "", "answer": ""}, format="json")

        assert response.json() == {"question": [REQUIRED], "answer": [REQUIRED]}

    def it_refuses_a_question_that_is_not_text(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}faqs/", {"question": {"a": 1}, "answer": "x"}, format="json")

        assert set(response.json()) == {"question"}
        assert not draft.faqs.exists()

    def it_changes_a_row(admin_client: APIClient, draft: ClassOffering):
        faq = ClassFaqFactory(class_offering=draft, question="Parking?")

        response = admin_client.patch(f"{_one(draft.pk)}faqs/{faq.pk}/", {"answer": "On the street."}, format="json")

        assert response.status_code == 200, response.json()
        faq.refresh_from_db()
        assert (faq.question, faq.answer) == ("Parking?", "On the street.")

    def it_removes_a_row(admin_client: APIClient, draft: ClassOffering):
        faq = ClassFaqFactory(class_offering=draft)

        assert admin_client.delete(f"{_one(draft.pk)}faqs/{faq.pk}/").status_code == 204
        assert not draft.faqs.exists()

    def it_puts_the_rows_in_the_order_sent(admin_client: APIClient, draft: ClassOffering):
        a, b, c = (ClassFaqFactory(class_offering=draft) for _ in range(3))

        response = admin_client.post(f"{_one(draft.pk)}faqs/reorder/", {"ids": [c.pk, a.pk, b.pk]}, format="json")

        assert response.status_code == 200
        assert [row["id"] for row in response.json()["faqs"]] == [c.pk, a.pk, b.pk]

    @pytest.mark.parametrize("ids", [lambda a, b: [a], lambda a, b: [a, a, b], lambda a, b: [a, b, 987654]])
    def it_refuses_a_reorder_that_is_not_every_row_once(
        admin_client: APIClient, draft: ClassOffering, ids: Callable[[int, int], Any]
    ):
        a, b = (ClassFaqFactory(class_offering=draft) for _ in range(2))

        response = admin_client.post(f"{_one(draft.pk)}faqs/reorder/", {"ids": ids(a.pk, b.pk)}, format="json")

        assert response.json() == {"ids": [REORDER_MISMATCH.format(ids=f"{a.pk}, {b.pk}")]}

    def it_needs_the_ids(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}faqs/reorder/", {}, format="json")

        assert response.status_code == 400
        assert set(response.json()) == {"ids"}

    @pytest.mark.parametrize("ids", ["1,2", None, [None], [10**30]])
    def it_refuses_ids_that_are_not_a_list_of_numbers(admin_client: APIClient, draft: ClassOffering, ids: Any):
        response = admin_client.post(f"{_one(draft.pk)}faqs/reorder/", {"ids": ids}, format="json")

        assert response.status_code == 400
        assert set(response.json()) == {"ids"}

    def it_names_no_ids_when_the_class_has_no_rows(admin_client: APIClient, draft: ClassOffering):
        response = admin_client.post(f"{_one(draft.pk)}faqs/reorder/", {"ids": [1]}, format="json")

        assert response.json() == {"ids": [REORDER_MISMATCH.format(ids="none")]}

    def it_answers_404_for_another_classs_row(admin_client: APIClient, draft: ClassOffering, live: ClassOffering):
        other = ClassFaqFactory(class_offering=live)

        assert admin_client.patch(f"{_one(draft.pk)}faqs/{other.pk}/", {}, format="json").status_code == 404
        assert admin_client.delete(f"{_one(draft.pk)}faqs/{other.pk}/").status_code == 404
        assert ClassFaq.objects.filter(pk=other.pk).exists()


def describe_registration_questions():
    def it_adds_a_single_choice_question(admin_client: APIClient):
        sent = {
            "prompt": "How did you hear about us?",
            "question_type": "single_choice",
            "choices": ["A friend", "Instagram"],
        }

        response = admin_client.post(QUESTIONS, sent, format="json")

        assert response.status_code == 201, response.json()
        question = RegistrationQuestion.objects.get()
        assert question.choices_json == ["A friend", "Instagram"]
        assert response.json() == {**response.json(), **sent, "is_active": True, "is_required": False}

    def it_refuses_a_single_choice_question_with_no_choices(admin_client: APIClient):
        response = admin_client.post(QUESTIONS, {"prompt": "Pick one", "question_type": "single_choice"}, format="json")

        assert response.json() == {"choices": ["Single choice questions need at least one option."]}

    def it_refuses_a_question_with_no_prompt(admin_client: APIClient):
        assert admin_client.post(QUESTIONS, {"question_type": "short_text"}, format="json").json() == {
            "prompt": [REQUIRED]
        }

    def it_changes_only_what_is_sent(admin_client: APIClient):
        question = RegistrationQuestion.objects.create(
            prompt="Pick one", question_type="single_choice", choices_json=["Yes", "No"], sort_order=3
        )

        response = admin_client.patch(f"{QUESTIONS}{question.pk}/", {"is_active": False}, format="json")

        assert response.status_code == 200, response.json()
        question.refresh_from_db()
        assert (question.is_active, question.choices_json, question.sort_order) == (False, ["Yes", "No"], 3)

    @pytest.mark.parametrize("choices", ["B\nC", [None], [["A"]]])
    def it_refuses_choices_that_are_not_a_list_of_text(admin_client: APIClient, choices: Any):
        question = RegistrationQuestion.objects.create(
            prompt="Pick one", question_type="single_choice", choices_json=["A"]
        )

        response = admin_client.patch(f"{QUESTIONS}{question.pk}/", {"choices": choices}, format="json")

        assert response.status_code == 400
        assert set(response.json()) == {"choices"}
        question.refresh_from_db()
        assert question.choices_json == ["A"]

    def it_lists_and_reads_them_in_order(admin_client: APIClient):
        later = RegistrationQuestion.objects.create(prompt="Second", sort_order=2)
        sooner = RegistrationQuestion.objects.create(prompt="First", sort_order=1, is_active=False)

        rows = admin_client.get(QUESTIONS).json()["results"]

        assert [row["id"] for row in rows] == [sooner.pk, later.pk]
        assert admin_client.get(f"{QUESTIONS}{later.pk}/").json()["prompt"] == "Second"

    def it_reorders_them(admin_client: APIClient):
        a, b = (RegistrationQuestion.objects.create(prompt=f"Q{n}") for n in range(2))

        response = admin_client.post(f"{QUESTIONS}reorder/", {"ids": [b.pk, a.pk]}, format="json")

        assert [row["id"] for row in response.json()] == [b.pk, a.pk]

    def it_refuses_to_delete_an_answered_question_and_says_to_retire_it(admin_client: APIClient):
        question = RegistrationQuestion.objects.create(prompt="Answered")
        RegistrationAnswer.objects.create(registration=RegistrationFactory(), question=question, answer_text="Yes")

        response = admin_client.delete(f"{QUESTIONS}{question.pk}/")

        assert response.status_code == 409
        assert response.json() == {"detail": QUESTION_HAS_ANSWERS}
        assert "is_active false" in response.json()["detail"]
        assert RegistrationQuestion.objects.filter(pk=question.pk).exists()

    def it_deletes_one(admin_client: APIClient):
        question = RegistrationQuestion.objects.create(prompt="Gone soon")

        assert admin_client.delete(f"{QUESTIONS}{question.pk}/").status_code == 204
        assert not RegistrationQuestion.objects.exists()

    def it_refuses_a_field_a_question_does_not_have(admin_client: APIClient):
        assert admin_client.post(QUESTIONS, {"prompt": "x", "class": 1}, format="json").json() == {
            "class": [NOT_WRITABLE]
        }


def describe_schema():
    @pytest.fixture
    def operations() -> list[tuple[str, str, dict[str, Any]]]:
        paths = APIClient().get("/api/v1/schema/", {"format": "json"}).json()["paths"]
        return [
            (method, path, operation)
            for path, item in paths.items()
            if path.startswith("/api/v1/classes/manage/")
            for method, operation in item.items()
            if method in {"get", "post", "patch", "delete"}
        ]

    def it_describes_every_authoring_route_as_admin_only(operations: list[tuple[str, str, dict[str, Any]]]):
        # With the lifecycle steps and delete (#1794), the photos (#1795), and the Class Types, discount
        # codes, sale and registrations (#1796).
        assert len(operations) == 49
        assert all(op["description"].startswith("Auth: an admin token.") for _method, _path, op in operations)

    def it_documents_each_write_with_the_shape_that_checks_it():
        schema = APIClient().get("/api/v1/schema/", {"format": "json"}).json()
        paths = schema["paths"]

        def body_of(path: str, method: str) -> str:
            return paths[path][method]["requestBody"]["content"]["application/json"]["schema"]["$ref"]

        assert body_of("/api/v1/classes/manage/", "post") == "#/components/schemas/ManagedClassWriteRequest"
        assert (
            body_of("/api/v1/classes/manage/{id}/sessions/", "post")
            == "#/components/schemas/ManagedSessionWriteRequest"
        )
        assert body_of("/api/v1/classes/manage/{id}/faqs/", "post") == "#/components/schemas/ManagedFaqWriteRequest"
        assert (
            body_of("/api/v1/classes/manage/questions/", "post") == "#/components/schemas/ManagedQuestionWriteRequest"
        )
        assert (
            body_of("/api/v1/classes/manage/questions/reorder/", "post") == "#/components/schemas/ManagedReorderRequest"
        )
        instructors = schema["components"]["schemas"]["ManagedClassWriteRequest"]["properties"]["instructors"]
        assert instructors["type"] == "array"
        assert instructors["items"]["type"] == "integer"
        assert "409" in paths["/api/v1/classes/manage/questions/{id}/"]["delete"]["responses"]

    def it_shows_a_new_class_slug_as_a_create_makes_it(admin_client: APIClient, body: dict[str, Any]):
        paths = APIClient().get("/api/v1/schema/", {"format": "json"}).json()["paths"]
        example = paths["/api/v1/classes/manage/{id}/"]["get"]["responses"]["200"]["content"]["application/json"]
        made = admin_client.post(LIST, body, format="json").json()["slug"]

        shown = example["examples"]["AClass"]["value"]["slug"]
        assert shown.rsplit("-", 3)[0] == made.rsplit("-", 3)[0] == "intro-to-woodturning"
        assert len(shown) == len(made)

    def it_gives_every_operation_with_a_body_an_example(operations: list[tuple[str, str, dict[str, Any]]]):
        def has_example(op: dict[str, Any]) -> bool:
            bodies = [op.get("requestBody", {}), *op["responses"].values()]
            return any("examples" in content for body in bodies for content in body.get("content", {}).values())

        missing = [f"{method} {path}" for method, path, op in operations if method != "delete" and not has_example(op)]

        assert missing == []


def describe_composer_page_still_saves():
    """The admin composer page saves through the same functions as the API; a draft still saves from it."""

    def it_saves_a_draft_from_the_admin_composer(client: Any, admin_member: Member, teacher: Member, woodworking: Any):
        client.force_login(admin_member.user)
        response = client.post(
            "/classes/admin/new/",
            {
                "title": "Page Made",
                "category": woodworking.pk,
                "instructors": [teacher.pk],
                "price_cents": "50.00",
                "capacity": 6,
                "scheduling_model": "fixed",
                "scheduling_type": "single_session",
                "sessions-TOTAL_FORMS": 0,
                "sessions-INITIAL_FORMS": 0,
            },
        )

        assert response.status_code == 302
        assert ClassOffering.objects.get(title="Page Made").status == ClassOffering.Status.DRAFT
