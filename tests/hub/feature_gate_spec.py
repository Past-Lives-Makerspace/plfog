"""What a feature in the Admins and chosen people state does for each visitor (#1815).

Admins and chosen members get it as On: the sidebar entry, the Help page card and its pages.
Everyone else gets it as Hidden and is refused its pages (``hub.feature_gate``) the way
``fog_admin_required`` refuses: a signed out visitor goes to sign in, a member gets a 403. On,
Coming soon and Hidden still close nothing.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core import feature_access
from core.features import FEATURES, FeatureState
from core.models import FeatureAccess
from membership.models import Member
from tests.features import coming_soon, for_chosen_people, hide, turn_on
from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

_SPACES_ENTRY = b'href="/spaces/" class="hub-sidebar__link'
_SPACES_HELP_CARD = b"Looking for a space?"

# One page per feature that owns any, opened with no arguments.
_LANDING = {
    "catalog": "classes:public_list",
    "teach": "classes:teach_why",
    "directory": "hub_member_directory",
    "leadership": "hub_leadership_directory",
    "my_tab": "hub_tab_detail",
    "spaces": "hub_spaces",
    "orientations": "hub_orientations",
    "equipment": "hub_equipment_index",
    "voting": "hub_guild_voting",
    "wiki": "hub_wiki_home",
    "guilds": "hub_guild_directory",
}


def _member(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="p")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = username.title()
    member.save()
    return member


def _signed_in(client: Client, member: Member) -> Client:
    client.force_login(member.user)
    return client


def _sidebar(client: Client) -> bytes:
    body = client.get(reverse("hub_home")).content
    match = re.search(rb'<nav class="hub-sidebar__nav".*?</nav>', body, re.S)
    assert match is not None
    return match.group(0)


def _grant(key: str, member: Member) -> None:
    feature_access.grant(key, member, by=User.objects.create_superuser(username=f"granter-{member.pk}", password="p"))


def describe_spaces_for_admins_and_chosen_people():
    @pytest.fixture(autouse=True)
    def _chosen(db):
        for_chosen_people("spaces")

    def describe_a_chosen_member():
        @pytest.fixture
        def client_(client: Client) -> Client:
            member = _member("chosen-one")
            _grant("spaces", member)
            return _signed_in(client, member)

        def it_shows_spaces_in_the_sidebar(client_: Client):
            assert _SPACES_ENTRY in _sidebar(client_)

        def it_shows_the_spaces_card_on_the_help_page(client_: Client):
            assert _SPACES_HELP_CARD in client_.get(reverse("hub_help")).content

        def it_opens_the_spaces_page(client_: Client):
            assert client_.get(reverse("hub_spaces")).status_code == 200

        def it_lets_them_through_to_the_map_pages(client_: Client):
            # A marker that does not exist: the view's own 404 shows the gate let them through.
            assert client_.get(reverse("hub_map_hotspot_detail", args=[999999])).status_code == 404

    def describe_an_admin():
        def it_has_spaces_everywhere(client: Client):
            _signed_in(client, _member("chosen-admin", fog_role=Member.FogRole.ADMIN))
            assert _SPACES_ENTRY in _sidebar(client)
            assert _SPACES_HELP_CARD in client.get(reverse("hub_help")).content
            assert client.get(reverse("hub_spaces")).status_code == 200

    def describe_a_member_who_is_not_chosen():
        @pytest.fixture
        def client_(client: Client) -> Client:
            _grant("spaces", _member("someone-else"))
            return _signed_in(client, _member("not-chosen"))

        def it_shows_no_spaces_entry(client_: Client):
            assert _SPACES_ENTRY not in _sidebar(client_)

        def it_shows_no_spaces_help_card(client_: Client):
            assert _SPACES_HELP_CARD not in client_.get(reverse("hub_help")).content

        def it_refuses_the_spaces_page_naming_the_feature(client_: Client):
            response = client_.get(reverse("hub_spaces"))
            assert response.status_code == 403
            assert response.content.decode() == "You don't have access to Spaces."

        def it_refuses_the_map_pages(client_: Client):
            assert client_.get(reverse("hub_map_hotspot_detail", args=[999999])).status_code == 403
            assert client_.get(reverse("hub_org_map_edit")).status_code == 403

    def describe_a_signed_out_visitor():
        def it_sends_them_to_sign_in_and_back(client: Client):
            response = client.get(reverse("hub_spaces"))
            assert response.status_code == 302
            assert response["Location"] == f"{reverse('account_login')}?next=/spaces/"

    def describe_removing_a_chosen_member():
        def it_closes_spaces_to_them_on_their_next_request(client: Client):
            member = _member("soon-removed")
            _grant("spaces", member)
            _signed_in(client, member)
            assert client.get(reverse("hub_spaces")).status_code == 200
            feature_access.revoke("spaces", member, by=User.objects.get(username=f"granter-{member.pk}"))
            assert client.get(reverse("hub_spaces")).status_code == 403
            assert _SPACES_ENTRY not in _sidebar(client)


def describe_every_feature_in_the_registry():
    def it_names_a_landing_page_for_every_feature_that_owns_pages():
        assert set(_LANDING) == {feature.key for feature in FEATURES if feature.pages}

    @pytest.mark.parametrize("key", sorted(_LANDING))
    def it_refuses_its_pages_to_members_who_are_neither_admin_nor_chosen(client: Client, key: str):
        url = reverse(_LANDING[key])
        _signed_in(client, _member(f"plain-{key}"))
        turn_on(key)
        on_status = client.get(url).status_code
        assert on_status != 403
        for_chosen_people(key)
        assert client.get(url).status_code == 403

    @pytest.mark.parametrize("key", sorted(_LANDING))
    def it_opens_them_to_chosen_members_as_on_does(client: Client, key: str):
        url = reverse(_LANDING[key])
        member = _member(f"picked-{key}")
        _signed_in(client, member)
        turn_on(key)
        on_status = client.get(url).status_code
        for_chosen_people(key)
        _grant(key, member)
        assert client.get(url).status_code == on_status

    @pytest.mark.parametrize("key", sorted(_LANDING))
    def it_opens_them_to_admins_as_on_does(client: Client, key: str):
        url = reverse(_LANDING[key])
        _signed_in(client, _member(f"boss-{key}", fog_role=Member.FogRole.ADMIN))
        turn_on(key)
        on_status = client.get(url).status_code
        for_chosen_people(key)
        assert client.get(url).status_code == on_status


def describe_the_other_three_states():
    @pytest.mark.parametrize("key", sorted(_LANDING))
    @pytest.mark.parametrize("switch_off", [hide, coming_soon])
    def it_still_opens_every_page_by_its_link_for_a_plain_member(client: Client, key: str, switch_off):
        url = reverse(_LANDING[key])
        _signed_in(client, _member(f"link-{key}"))
        turn_on(key)
        on_status = client.get(url).status_code
        switch_off(key)
        assert client.get(url).status_code == on_status

    def it_keeps_a_hidden_spaces_page_open_to_a_signed_out_visitor(client: Client):
        hide("spaces")
        assert client.get(reverse("hub_spaces")).status_code == 200


def describe_the_public_classes_host():
    @pytest.fixture
    def public_host(settings) -> str:
        settings.PUBLIC_HOSTS = ["classes.example.test"]
        settings.ALLOWED_HOSTS = ["*"]
        return "classes.example.test"

    def it_refuses_spaces_there_to_a_signed_out_visitor(client: Client, public_host: str):
        for_chosen_people("spaces")
        response = client.get(reverse("hub_spaces"), HTTP_HOST=public_host)
        assert response.status_code == 302
        assert response["Location"].startswith(reverse("account_login"))

    def it_refuses_spaces_there_to_a_member_who_is_not_chosen(client: Client, public_host: str):
        for_chosen_people("spaces")
        _signed_in(client, _member("public-not-chosen"))
        assert client.get(reverse("hub_spaces"), HTTP_HOST=public_host).status_code == 403

    def it_opens_spaces_there_to_a_chosen_member(client: Client, public_host: str):
        for_chosen_people("spaces")
        member = _member("public-chosen")
        _grant("spaces", member)
        _signed_in(client, member)
        assert client.get(reverse("hub_spaces"), HTTP_HOST=public_host).status_code == 200

    def it_never_gates_the_catalog_there(client: Client, settings):
        settings.PUBLIC_HOSTS = ["classes.example.test"]
        settings.ALLOWED_HOSTS = ["*"]
        for_chosen_people("catalog")
        response = client.get(reverse("classes:public_list"), HTTP_HOST="classes.example.test")
        assert response.status_code == 200


def describe_per_visitor_reads():
    def it_shows_the_guild_wiki_tab_only_to_a_chosen_member(client: Client):
        wiki_tab = "@click=\"section = 'wiki'\">Wiki"
        guild = GuildFactory()
        for_chosen_people("wiki")
        chosen = _member("wiki-chosen")
        _grant("wiki", chosen)
        _signed_in(client, chosen)
        assert wiki_tab in client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        _signed_in(client, _member("wiki-not-chosen"))
        assert wiki_tab not in client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()

    def it_offers_reservations_on_the_calendar_only_to_a_chosen_member():
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory

        from hub.view_as import ViewAs
        from hub.views import _get_calendar_context

        for_chosen_people("equipment")
        chosen = _member("cal-chosen")
        _grant("equipment", chosen)

        from hub.calendar_entries import CalendarKind

        def chips(user) -> list[str]:
            request = RequestFactory().get("/")
            request.user = user
            request.view_as = ViewAs(frozenset({"member"}), None)
            return [kind for kind, _label in _get_calendar_context(request)["what_chips"]]

        assert CalendarKind.RESERVATION in chips(chosen.user)
        assert CalendarKind.RESERVATION not in chips(AnonymousUser())


def describe_my_tab_billing():
    def it_keeps_guild_buyables_off_for_a_chosen_member_because_billing_reads_the_site_state(client: Client):
        guild = GuildFactory()
        for_chosen_people("my_tab")
        member = _member("tab-chosen")
        _grant("my_tab", member)
        _signed_in(client, member)
        body = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert "section = 'buyables'" not in body
        assert FeatureAccess.objects.filter(member=member, feature_key="my_tab").exists()

    def it_is_not_on_site_wide():
        from core.features import is_on

        for_chosen_people("my_tab")
        assert is_on("my_tab") is False
        assert FeatureState.CHOSEN != FeatureState.ON
