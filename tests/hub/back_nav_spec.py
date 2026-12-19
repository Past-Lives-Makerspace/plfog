"""The hub's one Back control (#1762, feedback request #79).

hub/base.html draws "‹ Back" at the top of every hub page below a sidebar destination; its href is
where a member with no history behind them goes. These specs pin which pages show it, where it falls
back to, that the sidebar and ``TOP_LEVEL_URL_NAMES`` never drift apart, and that no hub template
draws a top-of-page back link of its own again. The click itself (history or href) is driven in a
browser by tests/e2e/back_nav_spec.py.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import User
from django.test import Client
from django.urls import Resolver404, resolve, reverse

from hub.back_nav import SECTION_PARENTS, TOP_LEVEL_URL_NAMES, back_nav
from tests.features import turn_on
from tests.hq.factories import EventHubFactory
from tests.membership.factories import LocationFactory, MembershipPlanFactory, UserFactory

pytestmark = pytest.mark.django_db

_BACK = re.compile(r'<a href="([^"]*)" class="pl-back" data-pl-back>')


def _admin() -> User:
    return User.objects.create_superuser(username="back_admin", email="back_admin@example.com", password="p")


def _plain() -> User:
    from membership.models import Member

    MembershipPlanFactory()
    user = UserFactory(username="back_plain")
    Member.objects.filter(user=user).update(status=Member.Status.ACTIVE)
    return User.objects.get(pk=user.pk)


def _back_href(client: Client, url: str) -> str | None:
    """The Back control's href on ``url``, or None when the page draws none."""
    response = client.get(url)
    assert response.status_code == 200, url
    found = _BACK.findall(response.content.decode())
    assert len(found) <= 1, f"{url} draws {len(found)} Back controls"
    return found[0] if found else None


def describe_back_nav():
    def it_shows_nothing_on_a_sidebar_destination():
        for path in ("/home/", "/calendar/", "/guilds/ceramics-guild/", "/wiki/", "/sell/", "/manage/bookings/"):
            assert back_nav(path).show is False, path

    def it_falls_back_to_the_nearest_destination_above_the_page():
        assert back_nav("/sell/12/edit/").url == "/sell/"
        assert back_nav("/guilds/ceramics-guild/announcements/").url == "/guilds/ceramics-guild/"
        assert back_nav("/classes/teach/classes/3/").url == "/classes/teach/"
        assert back_nav("/manage/bookings/orientations/").url == "/manage/bookings/"

    def it_falls_back_to_the_section_destination_when_none_is_above():
        assert back_nav("/manage/members/").url == reverse("hub_admin_tools")
        assert back_nav("/announcements/compose/").url == reverse("hub_admin_tools")
        assert {url_name for _, url_name in SECTION_PARENTS} <= TOP_LEVEL_URL_NAMES

    def it_falls_back_to_home_otherwise():
        assert back_nav("/settings/").show is True
        assert back_nav("/settings/").url == reverse("hub_home")

    def it_falls_back_to_home_on_a_path_that_resolves_to_nothing():
        with pytest.raises(Resolver404):
            resolve("/no/such/page/")
        nav = back_nav("/no/such/page/")
        assert nav.show is True
        assert nav.url == reverse("hub_home")

    def it_names_only_urls_that_exist():
        for name in TOP_LEVEL_URL_NAMES:
            kwargs = {"slug": "x"} if name == "hub_guild_detail" else {}
            assert reverse(name, kwargs=kwargs)


def describe_the_back_nav_tag():
    def it_draws_nothing_without_a_request():
        from django.template import Context, Template

        rendered = Template("{% load hub_tags %}{% back_nav as back %}[{{ back.show }}|{{ back.url }}]").render(
            Context()
        )
        assert rendered == "[False|]"


def describe_the_sidebar_and_the_top_level_names():
    @pytest.fixture(autouse=True)
    def _setup(settings):
        settings.KNOWLEDGE_BASE_URL = "https://kb.example.org/"
        turn_on("wiki")
        turn_on("sell")
        EventHubFactory()

    @pytest.mark.parametrize("make_user", [_admin, _plain], ids=["admin", "plain_member"])
    def it_names_every_sidebar_destination(client: Client, make_user):
        client.force_login(make_user())
        body = client.get(reverse("hub_member_directory")).content.decode()
        nav = re.search(r'<nav class="hub-sidebar__nav".*?</nav>', body, re.S)
        assert nav is not None
        hrefs = {href.split("?")[0] for href in re.findall(r'href="(/[^"]*)"', nav.group(0))}
        hrefs.discard(reverse("account_logout"))
        assert hrefs, "the sidebar rendered no links"
        unnamed = sorted(href for href in hrefs if resolve(href).view_name not in TOP_LEVEL_URL_NAMES)
        assert unnamed == [], f"add these sidebar destinations to hub.back_nav.TOP_LEVEL_URL_NAMES: {unnamed}"


def describe_the_layout():
    def it_draws_back_on_a_page_below_the_sidebar(client: Client):
        client.force_login(_admin())
        assert _back_href(client, reverse("hub_user_settings")) == reverse("hub_home")

    def it_draws_none_on_a_sidebar_destination(client: Client):
        client.force_login(_admin())
        assert _back_href(client, reverse("hub_home")) is None
        assert _back_href(client, reverse("hub_member_directory")) is None

    def it_draws_none_for_a_signed_out_visitor(client: Client):
        assert _back_href(client, reverse("hub_help")) is None

    def it_takes_the_parent_a_page_names(client: Client):
        client.force_login(_admin())
        location = LocationFactory()
        url = reverse("hub_admin_location_edit", args=[location.pk])
        assert _back_href(client, url) == reverse("hub_admin_locations")

    def it_loads_its_script_once_from_the_head(client: Client):
        client.force_login(_admin())
        html = client.get(reverse("hub_user_settings")).content.decode()
        head, body = html.split("</head>", 1)
        assert head.count("js/back_nav.js") == 1
        assert "js/back_nav.js" not in body


# A link whose text starts with a left arrow or chevron: what every per-feature back link looked like.
_ARROW_LINK = re.compile(r"<a\b[^>]*>\s*(?:{%[^%]*%}\s*)?(?:&larr;|←|&#8249;|‹|<svg[^>]*>\s*<use[^>]*chev-left)", re.S)
# Where a page's own header begins; a back link above it is a top-of-page back link.
_TITLE = re.compile(r"<h1\b|page_header\.html|social/partials/_top\.html|<header\b")


def _hub_templates() -> list[Path]:
    root = Path(django_settings.BASE_DIR) / "templates"
    return [path for path in root.rglob("*.html") if '{% extends "hub/base.html" %}' in path.read_text()]


# A page that keeps a back link of its own, and why. Each one empties the layout's back_link while its own shows.
_OWN_BACK = {
    # Public: a signed out visitor from the HQ has no layout Back, and still needs the way back to the HQ.
    "templates/hub/event_detail.html",
}


def describe_no_page_draws_its_own_back():
    def it_finds_the_hub_templates():
        assert len(_hub_templates()) > 100

    def it_fails_a_hub_template_with_a_back_link_above_its_title():
        offenders = []
        for path in _hub_templates():
            text = path.read_text()
            content = text.split("{% block content %}", 1)[-1]
            title = _TITLE.search(content)
            head = content[: title.start()] if title else content
            if _ARROW_LINK.search(head) and str(path.relative_to(django_settings.BASE_DIR)) not in _OWN_BACK:
                offenders.append(str(path.relative_to(django_settings.BASE_DIR)))
        assert offenders == [], f"use the layout's Back and {{% block back_url %}} instead: {offenders}"

    def it_lists_only_pages_that_still_empty_the_layouts_back():
        for name in _OWN_BACK:
            assert "{% block back_link %}" in (Path(django_settings.BASE_DIR) / name).read_text(), name

    def it_catches_the_shape_it_forbids():
        sample = '<p><a href="/x/">&larr; Back to X</a></p><h1 class="hub-page-title">X</h1>'
        head = sample[: _TITLE.search(sample).start()]  # type: ignore[union-attr]
        assert _ARROW_LINK.search(head)
