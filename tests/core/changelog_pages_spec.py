"""The changelog loads on open (#1436): pages carry an empty container, and changelog_pages serves the entries."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils.html import escape

from core.models import PageView, SiteConfiguration
from membership.models import Member
from plfog.version import CHANGELOG, VERSION
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

URL = reverse("changelog_pages")
CLASSES = "classes.pastlives.space"
TOURS = "tours.pastlives.space"


@pytest.fixture(autouse=True)
def _hosts(settings) -> None:
    settings.ALLOWED_HOSTS = [CLASSES, TOURS, "testserver"]
    settings.PUBLIC_HOSTS = [CLASSES]
    settings.TOURS_HOSTS = [TOURS]


def _signed_in(status: str = Member.Status.ACTIVE) -> Client:
    MembershipPlanFactory()
    user = User.objects.create_user(username="reader", password="pw", email="reader@example.com")
    Member.objects.filter(user=user).update(status=status)
    client = Client()
    client.force_login(user)
    return client


def describe_a_page():
    def it_keeps_the_login_page_under_100_kb_with_no_entries_and_the_container():
        response = Client().get("/accounts/login/")

        assert response.status_code == 200
        assert len(response.content) < 100_000
        assert b"data-changelog-entry" not in response.content
        assert f'data-changelog-src="{URL}?v={VERSION}"'.encode() in response.content
        assert b"js/changelog.js" in response.content
        assert b'onclick="plChangelog.open()"' in response.content

    def it_carries_no_entries_on_a_members_hub_page():
        html = _signed_in().get(reverse("hub_beta_feedback")).content.decode()

        assert 'id="spotlight-changelog" data-changelog-pages' in html
        assert "data-changelog-entry" not in html
        assert escape(CHANGELOG[-1]["title"]) not in html


def describe_changelog_pages():
    def it_returns_every_entry_in_order_with_the_pager():
        html = Client().get(URL).content.decode()

        assert html.count("data-changelog-entry") == len(CHANGELOG)
        # Titles are compared as the page escapes them: a title with quotes ('Class times read "6 to 8 PM"')
        # is &quot; in the HTML, and a raw search for it failed on main (2026-12-11).
        assert html.index(escape(CHANGELOG[0]["title"])) < html.index(escape(CHANGELOG[-1]["title"]))
        assert "data-changelog-older" in html
        assert "<script" not in html

    def it_lets_the_browser_keep_this_release_for_a_year():
        response = Client().get(URL, {"v": VERSION})

        assert response["Cache-Control"] == "public, max-age=31536000, immutable"

    def it_does_not_let_another_release_be_kept():
        response = Client().get(URL, {"v": "0.0.1"})

        assert response.status_code == 200
        assert "max-age" not in response.get("Cache-Control", "")

    @pytest.mark.parametrize("host", [CLASSES, TOURS])
    def it_is_served_on_every_host(host: str):
        response = Client().get(URL, HTTP_HOST=host)

        assert response.status_code == 200
        assert b"data-changelog-entry" in response.content

    @pytest.mark.parametrize("host", ["testserver", CLASSES])
    def it_is_served_to_a_locked_out_member_whose_lockout_page_shows_the_badge(host: str):
        client = _signed_in(Member.Status.FORMER)

        assert client.get(reverse("hub_beta_feedback")).status_code == 302
        response = client.get(URL, HTTP_HOST=host)

        assert response.status_code == 200
        assert b"data-changelog-entry" in response.content

    def it_is_served_to_a_member_the_agreement_holds_back():
        config = SiteConfiguration.load()
        config.member_agreement_required = True
        config.member_agreement_url = "https://example.com/agreement"
        config.save()
        client = _signed_in()

        assert client.get(reverse("hub_beta_feedback")).status_code == 302
        response = client.get(URL)

        assert response.status_code == 200
        assert b"data-changelog-entry" in response.content

    def it_is_not_a_page_view():
        client = _signed_in()

        client.get(URL)

        assert not PageView.objects.filter(view_name="changelog_pages").exists()
