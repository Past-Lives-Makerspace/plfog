"""The list of everything an API token can do on portal pages, built from the running routes (#1899)."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import pytest
from django.http import Http404, HttpRequest, HttpResponse
from django.test import RequestFactory
from django.urls import URLResolver, get_resolver, include, path, re_path

from core.action_fields import FieldReader
from core.middleware import CanonicalHostMiddleware, SurfaceMiddleware
from core.portal_actions import PortalAction, portal_actions, search
from core.portal_token import ADMIN_EMAIL_WRITES, REFUSED_AREAS, REFUSED_WRITES

HOSTS = {
    "members": "members.testserver",
    "public": "classes.testserver",
    "tours": "tours.testserver",
    "signage": "signage.testserver",
}


def brand_new(request: HttpRequest, row: int) -> HttpResponse:
    """Save a thing that
    was just built.

    The rest of the story.
    """
    raise AssertionError(request.POST["thing"])


#: This module is a URLconf too: the site's own routes and one more view nobody registered anywhere.
urlpatterns = [
    path("brand/<int:row>/new/", brand_new, name="brand_new"),
    re_path(r"^old/(?P<year>\d{4})/$", brand_new),
    path("", include("plfog.urls")),
]


@pytest.fixture(autouse=True)
def _rebuilt() -> Iterator[None]:
    """Each spec builds the list for its own settings, and leaves none behind."""
    portal_actions.cache_clear()
    yield
    portal_actions.cache_clear()


def _addresses(patterns: Any, address: str = "/") -> Iterator[str]:
    """Every address in the URLconf, walked here on its own so the list is not checked against itself."""
    for entry in patterns:
        found = address + str(entry.pattern).removeprefix("^")
        if isinstance(entry, URLResolver):
            yield from _addresses(entry.url_patterns, found)
        else:
            yield found


def _named(name: str) -> PortalAction:
    (action,) = [action for action in portal_actions() if action.name == name]
    return action


def describe_the_list():
    def it_holds_every_portal_route_outside_the_refused_areas(caplog: pytest.LogCaptureFixture):
        wanted = [
            address
            for address in _addresses(get_resolver().url_patterns)
            if not address.startswith((*REFUSED_AREAS, "/api/"))
        ]

        with caplog.at_level(logging.ERROR):
            listed = [action.path for action in portal_actions()]

        assert len(wanted) > 800
        assert listed == wanted
        assert not caplog.records  # Every view could be read.

    def it_shows_a_new_view_by_itself(settings: Any):
        settings.ROOT_URLCONF = __name__

        action = _named("brand_new")

        assert action.path == "/brand/<int:row>/new/"
        assert [(parameter.name, parameter.type) for parameter in action.parameters] == [("row", "int")]
        assert action.description == "Save a thing that was just built."
        assert [(field.name, field.where) for field in action.fields] == [("thing", "form")]
        assert action.methods == ("GET", "POST")
        assert action.fields_complete

    def it_names_a_route_with_no_name_as_the_call_log_does(settings: Any):
        settings.ROOT_URLCONF = __name__

        action = _named(f"{__name__}.brand_new")

        assert action.path == r"/old/(?P<year>\d{4})/$"
        assert [(parameter.name, parameter.type) for parameter in action.parameters] == [("year", "regex")]

    def it_reads_the_code_once_per_process():
        assert portal_actions() is portal_actions()

    def it_keeps_a_view_it_cannot_read_and_says_so(caplog: pytest.LogCaptureFixture):
        with patch.object(FieldReader, "read", side_effect=RuntimeError):
            actions = portal_actions()

        assert len(actions) > 800
        assert not any(action.fields_complete for action in actions)
        assert "Could not read the fields of" in caplog.text


def describe_a_row():
    @pytest.mark.parametrize(
        ("name", "methods", "fields"),
        [
            (
                "hub_guild_staff_add",
                ("POST",),
                {("member", "form"), ("role", "form"), ("custom_title", "form"), ("class_reviewer", "form")},
            ),
            ("hub_event_image_upload", ("POST",), {("image", "file")}),
        ],
    )
    def it_has_the_right_fields(name: str, methods: tuple[str, ...], fields: set[tuple[str, str]]):
        action = _named(name)

        assert action.methods == methods
        assert {(field.name, field.where) for field in action.fields} == fields
        assert action.fields_complete

    def it_has_the_right_fields_for_a_refund():
        action = _named("classes:admin_registration_refund")

        assert action.path == "/classes/admin/registrations/<int:pk>/refund/"
        assert {"amount", "send_back"} <= {field.name for field in action.fields if field.where == "form"}
        assert "POST" in action.methods

    def it_has_the_right_fields_for_a_tour_action():
        action = _named("tours:booking_cancel")

        assert action.surfaces == ("members",)
        assert "POST" in action.methods
        assert action.fields

    def it_marks_what_a_token_may_never_write():
        by_name = {action.name: action for action in portal_actions()}
        always = {name for name, action in by_name.items() if action.refused and action.refused.when == "always"}
        sometimes = {name for name, action in by_name.items() if action.refused and action.refused.when == "sometimes"}

        assert always == set(REFUSED_WRITES)
        assert sometimes == {*ADMIN_EMAIL_WRITES, "hub_user_settings"}
        assert by_name["hub_own_password"].refused.reason == REFUSED_WRITES["hub_own_password"]


def describe_the_surfaces():
    #: Views that answer 404 by themselves off their own host, which the middleware does not know.
    GUARDED = ("tours_public:", "tours_kiosk:", "signage_")

    @pytest.mark.django_db
    @pytest.mark.parametrize("surface", sorted(HOSTS))
    def it_agrees_with_the_middleware_on_every_route(settings: Any, surface: str):
        settings.ALLOWED_HOSTS = list(HOSTS.values())
        settings.PUBLIC_HOSTS = [HOSTS["public"]]
        settings.TOURS_HOSTS = [HOSTS["tours"]]
        settings.SIGNAGE_HOSTS = [HOSTS["signage"]]
        served = SurfaceMiddleware(CanonicalHostMiddleware(lambda request: HttpResponse("served")))
        wrong = []

        for action in portal_actions():
            request = RequestFactory().get(_example(action.path), headers={"host": HOSTS[surface]})
            try:
                is_served = served(request).content == b"served"
            except Http404:
                is_served = False
            # The tours host's root runs the booking page, which is listed under its own address.
            is_listed = surface in action.surfaces or (surface, action.path) == ("tours", "/")
            if is_served != is_listed and not (is_served and action.name.startswith(GUARDED)):
                wrong.append((action.name, action.path, is_listed))

        assert wrong == []


def _example(address: str) -> str:
    """An address the pattern matches."""
    examples = {"int": "1", "uuid": "0" * 8 + "-0000-0000-0000-" + "0" * 12}
    return re.sub(r"<(?:(\w+):)?\w+>", lambda match: examples.get(match[1], "x"), address)


def describe_search():
    def it_wants_every_word_in_the_name_the_path_or_the_description():
        found = [action.name for action in search("STAFF add")]

        assert "hub_guild_staff_add" in found
        assert "hub_guild_staff_remove" not in found
        assert [action.name for action in search("staff guilds assigns")] == ["hub_guild_staff_add"]
        assert search("no such words anywhere") == []

    def it_gives_everything_for_no_words():
        assert search("  ") == list(portal_actions())
