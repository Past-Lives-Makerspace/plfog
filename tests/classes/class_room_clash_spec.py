"""BDD specs for a class and its Location (#1952, part 2): the composer, the live class's page, the review, the API.

A draft saves over a clash. Submitting, approving and publishing are refused, and so is moving a class in review
or live onto a taken date. An unrelated edit of a class that already overlaps always saves.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from classes import rooms
from classes.factories import (
    READY_DESCRIPTION,
    CategoryFactory,
    ClassSessionFactory,
    InstructorFactory,
    UserFactory,
)
from classes.models import ClassApproval, ClassOffering
from classes.spec.live_edit import live_facts
from core.models import SiteConfiguration
from membership.models import Member
from membership.services.room_clashes import ROOM_FREE, RoomTakenError
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, LocationFactory, MembershipPlanFactory
from classes.spec.room_uses import a_class, an_event, at, label

pytestmark = pytest.mark.django_db

Status = ClassOffering.Status
TAKEN = "Visual Arts is taken on 1 of your 3 dates."


@pytest.fixture
def area():
    return LocationFactory(name="Visual Arts")


@pytest.fixture
def meeting(area):
    """What is in the way: one evening that closes the room."""
    return an_event(area, at(18), at(21), title="Visual Arts Guild Meeting")


@pytest.fixture
def teacher():
    return InstructorFactory(user=UserFactory(username="heron@example.com"))


@pytest.fixture
def admin():
    MembershipPlanFactory()
    user = UserFactory(username="pepper@example.com")
    Member.objects.filter(user=user).update(fog_role=Member.FogRole.ADMIN, status=Member.Status.ACTIVE)
    user.member.refresh_from_db()
    user.member.sync_user_permissions()
    return user


def _a_class(area, teacher, *, status=Status.DRAFT, hour=18, dates=(0, 7, 14), **fields) -> ClassOffering:
    """A ready series in ``area`` on ``dates`` from the day, three hours each."""
    offering = a_class(
        area,
        at(hour, plus=dates[0]),
        at(hour + 3, plus=dates[0]),
        title="Watercolor",
        status=status,
        instructor=teacher,
        description=READY_DESCRIPTION,
        scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE,
        published_at=timezone.now() if status == Status.PUBLISHED else None,
        **fields,
    )
    for plus in dates[1:]:
        ClassSessionFactory(class_offering=offering, starts_at=at(hour, plus=plus), ends_at=at(hour + 3, plus=plus))
    return offering


def _dates(offering: ClassOffering | None = None, *, new: tuple[int, ...] = (), gone: int = 0, hour: int = 18) -> dict:
    """The scheduler's post: every saved date, the first ``gone`` of them removed, then the new ones."""
    saved = list(offering.sessions.order_by("starts_at")) if offering is not None else []
    rows: dict[str, Any] = {
        "sessions-TOTAL_FORMS": str(len(saved) + len(new)),
        "sessions-INITIAL_FORMS": str(len(saved)),
        "sessions-MIN_NUM_FORMS": "0",
        "sessions-MAX_NUM_FORMS": "1000",
    }
    spans = [(row.starts_at, row.ends_at) for row in saved]
    spans += [(at(hour, plus=plus), at(hour + 3, plus=plus)) for plus in new]
    for i, (starts_at, ends_at) in enumerate(spans):
        rows[f"sessions-{i}-starts_at"] = f"{timezone.localtime(starts_at):%Y-%m-%dT%H:%M}"
        rows[f"sessions-{i}-ends_at"] = f"{timezone.localtime(ends_at):%Y-%m-%dT%H:%M}"
        if i < len(saved):
            rows[f"sessions-{i}-id"] = str(saved[i].pk)
            if i < gone:
                rows[f"sessions-{i}-DELETE"] = "on"
    return rows


FAQ = {
    "faq-TOTAL_FORMS": "0",
    "faq-INITIAL_FORMS": "0",
    "faq-MIN_NUM_FORMS": "0",
    "faq-MAX_NUM_FORMS": "1000",
}


def _composer(area, dates: dict, *, title="Watercolor", category=None, **extra) -> dict:
    return {
        "title": title,
        "category": (category or CategoryFactory()).pk,
        "description": READY_DESCRIPTION,
        "price_cents": "60.00",
        "capacity": "6",
        "scheduling_model": ClassOffering.SchedulingModel.FIXED,
        "scheduling_type": ClassOffering.SchedulingType.SERIES_PACKAGE,
        "area": area.pk,
        "action": "save",
        "step": "3",
        **dates,
        **FAQ,
        **extra,
    }


def _edit(offering: ClassOffering) -> str:
    return reverse("classes:teach_class_edit", kwargs={"pk": offering.pk})


def _messages(response) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def describe_a_draft():
    def it_saves_over_a_clash_and_is_refused_when_submitted(client, area, meeting, teacher):
        client.force_login(teacher.user)
        offering = _a_class(area, teacher, dates=(0, 7, 14))
        post = _composer(area, _dates(offering), category=offering.category)
        assert client.post(_edit(offering), post).status_code == 302
        response = client.post(_edit(offering), {**post, "action": "submit"})
        assert response["Location"] == f"{_edit(offering)}?step=3"
        (said,) = _messages(response)[-1:]
        assert said == (
            f"Visual Arts is taken on 1 of your 3 dates: Visual Arts Guild Meeting, {label()}, 6:00 PM to 9:00 PM. "
            "Change the date or location."
        )
        offering.refresh_from_db()
        assert offering.status == Status.DRAFT

    def it_is_saved_and_refused_when_a_new_class_is_submitted_at_once(client, area, meeting, teacher):
        client.force_login(teacher.user)
        with patch.object(ClassOffering, "readiness", return_value=[]):
            response = client.post(
                reverse("classes:teach_class_create"), _composer(area, _dates(new=(0, 7, 14)), action="submit")
            )
        offering = ClassOffering.objects.get(title="Watercolor")
        assert response["Location"] == f"{_edit(offering)}?step=3"
        assert offering.status == Status.DRAFT
        assert offering.sessions.count() == 3

    def it_is_refused_from_the_quick_submit_button(client, area, meeting, teacher):
        client.force_login(teacher.user)
        offering = _a_class(area, teacher)
        response = client.post(reverse("classes:teach_class_submit", kwargs={"pk": offering.pk}))
        assert _messages(response)[0].startswith(TAKEN.removesuffix("."))
        offering.refresh_from_db()
        assert offering.status == Status.DRAFT

    def it_submits_beside_something_open_or_with_no_location_or_as_a_flexible_class(area, teacher):
        an_event(area, at(18), at(21), space_open=True)
        _a_class(area, teacher).submit_for_review()
        closed = LocationFactory()
        an_event(closed, at(18), at(21))
        _a_class(None, teacher).submit_for_review()
        flexible = _a_class(closed, teacher, scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        rooms.ensure_room_free(flexible)

    def it_copies_and_runs_again_with_no_check(area, meeting, teacher):
        offering = _a_class(area, teacher, status=Status.PUBLISHED)
        assert ClassOffering.objects.get(pk=offering.pk).duplicate_as_new_run().status == Status.DRAFT
        assert ClassOffering.objects.get(pk=offering.pk).duplicate().status == Status.DRAFT


def describe_an_admin_publishing():
    def it_is_refused_from_the_composer_of_a_saved_draft(client, area, meeting, teacher, admin):
        client.force_login(admin)
        offering = _a_class(area, teacher)
        post = _composer(area, _dates(offering), category=offering.category, instructors=[teacher.pk], action="publish")
        response = client.post(_edit(offering), post)
        assert response["Location"] == f"{_edit(offering)}?step=3"
        offering.refresh_from_db()
        assert offering.status == Status.DRAFT

    def it_is_refused_on_a_new_class_before_anything_is_written(client, area, meeting, teacher, admin):
        client.force_login(admin)
        post = _composer(area, _dates(new=(0, 7, 14)), instructors=[teacher.pk], action="publish")
        with patch("classes.views._create_form_readiness", return_value=[]):
            html = client.post(reverse("classes:admin_class_create"), post).content.decode()
        assert TAKEN in html
        assert 'data-room-clash="taken"' in html
        assert not ClassOffering.objects.filter(title="Watercolor").exists()

    def it_warns_after_saving_a_live_class_beside_something_open(client, area, teacher, admin):
        client.force_login(admin)
        offering = _a_class(area, teacher, status=Status.PUBLISHED)
        an_event(area, at(18, plus=21), at(19, plus=21), title="Coworking", space_open=True)
        post = _composer(area, _dates(offering, new=(21,)), category=offering.category, instructors=[teacher.pk])
        said = _messages(client.post(_edit(offering), post))
        assert any(line.startswith("You would share the Visual Arts on 1 of your 4 dates: Coworking") for line in said)
        assert offering.sessions.count() == 4


def describe_approving():
    def it_is_refused_to_an_admin_and_leaves_the_class_in_review(client, area, meeting, teacher, admin):
        client.force_login(admin)
        offering = _a_class(area, teacher, status=Status.PENDING)
        response = client.post(reverse("classes:admin_class_approve", kwargs={"pk": offering.pk}))
        assert _messages(response)[0].startswith("Visual Arts is taken")
        offering.refresh_from_db()
        assert offering.status == Status.PENDING
        assert not offering.approvals.exclude(decision="").exists()

    def it_is_refused_on_the_emailed_review_link(client, area, meeting, teacher, admin):
        client.force_login(admin)
        offering = _a_class(area, teacher, status=Status.PENDING)
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        url = reverse("classes:class_review", kwargs={"token": row.token})
        html = client.post(url, {"decision": "approved", "notes": ""}).content.decode()
        assert "Visual Arts is taken on 1 of your 3 dates" in html
        row.refresh_from_db()
        assert row.decision == ""

    def it_still_lets_a_reviewer_send_it_back(area, meeting, teacher):
        offering = _a_class(area, teacher, status=Status.PENDING)
        row = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.ADMIN)
        assert row.decide(ClassApproval.Decision.CHANGES_REQUESTED, notes="Pick another night.") is True

    def it_asks_again_under_the_lock(area, teacher):
        offering = _a_class(area, teacher, status=Status.PENDING)
        an_event(area, at(18), at(21))
        with pytest.raises(RoomTakenError):
            offering.publish(None)
        offering.refresh_from_db()
        assert offering.status == Status.PENDING


def describe_editing_a_class_in_review_or_live():
    @pytest.mark.parametrize("status", [Status.PENDING, Status.PUBLISHED])
    def it_saves_an_unrelated_edit_of_one_that_already_overlaps(client, area, meeting, teacher, admin, status):
        client.force_login(admin)
        offering = _a_class(area, teacher, status=status)
        post = _composer(area, _dates(offering), title="Renamed", category=offering.category, instructors=[teacher.pk])
        assert client.post(_edit(offering), post).status_code == 302
        offering.refresh_from_db()
        assert offering.title == "Renamed"

    def it_refuses_an_admin_moving_a_date_onto_a_taken_one(client, area, meeting, teacher, admin):
        client.force_login(admin)
        offering = _a_class(area, teacher, status=Status.PUBLISHED, dates=(7, 14, 21))
        post = _composer(
            area,
            _dates(offering, new=(0,), gone=1),
            title="Renamed",
            category=offering.category,
            instructors=[teacher.pk],
        )
        html = client.post(_edit(offering), post).content.decode()
        assert TAKEN in html
        assert "pl-clash-field--told" in html
        assert 'value="Renamed"' in html
        offering.refresh_from_db()
        assert offering.title == "Watercolor"
        assert offering.sessions.count() == 3

    def it_refuses_an_instructor_moving_a_pending_class_to_a_taken_location(client, area, meeting, teacher):
        client.force_login(teacher.user)
        offering = _a_class(LocationFactory(), teacher, status=Status.PENDING)
        html = client.post(_edit(offering), _composer(area, _dates(offering), category=offering.category)).content
        assert TAKEN in html.decode()
        offering.refresh_from_db()
        assert offering.area != area

    def describe_on_the_live_classs_own_page():
        def _post(offering, dates, **facts):
            return {**live_facts(offering, **facts), "description": READY_DESCRIPTION, **dates, **FAQ}

        def it_refuses_a_date_that_is_taken(client, area, meeting, teacher):
            client.force_login(teacher.user)
            offering = _a_class(area, teacher, status=Status.PUBLISHED, dates=(7, 14))
            html = client.post(_edit(offering), _post(offering, _dates(offering, new=(0,)))).content.decode()
            assert TAKEN in html
            assert offering.sessions.count() == 2

        def it_saves_a_date_that_is_free_and_an_unrelated_edit_of_an_overlap(client, area, meeting, teacher):
            client.force_login(teacher.user)
            offering = _a_class(area, teacher, status=Status.PUBLISHED)
            response = client.post(_edit(offering), _post(offering, _dates(offering, new=(21,)), title="Renamed"))
            assert response.status_code == 302
            offering.refresh_from_db()
            assert (offering.title, offering.sessions.count()) == ("Renamed", 4)

        def it_refuses_the_guilds_staff_a_taken_location(client, area, meeting, teacher):
            guild = GuildFactory()
            staffer = InstructorFactory(user=UserFactory(username="staffer@example.com"))
            GuildStaffMembershipFactory(guild=guild, member=staffer)
            offering = _a_class(
                LocationFactory(), teacher, status=Status.PUBLISHED, category=CategoryFactory(guild=guild)
            )
            client.force_login(staffer.user)
            html = client.post(_edit(offering), _post(offering, {}, area=str(area.pk))).content.decode()
            assert TAKEN in html

    def describe_when_somebody_takes_it_between_the_check_and_the_save():
        @pytest.fixture(autouse=True)
        def _checked_a_moment_ago():
            with patch.object(rooms.ClassRoomClaim, "check", return_value=ROOM_FREE):
                yield

        def it_tells_the_admin_and_saves_nothing(client, area, meeting, teacher, admin):
            client.force_login(admin)
            offering = _a_class(area, teacher, status=Status.PUBLISHED, dates=(7, 14, 21))
            dates = _dates(offering, new=(0,), gone=1)
            post = _composer(area, dates, category=offering.category, instructors=[teacher.pk])
            assert TAKEN in client.post(_edit(offering), post).content.decode()
            assert offering.sessions.count() == 3

        @pytest.mark.parametrize("status", [Status.PENDING, Status.PUBLISHED])
        def it_tells_the_instructor_and_saves_nothing(client, area, meeting, teacher, status):
            client.force_login(teacher.user)
            offering = _a_class(area, teacher, status=status, dates=(7, 14))
            dates = _dates(offering, new=(0,))
            post = {**_composer(area, dates, category=offering.category), **live_facts(offering)}
            if status == Status.PUBLISHED:
                del post["step"]
            assert TAKEN in client.post(_edit(offering), post).content.decode()
            assert offering.sessions.count() == 2

        def it_answers_the_api_with_the_same_words(area, meeting, teacher, admin):
            offering = _a_class(area, teacher, status=Status.PUBLISHED, dates=(7, 14))
            body = {"starts_at": at(18).isoformat(), "ends_at": at(21).isoformat()}
            response = _api(admin).post(f"/api/v1/classes/manage/{offering.pk}/sessions/", body, format="json")
            assert response.status_code == 400
            assert response.json()["area"][0].startswith(TAKEN.removesuffix("."))


def describe_the_live_check():
    def _ask(client: Client, area, url="classes:teach_new_class_room_check", dates=None, **kwargs):
        fields = {"area": area.pk, "scheduling_model": "fixed", **(dates or _dates(new=(0, 7, 14)))}
        return client.post(reverse(url, kwargs=kwargs), fields)

    def it_names_how_many_dates_are_taken_on_a_new_class_and_writes_nothing(client, area, meeting, teacher):
        client.force_login(teacher.user)
        html = _ask(client, area).content.decode()
        assert TAKEN in html
        assert "You can still save a draft." in html
        assert f"{label()}, 6:00 PM to 9:00 PM · Event" in html
        assert not ClassOffering.objects.exists()

    def it_warns_of_something_open(client, area, teacher):
        client.force_login(teacher.user)
        an_event(area, at(17, plus=7), at(19, plus=7), title="Coworking", space_open=True)
        html = _ask(client, area).content.decode()
        assert "You would share the Visual Arts on 1 of your 3 dates." in html
        assert 'role="status"' in html

    def it_reads_a_saved_draft_whole_and_a_live_class_by_what_changed(client, area, meeting, teacher):
        client.force_login(teacher.user)
        url = "classes:teach_class_room_check"
        draft = _a_class(area, teacher)
        assert TAKEN in _ask(client, area, url, _dates(draft), pk=draft.pk).content.decode()
        live = _a_class(area, teacher, status=Status.PUBLISHED, space_open=True)
        # The draft holds nothing, and what the live class already has there is not asked about again.
        assert _ask(client, area, url, _dates(live), pk=live.pk).content.decode().strip() == ""
        elsewhere = _a_class(LocationFactory(), teacher, status=Status.PUBLISHED)
        html = client.post(reverse(url, kwargs={"pk": elsewhere.pk}), {"area": area.pk}).content.decode()
        assert TAKEN in html
        assert "Your other changes are still here." in html

    def it_shows_nothing_for_a_flexible_class_no_location_or_a_broken_post(client, area, meeting, teacher):
        client.force_login(teacher.user)
        url = reverse("classes:teach_new_class_room_check")
        dates = _dates(new=(0,))
        for post in (
            {"area": area.pk, "scheduling_model": "flexible", **dates},
            {"area": "", **dates},
            {"area": "nope", **dates},
            {"area": area.pk, **dates, "sessions-0-starts_at": "soon"},
            {"area": area.pk, **dates, "sessions-0-ends_at": "9999-12-31T23:00"},
            {"area": area.pk, **dates, "sessions-0-ends_at": "2020-01-01T10:00"},
            {
                "area": area.pk,
                **dates,
                "sessions-0-starts_at": "9999-12-31T20:00",
                "sessions-0-ends_at": "9999-12-31T23:00",
            },
            {"area": area.pk},
        ):
            assert client.post(url, post).content.decode().strip() == ""

    def it_never_names_a_private_class(client, area, teacher):
        client.force_login(teacher.user)
        a_class(area, at(18), at(21), title="Dana's Birthday", is_private=True)
        html = _ask(client, area).content.decode()
        assert "Private class" in html
        assert "Dana" not in html

    def it_is_only_for_whoever_may_edit_the_class(client, area, teacher, admin):
        offering = _a_class(area, teacher)
        stranger = InstructorFactory(user=UserFactory(username="stranger@example.com"))
        client.force_login(stranger.user)
        assert _ask(client, area, "classes:teach_class_room_check", pk=offering.pk).status_code == 404
        assert _ask(client, area, "classes:admin_new_class_room_check").status_code in (302, 403, 404)
        client.force_login(admin)
        assert _ask(client, area, "classes:admin_new_class_room_check").status_code == 200
        client.logout()
        assert _ask(client, area).status_code in (302, 403)

    def it_asks_the_same_number_of_queries_however_many_dates(client, area, meeting, teacher):
        SiteConfiguration.load()
        client.force_login(teacher.user)
        offering = _a_class(area, teacher, status=Status.PUBLISHED, dates=(21, 28))

        def _queries(new):
            with CaptureQueriesContext(connection) as queries:
                dates = _dates(offering, new=new)
            dated = len(queries)
            with CaptureQueriesContext(connection) as queries:
                _ask(client, area, "classes:teach_class_room_check", dates, pk=offering.pk)
            assert dated == 1
            return len(queries)

        _queries((0,))  # the first request of a session also fills the caches every page shares
        assert _queries((0,)) == _queries(tuple(range(20)))


def _api(user) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=user)[0].key}")
    return client


def describe_the_class_api():
    @pytest.mark.parametrize(
        ("step", "status"), [("submit", Status.DRAFT), ("publish", Status.DRAFT), ("approve", Status.PENDING)]
    )
    def it_refuses_each_step_that_takes_the_location(area, meeting, teacher, admin, step, status):
        offering = _a_class(area, teacher, status=status)
        response = _api(admin).post(f"/api/v1/classes/manage/{offering.pk}/{step}/")
        assert response.status_code == 409
        assert response.json()["detail"].startswith(TAKEN.removesuffix("."))
        assert "readiness" not in response.json()
        offering.refresh_from_db()
        assert offering.status == status

    def it_refuses_a_new_date_on_a_live_class_and_keeps_taking_other_edits(area, meeting, teacher, admin):
        api = _api(admin)
        offering = _a_class(area, teacher, status=Status.PUBLISHED, dates=(7, 14))
        url = f"/api/v1/classes/manage/{offering.pk}/"
        body = {"starts_at": at(18).isoformat(), "ends_at": at(21).isoformat()}
        response = api.post(f"{url}sessions/", body, format="json")
        assert response.status_code == 400
        assert response.json()["area"][0].startswith(TAKEN.removesuffix("."))
        assert api.patch(url, {"title": "Renamed"}, format="json").status_code == 200
