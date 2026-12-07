"""BDD specs for ``/api/v1/spotlight/``: Spotlight messages through the FOG API (#1509).

Lists in the admin's order with each status; ``POST`` and ``PATCH`` go through
``hub.spotlight_forms.SpotlightApiForm``, the admin page's rules, so a refusal is a 400 naming
the field; ``DELETE`` removes one. Fog admins only, reads included.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from core.html_sanitize import ANNOUNCEMENT_MAX_CHARS
from core.models import Announcement
from hub.spotlight_forms import ANNOUNCEMENT_EMPTY, ANNOUNCEMENT_ENDS_FIRST, announcement_too_long

pytestmark = pytest.mark.django_db

URL = "/api/v1/spotlight/"


def _detail(announcement: Announcement) -> str:
    return f"{URL}{announcement.pk}/"


def _announcement(body: str = "<p>Open house Saturday</p>", **fields: object) -> Announcement:
    return Announcement.objects.create(body=body, **fields)


def describe_permissions():
    def _calls(announcement: Announcement) -> list[tuple[str, str, dict]]:
        return [
            ("get", URL, {}),
            ("post", URL, {"body": "New"}),
            ("get", _detail(announcement), {}),
            ("patch", _detail(announcement), {"body": "Changed"}),
            ("delete", _detail(announcement), {}),
        ]

    def it_refuses_a_member_on_every_route(member_client):
        announcement = _announcement()
        for method, url, payload in _calls(announcement):
            response = getattr(member_client, method)(url, payload, format="json")
            assert response.status_code == status.HTTP_403_FORBIDDEN, (method, url)
        assert list(Announcement.objects.values_list("body", flat=True)) == ["<p>Open house Saturday</p>"]

    def it_refuses_an_unauthenticated_caller_on_every_route(api_client):
        announcement = _announcement()
        for method, url, payload in _calls(announcement):
            response = getattr(api_client, method)(url, payload, format="json")
            assert response.status_code == status.HTTP_401_UNAUTHORIZED, (method, url)

    def it_lets_a_superuser_with_no_member_read():
        superuser = User.objects.create_superuser(username="spotsuper", password="x", email="spotsuper@example.com")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=superuser).key}")
        assert client.get(URL).status_code == status.HTTP_200_OK

    def it_offers_no_put(admin_client):
        response = admin_client.put(_detail(_announcement()), {"body": "Whole"}, format="json")
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


def describe_list():
    def it_lists_every_message_in_the_admins_order_with_its_status(admin_client):
        now = timezone.now()
        off = _announcement("<p>Off</p>", is_active=False, position=2)
        ended = _announcement("<p>Ended</p>", show_until=now - timedelta(hours=1), position=1)
        scheduled = _announcement("<p>Soon</p>", show_from=now + timedelta(days=1), position=1)
        live = _announcement("<p>Live</p>", position=0)

        rows = admin_client.get(URL).json()["results"]

        assert [row["id"] for row in rows] == [live.pk, scheduled.pk, ended.pk, off.pk]
        assert [row["status"] for row in rows] == ["live", "scheduled", "ended", "off"]

    def it_shows_each_rows_fields(admin_client, admin_member):
        announcement = _announcement("<p><strong>Kiln</strong> &amp; glaze</p>", created_by=admin_member.user)

        row = admin_client.get(_detail(announcement)).json()

        assert row["body"] == "<p><strong>Kiln</strong> &amp; glaze</p>"
        assert row["text"] == "Kiln & glaze"
        assert row["is_active"] is True
        assert row["show_from"] is None
        assert row["show_until"] is None
        assert row["position"] == 0
        assert row["created_by"] == admin_member.user.pk


def describe_create():
    def it_adds_one_with_body_active_and_dates_named_as_the_caller(admin_client, admin_member):
        response = admin_client.post(
            URL,
            {
                "body": "<p>Roundtable <em>tonight</em></p>",
                "is_active": False,
                "show_from": "2027-01-05T18:00:00-08:00",
                "show_until": "2027-01-06T21:30:00-08:00",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        announcement = Announcement.objects.get()
        assert announcement.body == "<p>Roundtable <em>tonight</em></p>"
        assert announcement.is_active is False
        assert announcement.show_from == datetime.fromisoformat("2027-01-05T18:00:00-08:00")
        assert announcement.show_until == datetime.fromisoformat("2027-01-06T21:30:00-08:00")
        assert announcement.created_by == admin_member.user
        assert response.json()["id"] == announcement.pk
        assert response.json()["status"] == "off"

    def it_defaults_to_active_now_with_no_dates(admin_client):
        response = admin_client.post(URL, {"body": "Open house"}, format="json")

        assert response.status_code == status.HTTP_201_CREATED
        announcement = Announcement.objects.get()
        assert announcement.is_active is True
        assert announcement.show_from is None
        assert announcement.show_until is None
        assert announcement.position == 0
        assert response.json()["status"] == "live"

    def it_reads_a_naive_datetime_as_portland_time(admin_client):
        admin_client.post(URL, {"body": "Hi", "show_from": "2027-07-04T09:00"}, format="json")

        assert timezone.localtime(Announcement.objects.get().show_from).isoformat() == "2027-07-04T09:00:00-07:00"


def describe_rules():
    def it_sanitizes_the_body(admin_client):
        response = admin_client.post(
            URL,
            {"body": '<p onclick="x()">Hi <script>alert(1)</script><a href="javascript:x()">there</a></p>'},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        body = Announcement.objects.get().body
        assert "script" not in body
        assert "onclick" not in body
        assert "javascript" not in body
        assert response.json()["text"] == "Hi there"

    def it_refuses_a_body_over_the_limit_naming_body(admin_client):
        too_long = "x" * (ANNOUNCEMENT_MAX_CHARS + 1)

        response = admin_client.post(URL, {"body": too_long}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"body": [announcement_too_long(ANNOUNCEMENT_MAX_CHARS + 1)]}
        assert not Announcement.objects.exists()

    def it_takes_a_body_exactly_at_the_limit(admin_client):
        response = admin_client.post(URL, {"body": "x" * ANNOUNCEMENT_MAX_CHARS}, format="json")

        assert response.status_code == status.HTTP_201_CREATED

    def it_refuses_an_empty_body(admin_client):
        response = admin_client.post(URL, {"body": "<p><br></p>"}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"body": [ANNOUNCEMENT_EMPTY]}

    def it_refuses_show_until_not_after_show_from_naming_show_until(admin_client):
        response = admin_client.post(
            URL,
            {"body": "Hi", "show_from": "2027-01-05T18:00:00Z", "show_until": "2027-01-05T18:00:00Z"},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"show_until": [ANNOUNCEMENT_ENDS_FIRST]}

    def it_refuses_an_unreadable_datetime_naming_the_field(admin_client):
        response = admin_client.post(
            URL, {"body": "Hi", "show_from": "next tuesday", "show_until": "2027-01-05T18:00:00Z"}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert list(response.json()) == ["show_from"]

    def it_refuses_a_negative_position(admin_client):
        response = admin_client.patch(_detail(_announcement()), {"position": -1}, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert list(response.json()) == ["position"]


def describe_partial_update():
    def it_changes_only_the_fields_sent(admin_client):
        start = timezone.now() + timedelta(days=2)
        announcement = _announcement("<p>Old</p>", show_from=start, position=3)

        response = admin_client.patch(_detail(announcement), {"body": "<p>New</p>"}, format="json")

        assert response.status_code == status.HTTP_200_OK
        announcement.refresh_from_db()
        assert announcement.body == "<p>New</p>"
        assert announcement.show_from == start
        assert announcement.is_active is True
        assert announcement.position == 3
        assert response.json()["status"] == "scheduled"

    def it_edits_active_dates_and_position(admin_client):
        announcement = _announcement(show_from=timezone.now() + timedelta(days=1))

        response = admin_client.patch(
            _detail(announcement),
            {"is_active": False, "show_from": None, "show_until": "2027-03-01T12:00:00Z", "position": 5},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        announcement.refresh_from_db()
        assert announcement.is_active is False
        assert announcement.show_from is None
        assert announcement.show_until == datetime.fromisoformat("2027-03-01T12:00:00+00:00")
        assert announcement.position == 5

    def it_keeps_the_original_author(admin_client, admin_member):
        author = User.objects.create(username="author")
        announcement = _announcement(created_by=author)

        admin_client.patch(_detail(announcement), {"body": "Edited"}, format="json")

        announcement.refresh_from_db()
        assert announcement.created_by == author

    def it_checks_a_new_end_against_the_saved_start(admin_client):
        start = timezone.now() + timedelta(days=2)
        announcement = _announcement(show_from=start)

        response = admin_client.patch(
            _detail(announcement), {"show_until": (start - timedelta(hours=1)).isoformat()}, format="json"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"show_until": [ANNOUNCEMENT_ENDS_FIRST]}
        announcement.refresh_from_db()
        assert announcement.show_until is None

    def it_answers_404_for_a_missing_message(admin_client):
        response = admin_client.patch(f"{URL}999999/", {"body": "Hi"}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND


def describe_destroy():
    def it_deletes_one(admin_client):
        kept = _announcement("<p>Kept</p>")
        gone = _announcement("<p>Gone</p>")

        response = admin_client.delete(_detail(gone))

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert list(Announcement.objects.all()) == [kept]
