"""core.visit_source's visit log: each class page a browser opens before it signs up (Morlock, 2026-12-13).

A ``ClassVisit`` row is the bronze record: the page's path (never its query string or a token), the
website that sent the browser and the three utm labels, keyed by a random first-party cookie.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from classes.factories import RegistrationFactory
from core.models import ClassVisit
from core.visit_source import SESSION_KEY, VISITOR_COOKIE, attach_visits

pytestmark = pytest.mark.django_db

PUBLIC_HOST = "classes.pastlives.space"


def _visits():
    return list(ClassVisit.objects.order_by("id"))


def describe_the_visit_log():
    def it_writes_one_row_per_class_page_with_its_path_only(client):
        client.get("/classes/?utm_source=craigslist&utm_medium=classified&utm_campaign=dec&email=a@example.com")

        (visit,) = _visits()
        assert visit.path == "/classes/"
        assert (visit.utm_source, visit.utm_medium, visit.utm_campaign) == ("craigslist", "classified", "dec")
        assert visit.registration is None

    def it_sets_the_visitor_cookie_once_and_reuses_it(client):
        first = client.get("/classes/")
        cookie = first.cookies[VISITOR_COOKIE]
        assert cookie["httponly"] is True
        assert cookie["samesite"] == "Lax"
        assert cookie["max-age"] == 90 * 24 * 60 * 60
        assert not cookie["secure"]

        second = client.get("/classes/")

        assert VISITOR_COOKIE not in second.cookies
        assert {v.visitor for v in _visits()} == {cookie.value}

    def it_marks_the_cookie_secure_over_https(client):
        assert client.get("/classes/", secure=True).cookies[VISITOR_COOKIE]["secure"] is True

    def it_replaces_a_cookie_that_is_not_one_of_ours(client):
        client.cookies[VISITOR_COOKIE] = "<script>"
        response = client.get("/classes/")

        assert response.cookies[VISITOR_COOKIE].value != "<script>"
        assert _visits()[0].visitor == response.cookies[VISITOR_COOKIE].value

    def it_keeps_the_sending_sites_name_only(client):
        client.get("/classes/", HTTP_REFERER="https://www.google.com/search?q=welding+class")

        assert _visits()[0].site == "google.com"

    def it_keeps_no_site_for_a_click_inside_the_portal(client):
        client.get("/classes/", HTTP_REFERER="http://testserver/classes/category/x/")

        assert _visits()[0].site == ""

    def it_hides_the_token_of_a_booking_page(client):
        registration = RegistrationFactory()

        client.get(f"/classes/my/{registration.self_serve_token}/")

        assert _visits()[0].path == "/classes/my/<token>/"

    def it_cuts_overlong_labels_to_fit_their_fields(client):
        client.get("/classes/?utm_source=" + "a" * 300)

        assert len(_visits()[0].utm_source) == 100

    @override_settings(ALLOWED_HOSTS=[PUBLIC_HOST, "testserver"], PUBLIC_HOSTS=[PUBLIC_HOST])
    def it_keeps_the_tags_of_a_link_to_the_classes_hosts_front_door(client):
        client.get("/?utm_source=website", HTTP_HOST=PUBLIC_HOST, follow=True)

        assert [(v.path, v.utm_source) for v in _visits()] == [("/classes/", "website")]
        assert client.session[SESSION_KEY]["source"] == "website"

    def it_leaves_the_members_home_page_alone(client):
        client.get("/")

        assert _visits() == []

    @pytest.mark.parametrize(
        "agent",
        [
            "Mozilla/5.0 (compatible; Googlebot/2.1)",
            "facebookexternalhit/1.1 Crawler",
            "Baiduspider",
            "Slack Link Preview",
            "PLM-Sublog/1.0",
        ],
    )
    def it_skips_bots(client, agent):
        response = client.get("/classes/", HTTP_USER_AGENT=agent)

        assert _visits() == []
        assert VISITOR_COOKIE not in response.cookies

    def it_skips_head_posts_and_htmx_partials(client):
        client.head("/classes/")
        client.post("/classes/")
        client.get("/classes/", HTTP_HX_REQUEST="true")

        assert _visits() == []

    def it_skips_the_class_admin_and_teaching_screens(client, admin_user):
        client.force_login(admin_user)
        assert client.get("/classes/admin/").status_code == 200
        client.get("/classes/teach/")

        assert _visits() == []

    def it_skips_a_page_that_is_not_found(client):
        client.get("/classes/category/no-such-category/")

        assert _visits() == []

    def it_skips_pages_outside_the_class_pages(client):
        client.get("/static/css/hub.css")
        client.get("/health/")

        assert _visits() == []

    def it_never_fails_the_page_when_the_write_fails(client, monkeypatch):
        def boom(**kwargs):
            raise RuntimeError("database down")

        monkeypatch.setattr(ClassVisit.objects, "create", boom)

        assert client.get("/classes/").status_code == 200


def describe_attach_visits():
    def _request_with(rf, visitor):
        request = rf.get("/")
        if visitor:
            request.COOKIES[VISITOR_COOKIE] = visitor
        return request

    def it_hands_this_browsers_unattached_visits_to_the_registration(rf):
        earlier = RegistrationFactory()
        mine = ClassVisit.objects.create(visitor="me" * 8, path="/classes/")
        already = ClassVisit.objects.create(visitor="me" * 8, path="/classes/x/", registration=earlier)
        theirs = ClassVisit.objects.create(visitor="them" * 4, path="/classes/")
        registration = RegistrationFactory()

        assert attach_visits(_request_with(rf, "me" * 8), registration) == 1

        mine.refresh_from_db(), already.refresh_from_db(), theirs.refresh_from_db()
        assert mine.registration == registration
        assert already.registration == earlier
        assert theirs.registration is None

    def it_attaches_nothing_without_a_visitor_cookie(rf):
        ClassVisit.objects.create(visitor="me" * 8, path="/classes/")

        assert attach_visits(_request_with(rf, ""), RegistrationFactory()) == 0
        assert ClassVisit.objects.filter(registration__isnull=False).count() == 0


def describe_prune():
    _NOW = timezone.make_aware(datetime(2026, 12, 13, 12))

    def _visit(days_ago, registration=None):
        return ClassVisit.objects.create(
            visitor="v" * 16, path="/classes/", visited_at=_NOW - timedelta(days=days_ago), registration=registration
        )

    def it_deletes_unattached_visits_after_90_days_and_attached_ones_after_730():
        registration = RegistrationFactory()
        _visit(91)
        kept_loose = _visit(89)
        _visit(731, registration)
        kept_attached = _visit(400, registration)

        assert ClassVisit.prune(_NOW) == 2

        assert set(ClassVisit.objects.values_list("pk", flat=True)) == {kept_loose.pk, kept_attached.pk}


def describe_came_by():
    def it_names_the_tags_then_the_site_then_nothing():
        assert ClassVisit(utm_source="instagram", utm_medium="social", utm_campaign="").came_by == "instagram · social"
        assert ClassVisit(site="google.com").came_by == "google.com"
        assert ClassVisit().came_by == ""

    def it_reads_as_its_path_and_time():
        visit = ClassVisit(path="/classes/", visited_at=timezone.make_aware(datetime(2026, 12, 13, 9, 5)))
        assert str(visit) == "/classes/ @ 2026-12-13 09:05"
